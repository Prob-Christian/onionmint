"""Tests for OnionMint OS privacy hardening, closed-lid blade configs, /os page, and manifest endpoint."""

from pathlib import Path
from fastapi.testclient import TestClient

from onionmint.coordinator.main import create_app


ROOT = Path(__file__).resolve().parent.parent
OS_DIR = ROOT / "os" / "onionmint-os"


def test_onionmint_os_privacy_and_blade_configs():
    logind = (OS_DIR / "overlay" / "etc" / "systemd" / "logind.conf.d" / "99-onionmint-blade.conf").read_text(encoding="utf-8")
    assert "HandleLidSwitch=ignore" in logind
    assert "HandleLidSwitchExternalPower=ignore" in logind
    assert "IdleAction=ignore" in logind

    journald = (OS_DIR / "overlay" / "etc" / "systemd" / "journald.conf.d" / "99-onionmint-volatile.conf").read_text(encoding="utf-8")
    assert "Storage=volatile" in journald
    assert "ForwardToSyslog=no" in journald

    sysctl = (OS_DIR / "overlay" / "etc" / "sysctl.d" / "99-onionmint-privacy.conf").read_text(encoding="utf-8")
    assert "fs.suid_dumpable = 0" in sysctl
    assert "kernel.core_pattern = |/bin/false" in sysctl
    assert "vm.swappiness = 0" in sysctl


def test_onionmint_os_init_script_security_invariants():
    init_sh = (OS_DIR / "overlay" / "usr" / "local" / "sbin" / "onionmint-os-init.sh").read_text(encoding="utf-8")
    # Must never source untrusted USB config directly
    assert "source \"$conf_file\"" not in init_sh
    assert ". \"$conf_file\"" not in init_sh
    # Must disable swap & core dumps and enforce umask 077
    assert "umask 077" in init_sh
    assert "swapoff -a" in init_sh
    assert "ulimit -c 0" in init_sh
    # Must unmount config partition after loading secrets into RAM
    assert "umount \"$MNT_CFG\"" in init_sh
    # Must default to fail-closed LAN-only firewall and SSH disabled
    assert 'ONIONMINT_LAN_ONLY="1"' in init_sh
    assert 'ENABLE_SSH="0"' in init_sh
    assert "type filter hook input priority 0; policy drop;" in init_sh
    assert "policy drop;" in init_sh
    # Must support Tensor Parallelism (SSE4.2 N4020-safe + AVX2)
    assert "dllama-sse42" in init_sh
    assert "dllama-avx2" in init_sh
    assert "tensor_worker" in init_sh
    assert "tensor_root" in init_sh


    # Must support embedded 64KB ISO config slot while still honoring external USB overrides
    assert "has_active_conf()" in init_sh
    assert "embedded ISO config" in init_sh
    assert "iso9660" in init_sh
    assert 'PYTHONPATH="/opt/onionmint-os"' in init_sh

    build_sh = (OS_DIR / "build-iso.sh").read_text(encoding="utf-8")
    assert "ONIONMINT_CONFIG_SLOT_V1_BEGIN" in build_sh
    assert "ONIONMINT_CONFIG_SLOT_V1_END" in build_sh
    assert "65536" in build_sh
    assert "python3-websockets" in build_sh
    assert "CHROOT_IMPORT_OK" in build_sh
    assert "dynamic-engram-engine" in build_sh
    assert "dynamic_engram_cli" in build_sh
    assert "rpc-server" in build_sh
    assert "rpc-server" in init_sh
    assert "engram_n100" in init_sh


def test_onionmint_os_page_and_manifest_routes(tmp_path: Path):
    app = create_app(db_path=tmp_path / "os_test.db", register_host_node=False, vault_root=tmp_path)
    with TestClient(app) as client:
        page = client.get("/os")
        assert page.status_code == 200
        # Zero ads or third-party trackers on /os
        assert "googlesyndication.com" not in page.text
        assert "acceptable.a-ads.com" not in page.text
        assert "OnionMintOS-x86_64.iso" in page.text
        assert "onionmint.conf" in page.text
        assert "HandleLidSwitch=ignore" in page.text
        assert "downloadConfiguredIsoBtn" in page.text
        assert "patchLocalIsoInput" in page.text
        assert "ONIONMINT_CONFIG_SLOT_V1_BEGIN" in page.text

        manifest = client.get("/api/downloads/os-manifest")
        assert manifest.status_code == 200
        data = manifest.json()
        assert data["filename"] == "OnionMintOS-x86_64.iso"
        assert data["tensor_parallel"] is True
        assert "distributed-llama" in data["engines"]
        assert "download_url" in data
        assert "config_slot" in data


def test_onionmint_os_cpu_llama_server_cmd_and_fallback(tmp_path: Path, monkeypatch):
    from onionmint.worker import pipeline_stage as ps

    fake_gguf = tmp_path / "instant-1.5b.gguf"
    fake_gguf.write_bytes(b"GGUF" + b"\x00" * 64)
    drv = ps.LlamaServerSubprocessDriver(
        binary_info={
            "path": "/usr/local/bin/llama-server",
            "backend": "cpu",
            "devices": [],
            "main_gpu": 0,
            "best_free_vram_mb": 0,
            "best_total_vram_mb": 0,
            "gpu_name": "CPU",
            "gpu_count": 0,
        },
        gguf_path=fake_gguf,
        ctx_size=2048,
        num_slots=2,
    )
    cmd = drv._build_cmd(18105, 2048)
    assert "-ngl" in cmd and cmd[cmd.index("-ngl") + 1] == "0"
    assert "-t" in cmd
    assert "--main-gpu" not in cmd

    monkeypatch.setenv("ONIONMINT_ALLOW_CPU_LLAMA_SERVER", "1")
    assert ps._allow_cpu_llama_server("auto") is True
