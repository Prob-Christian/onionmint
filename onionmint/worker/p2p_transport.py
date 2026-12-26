#!/usr/bin/env python3
"""
OnionMint Direct P2P QUIC / AEAD UDP Stage-Hop Transport with WSS Relay Fallback.

Allows Stage `s_idx` to transmit binary `OMAT` activation frames directly to Stage `s_idx + 1`
over an authenticated ChaCha20-Poly1305 AEAD UDP/QUIC-style datagram channel (plus optional
`aioquic` / `aiortc` adapters when installed), bypassing coordinator hop latency on LAN/open WAN.
If direct peer delivery fails or times out within `probe_timeout_ms` (default 350ms),
senders transparently fall back to the Coordinator WSS tunnel (`fallback="wss_relay"`).
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import importlib.util
import ipaddress
import os
import socket
import struct
import time
from collections.abc import Callable
from typing import Any

try:
    from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305 as _CryptoChaCha20Poly1305
except ImportError:
    _CryptoChaCha20Poly1305 = None  # type: ignore[assignment,misc]

P2P_MAGIC = b"OP2P"
P2P_PKT_PING = 1
P2P_PKT_PONG = 2
P2P_PKT_OMAT = 3
P2P_PKT_ACK = 4
P2P_PKT_KEEPALIVE = 5

# RFC 5389 STUN Wire Protocol constants
STUN_MAGIC_COOKIE = 0x2112A442
STUN_BINDING_REQUEST = 0x0001
STUN_BINDING_RESPONSE = 0x0101
STUN_ATTR_MAPPED_ADDRESS = 0x0001
STUN_ATTR_XOR_MAPPED_ADDRESS = 0x0020

DEFAULT_STUN_SERVERS: tuple[tuple[str, int], ...] = (
    ("stun.cloudflare.com", 3478),
    ("stun.l.google.com", 19302),
)

_CANDIDATE_PRIORITY = {
    "host": 2130706431,
    "prflx": 1853824767,
    "srflx": 1694498815,
    "relay": 16777215,
}

# magic(4s), pkt_type(B), flags(B), chunk_idx(H), total_chunks(H), transfer_id(16s), nonce(12s) = 38 bytes
_P2P_HEADER_STRUCT = struct.Struct("!4sBBHH16s12s")
_STUN_HEADER_STRUCT = struct.Struct("!HHI12s")
_P2P_MAX_CHUNK_BYTES = 1100
_P2P_REASSEMBLY_TTL_SEC = 10.0
_P2P_MAX_INFLIGHT_REASSEMBLY = 256
_P2P_COOLDOWN_SEC = 30.0
_P2P_KEEPALIVE_INTERVAL_SEC = 15.0


def detect_p2p_backends() -> dict[str, bool]:
    """Reports available direct P2P transport capabilities without failing on optional deps."""
    return {
        "udp_aead": True,
        "chacha20poly1305": _CryptoChaCha20Poly1305 is not None,
        "aioquic": importlib.util.find_spec("aioquic") is not None,
        "aiortc": importlib.util.find_spec("aiortc") is not None,
    }


def parse_p2p_key(raw_key: bytes | str) -> bytes:
    if isinstance(raw_key, (bytes, bytearray, memoryview)):
        b = bytes(raw_key)
    else:
        s = str(raw_key or "").strip()
        if not s:
            raise ValueError("Empty P2P session key.")
        pad = "=" * ((4 - (len(s) % 4)) % 4)
        b = base64.urlsafe_b64decode((s + pad).encode("ascii"))
    if len(b) != 32:
        raise ValueError(f"P2P session key must be 32 bytes, got {len(b)}.")
    return b


def encode_p2p_key(key_bytes: bytes) -> str:
    if len(key_bytes) != 32:
        raise ValueError("P2P session key must be 32 bytes.")
    return base64.urlsafe_b64encode(key_bytes).decode("ascii").rstrip("=")


def parse_p2p_endpoint(endpoint: str) -> tuple[str, int]:
    ep = str(endpoint or "").strip()
    if not ep:
        raise ValueError("Empty P2P endpoint.")
    if ep.startswith("[") and "]:" in ep:
        host_part, port_part = ep[1:].rsplit("]:", 1)
    elif ":" in ep:
        host_part, port_part = ep.rsplit(":", 1)
    else:
        raise ValueError(f"Invalid P2P endpoint '{endpoint}'; expected host:port.")
    port = int(port_part)
    if port <= 0 or port > 65535:
        raise ValueError(f"Invalid P2P UDP port {port}.")
    return host_part.strip(), port


def _detect_advertise_ip(bind_host: str) -> str:
    bh = (bind_host or "").strip()
    if bh and bh not in ("0.0.0.0", "::"):
        return bh
    for target in ("10.0.0.1", "192.168.1.1", "8.8.8.8"):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect((target, 80))
                ip = str(s.getsockname()[0])
                if ip and not ip.startswith(("127.", "169.254.")):
                    return ip
        except OSError:
            pass
    return "127.0.0.1"


def _aead_encrypt(key: bytes, nonce: bytes, plaintext: bytes, aad: bytes) -> bytes:
    if _CryptoChaCha20Poly1305 is not None:
        return _CryptoChaCha20Poly1305(key).encrypt(nonce, plaintext, aad)
    # Fallback authenticated stream cipher for minimal worker venvs without `cryptography`
    out = bytearray(len(plaintext))
    counter = 0
    pos = 0
    while pos < len(plaintext):
        ks = hashlib.sha256(key + nonce + struct.pack("!I", counter)).digest()
        take = min(len(ks), len(plaintext) - pos)
        for i in range(take):
            out[pos + i] = plaintext[pos + i] ^ ks[i]
        pos += take
        counter += 1
    tag = hmac.new(key, aad + nonce + bytes(out), hashlib.sha256).digest()[:16]
    return bytes(out) + tag


def _aead_decrypt(key: bytes, nonce: bytes, ciphertext: bytes, aad: bytes) -> bytes:
    if _CryptoChaCha20Poly1305 is not None:
        return _CryptoChaCha20Poly1305(key).decrypt(nonce, ciphertext, aad)
    if len(ciphertext) < 16:
        raise ValueError("AEAD ciphertext shorter than 16-byte tag.")
    body = ciphertext[:-16]
    tag = ciphertext[-16:]
    expected = hmac.new(key, aad + nonce + body, hashlib.sha256).digest()[:16]
    if not hmac.compare_digest(tag, expected):
        raise ValueError("Invalid AEAD authentication tag.")
    out = bytearray(len(body))
    counter = 0
    pos = 0
    while pos < len(body):
        ks = hashlib.sha256(key + nonce + struct.pack("!I", counter)).digest()
        take = min(len(ks), len(body) - pos)
        for i in range(take):
            out[pos + i] = body[pos + i] ^ ks[i]
        pos += take
        counter += 1
    return bytes(out)


def is_stun_packet(data: bytes | bytearray | memoryview) -> bool:
    """Returns True if `data` matches an RFC 5389 STUN header (top 2 bits == 00 and magic cookie)."""
    if not isinstance(data, (bytes, bytearray, memoryview)) or len(data) < 20:
        return False
    b = bytes(data)
    if (b[0] & 0xC0) != 0:
        return False
    msg_len = struct.unpack("!H", b[2:4])[0]
    cookie = struct.unpack("!I", b[4:8])[0]
    if cookie != STUN_MAGIC_COOKIE:
        return False
    if (msg_len & 0x03) != 0 or len(b) < 20 + msg_len:
        return False
    return True


def build_stun_binding_request(tx_id: bytes | None = None) -> tuple[bytes, bytes]:
    """Builds an RFC 5389 STUN Binding Request (`0x0001`). Returns `(tx_id_12bytes, packet_bytes)`."""
    tx = os.urandom(12) if tx_id is None else bytes(tx_id)
    if len(tx) != 12:
        raise ValueError(f"STUN transaction ID must be 12 bytes, got {len(tx)}.")
    pkt = _STUN_HEADER_STRUCT.pack(STUN_BINDING_REQUEST, 0, STUN_MAGIC_COOKIE, tx)
    return tx, pkt


def build_stun_binding_response(tx_id: bytes, peer_addr: tuple[str, int]) -> bytes:
    """Builds an RFC 5389 STUN Binding Success Response (`0x0101`) with XOR-MAPPED-ADDRESS and MAPPED-ADDRESS."""
    tx = bytes(tx_id)
    if len(tx) != 12:
        raise ValueError(f"STUN transaction ID must be 12 bytes, got {len(tx)}.")
    ip_str = str(peer_addr[0]).split("%")[0].strip()
    port = int(peer_addr[1]) & 0xFFFF
    ip_obj = ipaddress.ip_address(ip_str)
    xport = port ^ (STUN_MAGIC_COOKIE >> 16)
    cookie_bytes = struct.pack("!I", STUN_MAGIC_COOKIE)

    if ip_obj.version == 4:
        family = 0x01
        xip = bytes(a ^ b for a, b in zip(ip_obj.packed, cookie_bytes))
    else:
        family = 0x02
        mask = cookie_bytes + tx
        xip = bytes(a ^ b for a, b in zip(ip_obj.packed, mask))

    xor_val = struct.pack("!BBH", 0, family, xport) + xip
    map_val = struct.pack("!BBH", 0, family, port) + ip_obj.packed
    body = (
        struct.pack("!HH", STUN_ATTR_XOR_MAPPED_ADDRESS, len(xor_val))
        + xor_val
        + struct.pack("!HH", STUN_ATTR_MAPPED_ADDRESS, len(map_val))
        + map_val
    )
    hdr = _STUN_HEADER_STRUCT.pack(STUN_BINDING_RESPONSE, len(body), STUN_MAGIC_COOKIE, tx)
    return hdr + body


def parse_stun_message(data: bytes | bytearray | memoryview) -> dict[str, Any]:
    """Parses an RFC 5389 STUN packet and extracts mapped address (preferring XOR-MAPPED-ADDRESS)."""
    b = bytes(data)
    if not is_stun_packet(b):
        raise ValueError("Invalid RFC 5389 STUN packet.")
    msg_type, msg_len, _cookie, tx_id = _STUN_HEADER_STRUCT.unpack(b[:20])
    attrs = b[20 : 20 + msg_len]
    xor_mapped: tuple[str, int] | None = None
    mapped: tuple[str, int] | None = None
    cookie_bytes = struct.pack("!I", STUN_MAGIC_COOKIE)

    off = 0
    while off + 4 <= len(attrs):
        attr_type, attr_len = struct.unpack("!HH", attrs[off : off + 4])
        val_start = off + 4
        val_end = val_start + attr_len
        if val_end > len(attrs):
            break
        val = attrs[val_start:val_end]
        if attr_type in (STUN_ATTR_XOR_MAPPED_ADDRESS, STUN_ATTR_MAPPED_ADDRESS) and len(val) >= 8:
            _res, family, raw_port = struct.unpack("!BBH", val[:4])
            raw_ip = val[4:]
            if attr_type == STUN_ATTR_XOR_MAPPED_ADDRESS:
                port = raw_port ^ (STUN_MAGIC_COOKIE >> 16)
                if family == 0x01 and len(raw_ip) >= 4:
                    ip_b = bytes(a ^ b for a, b in zip(raw_ip[:4], cookie_bytes))
                    xor_mapped = (str(ipaddress.IPv4Address(ip_b)), port)
                elif family == 0x02 and len(raw_ip) >= 16:
                    mask = cookie_bytes + tx_id
                    ip_b = bytes(a ^ b for a, b in zip(raw_ip[:16], mask))
                    xor_mapped = (str(ipaddress.IPv6Address(ip_b)), port)
            else:
                port = raw_port
                if family == 0x01 and len(raw_ip) >= 4:
                    mapped = (str(ipaddress.IPv4Address(raw_ip[:4])), port)
                elif family == 0x02 and len(raw_ip) >= 16:
                    mapped = (str(ipaddress.IPv6Address(raw_ip[:16])), port)
        off += 4 + ((attr_len + 3) & ~3)

    chosen = xor_mapped or mapped or (None, None)
    return {
        "msg_type": msg_type,
        "tx_id": tx_id,
        "mapped_ip": chosen[0],
        "mapped_port": chosen[1],
    }


def _parse_stun_server_list(raw: str | None) -> list[tuple[str, int]]:
    if raw is None:
        return list(DEFAULT_STUN_SERVERS)
    text = raw.strip()
    if not text:
        return []
    out: list[tuple[str, int]] = []
    for item in text.split(","):
        tok = item.strip()
        if not tok:
            continue
        if tok.startswith("[") and "]:" in tok:
            h, p = tok[1:].rsplit("]:", 1)
            out.append((h.strip(), int(p)))
        elif ":" in tok:
            h, p = tok.rsplit(":", 1)
            out.append((h.strip(), int(p)))
        else:
            out.append((tok, 3478))
    return out


class _StunServerProtocol(asyncio.DatagramProtocol):
    def __init__(self) -> None:
        self.transport: asyncio.DatagramTransport | None = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        if self.transport is None or self.transport.is_closing():
            return
        if not is_stun_packet(data):
            return
        try:
            msg = parse_stun_message(data)
            if msg["msg_type"] == STUN_BINDING_REQUEST:
                resp = build_stun_binding_response(msg["tx_id"], addr)
                self.transport.sendto(resp, addr)
        except Exception:
            pass


class StunUdpServer:
    """Lightweight pure-Python RFC 5389 STUN Binding responder over asyncio UDP."""

    def __init__(self, bind_host: str = "0.0.0.0", bind_port: int = 3478) -> None:
        self.bind_host = (bind_host or "0.0.0.0").strip()
        self.bind_port = max(0, int(bind_port))
        self._transport: asyncio.DatagramTransport | None = None
        self._bound_port: int = 0
        self._endpoint: str = ""

    @property
    def bound_port(self) -> int:
        return self._bound_port

    @property
    def endpoint(self) -> str:
        return self._endpoint

    async def start(self) -> str:
        if self._transport is not None and not self._transport.is_closing() and self._endpoint:
            return self._endpoint
        loop = asyncio.get_running_loop()
        transport, _proto = await loop.create_datagram_endpoint(
            _StunServerProtocol,
            local_addr=(self.bind_host, self.bind_port),
        )
        self._transport = transport
        sockname = transport.get_extra_info("sockname")
        self._bound_port = int(sockname[1]) if sockname else self.bind_port
        host_disp = self.bind_host if self.bind_host not in ("0.0.0.0", "::") else "127.0.0.1"
        self._endpoint = f"{host_disp}:{self._bound_port}"
        return self._endpoint

    async def close(self) -> None:
        if self._transport is not None:
            self._transport.close()
            self._transport = None
        self._bound_port = 0
        self._endpoint = ""


class _P2PDatagramProtocol(asyncio.DatagramProtocol):
    def __init__(self, channel: DirectP2PStageChannel) -> None:
        self.channel = channel

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        if is_stun_packet(data):
            self.channel._on_stun_datagram(data, addr)
            return
        self.channel._on_datagram_received(data, addr)

    def error_received(self, exc: Exception) -> None:
        _ = exc

    def connection_lost(self, exc: Exception | None) -> None:
        _ = exc


class DirectP2PStageChannel:
    """
    Authenticated ChaCha20-Poly1305 AEAD UDP/QUIC-style datagram channel for direct
    Stage s -> Stage s+1 `OMAT` activation frame delivery with STUN/ICE-Lite NAT traversal
    and automatic WSS relay fallback.
    """

    def __init__(
        self,
        bind_host: str = "0.0.0.0",
        bind_port: int = 0,
        advertise_host: str | None = None,
        session_key: bytes | str | None = None,
        probe_timeout_ms: int = 350,
    ) -> None:
        self.bind_host = (bind_host or "0.0.0.0").strip()
        self.bind_port = max(0, int(bind_port))
        self.advertise_host = advertise_host.strip() if advertise_host else None
        self.session_key = parse_p2p_key(session_key) if session_key is not None else os.urandom(32)
        self.session_key_b64 = encode_p2p_key(self.session_key)
        self.probe_timeout_ms = max(50, int(probe_timeout_ms))
        self.backends = detect_p2p_backends()

        self._transport: asyncio.DatagramTransport | None = None
        self._bound_port: int = 0
        self._endpoint: str = ""
        self.candidates: list[dict[str, Any]] = []
        self.nat_type: str = "unknown"
        self._peer_keys: dict[str, bytes] = {}
        self._peer_id_by_key: dict[bytes, set[str]] = {}
        self._active_peer_endpoints: dict[str, tuple[str, int]] = {}
        self._prflx_candidates: dict[str, dict[str, Any]] = {}
        self._prflx_by_peer: dict[str, dict[str, Any]] = {}
        self._peer_cooldowns: dict[str, float] = {}
        self._peer_cooldown_endpoints: dict[str, set[str]] = {}
        self._pending_stun: dict[bytes, asyncio.Future[tuple[str, int, tuple[str, int]]]] = {}
        self._pending_probes: dict[bytes, tuple[bytes, asyncio.Future[tuple[float, tuple[str, int]]]]] = {}
        self._active_punch_waiters: dict[str, tuple[bytes, asyncio.Future[tuple[float, tuple[str, int]]], bytes, list[bytes]]] = {}
        self._pending_acks: dict[bytes, tuple[bytes, asyncio.Future[tuple[str, int]]]] = {}
        self._reassembly: dict[bytes, dict[str, Any]] = {}
        self._omat_handler: Callable[[bytes, tuple[str, int]], Any] | None = None
        self._recv_queue: asyncio.Queue[tuple[bytes, tuple[str, int]]] = asyncio.Queue(maxsize=256)
        self._handler_tasks: set[asyncio.Task[Any]] = set()
        self._keepalive_task: asyncio.Task[Any] | None = None

    @property
    def endpoint(self) -> str:
        return self._endpoint

    @property
    def bound_port(self) -> int:
        return self._bound_port

    def capabilities(self) -> dict[str, Any]:
        return {
            "p2p_endpoint": self._endpoint,
            "p2p_session_key": self.session_key_b64,
            "p2p_protocol": "op2p_chacha20poly1305_udp",
            "p2p_probe_timeout_ms": self.probe_timeout_ms,
            "p2p_backends": dict(self.backends),
            "p2p_candidates": list(self.candidates),
            "p2p_nat_type": self.nat_type,
        }

    def register_peer_key(
        self,
        peer_id_or_endpoint: str,
        peer_key: bytes | str,
        peer_id: str | None = None,
    ) -> None:
        key_b = parse_p2p_key(peer_key)
        ident = str(peer_id_or_endpoint).strip()
        if ident:
            self._peer_keys[ident] = key_b
        if peer_id:
            pid = str(peer_id).strip()
            if pid:
                self._peer_keys[pid] = key_b
                self._peer_id_by_key.setdefault(key_b, set()).add(pid)

    def register_omat_handler(self, handler: Callable[[bytes, tuple[str, int]], Any]) -> None:
        self._omat_handler = handler

    def is_peer_cooled_down(self, endpoint: str = "", peer_id: str | None = None) -> bool:
        now = time.monotonic()
        keys_to_check = [k for k in (str(endpoint or "").strip(), str(peer_id or "").strip()) if k]
        for k in keys_to_check:
            exp = self._peer_cooldowns.get(k)
            if exp is not None:
                if exp > now:
                    return True
                self._peer_cooldowns.pop(k, None)
        return False

    def _set_peer_cooldown(
        self,
        endpoint: str = "",
        peer_id: str | None = None,
        cooldown_sec: float = _P2P_COOLDOWN_SEC,
    ) -> None:
        exp = time.monotonic() + max(0.1, float(cooldown_sec))
        ep_clean = str(endpoint or "").strip()
        pid_clean = str(peer_id or "").strip()
        if ep_clean:
            self._peer_cooldowns[ep_clean] = exp
            if pid_clean:
                self._peer_cooldown_endpoints.setdefault(pid_clean, set()).add(ep_clean)
        if pid_clean:
            self._peer_cooldowns[pid_clean] = exp

    def _clear_peer_cooldown(
        self,
        endpoint: str = "",
        peer_id: str | None = None,
        extra_endpoints: list[str] | None = None,
    ) -> None:
        keys = [str(endpoint or "").strip(), str(peer_id or "").strip(), *(extra_endpoints or [])]
        pid_clean = str(peer_id or "").strip()
        if pid_clean and pid_clean in self._peer_cooldown_endpoints:
            keys.extend(self._peer_cooldown_endpoints.pop(pid_clean))
        for k in keys:
            if k:
                self._peer_cooldowns.pop(k, None)

    def get_best_endpoint(self, next_p2p: dict[str, Any] | str) -> str:
        if isinstance(next_p2p, str):
            return next_p2p.strip()
        if not isinstance(next_p2p, dict):
            return ""
        peer_id = str(next_p2p.get("node_id") or "").strip()
        if peer_id and peer_id in self._active_peer_endpoints:
            ip, port = self._active_peer_endpoints[peer_id]
            return f"{ip}:{port}"
        if peer_id and peer_id in self._prflx_by_peer:
            c = self._prflx_by_peer[peer_id]
            return f"{c['ip']}:{c['port']}"
        cands = list(next_p2p.get("p2p_candidates") or [])
        valid: list[dict[str, Any]] = []
        for c in cands:
            if isinstance(c, dict) and c.get("ip") and c.get("port"):
                valid.append(c)
        if valid:
            # Prefer srflx for WAN reachability, then prflx, then host
            type_order = {"prflx": 3, "srflx": 2, "host": 1, "relay": 0}
            valid.sort(
                key=lambda c: (type_order.get(str(c.get("type", "host")), 0), int(c.get("priority", 0))),
                reverse=True,
            )
            return f"{valid[0]['ip']}:{int(valid[0]['port'])}"
        return str(next_p2p.get("p2p_endpoint") or "").strip()

    async def start(self) -> str:
        if self._transport is not None and not self._transport.is_closing() and self._endpoint:
            return self._endpoint
        loop = asyncio.get_running_loop()
        transport, _proto = await loop.create_datagram_endpoint(
            lambda: _P2PDatagramProtocol(self),
            local_addr=(self.bind_host, self.bind_port),
        )
        self._transport = transport
        sockname = transport.get_extra_info("sockname")
        self._bound_port = int(sockname[1]) if sockname else self.bind_port
        adv_host = self.advertise_host or _detect_advertise_ip(self.bind_host)
        self._endpoint = f"{adv_host}:{self._bound_port}"
        if not self.candidates:
            self.candidates = [{
                "type": "host",
                "ip": adv_host,
                "port": self._bound_port,
                "priority": _CANDIDATE_PRIORITY["host"],
            }]
        return self._endpoint

    def _ensure_keepalive_task(self) -> None:
        if self._keepalive_task is not None and not self._keepalive_task.done():
            return
        try:
            self._keepalive_task = asyncio.create_task(self._keepalive_loop())
        except RuntimeError:
            pass

    async def _keepalive_loop(self) -> None:
        while self._transport is not None and not self._transport.is_closing():
            await asyncio.sleep(_P2P_KEEPALIVE_INTERVAL_SEC)
            for peer_id, addr in list(self._active_peer_endpoints.items()):
                ep = f"{addr[0]}:{addr[1]}"
                key = self._peer_keys.get(peer_id) or self._peer_keys.get(ep)
                if key is not None:
                    try:
                        await self.send_keepalive(ep, key)
                    except Exception:
                        pass

    async def send_keepalive(self, endpoint: str, peer_key: bytes | str) -> bool:
        if self._transport is None or self._transport.is_closing():
            return False
        try:
            host, port = parse_p2p_endpoint(endpoint)
            key = parse_p2p_key(peer_key)
            pkt = self._pack_packet(P2P_PKT_KEEPALIVE, key, os.urandom(16), b"OP2P_KA")
            self._transport.sendto(pkt, (host, port))
            return True
        except Exception:
            return False

    async def gather_candidates(
        self,
        stun_servers: list[tuple[str, int] | str | dict[str, Any]] | None = None,
        timeout_ms: int = 750,
    ) -> list[dict[str, Any]]:
        """
        Gathers ICE-Lite `host` and `srflx` candidates over the SAME bound UDP socket
        and classifies NAT topology (`open_or_cone`, `symmetric`, or `host_only`).
        """
        await self.start()
        assert self._transport is not None
        local_ip = self.advertise_host or _detect_advertise_ip(self.bind_host)
        host_cand = {
            "type": "host",
            "ip": local_ip,
            "port": int(self._bound_port),
            "priority": _CANDIDATE_PRIORITY["host"],
        }

        raw_servers: list[tuple[str, int]] = []
        if stun_servers is None:
            env_stun = os.environ.get("ONIONMINT_STUN_SERVERS")
            raw_servers = _parse_stun_server_list(env_stun)
        else:
            for item in stun_servers:
                if isinstance(item, tuple) and len(item) >= 2:
                    raw_servers.append((str(item[0]).strip(), int(item[1])))
                elif isinstance(item, dict) and item.get("host"):
                    raw_servers.append((str(item["host"]).strip(), int(item.get("port") or 3478)))
                elif isinstance(item, str) and item.strip():
                    raw_servers.extend(_parse_stun_server_list(item))

        eff_timeout = max(0.05, int(timeout_ms) / 1000.0)
        sock = self._transport.get_extra_info("socket")
        sock_family = sock.family if sock is not None else socket.AF_INET
        loop = asyncio.get_running_loop()

        async def _query_one_stun(s_host: str, s_port: int) -> tuple[str, int] | None:
            if self._transport is None or self._transport.is_closing():
                return None
            try:
                infos = await asyncio.wait_for(
                    loop.getaddrinfo(s_host, s_port, family=sock_family, type=socket.SOCK_DGRAM),
                    timeout=eff_timeout,
                )
                if not infos:
                    return None
                target_addr = (infos[0][4][0], int(infos[0][4][1]))
            except Exception:
                return None

            tx_id, req_pkt = build_stun_binding_request()
            fut: asyncio.Future[tuple[str, int, tuple[str, int]]] = loop.create_future()
            self._pending_stun[tx_id] = fut
            try:
                self._transport.sendto(req_pkt, target_addr)
                deadline = loop.time() + eff_timeout
                # Single retransmit halfway if needed
                first_wait = min(0.25, eff_timeout * 0.45)
                try:
                    mapped_ip, mapped_port, _srv = await asyncio.wait_for(asyncio.shield(fut), timeout=first_wait)
                    return mapped_ip, int(mapped_port)
                except asyncio.TimeoutError:
                    rem = deadline - loop.time()
                    if rem <= 0.01 or self._transport is None or self._transport.is_closing():
                        return None
                    self._transport.sendto(req_pkt, target_addr)
                    mapped_ip, mapped_port, _srv = await asyncio.wait_for(fut, timeout=rem)
                    return mapped_ip, int(mapped_port)
            except Exception:
                return None
            finally:
                self._pending_stun.pop(tx_id, None)

        srflx_responses: list[tuple[str, int]] = []
        if raw_servers:
            results = await asyncio.gather(
                *(_query_one_stun(h, p) for h, p in raw_servers),
                return_exceptions=True,
            )
            for res in results:
                if isinstance(res, tuple) and len(res) == 2 and res[0] and int(res[1]) > 0:
                    srflx_responses.append((str(res[0]), int(res[1])))

        if not srflx_responses:
            self.nat_type = "host_only"
        elif len(set(srflx_responses)) == 1:
            self.nat_type = "open_or_cone"
        else:
            self.nat_type = "symmetric"

        srflx_cands: list[dict[str, Any]] = []
        seen_srflx: set[tuple[str, int]] = set()
        for ip_s, port_i in srflx_responses:
            if (ip_s, port_i) in seen_srflx:
                continue
            seen_srflx.add((ip_s, port_i))
            srflx_cands.append({
                "type": "srflx",
                "ip": ip_s,
                "port": port_i,
                "priority": _CANDIDATE_PRIORITY["srflx"],
            })

        self.candidates = [host_cand] + srflx_cands
        if not self.advertise_host and srflx_cands:
            best_srflx = srflx_cands[0]
            if (best_srflx["ip"], best_srflx["port"]) != (local_ip, int(self._bound_port)):
                self._endpoint = f"{best_srflx['ip']}:{best_srflx['port']}"
        return list(self.candidates)

    async def close(self) -> None:
        if self._keepalive_task is not None and not self._keepalive_task.done():
            self._keepalive_task.cancel()
        self._keepalive_task = None
        for tx_id, fut in list(self._pending_stun.items()):
            if not fut.done():
                fut.set_exception(ConnectionError("P2P channel closed."))
            self._pending_stun.pop(tx_id, None)
        for tid, (_k, fut) in list(self._pending_probes.items()):
            if not fut.done():
                fut.set_exception(ConnectionError("P2P channel closed."))
            self._pending_probes.pop(tid, None)
        for tid, (_k, fut) in list(self._pending_acks.items()):
            if not fut.done():
                fut.set_exception(ConnectionError("P2P channel closed."))
            self._pending_acks.pop(tid, None)
        for task in list(self._handler_tasks):
            task.cancel()
        self._handler_tasks.clear()
        self._reassembly.clear()
        if self._transport is not None:
            self._transport.close()
            self._transport = None
        self._endpoint = ""
        self._bound_port = 0

    def _pack_packet(
        self,
        pkt_type: int,
        key: bytes,
        transfer_id: bytes,
        payload: bytes,
        chunk_idx: int = 0,
        total_chunks: int = 1,
        flags: int = 0,
    ) -> bytes:
        nonce = os.urandom(12)
        hdr = _P2P_HEADER_STRUCT.pack(
            P2P_MAGIC,
            int(pkt_type),
            int(flags),
            int(chunk_idx),
            int(total_chunks),
            transfer_id[:16].ljust(16, b"\x00"),
            nonce,
        )
        aad = hdr[:26]
        ct = _aead_encrypt(key, nonce, payload, aad)
        return hdr + ct

    def _candidate_keys_for_addr(self, addr: tuple[str, int], extra_key: bytes | None = None) -> list[bytes]:
        keys: list[bytes] = []
        if extra_key is not None:
            keys.append(extra_key)
        ep = f"{addr[0]}:{addr[1]}"
        if ep in self._peer_keys and self._peer_keys[ep] not in keys:
            keys.append(self._peer_keys[ep])
        if self.session_key not in keys:
            keys.append(self.session_key)
        for k in self._peer_keys.values():
            if k not in keys:
                keys.append(k)
        return keys

    def _try_decrypt_packet(
        self,
        pkt_bytes: bytes,
        candidate_keys: list[bytes],
    ) -> tuple[int, int, int, int, bytes, bytes, bytes] | None:
        if len(pkt_bytes) < _P2P_HEADER_STRUCT.size + 16:
            return None
        hdr = pkt_bytes[: _P2P_HEADER_STRUCT.size]
        magic, pkt_type, flags, chunk_idx, total_chunks, transfer_id, nonce = _P2P_HEADER_STRUCT.unpack(hdr)
        if magic != P2P_MAGIC:
            return None
        aad = hdr[:26]
        ct = pkt_bytes[_P2P_HEADER_STRUCT.size :]
        for k in candidate_keys:
            try:
                pt = _aead_decrypt(k, nonce, ct, aad)
                return pkt_type, flags, chunk_idx, total_chunks, transfer_id, pt, k
            except Exception:
                continue
        return None

    def _prune_reassembly(self, now: float) -> None:
        expired = [
            tid for tid, rec in self._reassembly.items()
            if (now - float(rec.get("ts", 0.0))) > _P2P_REASSEMBLY_TTL_SEC
        ]
        for tid in expired:
            self._reassembly.pop(tid, None)
        while len(self._reassembly) > _P2P_MAX_INFLIGHT_REASSEMBLY:
            oldest = next(iter(self._reassembly))
            self._reassembly.pop(oldest, None)

    def _on_stun_datagram(self, data: bytes, addr: tuple[str, int]) -> None:
        try:
            msg = parse_stun_message(data)
        except Exception:
            return
        mtype = msg["msg_type"]
        tx_id = msg["tx_id"]
        if mtype == STUN_BINDING_RESPONSE:
            fut = self._pending_stun.get(tx_id)
            if fut is not None and not fut.done() and msg["mapped_ip"] and msg["mapped_port"]:
                fut.set_result((str(msg["mapped_ip"]), int(msg["mapped_port"]), addr))
        elif mtype == STUN_BINDING_REQUEST:
            if self._transport is not None and not self._transport.is_closing():
                try:
                    resp = build_stun_binding_response(tx_id, addr)
                    self._transport.sendto(resp, addr)
                except Exception:
                    pass

    def _record_prflx(self, addr: tuple[str, int], used_key: bytes, peer_id: str | None = None) -> None:
        ep = f"{addr[0]}:{int(addr[1])}"
        cand = {
            "type": "prflx",
            "ip": str(addr[0]),
            "port": int(addr[1]),
            "priority": _CANDIDATE_PRIORITY["prflx"],
        }
        self._prflx_candidates[ep] = cand
        self._peer_keys[ep] = used_key
        if peer_id:
            self._prflx_by_peer[peer_id] = cand
            self._active_peer_endpoints[peer_id] = (str(addr[0]), int(addr[1]))
            self._peer_keys[peer_id] = used_key
            self._peer_id_by_key.setdefault(used_key, set()).add(peer_id)
            self._clear_peer_cooldown(endpoint=ep, peer_id=peer_id)
            self._ensure_keepalive_task()
            waiter = self._active_punch_waiters.get(peer_id)
            if waiter is not None and self._transport is not None and not self._transport.is_closing():
                w_key, w_fut, w_payload, w_tids = waiter
                if not w_fut.done():
                    tid = os.urandom(16)
                    w_tids.append(tid)
                    self._pending_probes[tid] = (w_key, w_fut)
                    try:
                        self._transport.sendto(self._pack_packet(P2P_PKT_PING, w_key, tid, w_payload), addr)
                    except OSError:
                        pass
        else:
            for pid in self._peer_id_by_key.get(used_key, ()):
                self._prflx_by_peer[pid] = cand
                self._active_peer_endpoints.setdefault(pid, (str(addr[0]), int(addr[1])))
                self._clear_peer_cooldown(endpoint=ep, peer_id=pid)

    def _on_datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        if len(data) < _P2P_HEADER_STRUCT.size + 16:
            return
        transfer_id_peek = data[10:26]
        extra_k: bytes | None = None
        if transfer_id_peek in self._pending_probes:
            extra_k = self._pending_probes[transfer_id_peek][0]
        elif transfer_id_peek in self._pending_acks:
            extra_k = self._pending_acks[transfer_id_peek][0]

        parsed = self._try_decrypt_packet(data, self._candidate_keys_for_addr(addr, extra_key=extra_k))
        if parsed is None:
            return
        pkt_type, _flags, chunk_idx, total_chunks, transfer_id, pt, used_key = parsed

        if pkt_type == P2P_PKT_KEEPALIVE:
            return

        if pkt_type == P2P_PKT_PING:
            sender_pid: str | None = None
            if pt.startswith(b"OP2P_PING:"):
                sender_pid = pt[len(b"OP2P_PING:") :].decode("utf-8", errors="ignore").strip() or None
            self._record_prflx(addr, used_key, peer_id=sender_pid)
            if self._transport is not None and not self._transport.is_closing():
                pong = self._pack_packet(P2P_PKT_PONG, used_key, transfer_id, pt)
                self._transport.sendto(pong, addr)
            return

        if pkt_type == P2P_PKT_PONG:
            entry = self._pending_probes.get(transfer_id)
            if entry is not None:
                _k, fut = entry
                if not fut.done():
                    fut.set_result((time.perf_counter(), addr))
            return

        if pkt_type == P2P_PKT_ACK:
            entry = self._pending_acks.get(transfer_id)
            if entry is not None:
                _k, fut = entry
                if not fut.done():
                    fut.set_result(addr)
            return

        if pkt_type == P2P_PKT_OMAT:
            if total_chunks <= 1:
                full_frame = pt
            else:
                if chunk_idx >= total_chunks or total_chunks > 4096:
                    return
                now = time.monotonic()
                self._prune_reassembly(now)
                rec = self._reassembly.get(transfer_id)
                if rec is None or rec.get("total") != total_chunks:
                    rec = {"total": total_chunks, "chunks": {}, "ts": now}
                    self._reassembly[transfer_id] = rec
                rec["chunks"][chunk_idx] = pt
                rec["ts"] = now
                if len(rec["chunks"]) < total_chunks:
                    return
                self._reassembly.pop(transfer_id, None)
                full_frame = b"".join(rec["chunks"][i] for i in range(total_chunks))

            if self._transport is not None and not self._transport.is_closing():
                ack_pkt = self._pack_packet(P2P_PKT_ACK, used_key, transfer_id, b"OK")
                self._transport.sendto(ack_pkt, addr)

            if self._recv_queue.full():
                try:
                    self._recv_queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                self._recv_queue.put_nowait((full_frame, addr))
            except asyncio.QueueFull:
                pass

            if self._omat_handler is not None:
                try:
                    res = self._omat_handler(full_frame, addr)
                    if asyncio.iscoroutine(res):
                        task = asyncio.create_task(res)
                        self._handler_tasks.add(task)
                        task.add_done_callback(self._handler_tasks.discard)
                except Exception:
                    pass

    async def recv_omat_frame(self, timeout_sec: float = 5.0) -> tuple[bytes, tuple[str, int]]:
        return await asyncio.wait_for(self._recv_queue.get(), timeout=timeout_sec)

    async def probe_peer(
        self,
        endpoint: str,
        peer_key: bytes | str,
        timeout_ms: int | None = None,
    ) -> dict[str, Any]:
        await self.start()
        assert self._transport is not None
        eff_timeout_ms = max(20, int(timeout_ms if timeout_ms is not None else self.probe_timeout_ms))
        try:
            host, port = parse_p2p_endpoint(endpoint)
            key = parse_p2p_key(peer_key)
        except Exception as exc:
            return {"reachable": False, "endpoint": endpoint, "error": str(exc)}

        tid = os.urandom(16)
        fut: asyncio.Future[tuple[float, tuple[str, int]]] = asyncio.get_running_loop().create_future()
        self._pending_probes[tid] = (key, fut)
        t0 = time.perf_counter()
        try:
            pkt = self._pack_packet(P2P_PKT_PING, key, tid, b"OP2P_PING")
            self._transport.sendto(pkt, (host, port))
            t_done, peer_addr = await asyncio.wait_for(fut, timeout=eff_timeout_ms / 1000.0)
            ep_str = f"{peer_addr[0]}:{peer_addr[1]}"
            self._clear_peer_cooldown(endpoint=endpoint, extra_endpoints=[ep_str])
            return {
                "reachable": True,
                "endpoint": endpoint,
                "resolved_addr": ep_str,
                "rtt_ms": round((t_done - t0) * 1000.0, 2),
            }
        except Exception as exc:
            return {
                "reachable": False,
                "endpoint": endpoint,
                "error": f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__,
            }
        finally:
            self._pending_probes.pop(tid, None)

    async def punch_peer(
        self,
        peer_id: str,
        peer_candidates: list[dict[str, Any]] | list[str],
        peer_key: bytes | str,
        timeout_ms: int = 600,
        from_peer_id: str | None = None,
    ) -> dict[str, Any]:
        """
        Simultaneously punches all candidate endpoints of `peer_id` using staggered
        authenticated `P2P_PKT_PING` bursts (0ms, 50ms, 120ms, 240ms) and resolves
        immediately on the first authenticated `P2P_PKT_PONG`.
        """
        await self.start()
        assert self._transport is not None
        pid = str(peer_id or "").strip()
        eff_timeout_sec = max(0.05, int(timeout_ms) / 1000.0)
        try:
            key = parse_p2p_key(peer_key)
        except Exception as exc:
            return {"reachable": False, "peer_id": pid, "error": str(exc)}

        if pid:
            self.register_peer_key(pid, key, peer_id=pid)

        dedup_targets: list[tuple[str, str, int]] = []
        seen_ep: set[tuple[str, int]] = set()
        cand_type_by_ep: dict[str, str] = {}
        for item in (peer_candidates or []):
            if isinstance(item, dict):
                ip = str(item.get("ip") or "").strip()
                try:
                    port = int(item.get("port") or 0)
                except (TypeError, ValueError):
                    port = 0
                ctype = str(item.get("type") or "host").strip()
            else:
                try:
                    ip, port = parse_p2p_endpoint(str(item))
                    ctype = "host"
                except Exception:
                    continue
            if not ip or port <= 0 or port > 65535:
                continue
            ep_key = (ip, port)
            ep_str = f"{ip}:{port}"
            self.register_peer_key(ep_str, key, peer_id=pid or None)
            if ep_key in seen_ep:
                continue
            seen_ep.add(ep_key)
            cand_type_by_ep[ep_str] = ctype
            dedup_targets.append((ctype, ip, port))

        if not dedup_targets:
            return {"reachable": False, "peer_id": pid, "error": "No valid candidate endpoints."}

        loop = asyncio.get_running_loop()
        win_fut: asyncio.Future[tuple[float, tuple[str, int]]] = loop.create_future()
        tids: list[bytes] = []
        t0 = time.perf_counter()
        deadline = loop.time() + eff_timeout_sec
        ping_payload = f"OP2P_PING:{from_peer_id}".encode("utf-8") if from_peer_id else b"OP2P_PING"
        burst_offsets = (0.0, 0.05, 0.12, 0.24)
        prev_offset = 0.0
        if pid:
            self._active_punch_waiters[pid] = (key, win_fut, ping_payload, tids)

        try:
            for offset in burst_offsets:
                wait_delta = offset - prev_offset
                prev_offset = offset
                if wait_delta > 0:
                    rem = deadline - loop.time()
                    if rem <= 0 or win_fut.done():
                        break
                    try:
                        await asyncio.wait_for(asyncio.shield(win_fut), timeout=min(wait_delta, rem))
                        break
                    except asyncio.TimeoutError:
                        pass
                if win_fut.done() or self._transport is None or self._transport.is_closing():
                    break
                for _ctype, host, port in dedup_targets:
                    tid = os.urandom(16)
                    tids.append(tid)
                    self._pending_probes[tid] = (key, win_fut)
                    pkt = self._pack_packet(P2P_PKT_PING, key, tid, ping_payload)
                    try:
                        self._transport.sendto(pkt, (host, port))
                    except OSError:
                        pass

            if not win_fut.done():
                rem = deadline - loop.time()
                if rem > 0:
                    await asyncio.wait_for(win_fut, timeout=rem)

            t_done, peer_addr = win_fut.result()
            ep_str = f"{peer_addr[0]}:{int(peer_addr[1])}"
            ctype = cand_type_by_ep.get(ep_str, "prflx")
            if ctype == "prflx" or ep_str not in cand_type_by_ep:
                self._record_prflx(peer_addr, key, peer_id=pid or None)
            if pid:
                self._active_peer_endpoints[pid] = (str(peer_addr[0]), int(peer_addr[1]))
            self._peer_keys[ep_str] = key
            self._clear_peer_cooldown(
                endpoint=ep_str,
                peer_id=pid or None,
                extra_endpoints=list(cand_type_by_ep.keys()),
            )
            self._ensure_keepalive_task()
            return {
                "reachable": True,
                "peer_id": pid,
                "selected_endpoint": ep_str,
                "candidate_type": ctype,
                "rtt_ms": round((t_done - t0) * 1000.0, 2),
            }
        except Exception as exc:
            return {
                "reachable": False,
                "peer_id": pid,
                "error": f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__,
            }
        finally:
            if pid:
                self._active_punch_waiters.pop(pid, None)
            for tid in tids:
                self._pending_probes.pop(tid, None)

    async def send_omat_frame(
        self,
        endpoint: str,
        peer_key: bytes | str,
        frame_bytes: bytes,
        timeout_ms: int | None = None,
        relay_fallback: Callable[[bytes], Any] | None = None,
        peer_id: str | None = None,
    ) -> dict[str, Any]:
        """
        Attempts authenticated ChaCha20-Poly1305 direct P2P delivery of `frame_bytes` to `endpoint`.
        If direct delivery fails or times out within `timeout_ms` (default `probe_timeout_ms=350`),
        transparently falls back to `relay_fallback(frame_bytes)` (`fallback="wss_relay"`) and
        records a 30s per-peer cooldown so subsequent frames avoid repeated timeout stalls.
        """
        eff_timeout_ms = max(20, int(timeout_ms if timeout_ms is not None else self.probe_timeout_ms))
        direct_err: str | None = None

        eff_endpoint = str(endpoint or "").strip()
        if peer_id and peer_id in self._active_peer_endpoints:
            a_ip, a_port = self._active_peer_endpoints[peer_id]
            eff_endpoint = f"{a_ip}:{a_port}"

        if self.is_peer_cooled_down(eff_endpoint, peer_id=peer_id):
            direct_err = "peer_cooldown_active"
        else:
            try:
                await self.start()
                assert self._transport is not None
                host, port = parse_p2p_endpoint(eff_endpoint)
                key = parse_p2p_key(peer_key)
                tid = os.urandom(16)
                total_chunks = max(1, (len(frame_bytes) + _P2P_MAX_CHUNK_BYTES - 1) // _P2P_MAX_CHUNK_BYTES)
                fut: asyncio.Future[tuple[str, int]] = asyncio.get_running_loop().create_future()
                self._pending_acks[tid] = (key, fut)
                t0 = time.perf_counter()
                try:
                    for c_idx in range(total_chunks):
                        chunk = frame_bytes[c_idx * _P2P_MAX_CHUNK_BYTES : (c_idx + 1) * _P2P_MAX_CHUNK_BYTES]
                        pkt = self._pack_packet(
                            P2P_PKT_OMAT,
                            key,
                            tid,
                            chunk,
                            chunk_idx=c_idx,
                            total_chunks=total_chunks,
                        )
                        self._transport.sendto(pkt, (host, port))
                    peer_addr = await asyncio.wait_for(fut, timeout=eff_timeout_ms / 1000.0)
                    self._clear_peer_cooldown(endpoint=eff_endpoint, peer_id=peer_id)
                    return {
                        "ok": True,
                        "transport": "p2p_udp",
                        "fallback": None,
                        "endpoint": eff_endpoint,
                        "peer_addr": f"{peer_addr[0]}:{peer_addr[1]}",
                        "chunks": total_chunks,
                        "bytes_sent": len(frame_bytes),
                        "rtt_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                    }
                finally:
                    self._pending_acks.pop(tid, None)
            except Exception as exc:
                direct_err = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
                self._set_peer_cooldown(eff_endpoint, peer_id=peer_id)

        if relay_fallback is not None:
            relay_res = relay_fallback(frame_bytes)
            if asyncio.iscoroutine(relay_res):
                relay_res = await relay_res
            return {
                "ok": True,
                "transport": "wss_relay",
                "fallback": "wss_relay",
                "direct_error": direct_err,
                "bytes_sent": len(frame_bytes),
                "relay_result": relay_res,
            }

        return {
            "ok": False,
            "transport": "wss_relay",
            "fallback": "wss_relay",
            "direct_error": direct_err,
            "bytes_sent": 0,
        }
