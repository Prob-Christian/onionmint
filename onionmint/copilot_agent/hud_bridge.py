"""Localhost-only bridge to OnionMint Dynamic Island HUD (127.0.0.1:17442)."""

from __future__ import annotations

import os
import uuid
import httpx


class IslandHudBridge:
    """Streams live step updates and blocking Allow [Y] / Deny [N] prompts to OnionMint Island."""

    def __init__(
        self,
        hook_port: int = 17442,
        project: str = "OnionMint",
        agent: str = "3-Controller Copilot",
        auto_approve: bool = False,
        run_id: str | None = None,
    ) -> None:
        self.base_url = f"http://127.0.0.1:{hook_port}"
        self.project = project
        self.agent = agent
        self.auto_approve = auto_approve
        self.run_id = (run_id or os.environ.get("ONIONMINT_ISLAND_RUN", "")).strip() or None
        self._client = httpx.Client(timeout=2.0)

    def is_alive(self) -> bool:
        try:
            r = self._client.get(f"{self.base_url}/health", timeout=0.6)
            return r.status_code == 200
        except Exception:
            return False

    def emit_step(self, step: int, total: int, title: str, status: str = "running", detail: str | None = None) -> None:
        payload: dict = {
            "project": self.project,
            "agent": self.agent,
            "step": step,
            "total": total,
            "title": title[:96],
            "status": status,
            "detail": detail,
        }
        if self.run_id:
            payload["run_id"] = self.run_id
        try:
            self._client.post(f"{self.base_url}/hook/step", json=payload, timeout=0.8)
        except Exception:
            pass

    def emit_done(self, summary: str, last_command: str | None = None, outcome: str = "review") -> None:
        payload: dict = {
            "project": self.project,
            "agent": self.agent,
            "outcome": outcome,
            "summary": summary[:1200],
            "last_command": last_command,
        }
        if self.run_id:
            payload["run_id"] = self.run_id
        try:
            self._client.post(f"{self.base_url}/hook/done", json=payload, timeout=1.0)
        except Exception:
            pass

    def emit_overlay(
        self,
        *,
        active: bool,
        mode: str = "act",
        label: str | None = None,
        target: dict | None = None,
        ripple: bool = False,
        screen_w: int | None = None,
        screen_h: int | None = None,
    ) -> None:
        """Streams live Mint Overlay animations (edge glow, curved guide arrow, spotlight box, click ripple) to OnionMint Island."""
        payload: dict = {
            "active": bool(active),
            "mode": str(mode or "act"),
            "ripple": bool(ripple),
        }
        if self.run_id:
            payload["run_id"] = self.run_id
        if label:
            payload["label"] = str(label)[:96]
        if target:
            payload["target"] = {
                "x": float(target.get("left", target.get("x", 0))),
                "y": float(target.get("top", target.get("y", 0))),
                "w": float(target.get("width", target.get("w", 48))),
                "h": float(target.get("height", target.get("h", 32))),
                "cx": float(target.get("x", target.get("cx", 0))),
                "cy": float(target.get("y", target.get("cy", 0))),
            }
        if screen_w:
            payload["screen_w"] = float(screen_w)
        if screen_h:
            payload["screen_h"] = float(screen_h)
        try:
            self._client.post(f"{self.base_url}/hook/overlay", json=payload, timeout=0.45)
        except Exception:
            pass

    def clear_overlay(self) -> None:
        self.emit_overlay(active=False, mode="idle")

    def dodge_island(self, x: int = 0, y: int = 0, reset: bool = False) -> None:
        """Asks OnionMint Island to glide out of the way if a click target sits under the top-center pill."""
        payload: dict = {"x": int(x), "y": int(y), "reset": bool(reset)}
        if self.run_id:
            payload["run_id"] = self.run_id
        try:
            self._client.post(
                f"{self.base_url}/hook/dodge",
                json=payload,
                timeout=0.35,
            )
        except Exception:
            pass

    def request_permission(self, command: str, reason: str = "Sensitive action requires approval") -> str:
        """Blocks until user clicks Allow [Y] / Deny [N] in OnionMint Island (returns 'allow'|'deny'|'always')."""
        if self.auto_approve:
            return "allow"
        if not self.is_alive():
            return "deny"
        payload: dict = {
            "id": str(uuid.uuid4()),
            "project": self.project,
            "agent": self.agent,
            "command": command[:180],
            "reason": reason,
        }
        if self.run_id:
            payload["run_id"] = self.run_id
        try:
            r = httpx.post(f"{self.base_url}/hook/permission", json=payload, timeout=120.0)
            if r.status_code == 200:
                return str(r.json().get("decision", "deny")).lower()
        except Exception:
            pass
        return "deny"
