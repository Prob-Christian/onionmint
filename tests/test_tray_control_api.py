"""Tests for Milestone M1: Headless Tray Engine, Loopback /_tray/* Control API, and Token ACLs."""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest


ROOT_DIR = Path(__file__).resolve().parents[1]
TRAY_CS = ROOT_DIR / "tray" / "OnionMintTray.cs"
TRAY_EXE = ROOT_DIR / "dist" / "OnionMintTray.exe"

TEST_ACCOUNT_KEY = "9876-5432-1098-7654"
TEST_ROOM_CODE = "alpha-bravo-charlie-delta-echo-foxtrot"
TEST_HF_TOKEN = "hf_TestSecretToken987654321"
TEST_PROXY_API_KEY = "sk-test-secret-proxy-key-42"


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _assert_no_cors_headers(headers: httpx.Headers) -> None:
    for forbidden in (
        "access-control-allow-origin",
        "access-control-allow-methods",
        "access-control-allow-headers",
    ):
        assert forbidden not in headers, f"Unexpected CORS header {forbidden!r} on /_tray/* response"


def _raw_http_request(host: str, port: int, raw_request: bytes) -> tuple[int, dict[str, str], str]:
    with socket.create_connection((host, port), timeout=5.0) as sock:
        sock.sendall(raw_request)
        chunks: list[bytes] = []
        while True:
            blk = sock.recv(4096)
            if not blk:
                break
            chunks.append(blk)
    raw = b"".join(chunks)
    head_bytes, _, body_bytes = raw.partition(b"\r\n\r\n")
    head_lines = head_bytes.decode("ascii", errors="replace").split("\r\n")
    status_code = int(head_lines[0].split(" ", 2)[1])
    hdrs: dict[str, str] = {}
    for line in head_lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            hdrs[k.strip().lower()] = v.strip()
    return status_code, hdrs, body_bytes.decode("utf-8", errors="replace")


def _split_top_level_params(param_str: str) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    for ch in param_str:
        if ch in "<([":
            depth += 1
            buf.append(ch)
        elif ch in ">)]":
            depth = max(0, depth - 1)
            buf.append(ch)
        elif ch == "," and depth == 0:
            item = "".join(buf).strip()
            if item:
                parts.append(item)
            buf.clear()
        else:
            buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _verify_user_only_ntfs_acl(*paths: Path) -> None:
    if not paths:
        return
    quoted_targets = ", ".join(f"'{str(p).replace(chr(39), chr(39) * 2)}'" for p in paths)
    ps_script = f"""
$ErrorActionPreference = "Stop"
$targets = @({quoted_targets})
$me = [System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value
foreach ($target in $targets) {{
    $acl = Get-Acl -LiteralPath $target
    if (-not $acl.AreAccessRulesProtected) {{
        throw "ACL inheritance is NOT protected on $target"
    }}
    $rules = @($acl.Access)
    if ($rules.Count -lt 1) {{
        throw "Expected at least 1 ACE on $target"
    }}
    foreach ($r in $rules) {{
        $sid = $r.IdentityReference.Translate([System.Security.Principal.SecurityIdentifier]).Value
        if ($sid -ne $me) {{
            throw "Unexpected ACE for SID $sid (expected only current user $me) on $target"
        }}
        if ($r.AccessControlType -ne [System.Security.AccessControl.AccessControlType]::Allow) {{
            throw "Unexpected non-Allow ACE on $target"
        }}
    }}
}}
Write-Output "ACL_OK"
"""
    res = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_script],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert res.returncode == 0, f"NTFS ACL check failed for {paths}:\n{res.stdout}\n{res.stderr}"
    assert "ACL_OK" in res.stdout


def test_tray_cs_csharp5_syntax_method_order_and_proxy_constructors():
    assert TRAY_CS.is_file(), f"Missing {TRAY_CS}"
    src = TRAY_CS.read_text(encoding="utf-8")

    # Strict C# 5.0 syntax & non-admin guardrails
    assert '$"' not in src, "C# 6 string interpolation ($\"...\") is forbidden in OnionMintTray.cs"
    assert "?." not in src, "C# 6 null-conditional (?.) is forbidden in OnionMintTray.cs"
    assert "?[" not in src, "C# 6 null-conditional (?[) is forbidden in OnionMintTray.cs"
    assert "nameof(" not in src, "C# 6 nameof() is forbidden in OnionMintTray.cs"
    assert not re.search(r"\bout\s+var\b", src), "C# 7 out var is forbidden in OnionMintTray.cs"
    assert "HttpListener" not in src, "HttpListener is forbidden in OnionMintTray.cs"
    assert "MainModule" not in src, "Process.MainModule is forbidden in OnionMintTray.cs"

    # Method declaration order invariant
    idx_self = src.index("private void RunQuickSelfCheckAsync()")
    idx_loop = src.index("private void RunPipelineWorkerLoop()")
    idx_ded = src.index("private static int DedicatedModelIdToIndex", idx_loop)
    assert idx_self < idx_loop < idx_ded

    # M1 headless & control API contract markers
    for tok in (
        "--headless",
        "--parent-pid",
        "tray_ui.token",
        "/_tray/state",
        "/_tray/action",
        "/_tray/snippets",
        "/_tray/logs",
        "WriteTrayJsonResponse",
    ):
        assert tok in src, f"Missing M1 contract token {tok!r} in OnionMintTray.cs"

    # Existing 9-, 10-, and 11-parameter LocalOpenAiProxyServer constructors preserved
    proxy_idx = src.index("private class LocalOpenAiProxyServer")
    proxy_tail = src[proxy_idx:]
    ctor_matches = re.findall(
        r"public\s+LocalOpenAiProxyServer\s*\(([^)]*)\)",
        proxy_tail,
        flags=re.DOTALL,
    )
    param_counts = {len(_split_top_level_params(m)) for m in ctor_matches}
    for required_arity in (9, 10, 11):
        assert required_arity in param_counts, (
            f"Missing {required_arity}-arg LocalOpenAiProxyServer constructor; found arities {sorted(param_counts)}"
        )


@pytest.mark.skipif(sys.platform != "win32", reason="Windows .NET Framework 4.8 assembly required")
def test_compiled_tray_preserves_proxy_constructors_and_render_preview_skips_token(tmp_path: Path):
    assert TRAY_EXE.is_file(), f"Missing compiled {TRAY_EXE}"

    # 1. Verify 9/10/11-arg LocalOpenAiProxyServer constructors via .NET reflection
    ps_refl = f"""
$ErrorActionPreference = "Stop"
[Reflection.Assembly]::LoadFrom('{str(TRAY_EXE).replace("'", "''")}') | Out-Null
$flags = [Reflection.BindingFlags]"Instance,NonPublic,Public"
$top = [AppDomain]::CurrentDomain.GetAssemblies() | ForEach-Object {{ $_.GetTypes() }} | Where-Object {{ $_.FullName -eq "ErgoGridTray.TrayControlForm" }} | Select-Object -First 1
$proxyType = $top.GetNestedType("LocalOpenAiProxyServer", [Reflection.BindingFlags]"NonPublic,Public")
if ($null -eq $proxyType) {{ throw "LocalOpenAiProxyServer type not found" }}
$counts = @($proxyType.GetConstructors($flags) | ForEach-Object {{ $_.GetParameters().Count }})
Write-Output ($counts -join ",")
"""
    refl_res = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_refl],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert refl_res.returncode == 0, f"Reflection check failed:\n{refl_res.stdout}\n{refl_res.stderr}"
    arities = {int(x) for x in refl_res.stdout.strip().splitlines()[-1].split(",") if x.strip()}
    for required_arity in (9, 10, 11):
        assert required_arity in arities, f"Compiled LocalOpenAiProxyServer missing {required_arity}-arg constructor: {arities}"

    # 2. Verify --render-preview never creates tray_ui.token
    preview_dir = tmp_path / "preview"
    preview_localappdata = tmp_path / "preview_localappdata"
    preview_localappdata.mkdir(parents=True, exist_ok=True)
    real_token = Path(os.environ["LOCALAPPDATA"]) / "OnionMint" / "tray_ui.token"
    real_token_existed = real_token.exists()
    real_token_mtime = real_token.stat().st_mtime_ns if real_token_existed else None

    env = os.environ.copy()
    env["LOCALAPPDATA"] = str(preview_localappdata)
    prev_res = subprocess.run(
        [str(TRAY_EXE), "--render-preview", str(preview_dir)],
        cwd=str(ROOT_DIR),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert prev_res.returncode == 0, f"--render-preview failed:\n{prev_res.stdout}\n{prev_res.stderr}"
    assert not (preview_localappdata / "OnionMint" / "tray_ui.token").exists(), (
        "--render-preview must never write tray_ui.token"
    )
    if real_token_existed:
        assert real_token.stat().st_mtime_ns == real_token_mtime, (
            "--render-preview must never touch existing tray_ui.token"
        )
    else:
        assert not real_token.exists(), "--render-preview must never create real tray_ui.token"


@pytest.mark.skipif(sys.platform != "win32", reason="Executes Windows OnionMintTray.exe --headless")
def test_headless_tray_control_api_security_masking_actions_snippets_and_logs(tmp_path: Path):
    assert TRAY_EXE.is_file(), f"Missing compiled {TRAY_EXE}"

    # Mock coordinator so headless tray never hits real internet
    class MockCoordHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            if self.path.startswith("/v1/models"):
                body = json.dumps({
                    "object": "list",
                    "data": [{"id": "flagship-35b-moe", "object": "model"}],
                }).encode("utf-8")
            elif self.path.startswith("/api/my/overview"):
                body = json.dumps({
                    "usd_earned": 0.1425,
                    "credits": 142.5,
                    "tokens_served": 0,
                }).encode("utf-8")
            elif self.path.startswith("/api/downloads/tray-manifest"):
                body = json.dumps({"version": "0.6.1"}).encode("utf-8")
            else:
                body = b'{"ok":true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:
            clen = int(self.headers.get("Content-Length", "0") or "0")
            if clen > 0:
                self.rfile.read(clen)
            body = b'{"ok":true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    coord_port = _find_free_port()
    coord_srv = ThreadingHTTPServer(("127.0.0.1", coord_port), MockCoordHandler)
    threading.Thread(target=coord_srv.serve_forever, daemon=True).start()

    proxy_port = _find_free_port()
    coord_url = f"http://127.0.0.1:{coord_port}"
    proxy_url = f"http://127.0.0.1:{proxy_port}"

    # Prepare isolated env + back up any existing user config/token files so host state is untouched
    iso_localappdata = tmp_path / "localappdata"
    iso_userprofile = tmp_path / "userprofile"
    iso_localappdata.mkdir(parents=True, exist_ok=True)
    iso_userprofile.mkdir(parents=True, exist_ok=True)

    real_home_work = Path.home() / ".onionmint-worker"
    real_cfg = real_home_work / "tray_config.json"
    real_diag = real_home_work / "tray_diagnostics.log"
    real_token_dir = Path(os.environ["LOCALAPPDATA"]) / "OnionMint"
    real_token = real_token_dir / "tray_ui.token"

    backup_dir = tmp_path / "backup"
    backup_dir.mkdir(parents=True, exist_ok=True)
    backed_up: list[tuple[Path, Path | None]] = []
    for orig in (real_cfg, real_diag, real_token):
        if orig.exists():
            bak = backup_dir / f"{orig.parent.name}__{orig.name}"
            shutil.copy2(orig, bak)
            backed_up.append((orig, bak))
        else:
            backed_up.append((orig, None))

    test_cfg = {
        "coordinator_url": coord_url,
        "account_wallet": TEST_ACCOUNT_KEY,
        "pool_mode": "room",
        "room_code": TEST_ROOM_CODE,
        "hf_token": TEST_HF_TOKEN,
        "local_proxy_enabled": True,
        "local_proxy_port": proxy_port,
        "local_proxy_api_key": TEST_PROXY_API_KEY,
        "local_proxy_default_model": "auto",
        "pipeline_slice_model": "off",
        "onboarding_completed": True,
        "onboarding_mode": "private_room",
    }

    # Seed config in both isolated USERPROFILE and real ~/.onionmint-worker (since .NET GetFolderPath ignores USERPROFILE)
    for work_root in (iso_userprofile / ".onionmint-worker", real_home_work):
        work_root.mkdir(parents=True, exist_ok=True)
        (work_root / "tray_config.json").write_text(json.dumps(test_cfg), encoding="utf-8")

    # Remove stale real token before launch so we can detect which path the binary writes
    if real_token.exists():
        real_token.unlink()

    env = os.environ.copy()
    env["LOCALAPPDATA"] = str(iso_localappdata)
    env["USERPROFILE"] = str(iso_userprofile)
    env["ONIONMINT_HUB_URL"] = coord_url

    proc = subprocess.Popen(
        [
            str(TRAY_EXE),
            "--headless",
            "--parent-pid",
            str(os.getpid()),
            "--proxy-port",
            str(proxy_port),
        ],
        cwd=str(ROOT_DIR),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    try:
        # Wait for /health to respond on our ephemeral port
        health_data: dict[str, Any] | None = None
        for _ in range(80):
            if proc.poll() is not None:
                out_b, err_b = proc.communicate(timeout=2)
                pytest.fail(
                    f"OnionMintTray.exe --headless exited early with code {proc.returncode}.\n"
                    f"STDOUT: {out_b.decode('utf-8', errors='replace')}\n"
                    f"STDERR: {err_b.decode('utf-8', errors='replace')}"
                )
            try:
                r = httpx.get(f"{proxy_url}/health", timeout=0.5)
                if r.status_code == 200:
                    health_data = r.json()
                    break
            except Exception:
                pass
            time.sleep(0.1)

        assert health_data is not None, "Headless tray proxy did not become ready on /health"
        assert health_data.get("proxy") == "onionmint-tray"
        assert int(health_data.get("port", 0)) == proxy_port

        # 1. Token file existence, 64 lowercase hex chars, no BOM/newline, and user-only NTFS ACL
        iso_token = iso_localappdata / "OnionMint" / "tray_ui.token"
        token_path = iso_token if iso_token.is_file() else real_token
        assert token_path.is_file(), (
            f"tray_ui.token not found at either {iso_token} or {real_token}"
        )
        raw_token_bytes = token_path.read_bytes()
        assert not raw_token_bytes.startswith((b"\xef\xbb\xbf", b"\xff\xfe", b"\xfe\xff")), (
            "tray_ui.token must not contain a BOM"
        )
        assert len(raw_token_bytes) == 64, f"Expected 64 bytes in tray_ui.token, got {len(raw_token_bytes)}"
        assert re.fullmatch(rb"[0-9a-f]{64}", raw_token_bytes), (
            "tray_ui.token must be 64 lowercase ASCII hex chars with no newline or whitespace"
        )
        token = raw_token_bytes.decode("ascii")
        _verify_user_only_ntfs_acl(token_path.parent, token_path)

        auth_headers = {"X-OnionMint-Tray-Token": token}

        # 2. Security & CORS checks on /_tray/*
        unauth_r = httpx.get(f"{proxy_url}/_tray/state", timeout=3.0)
        assert unauth_r.status_code == 401
        _assert_no_cors_headers(unauth_r.headers)

        bad_tok_r = httpx.get(
            f"{proxy_url}/_tray/state",
            headers={"X-OnionMint-Tray-Token": "0" * 64},
            timeout=3.0,
        )
        assert bad_tok_r.status_code == 401
        _assert_no_cors_headers(bad_tok_r.headers)

        origin_r = httpx.get(
            f"{proxy_url}/_tray/state",
            headers={"X-OnionMint-Tray-Token": token, "Origin": "http://evil.example"},
            timeout=3.0,
        )
        assert origin_r.status_code == 403
        _assert_no_cors_headers(origin_r.headers)

        opt_r = httpx.options(
            f"{proxy_url}/_tray/state",
            headers={"Origin": "http://evil.example"},
            timeout=3.0,
        )
        assert opt_r.status_code == 403
        _assert_no_cors_headers(opt_r.headers)

        bad_host_status, bad_host_hdrs, _ = _raw_http_request(
            "127.0.0.1",
            proxy_port,
            (
                f"GET /_tray/state HTTP/1.1\r\n"
                f"Host: evil.example\r\n"
                f"X-OnionMint-Tray-Token: {token}\r\n"
                f"Connection: close\r\n\r\n"
            ).encode("ascii"),
        )
        assert bad_host_status == 403
        assert "access-control-allow-origin" not in bad_host_hdrs

        # Pre-body header-only rejection checks on POST /_tray/action (no body sent)
        unauth_cl_status, unauth_cl_hdrs, _ = _raw_http_request(
            "127.0.0.1",
            proxy_port,
            (
                f"POST /_tray/action HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{proxy_port}\r\n"
                f"Content-Type: application/json\r\n"
                f"Content-Length: 50000000\r\n"
                f"Connection: close\r\n\r\n"
            ).encode("ascii"),
        )
        assert unauth_cl_status == 401
        _assert_no_cors_headers(httpx.Headers(unauth_cl_hdrs))

        evil_cl_status, evil_cl_hdrs, _ = _raw_http_request(
            "127.0.0.1",
            proxy_port,
            (
                f"POST /_tray/action HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{proxy_port}\r\n"
                f"Origin: http://evil.example\r\n"
                f"Content-Type: application/json\r\n"
                f"Content-Length: 50000000\r\n"
                f"Connection: close\r\n\r\n"
            ).encode("ascii"),
        )
        assert evil_cl_status == 403
        _assert_no_cors_headers(httpx.Headers(evil_cl_hdrs))

        oversize_status, oversize_hdrs, _ = _raw_http_request(
            "127.0.0.1",
            proxy_port,
            (
                f"POST /_tray/action HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{proxy_port}\r\n"
                f"X-OnionMint-Tray-Token: {token}\r\n"
                f"Content-Type: application/json\r\n"
                f"Content-Length: 2000000\r\n"
                f"Connection: close\r\n\r\n"
            ).encode("ascii"),
        )
        assert oversize_status == 413
        _assert_no_cors_headers(httpx.Headers(oversize_hdrs))

        bad_bool_r = httpx.post(
            f"{proxy_url}/_tray/action",
            headers=auth_headers,
            json={"action": "set_auto_pause_games", "enabled": "not-a-bool"},
            timeout=3.0,
        )
        assert bad_bool_r.status_code == 400
        _assert_no_cors_headers(bad_bool_r.headers)

        # 3. GET /_tray/state with valid token -> 200 & secrets masked by default
        state_r = httpx.get(f"{proxy_url}/_tray/state", headers=auth_headers, timeout=3.0)
        assert state_r.status_code == 200
        _assert_no_cors_headers(state_r.headers)
        state = state_r.json()

        for secret in (TEST_ACCOUNT_KEY, "5432-1098", TEST_ROOM_CODE, TEST_HF_TOKEN, TEST_PROXY_API_KEY):
            assert secret not in state_r.text, f"Raw secret {secret!r} leaked in GET /_tray/state"

        assert state["account_linked"] is True
        assert "****" in str(state["account_masked"])
        assert state["room_configured"] is True
        assert state["room_code_masked"] and TEST_ROOM_CODE not in str(state["room_code_masked"])
        assert state["hf_token_set"] is True
        assert state["proxy_api_key_set"] is True
        assert state["proxy_enabled"] is True
        assert int(state["proxy_port"]) == proxy_port
        assert isinstance(state["recent_requests"], list)
        assert isinstance(state["tok_history"], list)

        # 4. POST /_tray/action: toggle_sharing, set_power_cap, generate_room_code, set_proxy_config
        tog_on = httpx.post(
            f"{proxy_url}/_tray/action",
            headers=auth_headers,
            json={"action": "toggle_sharing", "enabled": True},
            timeout=5.0,
        )
        assert tog_on.status_code == 200 and tog_on.json().get("ok") is True
        _assert_no_cors_headers(tog_on.headers)
        st_after_on = httpx.get(f"{proxy_url}/_tray/state", headers=auth_headers, timeout=3.0).json()
        assert st_after_on["sharing_mode"] != "paused"

        cap_r = httpx.post(
            f"{proxy_url}/_tray/action",
            headers=auth_headers,
            json={"action": "set_power_cap", "cap_pct": 65},
            timeout=5.0,
        )
        assert cap_r.status_code == 200 and cap_r.json().get("ok") is True
        st_after_cap = httpx.get(f"{proxy_url}/_tray/state", headers=auth_headers, timeout=3.0).json()
        assert int(st_after_cap["custom_cap_pct"]) == 65
        assert st_after_cap["sharing_mode"] == "custom_cap"

        tog_off = httpx.post(
            f"{proxy_url}/_tray/action",
            headers=auth_headers,
            json={"action": "toggle_sharing", "enabled": False},
            timeout=5.0,
        )
        assert tog_off.status_code == 200 and tog_off.json().get("ok") is True
        st_after_off = httpx.get(f"{proxy_url}/_tray/state", headers=auth_headers, timeout=3.0).json()
        assert st_after_off["sharing_mode"] == "paused"

        gen_r = httpx.post(
            f"{proxy_url}/_tray/action",
            headers=auth_headers,
            json={"action": "generate_room_code", "activate": True},
            timeout=5.0,
        )
        assert gen_r.status_code == 200
        gen_json = gen_r.json()
        assert gen_json.get("ok") is True
        new_room_code = str(gen_json.get("room_code") or "")
        assert len(new_room_code.split("-")) == 6
        assert new_room_code != TEST_ROOM_CODE

        # Newly generated room code must still be masked in /_tray/state
        st_after_gen_r = httpx.get(f"{proxy_url}/_tray/state", headers=auth_headers, timeout=3.0)
        assert st_after_gen_r.status_code == 200
        assert new_room_code not in st_after_gen_r.text

        # Proxy enable -> /v1/models returns 200
        models_on = httpx.get(f"{proxy_url}/v1/models", timeout=5.0)
        assert models_on.status_code == 200

        # Disable local proxy -> /v1/models returns 503 while /_tray/state and /health still return 200
        dis_r = httpx.post(
            f"{proxy_url}/_tray/action",
            headers=auth_headers,
            json={"action": "set_proxy_config", "enabled": False},
            timeout=5.0,
        )
        assert dis_r.status_code == 200 and dis_r.json().get("ok") is True

        models_off = httpx.get(f"{proxy_url}/v1/models", timeout=5.0)
        assert models_off.status_code == 503

        health_off = httpx.get(f"{proxy_url}/health", timeout=3.0)
        assert health_off.status_code == 200
        assert health_off.json().get("proxy_enabled") is False

        state_off = httpx.get(f"{proxy_url}/_tray/state", headers=auth_headers, timeout=3.0)
        assert state_off.status_code == 200
        assert state_off.json().get("proxy_enabled") is False

        # 5. GET /_tray/snippets (cursor masked vs revealed, claude)
        snip_masked_r = httpx.get(
            f"{proxy_url}/_tray/snippets?tool=cursor&reveal=0",
            headers=auth_headers,
            timeout=3.0,
        )
        assert snip_masked_r.status_code == 200
        _assert_no_cors_headers(snip_masked_r.headers)
        snip_masked = snip_masked_r.json()
        assert snip_masked["ok"] is True
        assert snip_masked["tool"] == "cursor"
        assert snip_masked["revealed"] is False
        assert TEST_PROXY_API_KEY not in snip_masked["text"]
        assert new_room_code not in snip_masked["text"]

        snip_rev_r = httpx.get(
            f"{proxy_url}/_tray/snippets?tool=cursor&reveal=1",
            headers=auth_headers,
            timeout=3.0,
        )
        assert snip_rev_r.status_code == 200
        snip_rev = snip_rev_r.json()
        assert snip_rev["ok"] is True
        assert snip_rev["revealed"] is True
        assert TEST_PROXY_API_KEY in snip_rev["text"]
        assert new_room_code in snip_rev["text"]

        snip_claude_r = httpx.get(
            f"{proxy_url}/_tray/snippets?tool=claude&reveal=0",
            headers=auth_headers,
            timeout=3.0,
        )
        assert snip_claude_r.status_code == 200
        snip_claude = snip_claude_r.json()
        assert snip_claude["ok"] is True
        assert snip_claude["tool"] == "claude"
        assert len(snip_claude["text"].strip()) > 20
        assert TEST_PROXY_API_KEY not in snip_claude["text"]
        assert new_room_code not in snip_claude["text"]

        # 6. GET /_tray/logs
        logs_r = httpx.get(
            f"{proxy_url}/_tray/logs?limit=20&filter=all",
            headers=auth_headers,
            timeout=3.0,
        )
        assert logs_r.status_code == 200
        _assert_no_cors_headers(logs_r.headers)
        logs_json = logs_r.json()
        assert logs_json["ok"] is True
        assert logs_json["filter"] == "all"
        assert isinstance(logs_json["lines"], list)
        assert len(logs_json["lines"]) <= 20
        for secret in (TEST_ACCOUNT_KEY, TEST_HF_TOKEN, TEST_PROXY_API_KEY, new_room_code):
            assert secret not in logs_r.text

        # 7. Clean headless shutdown via POST /_tray/action {"action":"shutdown"}
        shut_r = httpx.post(
            f"{proxy_url}/_tray/action",
            headers=auth_headers,
            json={"action": "shutdown"},
            timeout=5.0,
        )
        assert shut_r.status_code == 200 and shut_r.json().get("ok") is True
        rc = proc.wait(timeout=10)
        assert rc == 0
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except Exception:
                proc.kill()
        coord_srv.shutdown()
        coord_srv.server_close()

        for orig, bak in backed_up:
            if bak is not None and bak.exists():
                orig.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(bak, orig)
            elif orig.exists():
                try:
                    orig.unlink()
                except Exception:
                    pass
