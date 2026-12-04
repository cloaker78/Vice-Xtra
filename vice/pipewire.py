"""Native PipeWire / PulseAudio multi-track audio layering & routing for Vice.

Solves the core multi-track problem on Linux/CachyOS:
  • Capturing ``default_output`` mixes Game + Discord + Browser + Music +
    Vice's own clipping notification sound into ONE inseparable track.
  • Even adding ``app:Discord`` alongside ``default_output`` still leaves
    Discord and Vice's clip ping baked inside Track 1.

This module provides:
  1. Live PipeWire / PulseAudio discovery (sinks, microphones, active app
     playback streams) via ``pactl -f json`` with graceful fallback to
     ``pw-dump`` / text ``pactl``.
  2. Automatic app categorization into layers:
       - ``game``    : Games & general desktop audio (clean, isolated)
       - ``voice``   : Discord, Vesktop, TeamSpeak, Mumble, Steam Voice, …
       - ``mic``     : Microphone input (with mute / PTT / filter support)
       - ``music``   : Spotify, YouTube Music, Cider, Rhythmbox, …
       - ``browser`` : Firefox, Chromium, Brave, Zen, …
       - ``sfx``     : Vice clip/highlight/session sounds (``Vice-SFX``)
  3. Isolated PipeWire virtual layer sinks (``vice_layer_<id>``) looped back
     to the user's real hardware output sink, automatically routing app
     ``sink-inputs`` into their assigned layer sink so ``gpu-screen-recorder``
     records 100% isolated tracks with zero cross-bleed, while the user hears
     everything normally in their headphones/speakers.
  4. Crash-safe module registry (``/tmp/vice/pw_modules.json``) so stale
     virtual sinks/loopbacks are always cleaned up on restart or exit.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import shutil
import struct
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

log = logging.getLogger("vice.pipewire")

PW_MODULE_REGISTRY = Path("/tmp/vice/pw_modules.json")
VICE_SINK_PREFIX = "vice_layer_"
VICE_SFX_APP_NAME = "Vice-SFX"

# ── App categorization patterns ──────────────────────────────────────────────

VOICE_APP_PATTERNS: tuple[str, ...] = (
    "discord",
    "vesktop",
    "webcord",
    "armcord",
    "dorion",
    "legcord",
    "equibop",
    "teamspeak",
    "ts3client",
    "ts5client",
    "mumble",
    "ventrilo",
    "guilded",
    "revolt",
    "element",
    "telegram",
    "zoom",
    "skype",
    "slack",
    "chatterino",
    "steam voice",
    "webrtc voiceengine",
)

MUSIC_APP_PATTERNS: tuple[str, ...] = (
    "spotify",
    "spotifyd",
    "ncspot",
    "cider",
    "youtube music",
    "pear-desktop",
    "rhythmbox",
    "tidal",
    "elisa",
    "lollypop",
    "amberol",
    "strawberry",
    "audacious",
    "clementine",
    "deadbeef",
    "cmus",
    "mpd",
    "gapless",
    "g4music",
    "feishin",
    "sonixd",
)

BROWSER_APP_PATTERNS: tuple[str, ...] = (
    "firefox",
    "floorp",
    "librewolf",
    "waterfox",
    "zen-browser",
    "zen",
    "chromium",
    "google-chrome",
    "chrome",
    "brave",
    "vivaldi",
    "opera",
    "microsoft-edge",
    "epiphany",
    "qutebrowser",
    "thorium",
    "helium",
)

SFX_APP_PATTERNS: tuple[str, ...] = (
    "vice-sfx",
    "vice_sfx",
    "vice-notifications",
    "vice",
)

LAYER_META: dict[str, dict[str, str]] = {
    "game": {
        "name": "Game Audio",
        "color": "#3b82f6",
        "icon": "gamepad",
        "description": "Gameplay & general desktop audio (isolated from voice & clip SFX)",
    },
    "voice": {
        "name": "Discord / Voice",
        "color": "#8b5cf6",
        "icon": "headset",
        "description": "Discord, Vesktop, TeamSpeak, Mumble & voice chat apps",
    },
    "mic": {
        "name": "Microphone",
        "color": "#22c55e",
        "icon": "mic",
        "description": "Your microphone input with independent gain, mute & filters",
    },
    "music": {
        "name": "Music / Media",
        "color": "#f59e0b",
        "icon": "music",
        "description": "Spotify, YouTube Music & media players (easy DMCA mute)",
    },
    "browser": {
        "name": "Browser",
        "color": "#06b6d4",
        "icon": "globe",
        "description": "Web browsers (Firefox, Chromium, Brave, Zen, etc.)",
    },
    "sfx": {
        "name": "Clip SFX",
        "color": "#ec4899",
        "icon": "bell",
        "description": "Vice clipping, highlight & session notification sounds",
    },
}

DEFAULT_LAYERS_TEMPLATE: tuple[dict[str, Any], ...] = (
    {
        "id": "game",
        "name": "Game Audio",
        "enabled": True,
        "volume": 1.0,
        "muted": False,
        "include_in_mix": True,
        "source": "default_output",
        "apps": [],
        "color": "#3b82f6",
    },
    {
        "id": "voice",
        "name": "Discord / Voice",
        "enabled": True,
        "volume": 1.0,
        "muted": False,
        "include_in_mix": True,
        "source": "app:Discord",
        "apps": ["Discord", "vesktop", "WebCord", "TeamSpeak", "Mumble"],
        "color": "#8b5cf6",
    },
    {
        "id": "mic",
        "name": "Microphone",
        "enabled": True,
        "volume": 1.0,
        "muted": False,
        "include_in_mix": True,
        "source": "default_input",
        "apps": [],
        "color": "#22c55e",
    },
    {
        "id": "music",
        "name": "Music / Media",
        "enabled": False,
        "volume": 0.7,
        "muted": False,
        "include_in_mix": False,
        "source": "app:spotify",
        "apps": ["spotify", "Cider", "YouTube Music"],
        "color": "#f59e0b",
    },
    {
        "id": "sfx",
        "name": "Clip SFX",
        "enabled": False,
        "volume": 0.8,
        "muted": False,
        "include_in_mix": False,
        "source": f"app:{VICE_SFX_APP_NAME}",
        "apps": [VICE_SFX_APP_NAME],
        "color": "#ec4899",
    },
)

AUDIO_LAYER_PRESETS: dict[str, dict[str, Any]] = {
    "medal_standard": {
        "id": "medal_standard",
        "label": "Medal Standard (Game + Discord + Mic)",
        "description": "Isolates Game, Discord/Voice, and Microphone into separate tracks with a balanced Mix track 1. Excludes clip sounds.",
        "audio_layering_enabled": True,
        "audio_tracks_mix_first": True,
        "exclude_clip_sounds": True,
        "capture_audio": True,
        "capture_microphone": True,
        "enabled_layers": ["game", "voice", "mic"],
        "mix_excluded": ["music", "sfx"],
    },
    "stream_safe": {
        "id": "stream_safe",
        "label": "Stream Safe (Separate Music, Excluded from Mix)",
        "description": "Separates Game, Discord, Mic, and Music. Keeps Music out of Track 1 so shared clips stay DMCA-safe.",
        "audio_layering_enabled": True,
        "audio_tracks_mix_first": True,
        "exclude_clip_sounds": True,
        "capture_audio": True,
        "capture_microphone": True,
        "enabled_layers": ["game", "voice", "mic", "music"],
        "mix_excluded": ["music", "sfx"],
    },
    "full_layered": {
        "id": "full_layered",
        "label": "Full 5-Layer Studio (Game + Discord + Mic + Music + SFX)",
        "description": "Records every source including Vice clip SFX on its own independent audio track.",
        "audio_layering_enabled": True,
        "audio_tracks_mix_first": True,
        "exclude_clip_sounds": True,
        "capture_audio": True,
        "capture_microphone": True,
        "enabled_layers": ["game", "voice", "mic", "music", "sfx"],
        "mix_excluded": ["sfx"],
    },
    "game_only": {
        "id": "game_only",
        "label": "Game Audio Only (No Discord / No Mic / No SFX)",
        "description": "Captures pure gameplay audio without Discord chatter, microphone, or clipping pings.",
        "audio_layering_enabled": True,
        "audio_tracks_mix_first": False,
        "exclude_clip_sounds": True,
        "capture_audio": True,
        "capture_microphone": False,
        "enabled_layers": ["game"],
        "mix_excluded": ["voice", "mic", "music", "sfx"],
    },
}


def default_audio_layers() -> list[dict[str, Any]]:
    """Return a fresh copy of the default audio layers definition."""
    return [
        {**layer, "apps": list(layer.get("apps") or [])}
        for layer in DEFAULT_LAYERS_TEMPLATE
    ]


def build_preset_layers(preset_id: str) -> Optional[dict[str, Any]]:
    """Build a recording config patch for a named Medal-style audio preset."""
    preset = AUDIO_LAYER_PRESETS.get(preset_id)
    if not preset:
        return None
    enabled_set = set(preset["enabled_layers"])
    mix_excluded = set(preset["mix_excluded"])
    layers = default_audio_layers()
    for layer in layers:
        lid = layer["id"]
        layer["enabled"] = lid in enabled_set
        layer["include_in_mix"] = lid in enabled_set and lid not in mix_excluded
    return {
        "audio_layering_enabled": preset["audio_layering_enabled"],
        "audio_tracks_mix_first": preset["audio_tracks_mix_first"],
        "exclude_clip_sounds": preset["exclude_clip_sounds"],
        "capture_audio": preset["capture_audio"],
        "capture_microphone": preset["capture_microphone"],
        "audio_layers": layers,
    }


def categorize_app(
    app_name: str,
    binary: str = "",
    media_name: str = "",
    media_role: str = "",
    user_overrides: Optional[dict[str, str]] = None,
) -> str:
    """Classify a PipeWire/PulseAudio playback stream into a Vice audio layer.

    Order of precedence:
      1. Vice's own notification stream (``Vice-SFX``) -> ``sfx``
      2. Explicit user layer overrides (exact or substring match)
      3. Voice chat apps (Discord, Vesktop, TeamSpeak, Mumble, …) -> ``voice``
      4. Music players (Spotify, Cider, …) -> ``music``
      5. Web browsers -> ``browser``
      6. Everything else (games, Steam/Proton, native games) -> ``game``
    """
    haystack = " ".join(
        part.strip().lower()
        for part in (app_name, binary, media_name)
        if part and str(part).strip()
    )
    role = (media_role or "").strip().lower()
    lower_name = (app_name or "").strip().lower()

    if lower_name in {"vice-sfx", "vice_sfx", "vice-notifications"} or (
        "vice" in lower_name and role in {"event", "notification"}
    ):
        return "sfx"

    if user_overrides:
        for needle, target_layer in user_overrides.items():
            n = (needle or "").strip().lower()
            if n and n in haystack:
                return target_layer

    if any(pat in haystack for pat in VOICE_APP_PATTERNS):
        return "voice"
    if any(pat in haystack for pat in MUSIC_APP_PATTERNS):
        return "music"
    if any(pat in haystack for pat in BROWSER_APP_PATTERNS):
        return "browser"
    if role == "event":
        return "sfx"
    return "game"


# ── Low-level pactl / pw-dump helpers ────────────────────────────────────────

def _run_cmd(cmd: list[str], timeout: float = 3.0) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return proc.returncode, (proc.stdout or "").strip()
    except (OSError, subprocess.TimeoutExpired) as exc:
        log.debug("Command %s failed: %s", cmd[:3], exc)
        return 1, ""


def _pactl_json(args: list[str], timeout: float = 3.0) -> Optional[Any]:
    if not shutil.which("pactl"):
        return None
    code, out = _run_cmd(["pactl", "-f", "json", *args], timeout=timeout)
    if code != 0 or not out:
        return None
    try:
        return json.loads(out)
    except ValueError:
        return None


def _parse_pactl_volume_pct(vol_obj: Any) -> int:
    """Extract average percentage (0..200) from a pactl JSON volume dict."""
    if not isinstance(vol_obj, dict):
        return 100
    pcts: list[int] = []
    for ch in vol_obj.values():
        if isinstance(ch, dict):
            raw = str(ch.get("value_percent", "")).strip().rstrip("%")
            try:
                pcts.append(int(raw))
            except ValueError:
                pass
    if not pcts:
        return 100
    return max(0, min(200, round(sum(pcts) / len(pcts))))


def is_pipewire_running() -> bool:
    """True when PipeWire (via pactl or pw-dump) answers in this session."""
    if shutil.which("pactl"):
        code, out = _run_cmd(["pactl", "info"], timeout=2.0)
        if code == 0 and out:
            return True
    if shutil.which("pw-dump"):
        code, _ = _run_cmd(["pw-dump", "-N"], timeout=2.0)
        return code == 0
    return False


def get_default_hardware_sink(sinks: Optional[list[dict[str, Any]]] = None) -> Optional[str]:
    """Return the user's real hardware output sink, never one of Vice's virtual sinks."""
    if shutil.which("pactl"):
        code, out = _run_cmd(["pactl", "get-default-sink"], timeout=2.0)
        if code == 0 and out and not out.startswith(VICE_SINK_PREFIX):
            return out

    if sinks is None:
        raw_sinks = _pactl_json(["list", "sinks"]) or []
    else:
        raw_sinks = sinks

    for sink in raw_sinks:
        name = str(sink.get("name") or "")
        if name and not name.startswith(VICE_SINK_PREFIX):
            return name
    return None


def get_default_mic_source() -> Optional[str]:
    """Return the system default microphone source name, or None."""
    if not shutil.which("pactl"):
        return None
    code, out = _run_cmd(["pactl", "get-default-source"], timeout=2.0)
    if code == 0 and out and not out.endswith(".monitor"):
        return out
    return None


def set_source_mute(source: str, muted: bool) -> bool:
    """Mute or unmute a PipeWire/PulseAudio microphone source."""
    if not shutil.which("pactl"):
        return False
    target = "@DEFAULT_SOURCE@"
    if source and source != "default_input":
        target = source[len("device:"):] if source.startswith("device:") else source
    code, _ = _run_cmd(
        ["pactl", "set-source-mute", target, "1" if muted else "0"],
        timeout=2.0,
    )
    return code == 0


def parse_sink_inputs(
    raw_inputs: list[dict[str, Any]],
    sinks_by_index: Optional[dict[int, str]] = None,
    user_overrides: Optional[dict[str, str]] = None,
) -> list[dict[str, Any]]:
    """Normalize ``pactl -f json list sink-inputs`` into clean app stream dicts."""
    sinks_by_index = sinks_by_index or {}
    apps: list[dict[str, Any]] = []
    for entry in raw_inputs:
        if not isinstance(entry, dict):
            continue
        props = entry.get("properties") or {}
        if not isinstance(props, dict):
            props = {}
        app_name = str(
            props.get("application.name")
            or props.get("node.name")
            or props.get("media.name")
            or ""
        ).strip()
        binary = str(props.get("application.process.binary") or "").strip()
        media_name = str(props.get("media.name") or "").strip()
        media_role = str(props.get("media.role") or "").strip()

        # Skip Vice's own loopback streams so we never move loopbacks into circles.
        if binary == "pipewire" and (
            VICE_SINK_PREFIX in media_name or VICE_SINK_PREFIX in app_name
        ):
            continue
        if app_name.startswith(VICE_SINK_PREFIX) or media_name.startswith(VICE_SINK_PREFIX):
            continue
        if props.get("vice.loopback") == "1":
            continue

        idx = entry.get("index")
        if not isinstance(idx, int):
            continue
        sink_idx = entry.get("sink")
        sink_name = sinks_by_index.get(sink_idx, "") if isinstance(sink_idx, int) else ""
        pid_raw = props.get("application.process.id")
        try:
            pid = int(pid_raw) if pid_raw is not None else 0
        except (TypeError, ValueError):
            pid = 0

        category = categorize_app(app_name, binary, media_name, media_role, user_overrides)
        apps.append({
            "index": idx,
            "name": app_name or binary or f"Stream #{idx}",
            "binary": binary,
            "media_name": media_name,
            "media_role": media_role,
            "pid": pid,
            "sink_index": sink_idx,
            "sink_name": sink_name,
            "volume": _parse_pactl_volume_pct(entry.get("volume")),
            "muted": bool(entry.get("mute")),
            "corked": bool(entry.get("corked")),
            "category": category,
            "gsr_id": f"app:{app_name or binary}" if (app_name or binary) else "",
            "is_vice_sfx": category == "sfx" and (
                VICE_SFX_APP_NAME.lower() in app_name.lower()
                or "vice" in app_name.lower()
            ),
        })
    return apps


def discover_audio_state(
    user_overrides: Optional[dict[str, str]] = None,
) -> dict[str, Any]:
    """Snapshot live PipeWire / PulseAudio sinks, microphones, and playing apps."""
    raw_sinks = _pactl_json(["list", "sinks"]) or []
    raw_sources = _pactl_json(["list", "sources"]) or []
    raw_inputs = _pactl_json(["list", "sink-inputs"]) or []

    sinks_by_index: dict[int, str] = {}
    sinks: list[dict[str, Any]] = []
    virtual_sinks: dict[str, str] = {}

    for s in raw_sinks:
        if not isinstance(s, dict):
            continue
        name = str(s.get("name") or "")
        idx = s.get("index")
        if isinstance(idx, int) and name:
            sinks_by_index[idx] = name
        if name.startswith(VICE_SINK_PREFIX):
            layer_id = name[len(VICE_SINK_PREFIX):]
            virtual_sinks[layer_id] = name
            continue
        sinks.append({
            "index": idx,
            "name": name,
            "description": str(s.get("description") or name),
            "monitor": f"{name}.monitor" if name else "",
            "volume": _parse_pactl_volume_pct(s.get("volume")),
            "muted": bool(s.get("mute")),
            "state": str(s.get("state") or ""),
        })

    microphones: list[dict[str, Any]] = []
    monitors: list[dict[str, Any]] = []
    for src in raw_sources:
        if not isinstance(src, dict):
            continue
        name = str(src.get("name") or "")
        if not name:
            continue
        is_mon = name.endswith(".monitor") or bool(src.get("monitor_source"))
        item = {
            "index": src.get("index"),
            "name": name,
            "id": f"device:{name}",
            "description": str(src.get("description") or name),
            "volume": _parse_pactl_volume_pct(src.get("volume")),
            "muted": bool(src.get("mute")),
            "state": str(src.get("state") or ""),
            "is_monitor": is_mon,
        }
        if is_mon:
            monitors.append(item)
        else:
            microphones.append(item)

    apps = parse_sink_inputs(raw_inputs, sinks_by_index, user_overrides)
    default_sink = get_default_hardware_sink(raw_sinks)
    default_mic = get_default_mic_source()

    return {
        "pipewire_available": bool(raw_sinks or raw_sources or is_pipewire_running()),
        "default_sink": default_sink,
        "default_mic": default_mic,
        "sinks": sinks,
        "microphones": microphones,
        "monitors": monitors,
        "apps": apps,
        "virtual_sinks": virtual_sinks,
    }


def list_pipewire_gsr_sources() -> list[dict[str, str]]:
    """Build GSR-compatible audio source entries directly from PipeWire/pactl.

    Used to enrich or backstop ``gpu-screen-recorder --list-audio-devices`` and
    ``--list-application-audio`` on CachyOS so the Audio Tray and Settings work
    even before GSR is started or when GSR misses an active PipeWire app.
    """
    state = discover_audio_state()
    sources: list[dict[str, str]] = []
    seen: set[str] = set()

    def _add(sid: str, label: str, kind: str, category: str = "") -> None:
        if not sid or sid in seen:
            return
        seen.add(sid)
        entry = {"id": sid, "label": label, "kind": kind}
        if category:
            entry["category"] = category
        sources.append(entry)

    for mic in state["microphones"]:
        _add(mic["id"], f"Microphone: {mic['description']}", "input", "mic")
    for mon in state["monitors"]:
        if not mon["name"].startswith(VICE_SINK_PREFIX):
            _add(mon["id"], f"Output: {mon['description']}", "monitor", "game")
    for app in state["apps"]:
        if app["is_vice_sfx"]:
            continue
        name = app["name"]
        if name:
            _add(f"app:{name}", f"Application: {name}", "app", app["category"])
            _add(f"app-inverse:{name}", f"All except: {name}", "app", "game")
    return sources


# ── Module registry for crash-safe PipeWire cleanup ──────────────────────────

def _read_module_registry() -> list[dict[str, Any]]:
    try:
        data = json.loads(PW_MODULE_REGISTRY.read_text())
        return [e for e in data if isinstance(e, dict)] if isinstance(data, list) else []
    except (FileNotFoundError, OSError, ValueError):
        return []


def _write_module_registry(entries: list[dict[str, Any]]) -> None:
    try:
        PW_MODULE_REGISTRY.parent.mkdir(parents=True, exist_ok=True)
        PW_MODULE_REGISTRY.write_text(json.dumps(entries))
    except OSError as exc:
        log.debug("Could not write PipeWire module registry: %s", exc)


def reap_orphaned_pipewire_modules() -> int:
    """Unload any Vice virtual sinks/loopbacks left behind by a crashed daemon."""
    entries = _read_module_registry()
    if not entries or not shutil.which("pactl"):
        return 0
    unloaded = 0
    kept: list[dict[str, Any]] = []
    for entry in entries:
        owner = entry.get("owner")
        if isinstance(owner, int) and owner != os.getpid() and Path(f"/proc/{owner}").exists():
            kept.append(entry)
            continue
        mod_id = entry.get("module_id")
        if isinstance(mod_id, int):
            code, _ = _run_cmd(["pactl", "unload-module", str(mod_id)], timeout=2.0)
            if code == 0:
                unloaded += 1
    _write_module_registry(kept)
    if unloaded:
        log.info("Cleaned up %d leftover Vice PipeWire virtual audio module(s)", unloaded)
    return unloaded


def cleanup_stale_virtual_layers(*, force: bool = False) -> int:
    """Move apps off any ``vice_layer_*`` virtual sinks and unload their modules.

    When *force* is True, unloads all ``vice_layer_*`` null-sinks and loopbacks
    regardless of PID registry (used by ``vice pipewire-reset`` and when
    switching back to native GSR PipeWire app-capture mode).
    """
    unloaded = reap_orphaned_pipewire_modules()
    if not shutil.which("pactl"):
        return unloaded

    # Restore any apps still sitting on a vice_layer_* sink to the hardware sink first.
    state = discover_audio_state()
    hw_sink = state.get("default_sink")
    if hw_sink:
        for app in state.get("apps") or []:
            sname = str(app.get("sink_name") or "")
            if sname.startswith(VICE_SINK_PREFIX):
                _run_cmd(["pactl", "move-sink-input", str(app["index"]), hw_sink], timeout=2.0)

    if force:
        entries = _read_module_registry()
        for entry in entries:
            mod_id = entry.get("module_id")
            if isinstance(mod_id, int):
                code, _ = _run_cmd(["pactl", "unload-module", str(mod_id)], timeout=2.0)
                if code == 0:
                    unloaded += 1
        _write_module_registry([])

    # Also scan live pactl modules for any vice_layer_* null-sink or loopback
    # not tracked in the registry (e.g. across daemon updates or /tmp resets).
    raw_mods = _pactl_json(["list", "modules"]) or []
    loopbacks: list[int] = []
    null_sinks: list[int] = []
    for mod in raw_mods:
        if not isinstance(mod, dict):
            continue
        name = str(mod.get("name") or "")
        arg = str(mod.get("argument") or "")
        idx = mod.get("index")
        if not isinstance(idx, int) or VICE_SINK_PREFIX not in arg:
            continue
        if name == "module-loopback":
            loopbacks.append(idx)
        elif name == "module-null-sink":
            null_sinks.append(idx)

    for mid in loopbacks + null_sinks:
        code, _ = _run_cmd(["pactl", "unload-module", str(mid)], timeout=2.0)
        if code == 0:
            unloaded += 1

    if unloaded:
        log.info("Removed %d Vice PipeWire virtual audio module(s)", unloaded)
    return unloaded


# ── Virtual Layer Sink Router ────────────────────────────────────────────────

@dataclass
class VirtualLayerHandle:
    layer_id: str
    sink_name: str
    monitor_source: str
    null_module_id: int
    loopback_module_id: int


class PipeWireLayerRouter:
    """Manages temporary PipeWire virtual sinks so each audio layer is 100% isolated.

    For each enabled non-mic layer (e.g. ``game``, ``voice``, ``music``, ``sfx``),
    creates:
      • ``module-null-sink sink_name=vice_layer_<id>``
      • ``module-loopback source=vice_layer_<id>.monitor sink=<hardware_sink>``

    Apps are automatically routed to their matching layer sink via
    ``pactl move-sink-input``, while Vice's own clipping sounds are played
    directly to ``vice_layer_sfx`` (when recording SFX) or directly to
    ``hardware_sink`` (so clip pings NEVER enter ``vice_layer_game``!).
    """

    def __init__(self) -> None:
        self._handles: dict[str, VirtualLayerHandle] = {}
        self._hardware_sink: Optional[str] = None
        self._active = False
        self._route_task: Optional[asyncio.Task] = None
        self._layer_configs: list[dict[str, Any]] = []
        self._exclude_clip_sounds = True

    @property
    def active(self) -> bool:
        return self._active and bool(self._handles)

    @property
    def hardware_sink(self) -> Optional[str]:
        return self._hardware_sink

    def sfx_playback_device(self) -> Optional[str]:
        """Which Pulse/PipeWire sink Vice's notification tones should play to.

        - If the ``sfx`` layer is active: route to ``vice_layer_sfx`` so it
          is captured ONLY on the dedicated Clip SFX track (never Game).
        - Otherwise if ``exclude_clip_sounds`` and virtual routing is active:
          play straight to ``hardware_sink`` so the user hears the ping in
          their headphones while ``vice_layer_game`` stays 100% clean.
        - Otherwise: None (system default sink).
        """
        if not self._active:
            return None
        if "sfx" in self._handles:
            return self._handles["sfx"].sink_name
        if self._exclude_clip_sounds and self._hardware_sink:
            return self._hardware_sink
        return None

    def source_for_layer(self, layer_id: str) -> Optional[str]:
        """GSR ``-a`` source string for an active virtual layer, or None."""
        handle = self._handles.get(layer_id)
        if not handle:
            return None
        return f"device:{handle.monitor_source}"

    def active_layer_sinks(self) -> dict[str, str]:
        return {lid: h.sink_name for lid, h in self._handles.items()}

    def _build_user_overrides(self) -> dict[str, str]:
        overrides: dict[str, str] = {}
        for layer in self._layer_configs:
            lid = str(layer.get("id") or "")
            if not lid or lid == "mic" or not layer.get("enabled"):
                continue
            for app in layer.get("apps") or []:
                app_s = str(app or "").strip()
                if app_s:
                    overrides[app_s] = lid
        return overrides

    async def start(
        self,
        layers: list[dict[str, Any]],
        *,
        exclude_clip_sounds: bool = True,
    ) -> bool:
        """Create virtual sinks for all enabled non-mic layers and start routing."""
        await self.stop()
        self._layer_configs = [dict(l) for l in layers]
        self._exclude_clip_sounds = bool(exclude_clip_sounds)

        if not shutil.which("pactl"):
            log.info("pactl not found; PipeWire virtual layer routing unavailable")
            return False

        needed_layers = [
            l for l in self._layer_configs
            if l.get("enabled") and str(l.get("id") or "") != "mic"
        ]
        if not needed_layers:
            return False

        hw_sink = await asyncio.to_thread(get_default_hardware_sink)
        if not hw_sink:
            log.warning("Could not detect default hardware PipeWire sink; falling back to native GSR tracks")
            return False

        self._hardware_sink = hw_sink
        created: list[VirtualLayerHandle] = []
        reg_entries = _read_module_registry()

        for layer in needed_layers:
            lid = re.sub(r"[^a-z0-9_]", "", str(layer["id"]).lower())
            if not lid:
                continue
            sink_name = f"{VICE_SINK_PREFIX}{lid}"
            desc = str(layer.get("name") or LAYER_META.get(lid, {}).get("name") or lid)
            safe_desc = desc.replace("'", "").replace('"', "")

            null_id = await asyncio.to_thread(
                self._load_module,
                [
                    "module-null-sink",
                    f"sink_name={sink_name}",
                    (
                        f'sink_properties=device.description="Vice - {safe_desc}" '
                        f'node.description="Vice - {safe_desc}" '
                        f"priority.session=0 priority.driver=0"
                    ),
                    "channels=2",
                    "rate=48000",
                ],
            )
            if null_id is None:
                log.warning("Failed to create PipeWire null sink for layer %s", lid)
                await self._rollback_handles(created)
                return False

            loop_id = await asyncio.to_thread(
                self._load_module,
                [
                    "module-loopback",
                    f"source={sink_name}.monitor",
                    f"sink={hw_sink}",
                    "latency_msec=15",
                    "sink_input_properties=vice.loopback=1 application.name=Vice-Router",
                ],
            )
            if loop_id is None:
                log.warning("Failed to create PipeWire loopback for layer %s", lid)
                await asyncio.to_thread(_run_cmd, ["pactl", "unload-module", str(null_id)], 2.0)
                await self._rollback_handles(created)
                return False

            handle = VirtualLayerHandle(
                layer_id=lid,
                sink_name=sink_name,
                monitor_source=f"{sink_name}.monitor",
                null_module_id=null_id,
                loopback_module_id=loop_id,
            )
            created.append(handle)
            self._handles[lid] = handle
            reg_entries.append({"module_id": loop_id, "owner": os.getpid(), "layer": lid})
            reg_entries.append({"module_id": null_id, "owner": os.getpid(), "layer": lid})

        _write_module_registry(reg_entries)
        self._active = True
        log.info(
            "PipeWire virtual audio layering active (%d layer sinks -> %s)",
            len(self._handles), hw_sink,
        )
        # Route currently running apps immediately, then keep watching.
        await asyncio.to_thread(self.route_active_apps)
        self._route_task = asyncio.create_task(self._routing_loop())
        return True

    async def stop(self) -> None:
        """Restore all routed apps to the hardware sink and unload virtual modules."""
        self._active = False
        if self._route_task and not self._route_task.done():
            self._route_task.cancel()
            try:
                await self._route_task
            except (asyncio.CancelledError, Exception):
                pass
        self._route_task = None

        if not self._handles:
            return

        handles = list(self._handles.values())
        self._handles.clear()
        hw_sink = self._hardware_sink
        self._hardware_sink = None

        await asyncio.to_thread(self._restore_and_unload, handles, hw_sink)

    async def _rollback_handles(self, handles: list[VirtualLayerHandle]) -> None:
        self._handles.clear()
        await asyncio.to_thread(self._restore_and_unload, handles, self._hardware_sink)
        self._hardware_sink = None

    @staticmethod
    def _load_module(args: list[str]) -> Optional[int]:
        code, out = _run_cmd(["pactl", "load-module", *args], timeout=3.0)
        if code != 0 or not out:
            return None
        try:
            return int(out.splitlines()[0].strip())
        except ValueError:
            return None

    @staticmethod
    def _restore_and_unload(
        handles: list[VirtualLayerHandle], hw_sink: Optional[str]
    ) -> None:
        if not shutil.which("pactl"):
            return
        vice_sinks = {h.sink_name for h in handles}
        if hw_sink:
            state = discover_audio_state()
            for app in state["apps"]:
                if app.get("sink_name") in vice_sinks:
                    _run_cmd(["pactl", "move-sink-input", str(app["index"]), hw_sink], timeout=2.0)

        unloaded_ids: set[int] = set()
        for h in handles:
            _run_cmd(["pactl", "unload-module", str(h.loopback_module_id)], timeout=2.0)
            _run_cmd(["pactl", "unload-module", str(h.null_module_id)], timeout=2.0)
            unloaded_ids.add(h.loopback_module_id)
            unloaded_ids.add(h.null_module_id)

        remaining = [
            e for e in _read_module_registry()
            if e.get("module_id") not in unloaded_ids
        ]
        _write_module_registry(remaining)

    def route_active_apps(self) -> int:
        """Move active PipeWire app streams to their assigned Vice layer sink.

        Returns how many streams were moved.
        """
        if not self._active or not self._handles:
            return 0
        overrides = self._build_user_overrides()
        state = discover_audio_state(overrides)
        moved = 0

        for app in state["apps"]:
            cat = app["category"]
            if app["is_vice_sfx"]:
                if "sfx" in self._handles:
                    target_sink = self._handles["sfx"].sink_name
                elif self._exclude_clip_sounds and self._hardware_sink:
                    target_sink = self._hardware_sink
                else:
                    continue
            elif cat in self._handles:
                target_sink = self._handles[cat].sink_name
            elif "game" in self._handles:
                # Any enabled layer catches its own apps; everything else goes
                # to Game Audio unless it was explicitly excluded.
                target_sink = self._handles["game"].sink_name
            else:
                continue

            if target_sink and app.get("sink_name") != target_sink:
                code, _ = _run_cmd(
                    ["pactl", "move-sink-input", str(app["index"]), target_sink],
                    timeout=2.0,
                )
                if code == 0:
                    moved += 1
                    log.debug(
                        "Routed audio stream %r (#%d) -> %s",
                        app["name"], app["index"], target_sink,
                    )
        return moved

    async def _routing_loop(self) -> None:
        try:
            while self._active:
                await asyncio.sleep(2.0)
                if not self._active:
                    break
                try:
                    await asyncio.to_thread(self.route_active_apps)
                except Exception as exc:
                    log.debug("PipeWire app routing tick failed: %s", exc)
        except asyncio.CancelledError:
            pass


# ── Track layout resolution for layered mode ─────────────────────────────────

def resolve_layered_tracks(
    layers: list[dict[str, Any]],
    *,
    capture_audio: bool = True,
    capture_microphone: bool = False,
    mic_source: str = "default_input",
    mix_first: bool = True,
    exclude_clip_sounds: bool = True,
    virtual_sinks: Optional[dict[str, str]] = None,
) -> list[dict[str, Any]]:
    """Build the ordered list of concrete GSR audio tracks from ``audio_layers``.

    Each returned dict has:
      - ``layer_id``: e.g. ``"mix"``, ``"game"``, ``"voice"``, ``"mic"``, ``"music"``, ``"sfx"``
      - ``title``: human-readable FFmpeg stream title (e.g. ``"Game Audio"``)
      - ``gsr_spec``: exact value passed to ``gpu-screen-recorder -a <spec>``
      - ``volume``: gain 0.0..2.0
      - ``muted``: bool
      - ``include_in_mix``: bool
      - ``is_mix``: bool
      - ``is_mic``: bool
      - ``color``: hex accent color for the UI
    """
    virtual_sinks = virtual_sinks or {}
    tracks: list[dict[str, Any]] = []
    max_sources = 8
    enabled_non_game_apps: list[str] = []
    mix_excluded_apps: list[str] = []
    sfx_in_mix = False

    def _clean_app_name(raw: str) -> str:
        s = str(raw or "").strip()
        for prefix in ("app:", "app-inverse:"):
            if s.startswith(prefix):
                s = s[len(prefix):]
        return s.strip()

    for layer in layers:
        if not layer.get("enabled"):
            continue
        lid = str(layer.get("id") or "").strip().lower()
        inc_mix = bool(layer.get("include_in_mix", True)) and not bool(layer.get("muted", False))
        if lid == "sfx" and inc_mix:
            sfx_in_mix = True
        if lid not in ("game", "mic"):
            for app in layer.get("apps") or []:
                name = _clean_app_name(app)
                if name and name not in enabled_non_game_apps:
                    enabled_non_game_apps.append(name)
                if name and not inc_mix and name not in mix_excluded_apps:
                    mix_excluded_apps.append(name)

    for layer in layers:
        if not layer.get("enabled"):
            continue
        lid = str(layer.get("id") or "").strip().lower()
        if not lid:
            continue
        is_mic = lid == "mic"
        if is_mic and not capture_microphone:
            continue
        if not is_mic and not capture_audio:
            continue

        title = str(layer.get("name") or LAYER_META.get(lid, {}).get("name") or lid)
        color = str(layer.get("color") or LAYER_META.get(lid, {}).get("color") or "#3b82f6")
        try:
            vol = max(0.0, min(2.0, float(layer.get("volume", 1.0))))
        except (TypeError, ValueError):
            vol = 1.0
        muted = bool(layer.get("muted", False))
        include_in_mix = bool(layer.get("include_in_mix", True)) and not muted

        if is_mic:
            gsr_spec = (mic_source or "default_input").strip() or "default_input"
        elif lid in virtual_sinks:
            sink_name = virtual_sinks[lid]
            mon = sink_name if sink_name.endswith(".monitor") else f"{sink_name}.monitor"
            gsr_spec = f"device:{mon}"
        else:
            # Native PipeWire app-capture via GSR (zero virtual Output Devices in KDE/GNOME!)
            explicit = str(layer.get("source") or "").strip()
            apps = [str(a).strip() for a in (layer.get("apps") or []) if str(a).strip()]
            if lid == "game":
                if explicit and explicit != "default_output":
                    gsr_spec = explicit
                else:
                    exclusions: list[str] = []
                    for app in enabled_non_game_apps:
                        if app not in exclusions:
                            exclusions.append(app)
                    if exclude_clip_sounds and VICE_SFX_APP_NAME not in exclusions:
                        exclusions.append(VICE_SFX_APP_NAME)
                    # Keep Vice-SFX guaranteed inside the per-track cap when requested.
                    if len(exclusions) > max_sources:
                        if exclude_clip_sounds and VICE_SFX_APP_NAME in exclusions:
                            exclusions = [a for a in exclusions if a != VICE_SFX_APP_NAME][: max_sources - 1]
                            exclusions.append(VICE_SFX_APP_NAME)
                        else:
                            exclusions = exclusions[:max_sources]
                    if exclusions:
                        gsr_spec = "|".join(f"app-inverse:{a}" for a in exclusions)
                    else:
                        gsr_spec = "default_output"
            elif apps:
                gsr_spec = "|".join(
                    a if a.startswith(("app:", "app-inverse:", "device:")) else f"app:{a}"
                    for a in apps[:max_sources]
                )
            elif explicit:
                gsr_spec = explicit
            else:
                continue

        tracks.append({
            "layer_id": lid,
            "title": title,
            "gsr_spec": gsr_spec,
            "volume": 0.0 if muted else vol,
            "muted": muted,
            "include_in_mix": include_in_mix,
            "is_mix": False,
            "is_mic": is_mic,
            "color": color,
        })

    if mix_first and len(tracks) > 1:
        mix_parts: list[str] = []
        included = [t for t in tracks if t["include_in_mix"]]
        if not included:
            included = list(tracks)
        has_virtual = bool(virtual_sinks)

        if has_virtual:
            for t in included:
                for part in t["gsr_spec"].split("|"):
                    if part and part not in mix_parts:
                        mix_parts.append(part)
        else:
            # Native GSR mode: build Track 0 without ever mixing `app:` and `app-inverse:`
            # on the same track. Respect layers with include_in_mix=False (e.g. DMCA-safe
            # Music) and exclude_clip_sounds via app-inverse:.
            included_mics = [t["gsr_spec"] for t in included if t["is_mic"]]
            included_desktop = [t for t in included if not t["is_mic"]]
            if included_desktop:
                has_game = any(t["layer_id"] == "game" for t in included_desktop)
                if has_game:
                    exclusions = list(mix_excluded_apps)
                    if exclude_clip_sounds and not sfx_in_mix and VICE_SFX_APP_NAME not in exclusions:
                        exclusions.append(VICE_SFX_APP_NAME)
                    cap = max(1, max_sources - len(included_mics))
                    if len(exclusions) > cap:
                        if exclude_clip_sounds and not sfx_in_mix and VICE_SFX_APP_NAME in exclusions:
                            exclusions = [a for a in exclusions if a != VICE_SFX_APP_NAME][: max(0, cap - 1)]
                            exclusions.append(VICE_SFX_APP_NAME)
                        else:
                            exclusions = exclusions[:cap]
                    if exclusions:
                        mix_parts = [f"app-inverse:{a}" for a in exclusions]
                    else:
                        mix_parts = ["default_output"]
                else:
                    for t in included_desktop:
                        for part in t["gsr_spec"].split("|"):
                            if part and part not in mix_parts:
                                mix_parts.append(part)
            for mic in included_mics:
                if mic not in mix_parts:
                    mix_parts.append(mic)

        if mix_parts:
            tracks.insert(0, {
                "layer_id": "mix",
                "title": "Combined Mix",
                "gsr_spec": "|".join(mix_parts[:max_sources]),
                "volume": 1.0,
                "muted": False,
                "include_in_mix": False,
                "is_mix": True,
                "is_mic": False,
                "color": "#94a3b8",
            })

    return tracks


# ── Lightweight live peak level sampling (VU meter for Audio Tray) ───────────

def sample_source_rms_db(source: str, duration: float = 0.08) -> float:
    """Measure a short audio peak/RMS level in dBFS (-60..0) from a PipeWire source."""
    if not source:
        return -60.0
    dev = source[len("device:"):] if source.startswith("device:") else source
    if dev == "default_input":
        dev = "@DEFAULT_SOURCE@"
    elif dev == "default_output":
        hw = get_default_hardware_sink()
        dev = f"{hw}.monitor" if hw else "@DEFAULT_MONITOR@"

    if shutil.which("parec"):
        cmd = [
            "parec", "--rate=16000", "--channels=1", "--format=s16le",
            "--latency-msec=30", "--raw", "-d", dev,
        ]
    elif shutil.which("pw-record"):
        cmd = ["pw-record", "--rate=16000", "--channels=1", "--format=s16", "--target", dev, "-"]
    else:
        return -60.0

    want_bytes = max(320, int(16000 * 2 * duration))
    proc = None
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        data = b""
        if proc.stdout:
            data = proc.stdout.read(want_bytes)
    except OSError:
        return -60.0
    finally:
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=0.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    if len(data) < 4:
        return -60.0
    count = len(data) // 2
    samples = struct.unpack(f"<{count}h", data[: count * 2])
    rms = math.sqrt(sum(s * s for s in samples) / count) / 32768.0
    if rms <= 1e-6:
        return -60.0
    return max(-60.0, min(0.0, round(20.0 * math.log10(rms), 1)))
