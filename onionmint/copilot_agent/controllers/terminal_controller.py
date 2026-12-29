"""Controller 1 (NOCA terminal_use): Deterministic OS, file, spreadsheet, volume, and shell operations."""

from __future__ import annotations

import csv
import json
import os
import platform
import re
import shutil
import subprocess
import threading
import time
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any

from onionmint.copilot_agent.hud_bridge import IslandHudBridge

DANGEROUS_SHELL_RE = re.compile(
    r"\b(remove-item|rm|del|erase|rmdir|rd|format-|clear-disk|stop-process|kill|shutdown|restart-computer|"
    r"set-itemproperty|reg\s+delete|reg\s+add|git\s+push|netsh|icacls|takeown)\b",
    re.IGNORECASE,
)

CATEGORY_MAP = {
    "Documents": {".pdf", ".doc", ".docx", ".txt", ".md", ".rtf", ".odt", ".eml"},
    "Spreadsheets": {".csv", ".xlsx", ".xls", ".tsv", ".ods"},
    "Images": {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".svg", ".ico"},
    "Code": {".py", ".js", ".ts", ".tsx", ".jsx", ".rs", ".cs", ".go", ".java", ".cpp", ".c", ".html", ".css", ".json", ".yaml", ".yml", ".toml", ".sql", ".ps1", ".sh"},
    "Archives": {".zip", ".7z", ".tar", ".gz", ".rar"},
    "Media": {".mp3", ".wav", ".flac", ".m4a", ".mp4", ".mov", ".mkv", ".avi", ".webm"},
}


def _resolve_path(p: str) -> Path:
    expanded = os.path.expandvars(os.path.expanduser(p.strip().strip('"').strip("'")))
    return Path(expanded).resolve()


def _write_minimal_xlsx(path: Path, headers: list[str], rows: list[list[Any]]) -> None:
    """Writes a standards-compliant .xlsx workbook using pure Python stdlib (zero openpyxl needed)."""
    def col_letter(idx: int) -> str:
        res = ""
        n = idx + 1
        while n > 0:
            n, rem = divmod(n - 1, 26)
            res = chr(65 + rem) + res
        return res

    def xml_esc(val: Any) -> str:
        s = str(val)
        return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")

    all_rows = [headers] + rows
    sheet_lines = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>',
    ]
    for r_idx, row in enumerate(all_rows, start=1):
        cells = []
        for c_idx, val in enumerate(row):
            ref = f"{col_letter(c_idx)}{r_idx}"
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                cells.append(f'<c r="{ref}"><v>{val}</v></c>')
            else:
                cells.append(f'<c r="{ref}" t="inlineStr"><is><t>{xml_esc(val)}</t></is></c>')
        sheet_lines.append(f'<row r="{r_idx}">{"".join(cells)}</row>')
    sheet_lines.append("</sheetData></worksheet>")

    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        "</Types>"
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
        "</Relationships>"
    )
    wb_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets><sheet name="Sheet1" sheetId="1" r:id="rId1"/></sheets></workbook>'
    )
    wb_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
        "</Relationships>"
    )

    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", rels)
        zf.writestr("xl/workbook.xml", wb_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", wb_rels)
        zf.writestr("xl/worksheets/sheet1.xml", "".join(sheet_lines))


def _read_xlsx_rows(path: Path) -> list[list[str]]:
    ns = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    with zipfile.ZipFile(path, "r") as zf:
        shared: list[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            root_ss = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in root_ss.findall("s:si", ns):
                shared.append("".join(t.text or "" for t in si.findall(".//s:t", ns)))
        sheet_xml = zf.read("xl/worksheets/sheet1.xml")
        root = ET.fromstring(sheet_xml)
        out: list[list[str]] = []
        for row_el in root.findall(".//s:sheetData/s:row", ns):
            rvals: list[str] = []
            for c_el in row_el.findall("s:c", ns):
                ctype = c_el.attrib.get("t", "")
                if ctype == "inlineStr":
                    t_el = c_el.find("s:is/s:t", ns)
                    rvals.append(t_el.text if t_el is not None and t_el.text else "")
                elif ctype == "s":
                    v_el = c_el.find("s:v", ns)
                    idx = int(v_el.text) if v_el is not None and v_el.text else -1
                    rvals.append(shared[idx] if 0 <= idx < len(shared) else "")
                else:
                    v_el = c_el.find("s:v", ns)
                    rvals.append(v_el.text if v_el is not None and v_el.text else "")
            if rvals:
                out.append(rvals)
        return out


class TerminalController:
    """Deterministic OS, filesystem, spreadsheet, volume, and guarded shell tools."""

    def __init__(self, hud: IslandHudBridge, uia_daemon: Any = None) -> None:
        self.hud = hud
        self._uia_daemon = uia_daemon

    def fs_list(self, path: str) -> dict[str, Any]:
        p = _resolve_path(path)
        if not p.exists():
            return {"ok": False, "error": f"Path not found: {p}"}
        if p.is_file():
            return {"ok": True, "path": str(p), "is_file": True, "size_bytes": p.stat().st_size}
        items = []
        for child in sorted(p.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower()))[:120]:
            items.append({
                "name": child.name,
                "kind": "dir" if child.is_dir() else "file",
                "ext": child.suffix.lower() if child.is_file() else "",
                "size_bytes": child.stat().st_size if child.is_file() else 0,
            })
        return {"ok": True, "path": str(p), "count": len(items), "items": items}

    def fs_read(self, path: str, max_chars: int = 6000) -> dict[str, Any]:
        p = _resolve_path(path)
        if not p.exists() or not p.is_file():
            return {"ok": False, "error": f"File not found: {p}"}
        if p.suffix.lower() == ".xlsx":
            rows = _read_xlsx_rows(p)
            return {"ok": True, "path": str(p), "rows": rows[:60], "total_rows": len(rows)}
        raw = p.read_bytes()
        text = raw.decode("utf-8", errors="replace")
        return {"ok": True, "path": str(p), "chars": len(text), "content": text[:max_chars]}

    def fs_write(self, path: str, content: str) -> dict[str, Any]:
        p = _resolve_path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        return {"ok": True, "path": str(p), "bytes_written": len(content.encode("utf-8"))}

    def fs_organize(self, directory: str) -> dict[str, Any]:
        root = _resolve_path(directory)
        if not root.exists() or not root.is_dir():
            return {"ok": False, "error": f"Directory not found: {root}"}
        moved: dict[str, list[str]] = {}
        for child in sorted(root.iterdir()):
            if not child.is_file():
                continue
            ext = child.suffix.lower()
            target_cat = "Other"
            for cat, exts in CATEGORY_MAP.items():
                if ext in exts:
                    target_cat = cat
                    break
            dest_dir = root / target_cat
            dest_dir.mkdir(exist_ok=True)
            dest = dest_dir / child.name
            if dest.exists():
                stem, suf = child.stem, child.suffix
                i = 1
                while (dest_dir / f"{stem}_{i}{suf}").exists():
                    i += 1
                dest = dest_dir / f"{stem}_{i}{suf}"
            shutil.move(str(child), str(dest))
            moved.setdefault(target_cat, []).append(dest.name)
        total_moved = sum(len(v) for v in moved.values())
        return {"ok": True, "directory": str(root), "total_moved": total_moved, "folders": moved}

    def spreadsheet_create(self, path: str, headers: list[str], rows: list[list[Any]]) -> dict[str, Any]:
        p = _resolve_path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        if p.suffix.lower() == ".xlsx":
            _write_minimal_xlsx(p, headers, rows)
        else:
            with p.open("w", newline="", encoding="utf-8") as fh:
                writer = csv.writer(fh)
                writer.writerow(headers)
                for r in rows:
                    writer.writerow(r)
        return {"ok": True, "path": str(p), "columns": len(headers), "rows": len(rows)}

    def spreadsheet_analyze(self, path: str) -> dict[str, Any]:
        p = _resolve_path(path)
        if not p.exists():
            return {"ok": False, "error": f"Spreadsheet not found: {p}"}
        if p.suffix.lower() == ".xlsx":
            all_rows = _read_xlsx_rows(p)
        else:
            with p.open("r", encoding="utf-8", errors="replace", newline="") as fh:
                all_rows = list(csv.reader(fh))
        if not all_rows:
            return {"ok": True, "path": str(p), "headers": [], "row_count": 0, "numeric_summary": {}}
        headers = all_rows[0]
        data_rows = all_rows[1:]
        numeric_summary: dict[str, dict[str, float]] = {}
        for idx, h in enumerate(headers):
            nums: list[float] = []
            for r in data_rows:
                if idx < len(r):
                    cleaned = str(r[idx]).strip().replace("$", "").replace(",", "").replace("%", "")
                    try:
                        nums.append(float(cleaned))
                    except ValueError:
                        pass
            if nums:
                numeric_summary[h] = {
                    "count": len(nums),
                    "sum": round(sum(nums), 4),
                    "avg": round(sum(nums) / len(nums), 4),
                    "min": round(min(nums), 4),
                    "max": round(max(nums), 4),
                }
        return {
            "ok": True,
            "path": str(p),
            "headers": headers,
            "row_count": len(data_rows),
            "numeric_summary": numeric_summary,
            "sample_rows": data_rows[:8],
        }

    def os_set_volume(self, percent: int = -1, delta: int = 0, mute: int = -1) -> dict[str, Any]:
        if platform.system() != "Windows":
            return {"ok": False, "error": "os_set_volume currently supports Windows"}
        pct = max(0, min(100, int(percent))) if percent >= 0 else -1
        # Fast ~3ms path via persistent C# helper (zero PowerShell / csc.exe cold start!)
        if self._uia_daemon is not None:
            try:
                fast = self._uia_daemon.set_volume(percent=pct, delta=int(delta), mute=int(mute))
                if isinstance(fast, dict) and fast.get("ok"):
                    return fast
            except Exception:
                pass
        if pct < 0:
            pct = 0 if mute == 1 else 50
        # Exact Windows CoreAudio IAudioEndpointVolume COM fallback via PowerShell (instant, exact %, zero drift!)
        ps = (
            "$code = @'\n"
            "using System; using System.Runtime.InteropServices;\n"
            "[Guid(\"5CDF2C82-841E-4546-9722-0CF74078229A\"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]\n"
            "interface IAudioEndpointVolume {\n"
            "  int f(); int g(); int h(); int i();\n"
            "  int SetMasterVolumeLevelScalar(float fLevel, Guid pguidEventContext);\n"
            "  int j(); int GetMasterVolumeLevelScalar(out float pfLevel);\n"
            "  int k(); int l(); int m(); int n();\n"
            "  int SetMute([MarshalAs(UnmanagedType.Bool)] bool bMute, Guid pguidEventContext);\n"
            "}\n"
            "[Guid(\"D666063F-1587-4E43-81F1-B948E807363F\"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]\n"
            "interface IMMDevice { int Activate(ref Guid iid, int dwClsCtx, IntPtr pActivationParams, [MarshalAs(UnmanagedType.IUnknown)] out object ppInterface); }\n"
            "[Guid(\"A95664D2-9614-4F35-A746-DE8DB63617E6\"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]\n"
            "interface IMMDeviceEnumerator { int f(); int GetDefaultAudioEndpoint(int dataFlow, int role, out IMMDevice ppDevice); }\n"
            "[ComImport, Guid(\"BCDE0395-E52F-467C-8E3D-C4579291692E\")] class MMDeviceEnumerator {}\n"
            "public class VolHelper {\n"
            "  public static int SetVol(float level) {\n"
            "    var en = (IMMDeviceEnumerator)(new MMDeviceEnumerator());\n"
            "    IMMDevice dev; en.GetDefaultAudioEndpoint(0, 1, out dev);\n"
            "    Guid iid = typeof(IAudioEndpointVolume).GUID; object o;\n"
            "    dev.Activate(ref iid, 23, IntPtr.Zero, out o);\n"
            "    var vol = (IAudioEndpointVolume)o;\n"
            "    vol.SetMute(false, Guid.Empty);\n"
            "    vol.SetMasterVolumeLevelScalar(level, Guid.Empty);\n"
            "    float cur; vol.GetMasterVolumeLevelScalar(out cur);\n"
            "    return (int)Math.Round(cur * 100.0f);\n"
            "  }\n"
            "}\n"
            "'@\n"
            "Add-Type -TypeDefinition $code;\n"
            f"Write-Output ([VolHelper]::SetVol({pct / 100.0:.4f}))"
        )
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", ps],
            capture_output=True,
            text=True,
            timeout=15,
            creationflags=0x08000000,
        )
        out = proc.stdout.strip()
        if proc.returncode == 0 and out.isdigit():
            return {"ok": True, "volume_percent": int(out)}
        return {"ok": False, "error": proc.stderr.strip()[:240] or out}

    def os_system_info(self) -> dict[str, Any]:
        ps = (
            "$os = Get-CimInstance Win32_OperatingSystem; "
            "$cs = Get-CimInstance Win32_ComputerSystem; "
            "$disk = Get-PSDrive C; "
            "$theme = (Get-ItemProperty -Path 'HKCU:\\Software\\Microsoft\\Windows\\CurrentVersion\\Themes\\Personalize' -ErrorAction SilentlyContinue).AppsUseLightTheme; "
            "$bat = Get-CimInstance Win32_Battery -ErrorAction SilentlyContinue | Select-Object -First 1; "
            "$obj = [ordered]@{ "
            "  os = $os.Caption; version = $os.Version; "
            "  total_ram_gb = [math]::Round($cs.TotalPhysicalMemory / 1GB, 1); "
            "  free_ram_gb = [math]::Round($os.FreePhysicalMemory / 1MB, 1); "
            "  disk_c_free_gb = [math]::Round($disk.Free / 1GB, 1); "
            "  theme = $(if ($theme -eq 0) { 'Dark' } else { 'Light' }); "
            "  battery_percent = $(if ($bat) { $bat.EstimatedChargeRemaining } else { $null }) "
            "}; "
            "$obj | ConvertTo-Json -Compress"
        )
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps],
            capture_output=True,
            text=True,
            timeout=12,
            creationflags=0x08000000,
        )
        try:
            data = json.loads(proc.stdout.strip())
            return {"ok": True, **data}
        except Exception:
            return {"ok": False, "error": proc.stderr.strip()[:200] or proc.stdout.strip()[:200]}

    _start_apps_cache: list[tuple[str, str]] = []
    _start_apps_loaded_at: float = 0.0
    _start_apps_lock = threading.Lock()

    @classmethod
    def _get_windows_start_apps(cls) -> list[tuple[str, str]]:
        """Lazily caches installed Windows Start Menu & Store apps via Get-StartApps (5-min TTL)."""
        now = time.monotonic()
        with cls._start_apps_lock:
            if cls._start_apps_cache and (now - cls._start_apps_loaded_at) < 300.0:
                return cls._start_apps_cache
        if platform.system() != "Windows":
            return []
        try:
            proc = subprocess.run(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; Get-StartApps | Select-Object Name,AppID | ConvertTo-Json -Compress",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=8,
                creationflags=0x08000000,
            )
            raw = proc.stdout.strip()
            if not raw:
                return []
            items = json.loads(raw)
            if isinstance(items, dict):
                items = [items]
            pairs: list[tuple[str, str]] = []
            for it in items or []:
                nm = str(it.get("Name", "")).strip()
                aid = str(it.get("AppID", "")).strip()
                if nm and aid:
                    pairs.append((nm, aid))
            with cls._start_apps_lock:
                cls._start_apps_cache = pairs
                cls._start_apps_loaded_at = time.monotonic()
            return pairs
        except Exception:
            return []

    @classmethod
    def _resolve_start_app(cls, query: str) -> tuple[str, str] | None:
        q = re.sub(r"[^a-z0-9 ]+", " ", (query or "").lower()).strip()
        q = re.sub(r"\s+", " ", q)
        if not q:
            return None
        # Strip common prefixes like "ms " / "microsoft " when matching Start Apps (e.g. "ms paint" -> "paint")
        variants = [q]
        for pref in ("ms ", "microsoft ", "google ", "windows "):
            if q.startswith(pref) and len(q) > len(pref) + 1:
                variants.append(q[len(pref):].strip())
        apps = cls._get_windows_start_apps()
        if not apps:
            return None
        best: tuple[int, str, str] | None = None
        for nm, aid in apps:
            n_clean = re.sub(r"[^a-z0-9 ]+", " ", nm.lower()).strip()
            n_clean = re.sub(r"\s+", " ", n_clean)
            score = 0
            for v in variants:
                if n_clean == v:
                    score = max(score, 100)
                elif n_clean.startswith(v + " ") or n_clean.endswith(" " + v):
                    score = max(score, 80 - abs(len(n_clean) - len(v)))
                elif v in n_clean and len(v) >= 3:
                    score = max(score, 60 - abs(len(n_clean) - len(v)))
            if score > 0 and (best is None or score > best[0]):
                best = (score, nm, aid)
        return (best[1], best[2]) if best else None

    @staticmethod
    def _resolve_browser_exe(browser: str) -> str:
        b = (browser or "").strip().lower()
        if not b:
            return ""
        candidates_map: dict[str, list[str]] = {
            "chrome": [
                "chrome.exe",
                r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
                os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
            ],
            "google chrome": [
                "chrome.exe",
                r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
                os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
            ],
            "edge": [
                "msedge.exe",
                r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
                r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
            ],
            "microsoft edge": [
                "msedge.exe",
                r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
                r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
            ],
            "firefox": [
                "firefox.exe",
                r"C:\Program Files\Mozilla Firefox\firefox.exe",
                r"C:\Program Files (x86)\Mozilla Firefox\firefox.exe",
            ],
            "brave": [
                "brave.exe",
                r"C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe",
                os.path.expandvars(r"%LOCALAPPDATA%\BraveSoftware\Brave-Browser\Application\brave.exe"),
            ],
        }
        for cand in candidates_map.get(b, []):
            found = shutil.which(cand)
            if found:
                return found
            if Path(cand).is_file():
                return cand
        return ""

    def os_open_app(self, target: str, browser: str = "") -> dict[str, Any]:
        t = target.strip().strip("\"'")
        low = re.sub(r"\s+", " ", t.lower()).strip()
        # Allow "chrome https://..." shorthand in target
        m_br_url = re.match(r"^(chrome|google chrome|edge|microsoft edge|firefox|brave)\s+(https?://\S+)$", t, re.IGNORECASE)
        if m_br_url:
            browser = browser or m_br_url.group(1)
            t = m_br_url.group(2).strip()
            low = t.lower()
        if low.startswith(("http://", "https://", "mailto:", "ms-settings:", "spotify:")):
            if low.startswith(("http://", "https://")) and browser:
                b_exe = self._resolve_browser_exe(browser)
                if b_exe:
                    subprocess.Popen(
                        [b_exe, t],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        close_fds=True,
                    )
                    return {"ok": True, "launched": t, "browser": Path(b_exe).name}
            subprocess.Popen(
                ["cmd.exe", "/C", "start", "", t],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=0x08000000,
            )
            return {"ok": True, "launched": t}

        alias_map = {
            "spotify": "spotify:",
            "calculator": "calc.exe",
            "calc": "calc.exe",
            "notepad": "notepad.exe",
            "paint": "mspaint.exe",
            "ms paint": "mspaint.exe",
            "mspaint": "mspaint.exe",
            "microsoft paint": "mspaint.exe",
            "settings": "ms-settings:",
            "windows settings": "ms-settings:",
            "display settings": "ms-settings:display",
            "sound settings": "ms-settings:sound",
            "wifi settings": "ms-settings:network-wifi",
            "bluetooth settings": "ms-settings:bluetooth",
            "personalization": "ms-settings:personalization",
            "explorer": "explorer.exe",
            "file explorer": "explorer.exe",
            "task manager": "taskmgr.exe",
            "cmd": "cmd.exe",
            "command prompt": "cmd.exe",
            "powershell": "powershell.exe",
            "terminal": "wt.exe",
            "windows terminal": "wt.exe",
            "snipping tool": "SnippingTool.exe",
            "control panel": "control.exe",
            "chrome": "chrome.exe",
            "google chrome": "chrome.exe",
            "edge": "msedge.exe",
            "microsoft edge": "msedge.exe",
            "firefox": "firefox.exe",
            "vs code": "code",
            "vscode": "code",
            "visual studio code": "code",
            "word": "winword.exe",
            "microsoft word": "winword.exe",
            "excel": "excel.exe",
            "microsoft excel": "excel.exe",
            "powerpoint": "powerpnt.exe",
            "microsoft powerpoint": "powerpnt.exe",
            "photos": "ms-photos:",
            "camera": "microsoft.windows.camera:",
            "clock": "ms-clock:",
            "store": "ms-windows-store:",
            "microsoft store": "ms-windows-store:",
            "weather": "bingweather:",
        }
        mapped = alias_map.get(low)
        if mapped:
            # Verify mapped executable exists on PATH / known Windows paths or is a URI protocol before spawning
            if ":" in mapped or shutil.which(mapped) or Path(mapped).exists():
                subprocess.Popen(
                    ["cmd.exe", "/C", "start", "", mapped],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=0x08000000,
                )
                return {"ok": True, "launched": mapped}
            # Fallback to Start Apps lookup (e.g. Chrome/Word/Paint Store package if not on PATH)
            sa_hit = self._resolve_start_app(low)
            if sa_hit:
                app_name, app_id = sa_hit
                subprocess.Popen(
                    ["explorer.exe", f"shell:AppsFolder\\{app_id}"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=0x08000000,
                )
                return {"ok": True, "launched": app_name, "app_id": app_id}

        # Direct existing file/folder path or executable on PATH
        p_direct = Path(os.path.expandvars(os.path.expanduser(t)))
        if p_direct.exists() or shutil.which(t):
            subprocess.Popen(
                ["cmd.exe", "/C", "start", "", str(p_direct if p_direct.exists() else t)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=0x08000000,
            )
            return {"ok": True, "launched": str(p_direct if p_direct.exists() else t)}

        # Universal Windows Start Menu / Microsoft Store App resolver (never shows "Windows cannot find" error popup!)
        sa_hit = self._resolve_start_app(t)
        if sa_hit:
            app_name, app_id = sa_hit
            subprocess.Popen(
                ["explorer.exe", f"shell:AppsFolder\\{app_id}"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=0x08000000,
            )
            return {"ok": True, "launched": app_name, "app_id": app_id}

        return {
            "ok": False,
            "error": f"App '{t}' was not found in Windows PATH or Start Apps (no broken dialog spawned).",
        }

    def shell_run(self, command: str) -> dict[str, Any]:
        cmd = command.strip()
        if DANGEROUS_SHELL_RE.search(cmd):
            decision = self.hud.request_permission(
                command=cmd,
                reason="Mutating or system-level shell command requires approval",
            )
            if decision not in ("allow", "always"):
                return {"ok": False, "denied": True, "error": "Denied by user in OnionMint Island"}
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", cmd],
            capture_output=True,
            text=True,
            timeout=25,
            creationflags=0x08000000,
        )
        return {
            "ok": proc.returncode == 0,
            "exit_code": proc.returncode,
            "stdout": proc.stdout.strip()[:3500],
            "stderr": proc.stderr.strip()[:1200],
        }
