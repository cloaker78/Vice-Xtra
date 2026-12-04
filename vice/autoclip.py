"""Medal.tv-style Automatic Clipping engine for Vice.

Supports three completely local, offline auto-clip trigger pipelines:
  1. Valve Game State Integration (GSI) for Counter-Strike 2 & Dota 2:
     Receives JSON payloads on ``POST /api/gsi`` and fires clips on Kills,
     Headshots, Multi-Kills (2K/3K/4K), Aces (5K), and Round/Match wins.
  2. Audio Spike / Hype Detector:
     Monitors microphone or desktop audio RMS loudness in dBFS and clips
     loud hype moments (cheering, clutch reactions) above a configurable dB
     threshold.
  3. Game Log Pattern Watcher:
     Tails user-configured game log files (e.g. Minecraft ``latest.log``,
     Source ``console.log``, etc.) and clips whenever a regex pattern matches.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import re
import shutil
import struct
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Coroutine, Optional

log = logging.getLogger("vice.autoclip")


def cs2_gsi_config_text(port: int = 8765, token: str = "vice-gsi-token") -> str:
    """Ready-to-use Counter-Strike 2 ``gamestate_integration_vice.cfg`` content."""
    safe_token = (token or "vice-gsi-token").replace('"', "")
    return (
        '"Vice Auto-Clipping"\n'
        "{\n"
        f'    "uri" "http://127.0.0.1:{int(port)}/api/gsi"\n'
        '    "timeout" "5.0"\n'
        '    "buffer" "0.1"\n'
        '    "throttle" "0.2"\n'
        '    "heartbeat" "30.0"\n'
        '    "auth"\n'
        "    {\n"
        f'        "token" "{safe_token}"\n'
        "    }\n"
        '    "data"\n'
        "    {\n"
        '        "provider" "1"\n'
        '        "map" "1"\n'
        '        "round" "1"\n'
        '        "player_id" "1"\n'
        '        "player_state" "1"\n'
        '        "player_match_stats" "1"\n'
        "    }\n"
        "}\n"
    )


@dataclass
class AutoClipEvent:
    timestamp: float
    source: str       # "gsi" | "audio_spike" | "log"
    reason: str       # e.g. "CS2 Ace (5K)", "Audio hype spike (-8.2 dB)"
    game: Optional[str] = None
    duration: Optional[int] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "timestamp": self.timestamp,
            "source": self.source,
            "reason": self.reason,
            "game": self.game,
            "duration": self.duration,
        }


class GsiStateTracker:
    """Stateful evaluator for CS2 / Dota 2 Game State Integration payloads."""

    def __init__(self) -> None:
        self._last_round_kills = 0
        self._last_round_killhs = 0
        self._last_round_phase = ""
        self._last_dota_kills = 0
        self._last_dota_streak = 0

    def reset(self) -> None:
        self._last_round_kills = 0
        self._last_round_killhs = 0
        self._last_round_phase = ""
        self._last_dota_kills = 0
        self._last_dota_streak = 0

    def evaluate(self, payload: dict[str, Any], cfg: Any) -> Optional[tuple[str, str]]:
        """Inspect one GSI payload. Returns ``(game, reason)`` when a rule fires, else None."""
        if not isinstance(payload, dict):
            return None
        provider = payload.get("provider") or {}
        app_id = int(provider.get("appid") or 0) if isinstance(provider, dict) else 0
        provider_name = str(provider.get("name") or "").strip() if isinstance(provider, dict) else ""

        # ── Dota 2 (appid 570) ───────────────────────────────────────────
        if app_id == 570 or "dota" in provider_name.lower():
            player = payload.get("player") or {}
            if not isinstance(player, dict):
                return None
            kills = int(player.get("kills") or 0)
            streak = int(player.get("kill_streak") or 0)
            prev_kills = self._last_dota_kills
            prev_streak = self._last_dota_streak
            self._last_dota_kills = kills
            self._last_dota_streak = streak

            if kills > prev_kills:
                delta = kills - prev_kills
                if getattr(cfg, "gsi_clip_ace", True) and streak >= 5 and prev_streak < 5:
                    return ("Dota 2", f"Rampage / {streak}x Kill Streak")
                min_mk = int(getattr(cfg, "gsi_min_multikill", 3))
                if streak >= min_mk and streak > prev_streak:
                    return ("Dota 2", f"{streak}x Kill Streak")
                if getattr(cfg, "gsi_clip_kills", False) and delta > 0:
                    return ("Dota 2", "Kill")
            return None

        # ── Counter-Strike 2 / CS:GO (appid 730 or default CS structure) ─
        game = provider_name or "Counter-Strike 2"
        player = payload.get("player") or {}
        state = player.get("state") if isinstance(player, dict) else {}
        if not isinstance(state, dict):
            state = {}
        round_info = payload.get("round") if isinstance(payload.get("round"), dict) else {}

        phase = str(round_info.get("phase") or "").lower()
        rk = int(state.get("round_kills") or 0)
        rk_hs = int(state.get("round_killhs") or 0)

        prev_rk = self._last_round_kills
        prev_hs = self._last_round_killhs
        prev_phase = self._last_round_phase

        # New round resets counters cleanly.
        if phase == "freezetime" or rk < prev_rk:
            prev_rk = 0
            prev_hs = 0

        self._last_round_kills = rk
        self._last_round_killhs = rk_hs
        self._last_round_phase = phase

        reason: Optional[str] = None
        if rk > prev_rk:
            if getattr(cfg, "gsi_clip_ace", True) and rk >= 5 and prev_rk < 5:
                reason = "Ace (5K)"
            elif rk >= int(getattr(cfg, "gsi_min_multikill", 3)):
                reason = f"{rk}K Multi-Kill"
            elif getattr(cfg, "gsi_clip_headshot", False) and rk_hs > prev_hs:
                reason = "Headshot Kill"
            elif getattr(cfg, "gsi_clip_kills", False):
                reason = "Kill"
        elif (
            getattr(cfg, "gsi_clip_round_win", False)
            and phase == "over"
            and prev_phase != "over"
            and round_info.get("win_team")
            and str(round_info.get("win_team")).upper() == str(player.get("team", "")).upper()
        ):
            reason = "Round Win"

        return (game, reason) if reason else None


class AutoClipManager:
    """Supervises GSI, Audio Spike, and Log Watcher auto-clip triggers."""

    def __init__(
        self,
        on_trigger: Callable[[Optional[int], str, str], Coroutine[Any, Any, None]],
    ) -> None:
        self._on_trigger = on_trigger
        self._cfg: Any = None
        self._mic_source = "default_input"
        self._gsi = GsiStateTracker()
        self._events: deque[AutoClipEvent] = deque(maxlen=50)
        self._last_triggered = 0.0
        self._spike_thread: Optional[threading.Thread] = None
        self._spike_stop: Optional[threading.Event] = None
        self._spike_proc: Optional[subprocess.Popen] = None
        self._log_task: Optional[asyncio.Task] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self.last_spike_db: float = -60.0

    def state(self) -> dict[str, Any]:
        enabled = bool(getattr(self._cfg, "enabled", False)) if self._cfg else False
        return {
            "enabled": enabled,
            "audio_spike_active": bool(
                self._spike_thread and self._spike_thread.is_alive()
                and self._spike_stop and not self._spike_stop.is_set()
            ),
            "gsi_enabled": bool(enabled and getattr(self._cfg, "gsi_enabled", True)),
            "log_watcher_active": bool(self._log_task and not self._log_task.done()),
            "last_spike_db": self.last_spike_db,
            "events": [e.to_dict() for e in reversed(self._events)],
        }

    async def sync(self, cfg: Any, mic_source: str = "default_input") -> None:
        self._cfg = cfg
        self._mic_source = mic_source or "default_input"
        try:
            self._loop = asyncio.get_running_loop()
        except RuntimeError:
            pass

        enabled = bool(getattr(cfg, "enabled", False))
        want_spike = enabled and bool(getattr(cfg, "audio_spike_enabled", False))
        want_log = enabled and bool(getattr(cfg, "log_watcher_enabled", False)) and bool(
            getattr(cfg, "log_watch_paths", None) and getattr(cfg, "log_patterns", None)
        )

        # Sync audio spike worker
        await self._stop_spike()
        if want_spike:
            self._start_spike()

        # Sync log watcher
        if self._log_task and not self._log_task.done():
            self._log_task.cancel()
            try:
                await self._log_task
            except (asyncio.CancelledError, Exception):
                pass
            self._log_task = None
        if want_log:
            self._log_task = asyncio.create_task(self._log_watch_loop())

    async def stop(self) -> None:
        await self._stop_spike()
        if self._log_task and not self._log_task.done():
            self._log_task.cancel()
            try:
                await self._log_task
            except (asyncio.CancelledError, Exception):
                pass
        self._log_task = None

    async def handle_gsi(self, payload: dict[str, Any]) -> tuple[bool, str]:
        """Handle a POST /api/gsi payload from CS2 or Dota 2."""
        if not self._cfg or not getattr(self._cfg, "enabled", False) or not getattr(self._cfg, "gsi_enabled", True):
            return False, "disabled"
        expected_token = str(getattr(self._cfg, "gsi_token", "") or "").strip()
        if expected_token:
            got_token = str((payload.get("auth") or {}).get("token") or "").strip()
            if got_token != expected_token:
                return False, "unauthorized"

        hit = self._gsi.evaluate(payload, self._cfg)
        if not hit:
            return False, "ignored"
        game, reason = hit
        fired = await self._fire("gsi", f"{game}: {reason}", game=game)
        return fired, reason if fired else "cooldown"

    async def _fire(self, source: str, reason: str, game: Optional[str] = None) -> bool:
        now = time.monotonic()
        raw_cooldown = getattr(self._cfg, "cooldown", 15.0) if self._cfg else 15.0
        cooldown = 15.0 if raw_cooldown is None else max(0.0, float(raw_cooldown))
        if cooldown > 0.0 and now - self._last_triggered < cooldown:
            log.debug("Auto-clip suppressed by cooldown (%s)", reason)
            return False
        self._last_triggered = now
        duration = int(getattr(self._cfg, "clip_duration", 25) or 25) if self._cfg else 25
        self._events.append(AutoClipEvent(
            timestamp=time.time(),
            source=source,
            reason=reason,
            game=game,
            duration=duration,
        ))
        log.info("Auto-clip triggered [%s]: %s (%ds)", source, reason, duration)
        asyncio.create_task(self._on_trigger(duration, source, reason))
        return True

    # ── Audio Spike Detector ─────────────────────────────────────────────

    def _spike_cmd(self) -> list[str]:
        src_mode = getattr(self._cfg, "audio_spike_source", "mic") if self._cfg else "mic"
        if src_mode == "desktop":
            dev = "@DEFAULT_MONITOR@"
        elif self._mic_source and self._mic_source != "default_input":
            dev = self._mic_source[len("device:"):] if self._mic_source.startswith("device:") else self._mic_source
        else:
            dev = "@DEFAULT_SOURCE@"

        if shutil.which("parec"):
            return [
                "parec", "--rate=16000", "--channels=1", "--format=s16le",
                "--latency-msec=80", "--raw", "-d", dev,
            ]
        if shutil.which("pw-record"):
            return ["pw-record", "--rate=16000", "--channels=1", "--format=s16", "--target", dev, "-"]
        return []

    def _start_spike(self) -> None:
        cmd = self._spike_cmd()
        if not cmd:
            log.warning("Audio spike auto-clipping needs parec or pw-record")
            return
        stop_ev = threading.Event()
        self._spike_stop = stop_ev
        self._spike_thread = threading.Thread(
            target=self._spike_loop,
            args=(cmd, stop_ev),
            name="ViceAutoClipSpike",
            daemon=True,
        )
        self._spike_thread.start()

    async def _stop_spike(self) -> None:
        if self._spike_stop:
            self._spike_stop.set()
        if self._spike_proc:
            try:
                self._spike_proc.terminate()
            except OSError:
                pass
            self._spike_proc = None
        if self._spike_thread and self._spike_thread.is_alive():
            await asyncio.to_thread(self._spike_thread.join, 1.5)
        self._spike_thread = None
        self._spike_stop = None

    def _spike_loop(self, cmd: list[str], stop_ev: threading.Event) -> None:
        proc: Optional[subprocess.Popen] = None
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            self._spike_proc = proc
        except OSError as exc:
            log.warning("Could not start audio spike monitor: %s", exc)
            return

        # Require 3 consecutive 100ms chunks above threshold (300ms sustained hype)
        # so a single mic bump or keyboard tap never false-triggers.
        chunk_bytes = 3200
        streak = 0
        try:
            while not stop_ev.is_set() and proc.stdout and proc.poll() is None:
                data = proc.stdout.read(chunk_bytes)
                if not data or len(data) < 4:
                    break
                n = len(data) // 2
                samples = struct.unpack(f"<{n}h", data[: n * 2])
                rms = math.sqrt(sum(s * s for s in samples) / n) / 32768.0
                db = -60.0 if rms <= 1e-6 else max(-60.0, min(0.0, 20.0 * math.log10(rms)))
                self.last_spike_db = round(db, 1)
                thresh = float(getattr(self._cfg, "audio_spike_threshold_db", -12.0)) if self._cfg else -12.0
                if db >= thresh:
                    streak += 1
                    if streak >= 3:
                        streak = 0
                        if self._loop and self._loop.is_running():
                            asyncio.run_coroutine_threadsafe(
                                self._fire("audio_spike", f"Audio hype spike ({db:.1f} dB)"),
                                self._loop,
                            )
                else:
                    streak = 0
        except Exception as exc:
            log.debug("Audio spike monitor stopped: %s", exc)
        finally:
            if proc:
                try:
                    proc.terminate()
                except OSError:
                    pass
            if self._spike_proc is proc:
                self._spike_proc = None

    # ── Game Log Pattern Watcher ─────────────────────────────────────────

    async def _log_watch_loop(self) -> None:
        offsets: dict[str, int] = {}
        try:
            while True:
                paths = list(getattr(self._cfg, "log_watch_paths", []) or [])
                raw_pats = list(getattr(self._cfg, "log_patterns", []) or [])
                compiled: list[re.Pattern] = []
                for p in raw_pats:
                    try:
                        compiled.append(re.compile(p, re.IGNORECASE))
                    except re.error:
                        compiled.append(re.compile(re.escape(p), re.IGNORECASE))

                for raw_path in paths:
                    path = Path(os.path.expanduser(raw_path))
                    if not path.is_file():
                        continue
                    try:
                        size = path.stat().st_size
                    except OSError:
                        continue
                    key = str(path)
                    if key not in offsets:
                        # Start tailing from EOF so old history never triggers clips.
                        offsets[key] = size
                        continue
                    if size < offsets[key]:
                        offsets[key] = 0
                    if size == offsets[key]:
                        continue
                    try:
                        with path.open("r", encoding="utf-8", errors="replace") as fh:
                            fh.seek(offsets[key])
                            chunk = fh.read(65536)
                            offsets[key] = fh.tell()
                    except OSError:
                        continue
                    for line in chunk.splitlines():
                        for pat in compiled:
                            if pat.search(line):
                                await self._fire("log", f"Log match: {pat.pattern[:40]}")
                                break
                await asyncio.sleep(1.0)
        except asyncio.CancelledError:
            pass
