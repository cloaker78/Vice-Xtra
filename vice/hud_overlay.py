"""In-game recording HUD overlay process (GTK3 + gtk-layer-shell).

Displays a subtle, non-interactive corner HUD over fullscreen games on
KDE Plasma Wayland, Hyprland, Sway, Niri, and X11:
  • Status dot + label: BUFFER (ready) or REC MM:SS (session active)
  • Microphone indicator: MIC ON / MIC MUTED / PTT
  • Active audio layer color dots (Game / Discord / Mic / Music / SFX)
  • Transient toast popups ("Clip Saved!", "Auto-Clip: 3K!", "Mic Muted")
"""

from __future__ import annotations

import json
import math
import os
import sys
import time
import traceback

EDGE = 24
PRESETS = ("top-left", "top-right", "bottom-left", "bottom-right")


def _rgb(hex_colour: str, alpha: float = 1.0) -> tuple[float, float, float, float]:
    value = (hex_colour or "#3b82f6").lstrip("#")
    try:
        r, g, b = (int(value[i:i + 2], 16) / 255 for i in (0, 2, 4))
    except ValueError:
        r, g, b = 0.23, 0.51, 0.96
    return r, g, b, alpha


def _rounded(cr, x: float, y: float, w: float, h: float, r: float) -> None:
    r = min(r, w / 2, h / 2)
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
    cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
    cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
    cr.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
    cr.close_path()


class HudOverlay:
    def __init__(self) -> None:
        import gi
        gi.require_version("Gtk", "3.0")
        gi.require_version("Gdk", "3.0")
        from gi.repository import Gdk, GLib, Gtk

        self.Gtk, self.Gdk, self.GLib = Gtk, Gdk, GLib
        self.position = "top-right"
        self.scale = 1.0
        self.opacity = 0.88
        self.accent = "#3b82f6"
        self.show_mic = True
        self.show_layers = True
        self.show_toasts = True

        self.recording = True
        self.session_active = False
        self.session_started_at = 0.0
        self.mic_on = False
        self.mic_muted = False
        self.layer_colors: list[str] = []
        self.toast_text = ""
        self.toast_tone = "accent"
        self.toast_until = 0.0

        self.wayland = bool(os.environ.get("WAYLAND_DISPLAY"))
        self.layer = None
        if self.wayland:
            try:
                gi.require_version("GtkLayerShell", "0.1")
                from gi.repository import GtkLayerShell
            except (ImportError, ValueError):
                GtkLayerShell = None
            if GtkLayerShell is None or not GtkLayerShell.is_supported():
                self.emit({"t": "error", "reason": "no-layer-shell"})
                raise SystemExit(3)
            self.layer = GtkLayerShell

        kind = Gtk.WindowType.TOPLEVEL if self.wayland else Gtk.WindowType.POPUP
        self.win = win = Gtk.Window(type=kind)
        win.set_title("Vice HUD")
        win.set_app_paintable(True)
        win.set_decorated(False)
        win.set_accept_focus(False)
        win.set_skip_taskbar_hint(True)
        win.set_skip_pager_hint(True)
        visual = win.get_screen().get_rgba_visual()
        if visual is not None:
            win.set_visual(visual)
        if self.layer:
            L = self.layer
            L.init_for_window(win)
            L.set_namespace(win, "vice-hud")
            L.set_layer(win, L.Layer.OVERLAY)
            L.set_keyboard_mode(win, L.KeyboardMode.NONE)
            L.set_exclusive_zone(win, -1)
        else:
            win.set_keep_above(True)

        self.area = Gtk.DrawingArea()
        self.area.connect("draw", self._on_draw)
        win.add(self.area)
        win.connect("realize", lambda *_: self._click_through())
        self._resize()
        self._place()
        win.show_all()

        self._pending = b""
        os.set_blocking(sys.stdin.fileno(), False)
        ch = GLib.IOChannel.unix_new(sys.stdin.fileno())
        GLib.io_add_watch(ch, GLib.PRIORITY_DEFAULT, GLib.IOCondition.IN | GLib.IOCondition.HUP, self._on_stdin)
        GLib.timeout_add(500, self._tick)
        self.emit({"t": "ready"})

    @staticmethod
    def emit(msg: dict) -> None:
        sys.stdout.write(json.dumps(msg) + "\n")
        sys.stdout.flush()

    def _click_through(self) -> None:
        import cairo
        gdk_win = self.win.get_window()
        if gdk_win is not None:
            gdk_win.input_shape_combine_region(cairo.Region(), 0, 0)

    def _hud_size(self) -> tuple[int, int]:
        s = self.scale
        return math.ceil(290 * s), math.ceil(84 * s)

    def _resize(self) -> None:
        w, h = self._hud_size()
        self.area.set_size_request(w, h)
        self.win.resize(w, h)

    def _place(self) -> None:
        pos = self.position if self.position in PRESETS else "top-right"
        if self.layer:
            L = self.layer
            edges = (L.Edge.TOP, L.Edge.BOTTOM, L.Edge.LEFT, L.Edge.RIGHT)
            for e in edges:
                L.set_anchor(self.win, e, False)
                L.set_margin(self.win, e, 0)
            v_edge = L.Edge.TOP if pos.startswith("top") else L.Edge.BOTTOM
            h_edge = L.Edge.LEFT if pos.endswith("left") else L.Edge.RIGHT
            L.set_anchor(self.win, v_edge, True)
            L.set_anchor(self.win, h_edge, True)
            L.set_margin(self.win, v_edge, EDGE)
            L.set_margin(self.win, h_edge, EDGE)
        else:
            screen = self.win.get_screen()
            sw, sh = screen.get_width(), screen.get_height()
            w, h = self._hud_size()
            x = EDGE if pos.endswith("left") else max(EDGE, sw - w - EDGE)
            y = EDGE if pos.startswith("top") else max(EDGE, sh - h - EDGE)
            self.win.move(x, y)

    def _tick(self) -> bool:
        if self.toast_text and time.monotonic() >= self.toast_until:
            self.toast_text = ""
        self.area.queue_draw()
        return True

    def _on_stdin(self, _ch, _cond) -> bool:
        try:
            chunk = os.read(sys.stdin.fileno(), 65536)
        except BlockingIOError:
            return True
        if not chunk:
            self.Gtk.main_quit()
            return False
        self._pending += chunk
        *lines, self._pending = self._pending.split(b"\n")
        for line in lines:
            try:
                self._handle(json.loads(line))
            except ValueError:
                continue
        return True

    def _handle(self, msg: dict) -> None:
        kind = msg.get("t")
        if kind == "config":
            self.position = str(msg.get("position") or "top-right")
            self.scale = max(0.6, min(2.0, float(msg.get("scale") or 1.0)))
            self.opacity = max(0.3, min(1.0, float(msg.get("opacity") or 0.88)))
            self.accent = str(msg.get("accent") or "#3b82f6")
            self.show_mic = bool(msg.get("show_mic", True))
            self.show_layers = bool(msg.get("show_layers", True))
            self.show_toasts = bool(msg.get("show_toasts", True))
            self._resize()
            self._place()
        elif kind == "state":
            self.recording = bool(msg.get("recording", True))
            sess = bool(msg.get("session_active", False))
            if sess and not self.session_active:
                self.session_started_at = time.monotonic()
            elif not sess:
                self.session_started_at = 0.0
            self.session_active = sess
            self.mic_on = bool(msg.get("mic_on", False))
            self.mic_muted = bool(msg.get("mic_muted", False))
            colors = msg.get("layer_colors")
            if isinstance(colors, list):
                self.layer_colors = [str(c) for c in colors[:6]]
        elif kind == "toast" and self.show_toasts:
            self.toast_text = str(msg.get("text") or "")[:44]
            self.toast_tone = str(msg.get("tone") or "accent")
            self.toast_until = time.monotonic() + max(1.5, float(msg.get("hold") or 3.0))
        self.area.queue_draw()

    def _on_draw(self, _widget, cr) -> bool:
        import cairo

        s = self.scale
        w, h = self._hud_size()
        cr.set_operator(cairo.OPERATOR_SOURCE)
        cr.set_source_rgba(0, 0, 0, 0)
        cr.paint()
        cr.set_operator(cairo.OPERATOR_OVER)

        # Status pill
        pill_h = 34 * s
        pill_w = w - 4
        _rounded(cr, 2, 2, pill_w, pill_h, 17 * s)
        cr.set_source_rgba(0.08, 0.09, 0.13, self.opacity)
        cr.fill_preserve()
        cr.set_line_width(1.2 * s)
        cr.set_source_rgba(1, 1, 1, 0.12)
        cr.stroke()

        # Live indicator dot
        dot_x = 18 * s
        dot_y = 2 + pill_h / 2
        if self.session_active:
            cr.set_source_rgba(0.95, 0.25, 0.30, 1.0)
        elif self.recording:
            cr.set_source_rgba(*_rgb(self.accent, 1.0))
        else:
            cr.set_source_rgba(0.55, 0.58, 0.65, 0.8)
        cr.arc(dot_x, dot_y, 5.2 * s, 0, 2 * math.pi)
        cr.fill()

        # Status text
        cr.select_font_face("sans-serif", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        cr.set_font_size(11.5 * s)
        if self.session_active:
            elapsed = max(0, int(time.monotonic() - self.session_started_at))
            label = f"REC {elapsed // 60:02d}:{elapsed % 60:02d}"
        elif self.recording:
            label = "VICE BUFFER"
        else:
            label = "IDLE"
        cr.set_source_rgba(0.96, 0.97, 0.99, 0.96)
        cr.move_to(30 * s, dot_y + 4 * s)
        cr.show_text(label)

        # Mic pill badge
        cursor_x = 128 * s
        if self.show_mic and self.mic_on:
            mic_txt = "MIC MUTE" if self.mic_muted else "MIC"
            cr.set_font_size(10 * s)
            if self.mic_muted:
                cr.set_source_rgba(0.94, 0.27, 0.27, 0.92)
            else:
                cr.set_source_rgba(0.13, 0.77, 0.37, 0.92)
            cr.move_to(cursor_x, dot_y + 3.5 * s)
            cr.show_text(mic_txt)
            cursor_x += 62 * s

        # Active audio layer dots
        if self.show_layers and self.layer_colors:
            for idx, col in enumerate(self.layer_colors[:5]):
                cx = pill_w - 14 * s - idx * 12 * s
                if cx > cursor_x:
                    cr.set_source_rgba(*_rgb(col, 0.95))
                    cr.arc(cx, dot_y, 3.8 * s, 0, 2 * math.pi)
                    cr.fill()

        # Transient toast bar below the pill
        if self.show_toasts and self.toast_text and time.monotonic() < self.toast_until:
            ty = pill_h + 10 * s
            th = 30 * s
            _rounded(cr, 2, ty, pill_w, th, 10 * s)
            bg = (0.85, 0.20, 0.25, 0.92) if self.toast_tone == "error" else _rgb(self.accent, 0.92)
            cr.set_source_rgba(*bg)
            cr.fill()
            cr.set_source_rgba(1, 1, 1, 0.98)
            cr.set_font_size(11.5 * s)
            cr.move_to(14 * s, ty + th / 2 + 4 * s)
            cr.show_text(self.toast_text)

        return False


def main() -> None:
    try:
        HudOverlay()
        import gi
        gi.require_version("Gtk", "3.0")
        from gi.repository import Gtk
        Gtk.main()
    except SystemExit:
        raise
    except Exception:
        traceback.print_exc(file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
