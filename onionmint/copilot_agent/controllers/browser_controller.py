"""Controller 2 (NOCA browser_use): Deterministic Playwright Chromium CDP browser automation."""

from __future__ import annotations

import json
import urllib.parse
from pathlib import Path
from typing import Any

import httpx
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None  # type: ignore[assignment]

DOM_SNAPSHOT_JS = """() => {
  const sels = 'a[href], button, input, textarea, select, [role="button"], [role="link"], [role="textbox"], [role="searchbox"]';
  const els = Array.from(document.querySelectorAll(sels));
  const out = [];
  let idx = 1;
  for (const el of els) {
    const r = el.getBoundingClientRect();
    if (r.width < 8 || r.height < 8 || r.bottom < 0 || r.top > window.innerHeight + 600) continue;
    const style = window.getComputedStyle(el);
    if (style.visibility === 'hidden' || style.display === 'none' || style.opacity === '0') continue;
    el.setAttribute('data-om-id', String(idx));
    const tag = el.tagName.toLowerCase();
    const label = (
      el.getAttribute('aria-label') ||
      el.getAttribute('placeholder') ||
      el.innerText ||
      el.value ||
      el.getAttribute('title') ||
      ''
    ).replace(/\\s+/g, ' ').trim().slice(0, 80);
    if (!label && tag !== 'input' && tag !== 'textarea') continue;
    out.push({ id: idx, tag, label, href: tag === 'a' ? (el.href || '').slice(0, 120) : '' });
    idx += 1;
    if (out.length >= 45) break;
  }
  const bodyText = (document.body ? document.body.innerText : '').replace(/\\s+/g, ' ').trim().slice(0, 2600);
  return { url: location.href, title: document.title, elements: out, text_excerpt: bodyText };
}"""


class BrowserController:
    """Chromium CDP controller with DOM element-ID snapshots and reliable web research / email drafts."""

    def __init__(self, headless: bool = True) -> None:
        self.headless = headless
        self._pw = None
        self._browser = None
        self._page = None
        self.last_url: str = ""

    def _ensure_page(self):
        if sync_playwright is None:
            raise RuntimeError("Playwright is not installed; use os_open_app('https://...') to open websites directly in Chrome.")
        if self._page is None:
            self._pw = sync_playwright().start()
            try:
                self._browser = self._pw.chromium.launch(channel="chrome", headless=self.headless)
            except Exception:
                self._browser = self._pw.chromium.launch(headless=self.headless)
            ctx = self._browser.new_context(
                viewport={"width": 1280, "height": 840},
                user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            )
            self._page = ctx.new_page()
            self._page.set_default_timeout(15000)
        return self._page

    def close(self) -> None:
        try:
            if self._browser:
                self._browser.close()
        except Exception:
            pass
        try:
            if self._pw:
                self._pw.stop()
        except Exception:
            pass
        self._page = None
        self._browser = None
        self._pw = None

    def browser_open(self, url: str) -> dict[str, Any]:
        u = url.strip()
        if not (u.startswith("http://") or u.startswith("https://")):
            u = "https://" + u
        page = self._ensure_page()
        page.goto(u, wait_until="domcontentloaded", timeout=18000)
        try:
            page.wait_for_load_state("networkidle", timeout=3500)
        except Exception:
            pass
        snap = page.evaluate(DOM_SNAPSHOT_JS)
        self.last_url = str(snap.get("url", u))
        return {"ok": True, **snap}

    def browser_snapshot(self) -> dict[str, Any]:
        page = self._ensure_page()
        snap = page.evaluate(DOM_SNAPSHOT_JS)
        self.last_url = str(snap.get("url", u))
        return {"ok": True, **snap}

    def browser_click(self, element_id: int) -> dict[str, Any]:
        page = self._ensure_page()
        loc = page.locator(f'[data-om-id="{int(element_id)}"]').first
        loc.click(timeout=6000)
        try:
            page.wait_for_load_state("networkidle", timeout=3000)
        except Exception:
            pass
        snap = page.evaluate(DOM_SNAPSHOT_JS)
        self.last_url = str(snap.get("url", self.last_url))
        return {"ok": True, "clicked_id": int(element_id), **snap}

    def browser_type(self, element_id: int, text: str, press_enter: bool = True) -> dict[str, Any]:
        page = self._ensure_page()
        loc = page.locator(f'[data-om-id="{int(element_id)}"]').first
        loc.fill(text, timeout=6000)
        if press_enter:
            loc.press("Enter")
            try:
                page.wait_for_load_state("networkidle", timeout=3500)
            except Exception:
                pass
        snap = page.evaluate(DOM_SNAPSHOT_JS)
        self.last_url = str(snap.get("url", self.last_url))
        return {"ok": True, "typed_id": int(element_id), **snap}

    def browser_search(self, query: str, max_results: int = 4) -> dict[str, Any]:
        """Fast, compact web + GitHub research (keeps results concise so LLM stays fast & never overflows context)."""
        import html as _html
        import re as _re
        import xml.etree.ElementTree as _ET

        q = query.strip()
        q_low = q.lower()
        results: list[dict[str, str]] = []
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        }

        # 1. If query looks technical / open-source / license / GitHub, query GitHub API FIRST (authoritative & 0.3s!)
        tech_hints = ("open source", "license", "github", "repo", "whisper", "noca", "agent", "llm", "sdk", "api", "library", "framework", ".cpp", ".py")
        if any(h in q_low for h in tech_hints):
            try:
                # Strip filler words so GitHub matches exact repo (e.g. "NVIDIA NOCA open source license" -> "NVIDIA NOCA")
                stop = {"open", "source", "license", "terms", "official", "documentation", "what", "is", "the", "for", "and", "of", "github", "repo"}
                core_words = [w for w in _re.findall(r"[A-Za-z0-9._-]+", q) if w.lower() not in stop]
                gh_q = " ".join(core_words[:4]) or " ".join(q.split()[:3])
                r = httpx.get(
                    "https://api.github.com/search/repositories",
                    params={"q": gh_q, "per_page": 2},
                    headers={"User-Agent": "OnionMint"},
                    timeout=6.0,
                )
                if r.status_code == 200:
                    for item in r.json().get("items", [])[:2]:
                        lic = (item.get("license") or {}).get("spdx_id") or (item.get("license") or {}).get("name") or "Unknown"
                        desc = str(item.get("description") or "")[:140]
                        results.append({
                            "title": f"GitHub: {item.get('full_name', '')}",
                            "url": str(item.get("html_url", "")),
                            "snippet": f"{desc} | License: {lic} | Stars: {item.get('stargazers_count', 0)}".strip(),
                        })
            except Exception:
                pass

        # 2. Bing RSS search (0.4s, works on any multi-word query, zero CAPTCHA/JS wall)
        try:
            r = httpx.get(
                "https://www.bing.com/search",
                params={"format": "rss", "q": q},
                headers=headers,
                timeout=6.0,
                follow_redirects=True,
            )
            if r.status_code == 200 and "<item>" in r.text:
                root = _ET.fromstring(r.text)
                for item in root.findall(".//item")[:max_results]:
                    title = (item.findtext("title") or "").strip()[:90]
                    link = (item.findtext("link") or "").strip()[:140]
                    desc = _html.unescape(_re.sub(r"<[^>]+>", "", (item.findtext("description") or ""))).strip()[:160]
                    if title:
                        results.append({"title": title, "url": link, "snippet": desc})
        except Exception:
            pass

        # 3. Wikipedia full-text search fallback if still sparse
        if len(results) < 2:
            try:
                r = httpx.get(
                    "https://en.wikipedia.org/w/api.php",
                    params={"action": "query", "list": "search", "srsearch": q, "srlimit": max_results, "format": "json"},
                    headers=headers,
                    timeout=6.0,
                )
                if r.status_code == 200:
                    for item in r.json().get("query", {}).get("search", [])[:max_results]:
                        title = str(item.get("title", "")).strip()[:90]
                        snip = _html.unescape(_re.sub(r"<[^>]+>", "", str(item.get("snippet", "")))).strip()[:160]
                        if title:
                            results.append({
                                "title": title,
                                "url": "https://en.wikipedia.org/wiki/" + urllib.parse.quote(title.replace(" ", "_")),
                                "snippet": snip,
                            })
            except Exception:
                pass

        return {"ok": True, "query": q, "count": len(results[:max_results]), "results": results[:max_results]}

    def browser_draft_email(self, to: str, subject: str, body: str, save_path: str | None = None) -> dict[str, Any]:
        """Creates an RFC-822 .eml email draft locally (never sends automatically without permission)."""
        eml = (
            f"To: {to.strip()}\n"
            f"Subject: {subject.strip()}\n"
            "MIME-Version: 1.0\n"
            "Content-Type: text/plain; charset=utf-8\n"
            "X-Unsent: 1\n\n"
            f"{body.strip()}\n"
        )
        out_path = Path(save_path).expanduser().resolve() if save_path else (Path.home() / "Desktop" / "draft_email.eml")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(eml, encoding="utf-8")
        mailto = "mailto:" + urllib.parse.quote(to.strip()) + "?" + urllib.parse.urlencode({"subject": subject.strip(), "body": body.strip()})
        return {
            "ok": True,
            "draft_file": str(out_path),
            "mailto_url": mailto[:260],
            "to": to.strip(),
            "subject": subject.strip(),
            "sent": False,
        }
