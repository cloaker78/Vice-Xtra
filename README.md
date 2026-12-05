<p align="center">
  <img src="assets/vice-wordmark.png" width="420" alt="Vice-Xtra"/>
</p>

<p align="center">
  <b>Vice-Xtra — Multi-Track Audio, Medal.tv Features &amp; CachyOS / KDE Plasma 6 Wayland Game Clipper</b><br/>
  Built on <a href="https://github.com/splitshotz/Vice">splitshotz/Vice</a> with isolated PipeWire audio layering, Wayland Portal window capture, Catbox.moe Discord-embed sharing, smart game auto-categorization, and a built-in GitHub auto-updater.
</p>

<p align="center">
  <a href="#install-cachyos--arch">Install</a> ·
  <a href="#whats-new-in-vice-xtra">What's New</a> ·
  <a href="#what-does-what">What Does What</a> ·
  <a href="#sharing--catboxmoe">Sharing</a> ·
  <a href="#auto-updater">Auto-Updater</a> ·
  <a href="#cli">CLI</a>
</p>

---

## What's New in Vice-Xtra

Vice-Xtra extends upstream Vice into a full Medal.tv-class Linux game clipper tuned specifically for **CachyOS**, **Arch Linux**, **PipeWire**, **NVIDIA NVENC / VAAPI**, and **KDE Plasma 6 Wayland**:

- **True Multi-Track Audio Layering (Zero Virtual Sink Clutter):** Instead of dumping your game, Discord, microphone, music, and Vice's own clipping sounds into one flat track, Vice-Xtra isolates them into cleanly titled tracks (`Combined Mix`, `Game Audio`, `Discord / Voice`, `Microphone`, optional `Music / Media`) using `gpu-screen-recorder`'s native PipeWire app isolation — with **zero** extra virtual output devices cluttering KDE's Audio Volume tray. Vice's own notification SFX (`Vice-SFX`) are automatically excluded from recordings.
- **Wayland Isolated Window Capture (KDE Plasma 6 Portal):** Lock capture to a single window via `xdg-desktop-portal` (`-w portal`, zero-copy PipeWire DMABUF → NVENC) so Discord, Vice, overlays, and KDE panels never appear in your clips even when they sit on top of your game. Restore tokens let Vice reconnect without re-prompting.
- **Direct Discord-Embed Sharing (Catbox.moe + Mullvad Split-Tunnel & Fallback):** Replaces Cloudflare Tunnel as the default share provider. One click uploads your clip (auto-remuxing `.mkv` → `.mp4` and sanitizing filenames) to `catbox.moe` (automatically bypassing Mullvad VPN via `mullvad-exclude` when installed, or falling back to `pomf.lain.la` if a VPN IP is blocked) and copies a permanent direct URL that embeds inline in Discord even when your PC is off.
- **Smart Game Auto-Detection & Organization:** Detects Steam games (walking Proton/Wine ancestor PIDs and `STEAM_COMPAT_DATA_PATH`), Windows `.exe` / Unreal Engine paths, and fullscreen/Proton game window titles (e.g. `GameThread` / `steam_proton`), then automatically tags clips, files them into per-game playlists, and optionally sorts them into per-game disk folders (`~/Videos/Vice/<Game>/`) with a one-click **Organize now** tool and a **Group by game** gallery toggle.
- **Medal.tv Feature Suite:** Auto-Clipping (CS2/Dota 2 Game State Integration, Audio Hype Spike detector, Game Log Watcher), Push-to-Talk / Mic Mute / Bookmark hotkeys, GTK Layer Shell corner HUD overlay, V4L2 Webcam PiP, Favorites / Tags / Notes / Auto Storage Quota cleanup (protecting favorites), and an upgraded Clip Editor (speed `0.25x–4x`, audio fades, visual filters, vertical `9:16` / `1:1` / `4:5`, palette GIF export, external Audio Library, Discord Webhooks).
- **Built-in GitHub Auto-Updater:** Automatically checks `cloaker78/Vice-Xtra` for new releases and `main` commits, and lets you install updates and restart `vice.service` with one click from the UI.
- **Turkish (`tr`) & English (`en`) Localization.**

---

## Install (CachyOS / Arch)

### One-Command CachyOS Setup (Recommended)

Uses native CachyOS repositories (`cachyos-extra-v3` / `extra`) with zero unnecessary AUR builds:

```bash
git clone https://github.com/cloaker78/Vice-Xtra.git
cd Vice-Xtra
./cachyos-setup.sh
```

What `./cachyos-setup.sh` sets up automatically:
1. Installs native packages (`gpu-screen-recorder`, `ffmpeg`, `pipewire-pulse`, `wireplumber`, `kdotool`, `gtk-layer-shell`, `v4l-utils`, `python-pyqt6-webengine`, `python-evdev`, etc.).
2. Installs Vice-Xtra into `~/.local/share/vice/venv` and links `vice` & `vice-app` into `~/.local/bin`.
3. Installs the udev input rule and adds your user to the `input` group for global Wayland hotkeys & Push-to-Talk.
4. Enables and starts `vice.service` with Medal Standard PipeWire Audio Layering, Catbox.moe sharing, and smart game organization preconfigured.

### Other Distros

```bash
git clone https://github.com/cloaker78/Vice-Xtra.git
cd Vice-Xtra
./install.sh
```

---

## What Does What

### 1. Home & Capture Source Picker
| Control | What it does |
|---|---|
| **Microphone / Desktop audio** | Live toggles for mic and desktop capture. |
| **Catbox.moe sharing** | Toggle between **On click** (uploads the first time you share a clip) and **Auto-upload** (uploads every new clip in the background). |
| **Game Capture** | Automatically tracks games using Wayland Portal (default) or KMS monitor/region pinning. |
| **Capture source → Pick Window…** | Opens KDE's native Screen Sharing dialog (**Windows** tab) to lock onto one isolated window (hides Vice, Discord, and panels). Also lets you pin a specific monitor (`DP-3`, etc.) or use an advanced KMS region crop. |

### 2. Audio Tray & Multi-Track Layering
Open **Audio Tray** in the sidebar to configure separate tracks recorded into every `.mp4` / `.mkv` clip:
- **Presets:**
  - **Medal Standard:** `Combined Mix` (Track 0) + `Game Audio` + `Discord / Voice` + `Microphone` (excludes `Vice-SFX`).
  - **Stream Safe (DMCA):** Excludes Music apps (Spotify, YouTube Music, Cider) from `Combined Mix` while optionally keeping them on a separate track.
  - **Full Layered:** Separates Game, Voice, Microphone, and Music into individual tracks.
  - **Game Only:** Records isolated game audio without voice chat or mic.
- **Zero Virtual Devices (`auto` / `gsr_native` mode):** Uses `gpu-screen-recorder`'s native PipeWire `app:` / `app-inverse:` routing so KDE Plasma's Audio Volume list stays completely clean. An opt-in `pipewire` virtual-sink routing mode is also available if you need custom PipeWire sink routing.
- **Mic DSP:** Built-in High-Pass Filter (`80 Hz`), Noise Gate (adjustable dB threshold), Dynamic Normalization, Mono downmix, Global Mic Mute hotkey, and Push-to-Talk (`mic_ptt`).
- **Viewer Audio Mixer:** Play back any clip with live per-track Mute / Solo / Volume sliders, real FFmpeg waveforms, and one-click **Remix** to bake a new mix directly into the clip.

### 3. Smart Game Auto-Detection & Organization
Located under **Settings → Output**:
- **Tag clip filenames with game (`tag_clips_with_game`):** Names clips like `Vice_Clip_16_Fortnite.mp4`.
- **Auto-playlist by game (`auto_playlist_by_game`):** Automatically creates and maintains per-game playlists in the sidebar.
- **Auto-detect any running game (`auto_detect_unknown_games`):** Identifies Steam, Proton/Wine `.exe`, Unreal Engine, and fullscreen games even when they aren't in `games.json` or when you alt-tabbed to Vice/Discord before pressing your clip key.
- **Organize clips into game folders (`organize_by_game_folders`):** Saves clips into `~/Videos/Vice/<Game Name>/` subfolders on disk.
- **Organize now:** Sorts all existing clips into their game folders and playlists in one click.
- **Group by game (All Clips view):** Toggle pill in the Clips toolbar to group your library visually under game headers.

### 4. Sharing & Catbox.moe
Located under **Settings → Sharing**:
- **Catbox.moe (Default):** Uploads clips (up to 200 MB) to permanent direct URLs (`https://files.catbox.moe/...`) that embed inline in Discord.
  - Automatically sanitizes non-ASCII filenames and fast-remuxes `.mkv` → `.mp4` (`-c copy`) before upload so Discord plays them inline.
  - **Mullvad VPN Split-Tunnel:** When `mullvad-exclude` is present, Vice automatically routes Catbox uploads through your real network interface so Catbox doesn't reject VPN exit IPs (`HTTP 412`). If another VPN blocks Catbox, it automatically falls back to `pomf.lain.la` (up to 1 GB, direct Discord embed).
  - Caches uploaded URLs per clip (invalidating automatically if you trim/remix the clip) so re-copying is instant.
- **pomf.lain.la:** Direct embed host up to 1 GB (works over VPNs with zero configuration).
- **Cloudflare Tunnel:** Legacy self-hosted quick tunnel (`cloudflared`) still available as an option.
- **Discord File Copy & Webhooks:** Right-click Share to copy a Discord-sized file (`20 / 50 / 500 MB`) or send directly to a Discord Webhook URL.

### 5. Medal.tv Extras (Editor, Auto-Clip, HUD, Storage)
- **Clip Editor:** Multi-track timeline with M/S/volume/color per track, speed ramps (`0.25x–4x`), fade in/out, visual filters (brightness/contrast/saturation/grayscale/vignette), vertical aspect presets (`9:16` with blurred background, `1:1`, `4:5`), external Audio Library (`MP3/WAV/OGG/FLAC/M4A/Opus/AAC`), and palette GIF export.
- **Auto-Clip (`Settings → Auto-Clip`):** CS2 & Dota 2 Game State Integration (`POST /api/gsi` with one-click `.cfg` export), Audio Hype Spike detector, and Game Log Watcher.
- **In-Game HUD Overlay (`Settings → HUD`):** Lightweight GTK3 + `gtk-layer-shell` Wayland corner overlay showing mic mute state, active audio layers, and clip-saved toasts.
- **Webcam PiP (`Settings → Webcam`):** V4L2 camera discovery + configurable corner, size, mirror, and shape (`rect` / `rounded` / `circle`).
- **Storage Quota (`Settings → Output`):** Auto-delete oldest clips above a GB or age limit while protecting ★ Favorited clips.

---

## Auto-Updater

Vice-Xtra checks `https://github.com/cloaker78/Vice-Xtra` automatically after startup and every 6 hours (for both GitHub Releases and new commits on `main`):
- **From the UI:** Click **Install update now** in the update notification modal or under **Settings → Advanced → Check now / Install update now**. Vice pulls the latest code from GitHub, updates its Python venv, and restarts `vice.service` automatically.
- **Manual update:**
  ```bash
  cd Vice-Xtra && git pull && ./cachyos-setup.sh
  ```

---

## CLI

```bash
vice start                # Start the recording daemon
vice start --no-open-ui   # Start headless (used by systemd vice.service)
vice stop                 # Stop the daemon
vice clip [SECONDS]       # Save a replay clip immediately
vice status               # Show daemon status, backend, and capture target
vice ui                   # Open the web/native UI
vice audio-status         # Inspect PipeWire audio layers and live app routing
vice pipewire-reset       # Restore apps and clean up any virtual PipeWire sinks
vice doctor               # Run CachyOS / Wayland / GPU / PipeWire diagnostics
vice config               # Print current config (~/.config/vice/config.toml)
vice list-keys            # List evdev hotkey names (KEY_F8, KEY_F9, …)
vice uninstall            # Remove Vice cleanly
```

---

## Credits

Vice-Xtra is a fork of [splitshotz/Vice](https://github.com/splitshotz/Vice) powered by [gpu-screen-recorder](https://git.dec05eba.com/gpu-screen-recorder), PipeWire, and FFmpeg.
