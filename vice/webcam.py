"""V4L2 Webcam / Facecam discovery and FFmpeg PiP filter helper for Vice."""

from __future__ import annotations

import logging
import re
import subprocess
from pathlib import Path
from typing import Any

log = logging.getLogger("vice.webcam")


def list_webcams() -> list[dict[str, Any]]:
    """Discover available V4L2 video capture devices (/dev/video*)."""
    devices: list[dict[str, Any]] = []
    sys_v4l = Path("/sys/class/video4linux")
    if not sys_v4l.is_dir():
        return devices

    # Map /dev/videoN -> friendly name from sysfs (zero external dependencies).
    candidates = sorted(
        sys_v4l.glob("video*"),
        key=lambda p: int(re.sub(r"\D+", "", p.name) or "0"),
    )
    seen_names: set[str] = set()
    for entry in candidates:
        dev_path = f"/dev/{entry.name}"
        if not Path(dev_path).exists():
            continue
        try:
            name = (entry / "name").read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            name = entry.name
        # Skip metadata-only companion nodes (V4L2 exposes video0 + video1 per camera).
        try:
            index_txt = (entry / "index").read_text(encoding="utf-8").strip()
            if index_txt.isdigit() and int(index_txt) > 0 and name in seen_names:
                continue
        except OSError:
            pass
        seen_names.add(name)
        devices.append({
            "id": dev_path,
            "label": f"{name} ({dev_path})" if name else dev_path,
            "name": name or dev_path,
        })
    return devices


def build_webcam_overlay_filter(
    base_label: str,
    cam_input_idx: int,
    out_label: str,
    *,
    canvas_w: int = 1920,
    canvas_h: int = 1080,
    position: str = "bottom-right",
    size_pct: int = 20,
    shape: str = "rounded",
    mirror: bool = True,
) -> str:
    """Build an FFmpeg filtergraph segment compositing a webcam stream as PiP."""
    cam_w = max(120, int(round(canvas_w * max(10, min(40, size_pct)) / 100.0)))
    cam_w -= cam_w % 2
    margin = max(16, round(canvas_h * 0.025))

    ops = [f"scale={cam_w}:-2"]
    if mirror:
        ops.append("hflip")
    if shape == "circle":
        # Crop to centered square and apply circular alpha mask.
        ops.append("crop=min(iw\\,ih):min(iw\\,ih)")
        ops.append("format=yuva420p")
        ops.append(
            "geq=lum='p(X,Y)':cb='p(X,Y)':cr='p(X,Y)':"
            "a='if(lte(hypot(X-W/2,Y-H/2),min(W,H)/2),255,0)'"
        )
    else:
        ops.append("format=yuva420p")

    pos_map = {
        "top-left": (f"{margin}", f"{margin}"),
        "top-right": (f"W-w-{margin}", f"{margin}"),
        "bottom-left": (f"{margin}", f"H-h-{margin}"),
        "bottom-right": (f"W-w-{margin}", f"H-h-{margin}"),
    }
    ox, oy = pos_map.get(position, pos_map["bottom-right"])
    cam_lbl = f"cam_{cam_input_idx}"
    return (
        f"[{cam_input_idx}:v]{','.join(ops)}[{cam_lbl}];"
        f"[{base_label}][{cam_lbl}]overlay=x={ox}:y={oy}:shortest=1[{out_label}]"
    )
