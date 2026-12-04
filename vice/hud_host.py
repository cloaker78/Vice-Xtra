"""Supervises the in-game HUD overlay child process for ViceDaemon."""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import time
from typing import Callable, Optional

from .runtime import has_display

log = logging.getLogger("vice.hud_host")

PERMANENT = {"no-layer-shell", "no-gtk"}


class HudOverlayHost:
    def __init__(self, on_state: Optional[Callable[[], None]] = None,
                 command: Optional[list[str]] = None) -> None:
        self._command = command or [sys.executable, "-m", "vice.hud_overlay"]
        self._on_state = on_state
        self._proc: Optional[asyncio.subprocess.Process] = None
        self._reader: Optional[asyncio.Task] = None
        self._wanted = False
        self._config_payload: dict = {}
        self._last_state: dict = {}
        self._starts: list[float] = []
        self.error: Optional[str] = None

    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    def state(self) -> dict:
        return {"running": self.running, "error": self.error}

    async def sync(self, hud_cfg, accent: str, runtime_state: dict) -> None:
        enabled = bool(getattr(hud_cfg, "enabled", False))
        self._wanted = enabled
        self._config_payload = {
            "t": "config",
            "position": getattr(hud_cfg, "position", "top-right"),
            "scale": float(getattr(hud_cfg, "scale", 1.0)),
            "opacity": float(getattr(hud_cfg, "opacity", 0.88)),
            "show_mic": bool(getattr(hud_cfg, "show_mic", True)),
            "show_layers": bool(getattr(hud_cfg, "show_layers", True)),
            "show_toasts": bool(getattr(hud_cfg, "show_toasts", True)),
            "accent": accent or "#3b82f6",
        }
        self._last_state = {"t": "state", **runtime_state}
        if not enabled:
            await self.stop()
            return
        if not self.running:
            await self._start()
            return
        self._send(self._config_payload)
        self._send(self._last_state)

    def push_state(self, runtime_state: dict) -> None:
        self._last_state = {"t": "state", **runtime_state}
        if self.running:
            self._send(self._last_state)

    def toast(self, text: str, tone: str = "accent", hold: float = 3.0) -> None:
        if self.running:
            self._send({"t": "toast", "text": text, "tone": tone, "hold": hold})

    async def _start(self) -> None:
        if self.error in PERMANENT:
            return
        if not has_display():
            self.error = "no-display"
            return
        now = time.monotonic()
        self._starts = [t for t in self._starts if now - t < 60] + [now]
        if len(self._starts) > 3:
            self.error = "crashed"
            return
        try:
            self._proc = await asyncio.create_subprocess_exec(
                *self._command,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as exc:
            self.error = "crashed"
            log.warning("Could not start HUD overlay: %s", exc)
            return
        self.error = None
        if self._config_payload:
            self._send(self._config_payload)
        if self._last_state:
            self._send(self._last_state)
        self._reader = asyncio.create_task(self._read(self._proc))
        if self._on_state:
            self._on_state()

    async def stop(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None:
            return
        if proc.returncode is None:
            try:
                if proc.stdin:
                    proc.stdin.close()
                await asyncio.wait_for(proc.wait(), timeout=2)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
        if self._reader:
            self._reader.cancel()
            self._reader = None
        if self._on_state:
            self._on_state()

    def _send(self, msg: dict) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.returncode is not None:
            return
        try:
            proc.stdin.write((json.dumps(msg) + "\n").encode())
        except (BrokenPipeError, ConnectionResetError, RuntimeError):
            pass

    async def _read(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stdout is not None
        while True:
            line = await proc.stdout.readline()
            if not line:
                break
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if msg.get("t") == "error":
                self.error = str(msg.get("reason") or "crashed")
        code = await proc.wait()
        stderr = (await proc.stderr.read()).decode(errors="replace").strip() if proc.stderr else ""
        if proc is not self._proc:
            return
        self._proc = None
        if code != 0 and not self.error:
            self.error = "no-gtk" if "No module named 'gi'" in stderr or "Namespace Gtk" in stderr else "crashed"
        if self._on_state:
            self._on_state()
