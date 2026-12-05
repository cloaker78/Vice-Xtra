"""Vice configuration: reads and writes ~/.config/vice/config.toml."""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from dataclasses import dataclass, field, fields, asdict
from typing import Optional

log = logging.getLogger("vice.config")

if sys.version_info >= (3, 11):
    import tomllib
else:
    try:
        import tomli as tomllib
    except ImportError:
        tomllib = None  # type: ignore[assignment]

import tomli_w

from .keys import DEFAULT_KEY_LAYOUT, KEY_LAYOUTS, LAYOUT_KEYS
from .runtime import actual_home_dir, resolve_path

CONFIG_DIR = actual_home_dir() / ".config" / "vice"
CONFIG_PATH = CONFIG_DIR / "config.toml"
CLIP_DURATION_MIN = 5
CLIP_DURATION_MAX = 1800
BUFFER_DURATION_MAX = 1800

# ── Hotkey combinations ──────────────────────────────────────────────────────
# A hotkey is a "+"-joined evdev string: zero or more modifiers followed by one
# main key, e.g. "KEY_LEFTALT+KEY_F9". A bare key ("KEY_F9") is just the
# zero-modifier case, so configs written before combos existed keep working.

# Right/left modifier variants collapse to the left name so either physical key
# (e.g. either Alt) triggers the same combo.
MODIFIER_CANON = {
    "KEY_RIGHTCTRL": "KEY_LEFTCTRL",
    "KEY_RIGHTALT": "KEY_LEFTALT",
    "KEY_RIGHTSHIFT": "KEY_LEFTSHIFT",
    "KEY_RIGHTMETA": "KEY_LEFTMETA",
}
# Every evdev name we treat as a modifier (canonical + right-hand variants).
MODIFIER_KEYS = set(MODIFIER_CANON) | set(MODIFIER_CANON.values())
# Stable emit order so press order never changes the stored/ matched string.
MODIFIER_ORDER = {
    "KEY_LEFTCTRL": 0,
    "KEY_LEFTALT": 1,
    "KEY_LEFTSHIFT": 2,
    "KEY_LEFTMETA": 3,
}


def normalize_combo(combo: str) -> str:
    """Canonicalize a hotkey string: collapse right→left modifiers, order them
    Ctrl/Alt/Shift/Meta, and put the single main key last.

    Malformed input (empty, only modifiers, more than one main key) is returned
    trimmed and otherwise untouched so callers that validate strictly can still
    flag it, while lenient callers degrade gracefully.
    """
    tokens = [t.strip() for t in str(combo or "").split("+") if t.strip()]
    if not tokens:
        return ""
    mods: list[str] = []
    mains: list[str] = []
    for tok in tokens:
        canon = MODIFIER_CANON.get(tok, tok)
        if canon in MODIFIER_ORDER:
            if canon not in mods:
                mods.append(canon)
        else:
            mains.append(tok)
    if len(mains) != 1:
        # Not a well-formed combo, hand it back as-is for the caller to judge.
        return "+".join(tokens)
    mods.sort(key=lambda m: MODIFIER_ORDER[m])
    return "+".join(mods + mains)


@dataclass
class RecordingConfig:
    # How many seconds to keep in the rolling buffer.
    buffer_duration: int = 120
    # How many seconds to save when you hit the clip hotkey.
    clip_duration: int = 20
    fps: int = 60
    # None = backend default capture target. Otherwise a backend-specific display/output id.
    display: Optional[str] = None
    # Retarget capture at whichever monitor the pointer is on, ignoring
    # `display`. The capture backend cannot switch targets mid-run, so moving
    # to another monitor restarts the recorder and its replay buffer.
    follow_mouse_display: bool = False
    # Capture just the focused game window instead of the whole display.
    # Requires the gpu-screen-recorder backend; on Wayland uses either
    # automatic window-region / monitor pinning (kdotool/Hyprland/Sway) or
    # xdg-desktop-portal window capture.
    window_capture: bool = False
    # Wayland Game Capture mode: "portal" (xdg-desktop-portal true isolated
    # window capture via KWin/PipeWire, hides Vice/Discord/panels) or "region"
    # (auto kdotool/Hyprland/Sway KMS region + monitor pin, zero popups).
    wayland_game_capture_mode: str = "portal"
    # When window_capture is on, pause the replay buffer while no recognized
    # game is running and auto-resume when a game focuses.
    game_only_pause: bool = False
    # None = auto-detect from display. E.g. "1920x1080".
    resolution: Optional[str] = None
    # "auto" | "h264_nvenc" | "hevc_nvenc" | "av1_nvenc" | "h264_vaapi" | "hevc_vaapi" | "av1_vaapi" | "libx264" | "libx265" | "copy"
    # GSR also accepts "h264_vulkan", "hevc_vulkan", and "av1_vulkan".
    encoder: str = "auto"
    # ffmpeg -crf equivalent; lower = better quality. Used only for libx264/libx265.
    crf: int = 23
    # Bits per colour channel: "8" or "10". 10-bit needs an HEVC or AV1
    # encoder; no GPU encoder does 10-bit H.264.
    color_depth: str = "8"
    # "auto" | "gsr" | "wf-recorder" | "ffmpeg"
    backend: str = "auto"
    # Include desktop audio in clips.
    capture_audio: bool = True
    # Loudness applied to new clips when they are saved: 1.0 = unchanged,
    # 0.5 = half, up to 2.0. With separate audio_tracks, desktop_volume is
    # ignored and microphone_volume applies to the microphone's own track.
    desktop_volume: float = 1.0
    microphone_volume: float = 1.0
    # Include microphone input in clips/session recordings.
    capture_microphone: bool = False
    # Which microphone to capture when capture_microphone is on.
    # "default_input" follows the system default; "device:<name>" pins a
    # specific input (same ids as gsr_audio_source).
    microphone_source: str = "default_input"
    # Downmix the microphone to the centre when clips are saved. XLR and other
    # single-channel interfaces present as stereo with signal on one channel
    # only, which puts your voice in one ear (#146). Ignored when separate
    # audio_tracks are set, and needs capture_microphone on.
    microphone_mono: bool = False
    # How to handle mic capture when wf-recorder cannot combine desktop + mic.
    # "prompt" | "backend_fallback" | "mic_only"
    wf_microphone_strategy: str = "prompt"
    # Burn the "Clipped with Vice" watermark into exported clips.
    # Disabled by default to avoid encoding spikes while gaming.
    apply_watermark: bool = False
    # PulseAudio/PipeWire sink name. "default" works for most setups.
    audio_sink: str = "default"
    # Optional extra flags appended to gpu-screen-recorder commands.
    # Example: "-k hevc -bm cbr -q 20000 -fm cfr"
    gsr_args: str = ""
    # Which gpu-screen-recorder to run: "auto" (the distro's when installed,
    # otherwise the Flatpak), "native", or "flatpak". The Flatpak one carries
    # its own FFmpeg and still records on the GPU with older NVIDIA drivers
    # that the distro's FFmpeg has left behind (#247).
    gsr_source: str = "auto"
    # gpu-screen-recorder desktop audio source. Examples:
    # default_output, device:alsa_output.pci.monitor, app:firefox, app-inverse:firefox
    gsr_audio_source: str = "default_output"
    # Where gpu-screen-recorder keeps the replay buffer. "ram" is fastest but
    # long buffers get expensive; "auto" switches to disk above 10 minutes.
    # "auto" | "ram" | "disk"
    gsr_replay_storage: str = "auto"
    # Clip container: "mp4" or "mkv". mkv survives crashes better and is the
    # base for multi-track audio, but Discord/browser embeds need mp4.
    # Applies to the gpu-screen-recorder backend.
    container: str = "mp4"
    # Record these audio sources as separate tracks instead of mixing them
    # (gpu-screen-recorder backend). Each entry is one track, same ids as
    # gsr_audio_source. Example: ["default_output", "default_input",
    # "app:Discord"]. Empty = mix into a single track (the default).
    audio_tracks: list[str] = field(default_factory=list)
    # When separate tracks are configured, also record an extra track 1 that
    # mixes every source. Players, Discord, and share embeds play track 1, so
    # this keeps shared clips complete while the separates stay editable.
    audio_tracks_mix_first: bool = False
    # Loudness of each separate track when a clip is saved, keyed by the
    # source id in audio_tracks: 1.0 = unchanged, up to 2.0. Missing means
    # 1.0. The microphone added on its own track uses microphone_volume.
    audio_track_volumes: dict[str, float] = field(default_factory=dict)
    # ── Medal-style Audio Layering & PipeWire isolation ──────────────────
    # When enabled, Vice records isolated layered tracks (Game Audio, Discord /
    # Voice, Microphone, optional Music / Media, optional Clip SFX) with
    # human-readable stream titles and independent per-layer levels.
    audio_layering_enabled: bool = False
    # "auto" (PipeWire virtual sinks when pactl is available, else native GSR)
    # | "pipewire" | "gsr_native"
    audio_layering_mode: str = "auto"
    # Keep Vice's own clipping / highlight notification sounds out of the Game
    # Audio track (plays directly to hardware sink or dedicated SFX layer).
    exclude_clip_sounds: bool = True
    # Ordered audio layer definitions (see vice.pipewire.default_audio_layers).
    # Empty list means defaults are seeded when layering is enabled.
    audio_layers: list[dict] = field(default_factory=list)
    # Microphone audio processing applied on save (works in both single-track
    # and multi-track layered clips).
    mic_noise_gate: bool = False
    mic_noise_gate_threshold_db: float = -40.0
    mic_highpass: bool = False
    mic_normalize: bool = False
    mic_push_to_talk: bool = False
    mic_muted: bool = False


@dataclass
class HotkeyClipPreset:
    # evdev key name and the duration this key saves from the rolling buffer.
    key: str = ""
    duration: int = 60


@dataclass
class HotkeyConfig:
    # evdev key name. Run `vice list-keys` to discover names.
    clip: str = "KEY_F9"
    # Optional: toggle continuous recording on/off.
    toggle: Optional[str] = None
    # Save a still of the screen. Unset by default, so nothing about hotkey
    # handling changes for anyone who does not ask for it.
    screenshot: Optional[str] = None
    # Optional: show or hide the keyboard overlay.
    key_overlay: Optional[str] = None
    # Optional: toggle microphone mute globally with sound + HUD feedback.
    mic_mute: Optional[str] = None
    # Optional: hold-to-talk key for microphone Push-to-Talk.
    mic_ptt: Optional[str] = None
    # Optional: drop a quick bookmark / highlight during sessions or save a short clip.
    bookmark: Optional[str] = None
    # Additional clip hotkeys with their own durations.
    clip_presets: list[HotkeyClipPreset] = field(default_factory=list)
    # Ignore Vice's hotkeys while one of these apps is focused, for games that
    # clip on the same keys themselves. Substrings matched case-insensitively
    # against the focused window's process name and class, e.g. ["mygame.exe"].
    disable_while_focused: list[str] = field(default_factory=list)


@dataclass
class OutputConfig:
    directory: str = str(actual_home_dir() / "Videos" / "Vice")
    # Screenshots live apart from clips, because a picture viewer indexing a
    # folder of 4 GB videos is nobody's idea of a good time.
    image_directory: str = str(actual_home_dir() / "Pictures" / "Vice")
    filename_format: str = "vice_%Y%m%d_%H%M%S.mp4"
    # Append the detected game to clip filenames (Vice_Clip_4_Overwatch-2.mp4).
    # Uses the same curated games list as Discord Rich Presence; clips save
    # untagged when no known game is focused or the compositor is unsupported.
    tag_clips_with_game: bool = True
    # Auto-file each clip into a per-game playlist when a known game is focused.
    # Independent of filename tagging; uses the same detection.
    auto_playlist_by_game: bool = True
    # Move/save clips into per-game subfolders (e.g. ~/Videos/Vice/Ready or Not/).
    organize_by_game_folders: bool = False
    # Also auto-detect Proton/Wine/Steam/fullscreen games not in games.json.
    auto_detect_unknown_games: bool = True
    # Override the Vice_Clip_N[_Game] clip filename. Supports $n, $date, $time
    # and $game; empty keeps the default naming. Session recordings are
    # unaffected. e.g. "clip_$date_$time" -> clip_2026-07-19_1600.mp4
    clip_name_template: str = ""


@dataclass
class SharingConfig:
    enabled: bool = True
    port: int = 8765
    # Port for the public share-only server. Defaults to sharing.port + 1.
    public_port: Optional[int] = None
    # Sharing backend: "catbox" (catbox.moe direct Discord embed, up to 200 MB),
    # "cloudflare" (self-hosted Cloudflare quick tunnel), or "local" (LAN only).
    share_provider: str = "catbox"
    # Optional catbox.moe userhash (empty = anonymous upload).
    catbox_userhash: str = ""
    # Automatically upload newly saved clips to catbox.moe in the background.
    catbox_auto_upload: bool = False
    # Expose via a Cloudflare quick tunnel (requires the cloudflared binary,
    # used when share_provider == "cloudflare"). Off by default now that
    # catbox.moe is the default share provider.
    cloudflare_tunnel: bool = False
    # Override the public base URL shown in share links (e.g. if behind reverse proxy).
    base_url: Optional[str] = None
    # Accent color for share-page embeds (Discord sidebar strip etc.).
    # Synced from the UI theme; must be a #rrggbb hex value.
    embed_color: str = "#0099ff"
    # What the Share button does: False copies the share link, True copies a
    # Discord-sized copy of the clip file. Right-click opens the share sheet
    # either way. Off unless chosen during setup or in Settings.
    share_discord_file: bool = False
    # Size cap of a Discord copy in MB: 20 is the free upload limit, 50 Nitro
    # Basic, 500 Nitro (#308).
    discord_max_mb: int = 20
    # Optional Discord Webhook URL for one-click direct upload to a channel.
    discord_webhook_url: Optional[str] = None


@dataclass
class DiscordCustomGame:
    # Display name shown in the Discord activity card (e.g. "My Game").
    name: str = ""
    # Substrings matched (case-insensitive) against the active window's process
    # name and class. First hit wins. E.g. ["mygame.exe", "MyGame"].
    matches: list[str] = field(default_factory=list)


@dataclass
class DiscordConfig:
    # Default ON for new configs; only shows when Discord is running and a known game is focused.
    enabled: bool = True
    # Override the default Vice Discord application ID (for users who want
    # custom app branding / icons in their activity card).
    client_id_override: Optional[str] = None
    # Keep the activity card up while the matched game's process is running,
    # not only while its window is focused.
    persist_while_running: bool = True
    # Show the game's own Discord icon as the large image, with Vice's logo as
    # a small badge. Off, or any failed lookup, sends the plain Vice logo.
    game_icons: bool = True
    # User-managed game additions on top of the bundled games.json database.
    custom_games: list[DiscordCustomGame] = field(default_factory=list)


@dataclass
class UpdatesConfig:
    # Ask GitHub once a day whether a newer release exists. Nothing is sent
    # about the user or their clips; turning this off stops the request.
    check_on_start: bool = True


@dataclass
class NotificationsConfig:
    # Loudness of the clip and session tones, 0.0 to 1.0. 0 plays nothing at
    # all rather than playing silence, so no audio player is spawned.
    sound_volume: float = 1.0
    # Play your own file instead of the built-in tone. None or a path that
    # cannot be read falls back to the tone, so a bad path is never silence.
    # Any format the system player handles; wav and ogg are safest.
    clip_sound: Optional[str] = None
    clip_failed_sound: Optional[str] = None
    session_start_sound: Optional[str] = None
    session_end_sound: Optional[str] = None
    highlight_sound: Optional[str] = None
    screenshot_sound: Optional[str] = None
    # Which built-in set of sounds plays: classic | futuristic (#300). A
    # custom sound above still wins for its own event.
    sound_pack: str = "classic"


@dataclass
class UIConfig:
    # Opt in to retaining the GUI in the tray on X / in-app Minimize.
    # Otherwise release the GUI while the recording daemon keeps running.
    close_to_tray: bool = False
    # Let Chromium decode clip previews on the GPU. Off by default: hardware
    # decode draws a black rectangle on a lot of Linux GPU and driver
    # combinations, and a laggy preview beats no picture (#140). Worth turning
    # on for high-resolution AV1 or HEVC clips that the CPU cannot keep up
    # with. Takes effect the next time the Vice window opens.
    hardware_video_decode: bool = False


@dataclass
class OverlayConfig:
    # Show the keys being pressed in a small panel over the game, which the
    # recording then picks up like anything else on screen (#209).
    keys: bool = False
    # bottom-left | bottom-right | top-left | top-right | bottom-center, or
    # custom after it has been dragged, which uses keys_x and keys_y: logical
    # pixels from the top-left corner of its monitor.
    keys_position: str = "bottom-left"
    keys_x: int = 32
    keys_y: int = 32
    # Size, 1.0 = keys 44 px across.
    keys_scale: float = 1.0
    # Also keep the keys pressed during each saved clip beside it, so the
    # viewer can show them afterwards. Only the overlay's keys are stored.
    keys_in_clips: bool = False
    # Keys left off the panel, by the ids in keys.LAYOUT. A key here is not
    # shown, read or kept with clips (#258).
    keys_hidden: list[str] = field(default_factory=list)
    # Which keyboard the panel's labels are for: qwerty | azerty. The keys
    # stay where they are and the same physical key lights up either way; only
    # what is printed on them changes.
    keys_layout: str = DEFAULT_KEY_LAYOUT


@dataclass
class VoiceConfig:
    # Continuously listen on the microphone for "Vice, clip that" / "Clip that".
    enabled: bool = False
    # Optional custom trigger phrase in addition to the defaults (e.g. "Record that").
    custom_phrase: str = ""
    # Cooldown seconds after a voice trigger before another voice clip can fire.
    cooldown: float = 4.0
    # Minimum word confidence threshold (0.20 to 0.90, default 0.50).
    min_confidence: float = 0.50
    # Custom path to an unpacked Vosk speech model; empty means default lookup.
    model_path: str = ""


@dataclass
class AutoClipConfig:
    """Medal.tv-style automatic clipping on game events & hype audio spikes."""
    enabled: bool = False
    # Audio spike (hype/loud reaction) auto-clipping via microphone or game audio.
    audio_spike_enabled: bool = False
    audio_spike_threshold_db: float = -12.0
    audio_spike_source: str = "mic"  # "mic" | "desktop"
    # Valve Game State Integration (CS2 / Dota 2) local HTTP receiver (/api/gsi).
    gsi_enabled: bool = True
    gsi_token: str = "vice-gsi-token"
    gsi_clip_kills: bool = False
    gsi_min_multikill: int = 3
    gsi_clip_headshot: bool = False
    gsi_clip_ace: bool = True
    gsi_clip_round_win: bool = False
    # Game log pattern watcher (Minecraft, Source console.log, custom games).
    log_watcher_enabled: bool = False
    log_watch_paths: list[str] = field(default_factory=list)
    log_patterns: list[str] = field(default_factory=list)
    # Cooldown between auto-clips and saved clip duration.
    cooldown: float = 15.0
    clip_duration: int = 25


@dataclass
class StorageConfig:
    """Automatic clip library disk quota & cleanup (Medal-style storage management)."""
    auto_cleanup_enabled: bool = False
    # Maximum library size in GB (0 = unlimited).
    max_storage_gb: float = 50.0
    # Maximum clip age in days (0 = unlimited).
    max_clip_age_days: int = 0
    # Never auto-delete starred/favorited clips.
    protect_favorites: bool = True


@dataclass
class HudConfig:
    """In-game recording status HUD overlay (GTK3 + gtk-layer-shell)."""
    enabled: bool = False
    position: str = "top-right"  # top-left | top-right | bottom-left | bottom-right
    scale: float = 1.0
    show_mic: bool = True
    show_layers: bool = True
    show_toasts: bool = True
    opacity: float = 0.88


@dataclass
class WebcamConfig:
    """Optional webcam / facecam Picture-in-Picture settings."""
    enabled: bool = False
    device: str = ""
    position: str = "bottom-right"  # top-left | top-right | bottom-left | bottom-right
    size_pct: int = 20
    shape: str = "rounded"  # rect | rounded | circle
    mirror: bool = True


@dataclass
class Config:
    recording: RecordingConfig = field(default_factory=RecordingConfig)
    hotkeys: HotkeyConfig = field(default_factory=HotkeyConfig)
    output: OutputConfig = field(default_factory=OutputConfig)
    sharing: SharingConfig = field(default_factory=SharingConfig)
    discord: DiscordConfig = field(default_factory=DiscordConfig)
    updates: UpdatesConfig = field(default_factory=UpdatesConfig)
    notifications: NotificationsConfig = field(default_factory=NotificationsConfig)
    ui: UIConfig = field(default_factory=UIConfig)
    overlay: OverlayConfig = field(default_factory=OverlayConfig)
    voice: VoiceConfig = field(default_factory=VoiceConfig)
    autoclip: AutoClipConfig = field(default_factory=AutoClipConfig)
    storage: StorageConfig = field(default_factory=StorageConfig)
    hud: HudConfig = field(default_factory=HudConfig)
    webcam: WebcamConfig = field(default_factory=WebcamConfig)


def _merge(defaults: dict, overrides: dict) -> dict:
    """Recursively merge overrides into defaults."""
    result = dict(defaults)
    for k, v in overrides.items():
        if k in result and isinstance(result[k], dict) and isinstance(v, dict):
            result[k] = _merge(result[k], v)
        else:
            result[k] = v
    return result


def normalize_clip_presets(raw, *, strict: bool = False) -> list[HotkeyClipPreset]:
    """Parse clip preset rows from TOML/API data.

    Manual config edits should not crash daemon startup, so invalid rows are
    ignored unless strict=True is requested by the settings API.
    """
    if raw is None:
        return []
    if not isinstance(raw, list):
        if strict:
            raise ValueError("hotkeys.clip_presets must be a list")
        return []

    presets: list[HotkeyClipPreset] = []
    for idx, item in enumerate(raw, start=1):
        if isinstance(item, HotkeyClipPreset):
            key = item.key
            duration_raw = item.duration
        elif isinstance(item, dict):
            key = item.get("key", "")
            duration_raw = item.get("duration", "")
        else:
            if strict:
                raise ValueError(f"clip preset #{idx} must be an object")
            continue

        key = normalize_combo(str(key or "").strip())
        try:
            if isinstance(duration_raw, bool):
                raise ValueError
            duration = int(duration_raw)
        except (TypeError, ValueError):
            if strict:
                raise ValueError(f"clip preset #{idx} duration must be a number") from None
            continue

        if not key:
            if strict:
                raise ValueError(f"clip preset #{idx} needs a key")
            continue
        if duration < CLIP_DURATION_MIN or duration > CLIP_DURATION_MAX:
            if strict:
                raise ValueError(
                    f"clip preset #{idx} duration must be between "
                    f"{CLIP_DURATION_MIN} and {CLIP_DURATION_MAX} seconds"
                )
            continue
        presets.append(HotkeyClipPreset(key=key, duration=duration))
    return presets


def normalize_focus_blocklist(raw) -> list[str]:
    """Trimmed, de-duplicated app matches for hotkeys.disable_while_focused."""
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in raw:
        value = str(item or "").strip()
        if value and value not in out:
            out.append(value)
    return out


def validate_hotkeys(hotkeys: HotkeyConfig) -> None:
    seen: set[str] = set()
    primary = normalize_combo((hotkeys.clip or "").strip())
    if primary:
        seen.add(primary)

    for preset in hotkeys.clip_presets:
        key = normalize_combo((preset.key or "").strip())
        if not key:
            raise ValueError("clip preset keys cannot be empty")
        if preset.duration < CLIP_DURATION_MIN or preset.duration > CLIP_DURATION_MAX:
            raise ValueError(
                f"clip preset duration for {key} must be between "
                f"{CLIP_DURATION_MIN} and {CLIP_DURATION_MAX} seconds"
            )
        if key in seen:
            raise ValueError(f"duplicate clip hotkey: {key}")
        seen.add(key)

    # The screenshot key shares the dispatcher with the clip keys, so a
    # collision would silently give one of them to the other.
    for extra in (hotkeys.screenshot, hotkeys.key_overlay, hotkeys.mic_mute, hotkeys.bookmark):
        key = normalize_combo((extra or "").strip())
        if key:
            if key in seen:
                raise ValueError(f"duplicate hotkey: {key}")
            seen.add(key)


def effective_clip_bindings(cfg: Config) -> list[tuple[str, int]]:
    bindings: list[tuple[str, int]] = []
    seen: set[str] = set()

    primary = normalize_combo((cfg.hotkeys.clip or "").strip())
    if primary:
        bindings.append((primary, int(cfg.recording.clip_duration)))
        seen.add(primary)

    for preset in cfg.hotkeys.clip_presets:
        key = normalize_combo((preset.key or "").strip())
        if not key or key in seen:
            continue
        bindings.append((key, int(preset.duration)))
        seen.add(key)
    return bindings


def ensure_buffer_covers_clip_presets(cfg: Config) -> None:
    durations = [int(cfg.recording.clip_duration)]
    durations.extend(int(p.duration) for p in cfg.hotkeys.clip_presets)
    cfg.recording.buffer_duration = max(int(cfg.recording.buffer_duration), max(durations))


KEY_OVERLAY_POSITIONS = ("bottom-left", "bottom-right", "top-left", "top-right",
                         "bottom-center", "custom")


def normalize_overlay(cfg: "Config") -> None:
    ov = cfg.overlay
    if ov.keys_position not in KEY_OVERLAY_POSITIONS:
        log.warning("overlay.keys_position=%r is unknown, using bottom-left", ov.keys_position)
        ov.keys_position = "bottom-left"
    for name in ("keys_x", "keys_y"):
        try:
            setattr(ov, name, max(0, int(getattr(ov, name))))
        except (TypeError, ValueError):
            setattr(ov, name, 32)
    try:
        ov.keys_scale = max(0.5, min(float(ov.keys_scale), 3.0))
    except (TypeError, ValueError):
        ov.keys_scale = 1.0
    ov.keys = bool(ov.keys)
    ov.keys_in_clips = bool(ov.keys_in_clips)
    raw = ov.keys_hidden if isinstance(ov.keys_hidden, (list, tuple)) else []
    hidden = sorted({k for k in raw if k in LAYOUT_KEYS})
    # A panel with nothing on it is never what was meant.
    ov.keys_hidden = [] if len(hidden) == len(LAYOUT_KEYS) else hidden
    layout = str(ov.keys_layout or "").strip().lower()
    if layout not in KEY_LAYOUTS:
        log.warning("overlay.keys_layout=%r is unknown, using %s", ov.keys_layout, DEFAULT_KEY_LAYOUT)
        layout = DEFAULT_KEY_LAYOUT
    ov.keys_layout = layout


DISCORD_SIZE_CHOICES = (20, 50, 500)


def normalize_sharing(cfg: "Config") -> None:
    try:
        size = int(cfg.sharing.discord_max_mb)
    except (TypeError, ValueError):
        size = 20
    cfg.sharing.discord_max_mb = size if size in DISCORD_SIZE_CHOICES else 20


def normalize_notifications(cfg: "Config") -> None:
    from .audio import normalize_pack  # audio imports nothing from config
    cfg.notifications.sound_pack = normalize_pack(cfg.notifications.sound_pack)


def normalize_voice(cfg: Config) -> None:
    vc = getattr(cfg, "voice", None)
    if not isinstance(vc, VoiceConfig):
        return
    vc.custom_phrase = str(getattr(vc, "custom_phrase", "") or "").strip()
    try:
        vc.cooldown = max(1.0, min(float(getattr(vc, "cooldown", 4.0)), 60.0))
    except (TypeError, ValueError):
        vc.cooldown = 4.0
    try:
        vc.min_confidence = max(0.20, min(float(getattr(vc, "min_confidence", 0.50)), 0.90))
    except (TypeError, ValueError):
        vc.min_confidence = 0.50
    vc.model_path = str(getattr(vc, "model_path", "") or "").strip()
    vc.enabled = bool(vc.enabled)


def normalize_audio_layers(raw) -> list[dict]:
    """Validate and sanitize audio_layers entries."""
    if not isinstance(raw, list):
        return []
    out: list[dict] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        lid = str(item.get("id") or "").strip().lower()
        if not lid or lid in seen:
            continue
        seen.add(lid)
        try:
            vol = max(0.0, min(2.0, float(item.get("volume", 1.0))))
        except (TypeError, ValueError):
            vol = 1.0
        apps_raw = item.get("apps") or []
        apps = [str(a).strip() for a in apps_raw if str(a or "").strip()] if isinstance(apps_raw, list) else []
        out.append({
            "id": lid,
            "name": str(item.get("name") or lid)[:32],
            "enabled": bool(item.get("enabled", True)),
            "volume": round(vol, 3),
            "muted": bool(item.get("muted", False)),
            "include_in_mix": bool(item.get("include_in_mix", True)),
            "source": str(item.get("source") or "").strip(),
            "apps": apps,
            "color": str(item.get("color") or "#3b82f6")[:16],
        })
    return out


def normalize_extended(cfg: Config) -> None:
    """Normalize audio layering, auto-clip, storage, HUD and webcam configs."""
    rc = cfg.recording
    rc.audio_layering_enabled = bool(getattr(rc, "audio_layering_enabled", False))
    mode = str(getattr(rc, "audio_layering_mode", "auto") or "auto").strip().lower()
    rc.audio_layering_mode = mode if mode in {"auto", "pipewire", "gsr_native"} else "auto"
    rc.exclude_clip_sounds = bool(getattr(rc, "exclude_clip_sounds", True))
    rc.audio_layers = normalize_audio_layers(getattr(rc, "audio_layers", []))
    rc.mic_noise_gate = bool(getattr(rc, "mic_noise_gate", False))
    try:
        rc.mic_noise_gate_threshold_db = max(
            -80.0, min(-5.0, float(getattr(rc, "mic_noise_gate_threshold_db", -40.0)))
        )
    except (TypeError, ValueError):
        rc.mic_noise_gate_threshold_db = -40.0
    rc.mic_highpass = bool(getattr(rc, "mic_highpass", False))
    rc.mic_normalize = bool(getattr(rc, "mic_normalize", False))
    rc.mic_push_to_talk = bool(getattr(rc, "mic_push_to_talk", False))
    rc.mic_muted = bool(getattr(rc, "mic_muted", False))
    wgc = str(getattr(rc, "wayland_game_capture_mode", "portal") or "portal").strip().lower()
    rc.wayland_game_capture_mode = wgc if wgc in {"region", "portal"} else "portal"
    rc.game_only_pause = bool(getattr(rc, "game_only_pause", False))

    ac = getattr(cfg, "autoclip", None)
    if isinstance(ac, AutoClipConfig):
        ac.enabled = bool(ac.enabled)
        ac.audio_spike_enabled = bool(ac.audio_spike_enabled)
        try:
            ac.audio_spike_threshold_db = max(-45.0, min(-1.0, float(ac.audio_spike_threshold_db)))
        except (TypeError, ValueError):
            ac.audio_spike_threshold_db = -12.0
        ac.audio_spike_source = ac.audio_spike_source if ac.audio_spike_source in {"mic", "desktop"} else "mic"
        ac.gsi_enabled = bool(ac.gsi_enabled)
        ac.gsi_token = str(ac.gsi_token or "vice-gsi-token").strip()[:80]
        try:
            ac.gsi_min_multikill = max(2, min(5, int(ac.gsi_min_multikill)))
        except (TypeError, ValueError):
            ac.gsi_min_multikill = 3
        try:
            ac.cooldown = max(3.0, min(300.0, float(ac.cooldown)))
        except (TypeError, ValueError):
            ac.cooldown = 15.0
        try:
            ac.clip_duration = max(CLIP_DURATION_MIN, min(CLIP_DURATION_MAX, int(ac.clip_duration)))
        except (TypeError, ValueError):
            ac.clip_duration = 25
        ac.log_watch_paths = normalize_focus_blocklist(ac.log_watch_paths)
        ac.log_patterns = normalize_focus_blocklist(ac.log_patterns)

    st = getattr(cfg, "storage", None)
    if isinstance(st, StorageConfig):
        st.auto_cleanup_enabled = bool(st.auto_cleanup_enabled)
        try:
            st.max_storage_gb = max(0.0, min(10000.0, float(st.max_storage_gb)))
        except (TypeError, ValueError):
            st.max_storage_gb = 50.0
        try:
            st.max_clip_age_days = max(0, min(3650, int(st.max_clip_age_days)))
        except (TypeError, ValueError):
            st.max_clip_age_days = 0
        st.protect_favorites = bool(st.protect_favorites)

    hud = getattr(cfg, "hud", None)
    if isinstance(hud, HudConfig):
        hud.enabled = bool(hud.enabled)
        if hud.position not in {"top-left", "top-right", "bottom-left", "bottom-right"}:
            hud.position = "top-right"
        try:
            hud.scale = max(0.6, min(2.0, float(hud.scale)))
        except (TypeError, ValueError):
            hud.scale = 1.0
        try:
            hud.opacity = max(0.3, min(1.0, float(hud.opacity)))
        except (TypeError, ValueError):
            hud.opacity = 0.88

    wc = getattr(cfg, "webcam", None)
    if isinstance(wc, WebcamConfig):
        wc.enabled = bool(wc.enabled)
        wc.device = str(wc.device or "").strip()
        if wc.position not in {"top-left", "top-right", "bottom-left", "bottom-right"}:
            wc.position = "bottom-right"
        try:
            wc.size_pct = max(10, min(40, int(wc.size_pct)))
        except (TypeError, ValueError):
            wc.size_pct = 20
        if wc.shape not in {"rect", "rounded", "circle"}:
            wc.shape = "rounded"
        wc.mirror = bool(wc.mirror)

    out = getattr(cfg, "output", None)
    if isinstance(out, OutputConfig):
        out.organize_by_game_folders = bool(getattr(out, "organize_by_game_folders", False))
        out.auto_detect_unknown_games = bool(getattr(out, "auto_detect_unknown_games", True))

    sh = getattr(cfg, "sharing", None)
    if isinstance(sh, SharingConfig):
        prov = str(getattr(sh, "share_provider", "catbox") or "catbox").strip().lower()
        sh.share_provider = prov if prov in {"catbox", "pomf", "cloudflare", "local"} else "catbox"
        sh.catbox_userhash = str(getattr(sh, "catbox_userhash", "") or "").strip()[:64]
        sh.catbox_auto_upload = bool(getattr(sh, "catbox_auto_upload", False))


def clamp_recording_limits(cfg: Config) -> None:
    """Keep durations inside supported bounds regardless of where the config
    came from (hand-edited TOML, old versions, the settings API)."""
    rc = cfg.recording

    def _clamped(value, fallback: int, low: int, high: int, name: str) -> int:
        try:
            number = int(value)
        except (TypeError, ValueError):
            log.warning("recording.%s=%r is not a number, using %d", name, value, fallback)
            return fallback
        bounded = max(low, min(number, high))
        if bounded != number:
            log.warning("recording.%s=%d is out of range, clamped to %d", name, number, bounded)
        return bounded

    rc.clip_duration = _clamped(
        rc.clip_duration, 20, CLIP_DURATION_MIN, CLIP_DURATION_MAX, "clip_duration"
    )
    rc.buffer_duration = _clamped(
        rc.buffer_duration, 120, rc.clip_duration, BUFFER_DURATION_MAX, "buffer_duration"
    )

    storage = (getattr(rc, "gsr_replay_storage", "") or "auto").strip().lower()
    if storage not in {"auto", "ram", "disk"}:
        log.warning("recording.gsr_replay_storage=%r is unknown, using auto", storage)
        storage = "auto"
    rc.gsr_replay_storage = storage

    source = str(getattr(rc, "gsr_source", "") or "auto").strip().lower()
    if source not in {"auto", "native", "flatpak"}:
        log.warning("recording.gsr_source=%r is unknown, using auto", source)
        source = "auto"
    rc.gsr_source = source

    depth = str(getattr(rc, "color_depth", "") or "8").strip()
    if depth not in {"8", "10"}:
        log.warning("recording.color_depth=%r is unknown, using 8", depth)
        depth = "8"
    rc.color_depth = depth

    volumes = getattr(rc, "audio_track_volumes", None)
    if not isinstance(volumes, dict):
        log.warning("recording.audio_track_volumes=%r is not a table, ignoring it", volumes)
        volumes = {}
    clean: dict[str, float] = {}
    for source, volume in volumes.items():
        try:
            clean[str(source)] = max(0.0, min(float(volume), 2.0))
        except (TypeError, ValueError):
            log.warning("recording.audio_track_volumes[%r]=%r is not a number, ignoring it",
                        source, volume)
    rc.audio_track_volumes = clean

    for name in ("desktop_volume", "microphone_volume"):
        try:
            volume = float(getattr(rc, name, 1.0))
        except (TypeError, ValueError):
            log.warning("recording.%s=%r is not a number, using 1.0", name, getattr(rc, name))
            volume = 1.0
        setattr(rc, name, max(0.0, min(volume, 2.0)))


def _known_keys(cls, data: dict) -> dict:
    """Drop keys the dataclass does not define, with a warning.

    A config written by a newer Vice (or a typo) must degrade to defaults,
    not crash the daemon at startup: 1.2.x died on sight of the recording
    keys 1.3.0 added.
    """
    known = {f.name for f in fields(cls)}
    unknown = sorted(set(data) - known)
    if unknown:
        log.warning(
            "Ignoring unknown config keys in [%s]: %s",
            cls.__name__, ", ".join(unknown),
        )
    return {k: v for k, v in data.items() if k in known}


def load() -> Config:
    """Load config from disk, filling in defaults for any missing keys."""
    if not CONFIG_PATH.exists():
        cfg = Config()
        save(cfg)
        return cfg

    with CONFIG_PATH.open("rb") as fh:
        if tomllib is None:
            raise RuntimeError(
                "tomllib/tomli is required for Python < 3.11. Install tomli: pip install tomli"
            )
        raw = tomllib.load(fh)

    def _nested_asdict(obj) -> dict:
        if hasattr(obj, "__dataclass_fields__"):
            return {k: _nested_asdict(v) for k, v in asdict(obj).items()}
        return obj

    defaults = _nested_asdict(Config())
    merged = _merge(defaults, raw)
    output = dict(merged.get("output", {}))
    output["directory"] = str(resolve_path(output.get("directory", OutputConfig().directory)))

    discord_raw = dict(merged.get("discord", {}))
    custom_games_raw = discord_raw.pop("custom_games", []) or []
    custom_games = [
        DiscordCustomGame(
            name=str(g.get("name", "")),
            matches=[str(m) for m in (g.get("matches") or [])],
        )
        for g in custom_games_raw
        if isinstance(g, dict)
    ]
    hotkeys_raw = dict(merged.get("hotkeys", {}))
    hotkeys_raw["clip_presets"] = normalize_clip_presets(
        hotkeys_raw.get("clip_presets", []),
        strict=False,
    )
    hotkeys_raw["disable_while_focused"] = normalize_focus_blocklist(
        hotkeys_raw.get("disable_while_focused")
    )

    cfg = Config(
        recording=RecordingConfig(**_known_keys(RecordingConfig, merged.get("recording", {}))),
        hotkeys=HotkeyConfig(**_known_keys(HotkeyConfig, hotkeys_raw)),
        output=OutputConfig(**_known_keys(OutputConfig, output)),
        sharing=SharingConfig(**_known_keys(SharingConfig, merged.get("sharing", {}))),
        discord=DiscordConfig(**_known_keys(DiscordConfig, discord_raw), custom_games=custom_games),
        updates=UpdatesConfig(**_known_keys(UpdatesConfig, merged.get("updates", {}))),
        notifications=NotificationsConfig(
            **_known_keys(NotificationsConfig, merged.get("notifications", {}))
        ),
        ui=UIConfig(**_known_keys(UIConfig, merged.get("ui", {}))),
        overlay=OverlayConfig(**_known_keys(OverlayConfig, merged.get("overlay", {}))),
        voice=VoiceConfig(**_known_keys(VoiceConfig, merged.get("voice", {}))),
        autoclip=AutoClipConfig(**_known_keys(AutoClipConfig, merged.get("autoclip", {}))),
        storage=StorageConfig(**_known_keys(StorageConfig, merged.get("storage", {}))),
        hud=HudConfig(**_known_keys(HudConfig, merged.get("hud", {}))),
        webcam=WebcamConfig(**_known_keys(WebcamConfig, merged.get("webcam", {}))),
    )
    ensure_buffer_covers_clip_presets(cfg)
    clamp_recording_limits(cfg)
    normalize_overlay(cfg)
    normalize_notifications(cfg)
    normalize_sharing(cfg)
    normalize_voice(cfg)
    normalize_extended(cfg)
    return cfg


def save(cfg: Config) -> None:
    """Persist config to disk."""
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    from dataclasses import asdict as _asdict

    def _clean(d):
        """Convert None to sentinel string so tomli_w can handle it."""
        if isinstance(d, dict):
            return {k: _clean(v) for k, v in d.items()}
        return d

    data = _clean(_asdict(cfg))
    # Remove None values, TOML doesn't have null; omitting is cleaner.
    def _drop_none(d):
        if isinstance(d, dict):
            return {k: _drop_none(v) for k, v in d.items() if v is not None}
        return d

    with CONFIG_PATH.open("wb") as fh:
        tomli_w.dump(_drop_none(data), fh)
