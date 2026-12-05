"""Active-window detection: adapters for X11, Hyprland, Sway, Niri and KDE
Plasma.

Each adapter shells out to the compositor's CLI/IPC and returns
{"process": str, "class": str, "pid": int} or None. On other Wayland
sessions (KDE Plasma/KWin, GNOME/Mutter) where DISPLAY is set, we fall back
to the X11 adapter via XWayland, which resolves any focused XWayland window.
That covers most games (Steam/Proton, Lutris). Focused native-Wayland
windows yield no result on those compositors, so detection returns None.

KDE Plasma Wayland uses kdotool when available, with the existing
XWayland adapter retained as a fallback.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
from pathlib import Path
from typing import Callable, Optional

from .runtime import actual_home_dir, host_argv, host_which, read_host_proc

log = logging.getLogger(__name__)

ActiveWindow = dict  # {"process": str, "class": str, "pid": int, "window_id": str | None}
# window_id is the same id space as get_focused_window_id(); only the X11
# adapter fills it, and it names the very window that was matched, so a
# caller can pin capture without asking X11 for focus a second time.


# Compositor tools that only exist on the host, never inside the Flatpak.
_HOST_TOOLS = frozenset({"hyprctl", "swaymsg", "niri", "kdotool", "kscreen-doctor"})


def _read_proc_comm(pid: int) -> str:
    raw = read_host_proc(pid, "comm")
    return raw.decode(errors="replace").strip() if raw else ""


def _read_proc_ppid(pid: int) -> int:
    raw = read_host_proc(pid, "stat")
    if not raw:
        return 0
    try:
        text = raw.decode("utf-8", "replace")
        rparen = text.rfind(")")
        if rparen < 0:
            return 0
        fields = text[rparen + 2:].split()
        return int(fields[1]) if len(fields) >= 2 else 0
    except (ValueError, IndexError):
        return 0


def _extract_steam_app_id_from_environ(raw: bytes) -> Optional[str]:
    fallback = None
    compat_fallback = None
    for entry in raw.split(b"\0"):
        name, sep, value = entry.partition(b"=")
        if not sep:
            continue
        if name in (b"SteamAppId", b"SteamGameId"):
            app_id = value.decode("utf-8", "replace").strip()
            if not app_id.isdigit() or app_id == "0":
                continue
            if name == b"SteamAppId":
                return app_id
            fallback = fallback or app_id
        elif name == b"STEAM_COMPAT_DATA_PATH":
            path_str = value.decode("utf-8", "replace").strip()
            m = re.search(r"/compatdata/(\d+)(?:/|$)", path_str)
            if m and m.group(1) != "0":
                compat_fallback = compat_fallback or m.group(1)
    return fallback or compat_fallback


def read_steam_app_id(pid) -> Optional[str]:
    """Steam's app id for a running process (or its Proton/reaper ancestors)."""
    try:
        cur = int(pid or 0)
    except (TypeError, ValueError):
        return None
    seen: set[int] = set()
    for _ in range(5):
        if cur <= 1 or cur in seen:
            break
        seen.add(cur)
        raw = read_host_proc(cur, "environ")
        if raw is not None:
            found = _extract_steam_app_id_from_environ(raw)
            if found:
                return found
        cur = _read_proc_ppid(cur)
    return None


_IGNORED_WINE_EXES = frozenset({
    "explorer", "services", "winedevice", "plugplay", "svchost", "rpcss",
    "conhost", "start", "cmd", "tabtip", "wineboot", "winecfg", "rundll32",
    "msiexec", "regedit", "taskmgr", "crashreportclient", "unrealcefsubprocess",
    "easyanticheat_eos", "battleye", "beservice", "steam", "steamwebhelper",
    "vortex", "modorganizer", "launcher", "bootstrapper", "updater", "setup",
})

_NON_GAME_TITLES = frozenset({
    "vice", "discord", "discord phoenix", "sunbird", "steam", "friends list",
    "brave", "firefox", "chromium", "google chrome", "vivaldi", "zen",
    "konsole", "kitty", "alacritty", "wezterm", "dolphin", "kate", "kwrite",
    "system settings", "settings", "youtube music", "spotify", "obs",
    "obs studio", "antigravity", "visual studio code", "code", "plasma",
    "desktop", "krunner", "spectacle", "pavucontrol",
})


def _humanize_exe_stem(stem: str) -> Optional[str]:
    s = re.sub(
        r"(?i)(?:[-_]?win(?:64|32)|[-_]?shipping|[-_]?dx1[12]|[-_]?vulkan|[-_]?steam|[-_]?x64|[-_]?x86_64|[-_]?retail|[-_]?client|[-_]?game)+$",
        "",
        stem,
    )
    s = s.strip(" -_.")
    if not s or s.lower() in _IGNORED_WINE_EXES or len(s) < 2:
        return None
    s = re.sub(r"[_-]+", " ", s)
    s = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", s)
    s = re.sub(r"(?<=[A-Z])(?=[A-Z][a-z])", " ", s)
    s = " ".join(s.split())
    return s[:64] if len(s) >= 2 else None


def read_wine_exe_name(pid) -> Optional[str]:
    """Extract a clean game name from a Wine/Proton process's Windows .exe cmdline."""
    try:
        cur = int(pid or 0)
    except (TypeError, ValueError):
        return None
    if cur <= 1:
        return None
    raw = read_host_proc(cur, "cmdline")
    if not raw:
        return None
    parts = [p.decode("utf-8", "replace").strip() for p in raw.split(b"\0") if p]
    for part in parts:
        norm = part.replace("\\", "/")
        if not norm.lower().endswith(".exe"):
            continue
        stem = norm.rsplit("/", 1)[-1][:-4]
        if stem.lower() in _IGNORED_WINE_EXES:
            continue
        m_ue = re.search(r"/([^/]+)/[^/]+/Binaries/Win(?:64|32)/[^/]+\.exe$", norm, re.IGNORECASE)
        if m_ue:
            folder = m_ue.group(1).strip()
            if folder and folder.lower() not in {"common", "games", "drive_c", "program files", "program files (x86)"}:
                return folder[:64]
        human = _humanize_exe_stem(stem)
        if human:
            return human
    return None


def clean_game_window_title(title: str) -> Optional[str]:
    """Normalize a game window's title for automatic categorization, rejecting desktop apps."""
    t = " ".join((title or "").replace("™", "").replace("®", "").split()).strip()
    if not t or len(t) < 2:
        return None
    t = re.sub(r"\s*[\(\[]\s*(?:64-?bit|32-?bit|dx1[12]|directx\s*\d+|vulkan|opengl|shipping|win64)[^\)\]]*[\)\]]\s*$", "", t, flags=re.IGNORECASE)
    t = re.sub(r"\s*[-–—]\s*(?:directx\s*\d+|dx1[12]|vulkan|opengl|64-?bit|shipping)\s*$", "", t, flags=re.IGNORECASE)
    t = t.strip(" -–—:")
    if not t or len(t) < 2:
        return None
    low = t.lower()
    if low in _NON_GAME_TITLES:
        return None
    for blocked in (" - brave", " - mozilla firefox", " - google chrome", " - discord", " - visual studio code", " - kate", " — dolphin", " — konsole"):
        if low.endswith(blocked):
            return None
    return t[:64]


def _run(cmd: list[str], timeout: float = 1.0) -> str:
    if cmd and cmd[0] in _HOST_TOOLS:
        cmd = host_argv(cmd)
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if result.returncode != 0:
            return ""
        return result.stdout
    except Exception:
        return ""


# ─── Hyprland ───────────────────────────────────────────────────────────────

def _get_active_window_hyprland() -> Optional[ActiveWindow]:
    out = _run(["hyprctl", "activewindow", "-j"])
    if not out:
        return None
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return None
    pid = int(data.get("pid") or 0)
    cls = str(data.get("class") or "")
    proc = _read_proc_comm(pid) if pid else ""
    if not (cls or proc):
        return None
    res: ActiveWindow = {"process": proc, "class": cls, "pid": pid}
    addr = str(data.get("address") or "").strip()
    if addr:
        res["window_id"] = addr
    return res


# ─── Sway ───────────────────────────────────────────────────────────────────

def _walk_sway_tree(node: dict) -> Optional[dict]:
    """Depth-first search for the focused leaf node."""
    if node.get("focused") and not node.get("nodes") and not node.get("floating_nodes"):
        return node
    for child in (node.get("nodes") or []) + (node.get("floating_nodes") or []):
        hit = _walk_sway_tree(child)
        if hit:
            return hit
    return None


def _get_active_window_sway() -> Optional[ActiveWindow]:
    out = _run(["swaymsg", "-t", "get_tree"])
    if not out:
        return None
    try:
        tree = json.loads(out)
    except json.JSONDecodeError:
        return None
    leaf = _walk_sway_tree(tree)
    if not leaf:
        return None
    pid = int(leaf.get("pid") or 0)
    cls = str(
        leaf.get("app_id")
        or (leaf.get("window_properties") or {}).get("class")
        or ""
    )
    proc = _read_proc_comm(pid) if pid else ""
    if not (cls or proc):
        return None
    res: ActiveWindow = {"process": proc, "class": cls, "pid": pid}
    wid = leaf.get("id")
    if wid is not None:
        res["window_id"] = str(wid)
    return res

# ─── Niri ───────────────────────────────────────────────────────────────────
# `niri msg --json focused-window` prints the window object, or `null` when
# nothing has focus. X11 clients go through xwayland-satellite, so their pid
# is the satellite's, but app_id still carries the X class (#232).

def _niri_focused_window() -> Optional[dict]:
    out = _run(["niri", "msg", "--json", "focused-window"])
    if not out:
        return None
    try:
        win = json.loads(out)
    except json.JSONDecodeError:
        return None
    return win if isinstance(win, dict) else None


def _get_active_window_niri() -> Optional[ActiveWindow]:
    win = _niri_focused_window()
    if not win:
        return None
    try:
        pid = int(win.get("pid") or 0)
    except (TypeError, ValueError):
        pid = 0
    cls = str(win.get("app_id") or "")
    proc = _read_proc_comm(pid) if pid else ""
    if not (cls or proc):
        return None
    res: ActiveWindow = {"process": proc, "class": cls, "pid": pid}
    wid = win.get("id")
    if wid is not None:
        res["window_id"] = str(wid)
    return res


def _active_window_geometry_niri() -> Optional[tuple[int, int]]:
    win = _niri_focused_window()
    size = ((win or {}).get("layout") or {}).get("window_size")
    try:
        w, h = int(size[0]), int(size[1])
    except (TypeError, ValueError, IndexError):
        return None
    return (w, h) if w > 0 and h > 0 else None

# ─── KDE Plasma / KWin ─────────────────────────────────────────────────────
def _get_active_window_kde() -> Optional[ActiveWindow]:
    wid = _run(["kdotool", "getactivewindow"]).strip()
    if wid:
        pid_text = _run(["kdotool", "getwindowpid", wid]).strip()
        cls = _run(["kdotool", "getwindowclassname", wid]).strip()
        title = _run(["kdotool", "getwindowname", wid]).strip()
    else:
        pid_text = _run(["kdotool", "getactivewindow", "getwindowpid"]).strip()
        cls = _run(["kdotool", "getactivewindow", "getwindowclassname"]).strip()
        title = _run(["kdotool", "getactivewindow", "getwindowname"]).strip()
    try:
        pid = int(pid_text) if pid_text else 0
    except ValueError:
        pid = 0

    proc = _read_proc_comm(pid) if pid else ""
    if not (cls or proc):
        if os.environ.get("DISPLAY"):
            return _get_active_window_x11()
        return None
    res: ActiveWindow = {"process": proc, "class": cls, "pid": pid}
    if wid:
        res["window_id"] = wid
    if title:
        res["title"] = title
    return res


def parse_kdotool_geometry(raw: str) -> Optional[tuple[int, int, int, int]]:
    """Parse ``kdotool getwindowgeometry`` stdout into ``(x, y, width, height)``.

    kdotool v0.3 emits:
        Window {uuid}
          Position: 100,200
          Geometry: 1920x1080
    """
    if not raw:
        return None
    pos_m = re.search(r"Position:\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)", raw)
    geo_m = re.search(r"Geometry:\s*(\d+(?:\.\d+)?)\s*x\s*(\d+(?:\.\d+)?)", raw)
    if not geo_m:
        return None
    x = round(float(pos_m.group(1))) if pos_m else 0
    y = round(float(pos_m.group(2))) if pos_m else 0
    w = round(float(geo_m.group(1)))
    h = round(float(geo_m.group(2)))
    return (x, y, w, h) if w > 0 and h > 0 else None


def _window_rect_by_id_kde(wid: str) -> Optional[tuple[int, int, int, int]]:
    if not wid:
        return None
    rect = parse_kdotool_geometry(_run(["kdotool", "getwindowgeometry", wid]))
    if rect is not None:
        return rect
    # Proton / XWayland games can fall back to xdotool window ids on KDE (#152).
    if os.environ.get("DISPLAY"):
        hex_part = wid[2:] if wid.lower().startswith("0x") else wid
        if hex_part and all(c in "0123456789abcdefABCDEF" for c in hex_part):
            return _window_rect_by_id_x11(wid)
    return None


def _active_window_geometry_kde() -> Optional[tuple[int, int]]:
    rect = parse_kdotool_geometry(_run(["kdotool", "getactivewindow", "getwindowgeometry"]))
    return (rect[2], rect[3]) if rect else None


def _window_rect_by_id_hyprland(wid: str) -> Optional[tuple[int, int, int, int]]:
    out = _run(["hyprctl", "clients", "-j"])
    if not out:
        return None
    try:
        clients = json.loads(out)
    except json.JSONDecodeError:
        return None
    for c in clients if isinstance(clients, list) else []:
        if str(c.get("address") or "") == wid:
            at = c.get("at") or [0, 0]
            size = c.get("size") or [0, 0]
            try:
                x, y = int(at[0]), int(at[1])
                w, h = int(size[0]), int(size[1])
                if w > 0 and h > 0:
                    return (x, y, w, h)
            except (TypeError, ValueError, IndexError):
                return None
    return None


def _walk_sway_tree_by_id(node: dict, wid: str) -> Optional[dict]:
    if str(node.get("id") or "") == wid:
        return node
    for child in (node.get("nodes") or []) + (node.get("floating_nodes") or []):
        hit = _walk_sway_tree_by_id(child, wid)
        if hit:
            return hit
    return None


def _window_rect_by_id_sway(wid: str) -> Optional[tuple[int, int, int, int]]:
    out = _run(["swaymsg", "-t", "get_tree"])
    if not out:
        return None
    try:
        tree = json.loads(out)
    except json.JSONDecodeError:
        return None
    node = _walk_sway_tree_by_id(tree, wid)
    if not node:
        return None
    rect = node.get("rect") or {}
    try:
        x, y = int(rect.get("x") or 0), int(rect.get("y") or 0)
        w, h = int(rect.get("width") or 0), int(rect.get("height") or 0)
        if w > 0 and h > 0:
            return (x, y, w, h)
    except (TypeError, ValueError):
        pass
    return None


def _window_rect_by_id_x11(wid: str) -> Optional[tuple[int, int, int, int]]:
    out = _run(["xdotool", "getwindowgeometry", "--shell", wid])
    x = y = width = height = 0
    for line in out.splitlines():
        if line.startswith("X="):
            x = int(line.split("=", 1)[1] or 0)
        elif line.startswith("Y="):
            y = int(line.split("=", 1)[1] or 0)
        elif line.startswith("WIDTH="):
            width = int(line.split("=", 1)[1] or 0)
        elif line.startswith("HEIGHT="):
            height = int(line.split("=", 1)[1] or 0)
    return (x, y, width, height) if width > 0 and height > 0 else None


# ─── X11 ────────────────────────────────────────────────────────────────────

def _get_active_window_x11() -> Optional[ActiveWindow]:
    wid = _run(["xdotool", "getactivewindow"]).strip()
    if not wid:
        return None
    pid_text = _run(["xdotool", "getwindowpid", wid]).strip()
    try:
        pid = int(pid_text) if pid_text else 0
    except ValueError:
        pid = 0
    proc = _read_proc_comm(pid) if pid else ""
    cls = ""
    wmclass = _run(["xprop", "-id", wid, "WM_CLASS"]).strip()
    # wmclass looks like:  WM_CLASS(STRING) = "firefox", "firefox"
    if "=" in wmclass:
        rhs = wmclass.split("=", 1)[1].strip()
        # Take the second of the two quoted names if both present
        parts = [p.strip().strip('"') for p in rhs.split(",")]
        if parts:
            cls = parts[-1] or parts[0]
    if not (cls or proc):
        return None
    return {"process": proc, "class": cls, "pid": pid, "window_id": wid}


def _active_window_id_x11() -> Optional[str]:
    wid = _run(["xdotool", "getactivewindow"]).strip()
    return wid or None


def _active_window_geometry_hyprland() -> Optional[tuple[int, int]]:
    out = _run(["hyprctl", "activewindow", "-j"])
    if not out:
        return None
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return None
    size = data.get("size") or []
    if len(size) == 2:
        try:
            w, h = int(size[0]), int(size[1])
            if w > 0 and h > 0:
                return (w, h)
        except (TypeError, ValueError):
            pass
    return None


def _active_window_geometry_sway() -> Optional[tuple[int, int]]:
    out = _run(["swaymsg", "-t", "get_tree"])
    if not out:
        return None
    try:
        tree = json.loads(out)
    except json.JSONDecodeError:
        return None
    leaf = _walk_sway_tree(tree)
    if not leaf:
        return None
    rect = leaf.get("rect") or {}
    try:
        w, h = int(rect.get("width") or 0), int(rect.get("height") or 0)
        if w > 0 and h > 0:
            return (w, h)
    except (TypeError, ValueError):
        pass
    return None


def _window_geometry_by_id_x11(wid: str) -> Optional[tuple[int, int]]:
    out = _run(["xdotool", "getwindowgeometry", "--shell", wid])
    width = height = 0
    for line in out.splitlines():
        if line.startswith("WIDTH="):
            width = int(line.split("=", 1)[1] or 0)
        elif line.startswith("HEIGHT="):
            height = int(line.split("=", 1)[1] or 0)
    return (width, height) if width > 0 and height > 0 else None


def _active_window_geometry_x11() -> Optional[tuple[int, int]]:
    wid = _run(["xdotool", "getactivewindow"]).strip()
    return _window_geometry_by_id_x11(wid) if wid else None


def _candidate_windows_wmctrl() -> list[ActiveWindow]:
    out = _run(["wmctrl", "-lpx"], timeout=2.0)
    windows: list[ActiveWindow] = []
    for line in out.splitlines():
        # 0x03a00003  0 1234   steam_app_123.steam_app_123  host Title
        parts = line.split(None, 4)
        if len(parts) < 4:
            continue
        try:
            pid = int(parts[2])
        except ValueError:
            continue
        cls = parts[3].split(".")[-1]
        proc = _read_proc_comm(pid) if pid else ""
        if cls or proc:
            windows.append({"process": proc, "class": cls, "pid": pid})
    return windows


def _candidate_windows_xdotool(cap: int = 30) -> list[ActiveWindow]:
    out = _run(["xdotool", "search", "--onlyvisible", "--class", ""], timeout=2.0)
    windows: list[ActiveWindow] = []
    for wid in out.split()[:cap]:
        pid_text = _run(["xdotool", "getwindowpid", wid]).strip()
        try:
            pid = int(pid_text) if pid_text else 0
        except ValueError:
            pid = 0
        cls = ""
        wmclass = _run(["xprop", "-id", wid, "WM_CLASS"]).strip()
        if "=" in wmclass:
            rhs = wmclass.split("=", 1)[1].strip()
            parts = [p.strip().strip('"') for p in rhs.split(",")]
            if parts:
                cls = parts[-1] or parts[0]
        proc = _read_proc_comm(pid) if pid else ""
        if cls or proc:
            windows.append({"process": proc, "class": cls, "pid": pid})
    return windows


def list_candidate_windows() -> list[ActiveWindow]:
    """All visible X clients with process/class info. Fallback for
    compositors where the focused window can't be read reliably (KWin only
    partially mirrors focus into XWayland's EWMH properties, #102). Empty on
    Hyprland, Sway and Niri, which report focus natively.

    KDE is included: kdotool can come back empty for a Proton game, which is
    an XWayland window the scan can still see (#152)."""
    adapter = _current_adapter()
    if adapter is _get_active_window_kde:
        if not os.environ.get("DISPLAY"):
            return []
    elif adapter is not _get_active_window_x11:
        return []
    try:
        windows = _candidate_windows_wmctrl()
        if windows:
            return windows
        return _candidate_windows_xdotool()
    except Exception as exc:
        log.debug("candidate window scan raised: %s", exc)
        return []


# ─── pointer monitor ────────────────────────────────────────────────────────
# Which monitor the pointer sits on, named the way the capture backends name
# it (DP-1, HDMI-A-1) so the result can be handed straight to
# gpu-screen-recorder's -w or matched against xrandr's output list.

def _monitor_at(point: tuple[int, int], rects: list[dict]) -> Optional[str]:
    x, y = point
    for r in rects:
        if r["x"] <= x < r["x"] + r["w"] and r["y"] <= y < r["y"] + r["h"]:
            return r["name"]
    return None


def _pointer_display_hyprland() -> Optional[str]:
    monitors_raw = _run(["hyprctl", "monitors", "-j"])
    if not monitors_raw:
        return None
    try:
        monitors = json.loads(monitors_raw)
    except json.JSONDecodeError:
        return None

    # x/y and the cursor position are logical coordinates, but width/height are
    # the raw mode, so a scaled monitor needs dividing through to match.
    rects = []
    for m in monitors:
        if not m.get("name"):
            continue
        try:
            scale = float(m.get("scale") or 1.0) or 1.0
        except (TypeError, ValueError):
            scale = 1.0
        rects.append({
            "name": str(m["name"]),
            "x": int(m.get("x") or 0),
            "y": int(m.get("y") or 0),
            "w": round(int(m.get("width") or 0) / scale),
            "h": round(int(m.get("height") or 0) / scale),
        })
    cursor_raw = _run(["hyprctl", "cursorpos", "-j"])
    if cursor_raw:
        try:
            pos = json.loads(cursor_raw)
            hit = _monitor_at((int(pos["x"]), int(pos["y"])), rects)
            if hit:
                return hit
        except (json.JSONDecodeError, KeyError, TypeError, ValueError):
            pass
    # cursorpos fails while the pointer is over a locked/DPMS-off screen;
    # the focused monitor is the same one in every case that matters here.
    for m in monitors:
        if m.get("focused") and m.get("name"):
            return str(m["name"])
    return None


def _pointer_display_sway() -> Optional[str]:
    """Sway has no cursor-position IPC, but it moves focus to the output the
    pointer enters, so the focused output is the pointer's output."""
    out = _run(["swaymsg", "-t", "get_outputs", "-r"])
    if not out:
        return None
    try:
        outputs = json.loads(out)
    except json.JSONDecodeError:
        return None
    for o in outputs:
        if o.get("focused") and o.get("name"):
            return str(o["name"])
    return None


def _parse_xdotool_mouselocation(raw: str) -> Optional[tuple[int, int]]:
    values: dict[str, int] = {}
    for line in raw.splitlines():
        key, _, value = line.partition("=")
        if key in ("X", "Y"):
            try:
                values[key] = int(value)
            except ValueError:
                return None
    if "X" in values and "Y" in values:
        return values["X"], values["Y"]
    return None


def _parse_xrandr_monitor_rects(raw: str) -> list[dict]:
    rects: list[dict] = []
    for line in raw.splitlines():
        # " 0: +*DP-1 3440/800x1440/340+0+0  DP-1"
        parts = line.split()
        if len(parts) < 4 or not parts[0].rstrip(":").isdigit():
            continue
        geometry = parts[2]
        match = re.match(r"(\d+)/\d+x(\d+)/\d+\+(-?\d+)\+(-?\d+)$", geometry)
        if not match:
            continue
        w, h, x, y = (int(g) for g in match.groups())
        rects.append({"name": parts[-1], "x": x, "y": y, "w": w, "h": h})
    return rects


def parse_kscreen_monitors(raw: str) -> list[dict]:
    """Parse ``kscreen-doctor -j`` output (KDE Plasma 6 Wayland/X11) into
    logical monitor rects + metadata (name, x, y, w, h, width, height, scale, primary)."""
    if not raw or not raw.strip():
        return []
    # kscreen-doctor sometimes emits ANSI escape codes even with -j.
    cleaned = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", raw)
    start = cleaned.find("{")
    if start < 0:
        return []
    try:
        data = json.loads(cleaned[start:])
    except json.JSONDecodeError:
        return []
    outputs = data.get("outputs") if isinstance(data, dict) else None
    if not isinstance(outputs, list):
        return []
    rects: list[dict] = []
    for out in outputs:
        if not isinstance(out, dict) or not out.get("enabled"):
            continue
        name = str(out.get("name") or "").strip()
        if not name:
            continue
        pos = out.get("pos") or {}
        size = out.get("size") or {}
        try:
            scale = float(out.get("scale") or 1.0) or 1.0
        except (TypeError, ValueError):
            scale = 1.0
        try:
            px = int(pos.get("x") or 0)
            py = int(pos.get("y") or 0)
            pw = int(size.get("width") or 0)
            ph = int(size.get("height") or 0)
        except (TypeError, ValueError):
            continue
        if pw <= 0 or ph <= 0:
            continue
        rects.append({
            "name": name,
            "x": px,
            "y": py,
            "w": round(pw / scale),
            "h": round(ph / scale),
            "width": pw,
            "height": ph,
            "scale": scale,
            "primary": int(out.get("priority") or 0) == 1 or bool(out.get("primary")),
        })
    return rects


def _kscreen_monitor_rects() -> list[dict]:
    return parse_kscreen_monitors(_run(["kscreen-doctor", "-j"], timeout=2.0))


def _parse_kdotool_mouselocation(raw: str) -> Optional[tuple[int, int]]:
    if not raw:
        return None
    # Supports both "x:123 y:456" and "X=123\nY=456" formats.
    m = re.search(r"\bx:(-?\d+)\s+y:(-?\d+)", raw, re.IGNORECASE)
    if m:
        return int(m.group(1)), int(m.group(2))
    return _parse_xdotool_mouselocation(raw)


def _pointer_display_kde() -> Optional[str]:
    """Resolve pointer monitor on KDE Plasma 6 Wayland via kscreen-doctor + kdotool."""
    rects = _kscreen_monitor_rects()
    if not rects:
        return None
    if host_which("kdotool"):
        loc = _run(["kdotool", "getmouselocation"])
        pt = _parse_kdotool_mouselocation(loc)
        if pt is not None:
            hit = _monitor_at(pt, rects)
            if hit:
                return hit
    for r in rects:
        if r.get("primary"):
            return r["name"]
    return rects[0]["name"]


def _pointer_display_x11() -> Optional[str]:
    location = _run(["xdotool", "getmouselocation", "--shell"])
    point = _parse_xdotool_mouselocation(location) if location else None
    if point is None:
        return None
    rects = _parse_xrandr_monitor_rects(_run(["xrandr", "--listactivemonitors"]))
    return _monitor_at(point, rects)


def pointer_display() -> Optional[str]:
    """Name of the monitor the pointer is on, or None when it cannot be
    determined (unsupported compositor, missing tools)."""
    adapter = _current_adapter()
    if adapter is _get_active_window_hyprland:
        resolver = _pointer_display_hyprland
    elif adapter is _get_active_window_sway:
        resolver = _pointer_display_sway
    elif adapter is _get_active_window_kde:
        resolver = _pointer_display_kde
    elif adapter is _get_active_window_x11 and not os.environ.get("WAYLAND_DISPLAY"):
        # Under XWayland the X pointer only tracks the real one while it is
        # over an X surface, so this is X11 sessions only.
        resolver = _pointer_display_x11
    else:
        return None
    try:
        return resolver()
    except Exception as exc:
        log.debug("pointer_display resolver raised: %s", exc)
        return None


def pointer_display_supported() -> bool:
    """For the settings UI. Whether follow-the-pointer capture can work on the
    running session."""
    adapter = _current_adapter()
    if adapter in (_get_active_window_hyprland, _get_active_window_sway):
        return True
    if adapter is _get_active_window_kde:
        return bool(host_which("kscreen-doctor") and host_which("kdotool"))
    return adapter is _get_active_window_x11 and not os.environ.get("WAYLAND_DISPLAY")


def detection_tools_status() -> dict:
    """Which window-detection tools are installed, for doctor and logs."""
    import shutil
    return {tool: (host_which(tool) if tool in _HOST_TOOLS else bool(shutil.which(tool)))
            for tool in ("xdotool", "xprop", "wmctrl", "kdotool", "kscreen-doctor")}


# ─── compositor detection (one-shot at import time) ─────────────────────────

def _detect_compositor_adapter() -> Optional[Callable[[], Optional[ActiveWindow]]]:
    desktop = os.environ.get("XDG_CURRENT_DESKTOP", "").lower()
    if os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"):
        return _get_active_window_hyprland
    if os.environ.get("SWAYSOCK"):
        return _get_active_window_sway
    if os.environ.get("NIRI_SOCKET"):
        if host_which("niri"):
            return _get_active_window_niri
    if os.environ.get("WAYLAND_DISPLAY") and ("kde" in desktop or "plasma" in desktop):
        if host_which("kdotool"):
            return _get_active_window_kde
        if os.environ.get("DISPLAY"):
            return _get_active_window_x11
        return None
    if os.environ.get("XDG_SESSION_TYPE") == "x11" or (
        os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY")
    ):
        return _get_active_window_x11
    # Other Wayland compositors (KDE/KWin, GNOME/Mutter): no native IPC adapter,
    # but if XWayland is up we can still read focused X clients (most games).
    if os.environ.get("DISPLAY"):
        return _get_active_window_x11
    return None


# Resolved on first use and kept once found. Deliberately not resolved at import
# time: the daemon can reach this module before the session has exported
# DISPLAY, because the unit is wanted by default.target as well as
# graphical-session.target (#139) and wait_for_display() is satisfied by
# WAYLAND_DISPLAY on its own. Deciding once, that early, left KDE and GNOME
# Wayland sessions with no window detection at all for the life of the process,
# which is why restarting the daemon by hand appeared to fix game tagging
# (#176). A failed detection is never cached, so a display arriving late is
# picked up on the next call.
_ADAPTER: Optional[Callable[[], Optional[ActiveWindow]]] = None


def _current_adapter() -> Optional[Callable[[], Optional[ActiveWindow]]]:
    global _ADAPTER
    if _ADAPTER is None:
        _ADAPTER = _detect_compositor_adapter()
    return _ADAPTER

_GEOMETRY_ADAPTERS: dict = {
    _get_active_window_hyprland: _active_window_geometry_hyprland,
    _get_active_window_sway: _active_window_geometry_sway,
    _get_active_window_niri: _active_window_geometry_niri,
    _get_active_window_kde: _active_window_geometry_kde,
    _get_active_window_x11: _active_window_geometry_x11,
}


def get_window_rect(window_id: str) -> Optional[tuple[int, int, int, int]]:
    """Return ``(x, y, width, height)`` for *window_id* on KDE Plasma 6 Wayland,
    Hyprland, Sway, or X11. Used by Wayland Game Capture to pin GSR's
    ``-w region`` or fullscreen monitor target."""
    if not window_id:
        return None
    adapter = _current_adapter()
    try:
        if adapter is _get_active_window_kde:
            return _window_rect_by_id_kde(window_id)
        if adapter is _get_active_window_hyprland:
            return _window_rect_by_id_hyprland(window_id)
        if adapter is _get_active_window_sway:
            return _window_rect_by_id_sway(window_id)
        if adapter is _get_active_window_x11:
            return _window_rect_by_id_x11(window_id)
    except Exception as exc:
        log.debug("get_window_rect(%s) raised: %s", window_id, exc)
    return None


def supports_wayland_window_rect() -> bool:
    """Whether the current Wayland compositor exposes window coordinates/sizes
    for automatic ``-w region`` / fullscreen monitor Game Capture."""
    adapter = _current_adapter()
    if adapter is _get_active_window_kde:
        return bool(host_which("kdotool"))
    return adapter in (_get_active_window_hyprland, _get_active_window_sway)


def _active_monitor_rects() -> list[dict]:
    adapter = _current_adapter()
    if adapter is _get_active_window_kde:
        return _kscreen_monitor_rects()
    if adapter is _get_active_window_hyprland:
        raw = _run(["hyprctl", "monitors", "-j"])
        if not raw:
            return []
        try:
            monitors = json.loads(raw)
        except json.JSONDecodeError:
            return []
        out: list[dict] = []
        for m in monitors if isinstance(monitors, list) else []:
            name = str(m.get("name") or "")
            if not name:
                continue
            try:
                scale = float(m.get("scale") or 1.0) or 1.0
                pw = int(m.get("width") or 0)
                ph = int(m.get("height") or 0)
            except (TypeError, ValueError):
                continue
            if pw <= 0 or ph <= 0:
                continue
            out.append({
                "name": name,
                "x": int(m.get("x") or 0),
                "y": int(m.get("y") or 0),
                "w": round(pw / scale),
                "h": round(ph / scale),
                "width": pw,
                "height": ph,
                "scale": scale,
            })
        return out
    if adapter is _get_active_window_sway:
        raw = _run(["swaymsg", "-t", "get_outputs", "-r"])
        if not raw:
            return []
        try:
            outputs = json.loads(raw)
        except json.JSONDecodeError:
            return []
        out = []
        for o in outputs if isinstance(outputs, list) else []:
            if not o.get("active") or not o.get("name"):
                continue
            r = o.get("rect") or {}
            mode = o.get("current_mode") or {}
            try:
                scale = float(o.get("scale") or 1.0) or 1.0
                w = int(r.get("width") or 0)
                h = int(r.get("height") or 0)
                pw = int(mode.get("width") or round(w * scale))
                ph = int(mode.get("height") or round(h * scale))
            except (TypeError, ValueError):
                continue
            if w <= 0 or h <= 0:
                continue
            out.append({
                "name": str(o["name"]),
                "x": int(r.get("x") or 0),
                "y": int(r.get("y") or 0),
                "w": w,
                "h": h,
                "width": pw,
                "height": ph,
                "scale": scale,
            })
        return out
    return []


def resolve_wayland_capture_target(
    rect: tuple[int, int, int, int],
    monitors: Optional[list[dict]] = None,
) -> tuple[Optional[str], tuple[int, int, int, int]]:
    """Map a Wayland window rect ``(x, y, w, h)`` to either a fullscreen monitor
    name (preferred for KMS speed/HDR/VRR) or a physical-pixel ``-region`` tuple.

    Returns ``(monitor_name_or_None, (px, py, pw, ph))``.
    """
    x, y, w, h = rect
    mons = _active_monitor_rects() if monitors is None else monitors
    cx, cy = x + w // 2, y + h // 2
    hit: Optional[dict] = None
    for m in mons:
        if m["x"] <= cx < m["x"] + m["w"] and m["y"] <= cy < m["y"] + m["h"]:
            hit = m
            break

    if hit is not None:
        mx, my, mw, mh = int(hit["x"]), int(hit["y"]), int(hit["w"]), int(hit["h"])
        pw = int(hit.get("width") or mw)
        ph = int(hit.get("height") or mh)
        scale = float(hit.get("scale") or 1.0) or 1.0
        # Fullscreen / borderless fullscreen check (within 12px tolerance on all edges)
        if (
            abs(x - mx) <= 12
            and abs(y - my) <= 12
            and abs(w - mw) <= 16
            and abs(h - mh) <= 16
        ):
            return str(hit["name"]), (0, 0, pw, ph)
        # Windowed game: translate to physical coordinates for GSR -region
        rel_x = max(0, round((x - mx) * scale))
        rel_y = max(0, round((y - my) * scale))
        # Multi-monitor desktop offsets in GSR -region use compositor physical space
        phys_x = max(0, round(mx * scale) + rel_x)
        phys_y = max(0, round(my * scale) + rel_y)
        phys_w = max(2, (round(w * scale) // 2) * 2)
        phys_h = max(2, (round(h * scale) // 2) * 2)
        return None, (phys_x, phys_y, phys_w, phys_h)

    even_w = max(2, (int(w) // 2) * 2)
    even_h = max(2, (int(h) // 2) * 2)
    return None, (max(0, int(x)), max(0, int(y)), even_w, even_h)


# ─── Open-window listing (for "Choose Window to Record" picker) ─────────────

_KDE_LIST_WINDOWS_JS = (
    "let out = [];"
    "let act = workspace.activeWindow ? String(workspace.activeWindow.internalId || '') : '';"
    "for (let w of workspace.windowList()) {"
    "  if (!w || w.desktopWindow || w.dock || w.splash || w.popupWindow || w.specialWindow || w.deleted) continue;"
    "  if (!w.width || !w.height || w.width < 60 || w.height < 60) continue;"
    "  let wid = String(w.internalId || '');"
    "  out.push({"
    "    window_id: wid,"
    "    title: String(w.caption || ''),"
    "    class: String(w.resourceClass || ''),"
    "    pid: Number(w.pid || 0),"
    "    x: Math.round(Number(w.x || 0)),"
    "    y: Math.round(Number(w.y || 0)),"
    "    w: Math.round(Number(w.width || 0)),"
    "    h: Math.round(Number(w.height || 0)),"
    "    minimized: Boolean(w.minimized),"
    "    fullscreen: Boolean(w.fullScreen),"
    "    active: Boolean(act && wid === act)"
    "  });"
    "}"
    "output_result(JSON.stringify(out));"
)


def parse_kdotool_window_list(raw: str) -> list[dict]:
    """Parse JSON array emitted by ``_KDE_LIST_WINDOWS_JS`` via kdotool."""
    if not raw:
        return []
    start = raw.find("[")
    end = raw.rfind("]")
    if start == -1 or end <= start:
        return []
    try:
        items = json.loads(raw[start : end + 1])
    except json.JSONDecodeError:
        return []
    if not isinstance(items, list):
        return []
    out: list[dict] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        wid = str(item.get("window_id") or "").strip()
        if not wid:
            continue
        try:
            pid = int(item.get("pid") or 0)
            x, y = int(item.get("x") or 0), int(item.get("y") or 0)
            w, h = int(item.get("w") or 0), int(item.get("h") or 0)
        except (TypeError, ValueError):
            continue
        if w <= 0 or h <= 0:
            continue
        cls = str(item.get("class") or "").strip()
        title = str(item.get("title") or "").strip() or cls or wid
        proc = _read_proc_comm(pid) if pid else ""
        out.append({
            "window_id": wid,
            "title": title[:160],
            "class": cls,
            "process": proc,
            "pid": pid,
            "x": x,
            "y": y,
            "w": w,
            "h": h,
            "minimized": bool(item.get("minimized")),
            "fullscreen": bool(item.get("fullscreen")),
            "active": bool(item.get("active")),
        })
    return out


def _list_open_windows_kde() -> list[dict]:
    out = _run(["kdotool", "kwinscript", "--inline", _KDE_LIST_WINDOWS_JS], timeout=2.5)
    windows = parse_kdotool_window_list(out)
    if windows:
        return windows
    # Fallback for older kdotool or XWayland-only sessions
    if os.environ.get("DISPLAY"):
        return _list_open_windows_x11()
    return []


def _list_open_windows_hyprland() -> list[dict]:
    raw = _run(["hyprctl", "clients", "-j"], timeout=2.0)
    if not raw:
        return []
    try:
        clients = json.loads(raw)
    except json.JSONDecodeError:
        return []
    act_raw = _run(["hyprctl", "activewindow", "-j"], timeout=1.0)
    act_addr = ""
    if act_raw:
        try:
            act_addr = str(json.loads(act_raw).get("address") or "")
        except json.JSONDecodeError:
            pass
    out: list[dict] = []
    for c in clients if isinstance(clients, list) else []:
        if not isinstance(c, dict) or not c.get("mapped", True):
            continue
        wid = str(c.get("address") or "").strip()
        at = c.get("at") or [0, 0]
        size = c.get("size") or [0, 0]
        try:
            x, y = int(at[0]), int(at[1])
            w, h = int(size[0]), int(size[1])
            pid = int(c.get("pid") or 0)
        except (TypeError, ValueError, IndexError):
            continue
        if not wid or w < 60 or h < 60:
            continue
        cls = str(c.get("class") or "").strip()
        title = str(c.get("title") or "").strip() or cls or wid
        proc = _read_proc_comm(pid) if pid else ""
        out.append({
            "window_id": wid,
            "title": title[:160],
            "class": cls,
            "process": proc,
            "pid": pid,
            "x": x,
            "y": y,
            "w": w,
            "h": h,
            "minimized": bool(c.get("hidden")),
            "fullscreen": bool(c.get("fullscreen")),
            "active": bool(act_addr and wid == act_addr),
        })
    return out


def _collect_sway_windows(node: dict, out: list[dict]) -> None:
    if not isinstance(node, dict):
        return
    is_leaf = not node.get("nodes") and not node.get("floating_nodes")
    if is_leaf and node.get("type") in ("con", "floating_con") and node.get("id") is not None:
        rect = node.get("rect") or {}
        try:
            x, y = int(rect.get("x") or 0), int(rect.get("y") or 0)
            w, h = int(rect.get("width") or 0), int(rect.get("height") or 0)
            pid = int(node.get("pid") or 0)
        except (TypeError, ValueError):
            w = h = 0
            x = y = pid = 0
        if w >= 60 and h >= 60:
            cls = str(node.get("app_id") or (node.get("window_properties") or {}).get("class") or "").strip()
            title = str(node.get("name") or "").strip() or cls or str(node["id"])
            proc = _read_proc_comm(pid) if pid else ""
            if cls or proc or title:
                out.append({
                    "window_id": str(node["id"]),
                    "title": title[:160],
                    "class": cls,
                    "process": proc,
                    "pid": pid,
                    "x": x,
                    "y": y,
                    "w": w,
                    "h": h,
                    "minimized": not bool(node.get("visible", True)),
                    "fullscreen": bool(node.get("fullscreen_mode")),
                    "active": bool(node.get("focused")),
                })
    for child in (node.get("nodes") or []) + (node.get("floating_nodes") or []):
        _collect_sway_windows(child, out)


def _list_open_windows_sway() -> list[dict]:
    raw = _run(["swaymsg", "-t", "get_tree"], timeout=2.0)
    if not raw:
        return []
    try:
        tree = json.loads(raw)
    except json.JSONDecodeError:
        return []
    out: list[dict] = []
    _collect_sway_windows(tree, out)
    return out


def _list_open_windows_x11() -> list[dict]:
    out = _run(["wmctrl", "-lpxG"], timeout=2.0)
    if not out:
        return []
    active_hex = ""
    raw_act = _run(["xdotool", "getactivewindow"]).strip()
    if raw_act.isdigit():
        active_hex = f"0x{int(raw_act):08x}"
    windows: list[dict] = []
    for line in out.splitlines():
        # 0x03a00003  0 1234   0    0    1920 1080 steam_app_730.steam_app_730  host Counter-Strike 2
        parts = line.split(None, 8)
        if len(parts) < 8:
            continue
        wid = parts[0]
        try:
            pid = int(parts[2])
            x, y, w, h = int(parts[3]), int(parts[4]), int(parts[5]), int(parts[6])
        except ValueError:
            continue
        if w < 60 or h < 60:
            continue
        cls = parts[7].split(".")[-1]
        rest = parts[8] if len(parts) > 8 else ""
        # Strip hostname token before title
        title = rest.split(None, 1)[1].strip() if " " in rest.strip() else cls
        proc = _read_proc_comm(pid) if pid else ""
        windows.append({
            "window_id": wid,
            "title": (title or cls or wid)[:160],
            "class": cls,
            "process": proc,
            "pid": pid,
            "x": x,
            "y": y,
            "w": w,
            "h": h,
            "minimized": False,
            "fullscreen": False,
            "active": bool(active_hex and wid.lower() == active_hex.lower()),
        })
    return windows


def list_open_windows() -> list[dict]:
    """List open application/game windows across KDE Plasma 6, Hyprland, Sway, and X11."""
    adapter = _current_adapter()
    try:
        if adapter is _get_active_window_kde:
            windows = _list_open_windows_kde()
        elif adapter is _get_active_window_hyprland:
            windows = _list_open_windows_hyprland()
        elif adapter is _get_active_window_sway:
            windows = _list_open_windows_sway()
        elif adapter is _get_active_window_x11:
            windows = _list_open_windows_x11()
        else:
            windows = []
    except Exception as exc:
        log.debug("list_open_windows raised: %s", exc)
        return []

    mons = _active_monitor_rects()
    seen: set[str] = set()
    result: list[dict] = []
    for win in windows:
        wid = str(win.get("window_id") or "")
        if not wid or wid in seen:
            continue
        seen.add(wid)
        mon = _monitor_at((win["x"] + win["w"] // 2, win["y"] + win["h"] // 2), mons) if mons else None
        win["monitor"] = mon
        result.append(win)
    return result


def get_active_window() -> Optional[ActiveWindow]:
    """Return the currently focused window, or None on unsupported compositors
    or when no focused window can be determined."""
    adapter = _current_adapter()
    if adapter is None:
        return None
    try:
        return adapter()
    except Exception as exc:
        log.debug("active_window adapter raised: %s", exc)
        return None


def get_active_window_geometry() -> Optional[tuple[int, int]]:
    """Pixel (width, height) of the currently focused window, or None when
    unsupported or undetectable. Used by window_capture to size gpu-screen-
    recorder's `-s` flag, which it requires for `-w focused`."""
    fn = _GEOMETRY_ADAPTERS.get(_ADAPTER)
    if fn is None:
        return None
    try:
        return fn()
    except Exception as exc:
        log.debug("active_window geometry adapter raised: %s", exc)
        return None


def get_focused_window_id() -> Optional[str]:
    """A stable id for the currently focused window, suitable for gpu-screen-
    recorder's `-w <window_id>` mode, which pins capture to that window
    instead of following focus around like `-w focused` does. X11/XWayland
    only (GSR's per-window capture doesn't support native-Wayland windows);
    None on Hyprland/Sway sessions with no XWayland fallback in play."""
    if _ADAPTER is not _get_active_window_x11:
        return None
    try:
        return _active_window_id_x11()
    except Exception as exc:
        log.debug("active_window id lookup raised: %s", exc)
        return None


def get_window_geometry(window_id: str) -> Optional[tuple[int, int]]:
    """Pixel (width, height) of a specific window by id, same id space as
    get_focused_window_id(), so this works even after focus has moved
    elsewhere. Used to size gpu-screen-recorder's `-s` flag for a pinned
    window_capture target."""
    if _ADAPTER is not _get_active_window_x11 or not window_id:
        return None
    try:
        return _window_geometry_by_id_x11(window_id)
    except Exception as exc:
        log.debug("active_window geometry-by-id lookup raised: %s", exc)
        return None


def supported_compositor() -> bool:
    """For UI display, whether v1 supports the running compositor."""
    return _current_adapter() is not None


def uses_x11_adapter() -> bool:
    """Whether detection goes through xdotool/xprop (X11 or XWayland)."""
    return _current_adapter() is _get_active_window_x11


def adapter_name() -> str:
    """Which adapter detection is using, for logs and doctor."""
    return {
        _get_active_window_hyprland: "hyprland",
        _get_active_window_sway:     "sway",
        _get_active_window_niri:     "niri",
        _get_active_window_kde:      "kde",
        _get_active_window_x11:      "x11",
    }.get(_current_adapter(), "none")


# Where steam keeps its files: the native install, the legacy symlink, flatpak.
_STEAM_ROOT_DIRS = (
    ".local/share/Steam",
    ".steam/steam",
    ".var/app/com.valvesoftware.Steam/.local/share/Steam",
)
# Steam installs these as apps too, but they are tools not games.
_STEAM_TOOL_PREFIXES = ("proton", "steam linux runtime", "steamworks")
_STEAM_LIBRARY_PATH_RE = re.compile(r'"path"\s+"([^"]+)"')
_STEAM_NAME_RE = re.compile(r'"name"\s+"([^"]+)"')


def _steam_roots() -> list[Path]:
    """Every steam folder worth checking, without repeats.

    Each root's libraryfolders.vdf lists the extra libraries (other drives), so
    it is read from all of them, flatpak included.
    """
    roots = [actual_home_dir() / rel for rel in _STEAM_ROOT_DIRS]
    libraries: list[Path] = []
    for root in roots:
        vdf = root / "steamapps" / "libraryfolders.vdf"
        try:
            text = vdf.read_text(errors="replace")
        except FileNotFoundError:
            continue
        except OSError as exc:
            log.debug("Cannot read the Steam library list %s: %s", vdf, exc)
            continue
        libraries += [Path(p) for p in _STEAM_LIBRARY_PATH_RE.findall(text)]

    unique: list[Path] = []
    seen: set[Path] = set()
    for root in roots + libraries:
        # ~/.steam/steam is normally a symlink to the native install.
        key = root.resolve()
        if key not in seen:
            seen.add(key)
            unique.append(root)
    return unique


def steam_game_name(app_id) -> Optional[str]:
    """Name of an installed Steam game, read from its appmanifest.

    Returns None for an unknown id and for Proton, runtime and redistributable
    entries, so a tool never shows up as the game being played.
    """
    app_id = str(app_id or "")
    if not app_id.isdigit():
        return None
    for root in _steam_roots():
        manifest = root / "steamapps" / f"appmanifest_{app_id}.acf"
        try:
            text = manifest.read_text(errors="replace")
        except FileNotFoundError:
            continue
        except OSError as exc:
            log.debug("Cannot read the Steam manifest %s: %s", manifest, exc)
            continue
        found = _STEAM_NAME_RE.search(text)
        if not found:
            log.debug("The Steam manifest %s has no name", manifest)
            continue
        name = found.group(1).strip()
        if name.lower().startswith(_STEAM_TOOL_PREFIXES):
            log.debug("Steam app %s (%s) is a tool, not a game", app_id, name)
            return None
        return name
    log.debug("No Steam manifest for app %s in any library", app_id)
    return None
