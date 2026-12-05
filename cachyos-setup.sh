#!/usr/bin/env bash
# Vice-Xtra — CachyOS One-Command Setup Script
# Installs official CachyOS/Arch repo dependencies (gpu-screen-recorder,
# cloudflared, PipeWire/WirePlumber, PyQt6-WebEngine, GTK layer-shell),
# builds the web UI if needed, installs Vice-Xtra into ~/.local/share/vice/venv,
# installs udev/systemd/desktop integration, and optionally enables Medal
# Standard multi-track PipeWire audio layering.

set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_DIR="$HOME/.local/share/vice/venv"
BIN_DIR="$HOME/.local/bin"
CONFIG_FILE="$HOME/.config/vice/config.toml"

info()  { printf '\033[1;34m::\033[0m %s\n' "$*"; }
ok()    { printf '\033[1;32m[ok]\033[0m %s\n' "$*"; }
warn()  { printf '\033[1;33m[!]\033[0m %s\n' "$*"; }
error() { printf '\033[1;31m[err]\033[0m %s\n' "$*" >&2; }

if [[ $EUID -eq 0 ]]; then
    error "Run ./cachyos-setup.sh as your normal user (not root). sudo will be used only when needed."
    exit 1
fi

if ! command -v pacman &>/dev/null; then
    error "pacman not found. This setup script is tailored for CachyOS / Arch Linux."
    exit 1
fi

OS_ID=""
if [[ -f /etc/os-release ]]; then
    # shellcheck disable=SC1091
    source /etc/os-release
    OS_ID="${ID:-}"
fi

info "Detected distro: ${PRETTY_NAME:-Arch-based} (session=${XDG_SESSION_TYPE:-unknown}, desktop=${XDG_CURRENT_DESKTOP:-unknown})"
if [[ "$OS_ID" == "cachyos" ]]; then
    ok "CachyOS detected — using native CachyOS repositories (zero unnecessary AUR builds!)"
fi

# 1. Official CachyOS / Arch packages
CORE_PKGS=(
    python
    python-pip
    python-setuptools
    python-wheel
    ffmpeg
    gpu-screen-recorder
    cloudflared
    pipewire-pulse
    wireplumber
    python-aiohttp
    python-click
    python-evdev
    python-psutil
    python-pywebview
    python-tomli-w
    python-pyqt6
    python-pyqt6-webengine
    python-qtpy
    webkit2gtk-4.1
    gstreamer
    gst-plugins-base
    gst-plugins-good
    wl-clipboard
    xclip
    xdotool
    xorg-xprop
    wmctrl
    python-gobject
    python-cairo
    gtk-layer-shell
    v4l-utils
)

INSTALL_PKGS=()
for p in "${CORE_PKGS[@]}"; do
    if pacman -Si "$p" >/dev/null 2>&1; then
        INSTALL_PKGS+=("$p")
    else
        warn "Package $p not found in enabled pacman repos; skipping."
    fi
done

if command -v nvidia-smi &>/dev/null; then
    ok "NVIDIA GPU detected ($(nvidia-smi --query-gpu=name --format=csv,noheader 2>/dev/null | head -n1 || echo NVIDIA))"
fi

info "Installing CachyOS / Arch system packages..."
sudo pacman -S --needed --noconfirm "${INSTALL_PKGS[@]}"

# Optional kdotool on KDE Plasma Wayland for native Wayland window detection
if [[ "${XDG_SESSION_TYPE:-}" == "wayland" && "${XDG_CURRENT_DESKTOP,,}" == *kde* ]]; then
    if ! command -v kdotool &>/dev/null; then
        if command -v yay &>/dev/null; then
            info "Installing optional kdotool for native KDE Plasma Wayland game detection..."
            yay -S --needed --noconfirm --answerdiff None --answerclean None kdotool || warn "kdotool install skipped; XWayland/kscreen-doctor fallback will still work."
        elif command -v paru &>/dev/null; then
            info "Installing optional kdotool for native KDE Plasma Wayland game detection..."
            paru -S --needed --noconfirm --skipreview kdotool || warn "kdotool install skipped; XWayland/kscreen-doctor fallback will still work."
        else
            warn "Tip: install kdotool from AUR for native Wayland window titles on KDE Plasma."
        fi
    else
        ok "kdotool already installed"
    fi
fi

# 2. Rebuild UI bundle if npm is available and bundle is missing
if [[ ! -f "$REPO_DIR/vice/ui/scripts/app.js" ]] && command -v npm &>/dev/null; then
    info "Building Vice-Xtra web UI bundle..."
    (cd "$REPO_DIR" && npm install --no-audit --no-fund && npm run build)
fi

# 3. Install Vice-Xtra into user venv sharing CachyOS system site-packages (QtWebEngine + GTK)
info "Installing Vice-Xtra into $VENV_DIR..."
mkdir -p "$(dirname "$VENV_DIR")" "$BIN_DIR"
rm -rf "$VENV_DIR"
python -m venv --system-site-packages "$VENV_DIR"
if "$VENV_DIR/bin/python" -c "import setuptools.build_meta" 2>/dev/null; then
    "$VENV_DIR/bin/pip" install --no-build-isolation --no-deps "$REPO_DIR"
else
    "$VENV_DIR/bin/pip" install --no-deps "$REPO_DIR"
fi

for mod in vice aiohttp click evdev psutil tomli_w webview; do
    if ! "$VENV_DIR/bin/python" -c "import $mod" 2>/dev/null; then
        error "Missing Python module in venv after install: $mod"
        exit 1
    fi
done

ln -sf "$VENV_DIR/bin/vice" "$BIN_DIR/vice"
ln -sf "$VENV_DIR/bin/vice-app" "$BIN_DIR/vice-app"
ok "Linked $BIN_DIR/vice and $BIN_DIR/vice-app"

# Record installed git commit & repo directory so the built-in GitHub auto-updater
# tracks updates on cloaker78/Vice-Xtra accurately.
mkdir -p "$HOME/.local/share/vice"
printf '%s\n' "$REPO_DIR" > "$HOME/.local/share/vice/repo_dir.txt"
if command -v git &>/dev/null && [[ -d "$REPO_DIR/.git" ]]; then
    git -C "$REPO_DIR" rev-parse HEAD > "$HOME/.local/share/vice/installed_commit.txt" 2>/dev/null || true
fi

# 4. Input permissions (udev rule + input group) for global Wayland hotkeys & PTT
if [[ -f "$REPO_DIR/packaging/vice.rules" ]]; then
    info "Installing udev input rule for global hotkeys..."
    sudo install -Dm644 "$REPO_DIR/packaging/vice.rules" /etc/udev/rules.d/70-vice-input.rules
    sudo udevadm control --reload-rules && sudo udevadm trigger || true
fi
if ! id -nG "$USER" | grep -qw input; then
    info "Adding $USER to 'input' group for global hotkeys..."
    sudo usermod -aG input "$USER"
    warn "Log out and back in once for the 'input' group membership to activate."
fi

# 5. Desktop entry, icon & systemd user service
install -Dm644 "$REPO_DIR/vice.desktop" "$HOME/.local/share/applications/vice.desktop"
install -Dm644 "$REPO_DIR/assets/vice.svg" "$HOME/.local/share/icons/hicolor/scalable/apps/vice.svg"
sed -i "s|^Exec=.*|Exec=$BIN_DIR/vice-app %u|" "$HOME/.local/share/applications/vice.desktop"

SERVICE_DIR="$HOME/.config/systemd/user"
mkdir -p "$SERVICE_DIR"
cat > "$SERVICE_DIR/vice.service" <<EOF
[Unit]
Description=Vice-Xtra Game Clip Recorder (CachyOS / PipeWire Multi-Track)
After=graphical-session.target pipewire.service pipewire-pulse.service wireplumber.service
StartLimitIntervalSec=60
StartLimitBurst=3

[Service]
Type=simple
ExecStart=$BIN_DIR/vice start --no-open-ui
Restart=on-failure
RestartSec=3
PassEnvironment=WAYLAND_DISPLAY DISPLAY XAUTHORITY XDG_RUNTIME_DIR DBUS_SESSION_BUS_ADDRESS XDG_SESSION_TYPE XDG_CURRENT_DESKTOP KDE_SESSION_VERSION

[Install]
WantedBy=graphical-session.target default.target
EOF

# 6. Enable Medal Standard Multi-Track Audio Layering on fresh config
if [[ ! -f "$CONFIG_FILE" ]]; then
    info "Creating initial CachyOS config with Medal Standard PipeWire Audio Layering..."
    "$VENV_DIR/bin/python" - <<'PY'
from vice.config import Config, save
from vice import pipewire

cfg = Config()
patch = pipewire.build_preset_layers("medal_standard")
cfg.recording.audio_layering_enabled = True
cfg.recording.audio_layering_mode = "auto"
cfg.recording.audio_tracks_mix_first = True
cfg.recording.exclude_clip_sounds = True
cfg.recording.capture_audio = True
cfg.recording.capture_microphone = True
cfg.recording.audio_layers = patch["audio_layers"]
cfg.sharing.share_provider = "catbox"
cfg.sharing.cloudflare_tunnel = False
cfg.output.tag_clips_with_game = True
cfg.output.auto_playlist_by_game = True
cfg.output.organize_by_game_folders = True
cfg.output.auto_detect_unknown_games = True
cfg.notifications.sound_pack = "xtra"
save(cfg)
PY
    ok "Created $CONFIG_FILE (Game Audio + Discord/Voice + Microphone isolated; Vice clip SFX excluded)"
else
    info "Keeping existing $CONFIG_FILE (enable Audio Layering anytime in Settings -> Audio Tray)"
fi

systemctl --user daemon-reload || true
systemctl --user enable vice.service >/dev/null 2>&1 || true
systemctl --user restart vice.service || warn "Start the service manually with: systemctl --user enable --now vice.service"

if command -v update-desktop-database &>/dev/null; then
    update-desktop-database "$HOME/.local/share/applications" 2>/dev/null || true
fi

echo ""
ok "Vice-Xtra is installed and ready on CachyOS!"
echo "  • Open app     : vice-app  (or launch Vice from Application Launcher)"
echo "  • Check health : vice doctor"
echo "  • Audio layers : vice audio-status"
echo "  • Reset sinks  : vice pipewire-reset"
