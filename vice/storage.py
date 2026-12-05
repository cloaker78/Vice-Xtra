"""Clip metadata (favorites, custom tags, saved mix), external audio library,
and Medal.tv-style automatic storage quota cleanup for Vice.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from pathlib import Path
from typing import Any, Callable, Coroutine, Optional

from .media import probe_media
from .runtime import actual_home_dir

log = logging.getLogger("vice.storage")

CLIP_META_PATH = actual_home_dir() / ".local" / "share" / "vice" / "clip_metadata.json"
AUDIO_LIBRARY_DIR = actual_home_dir() / ".local" / "share" / "vice" / "audio_library"

ALLOWED_AUDIO_EXTS = frozenset({".mp3", ".wav", ".ogg", ".flac", ".m4a", ".opus", ".aac"})


class ClipMetadataStore:
    """Stores per-clip favorites, custom tags, notes, and saved Viewer audio mixes.

    Follows clips through renames and deletions just like playlists & views.
    """

    def __init__(self, path: Optional[Path] = None) -> None:
        self.path = path or CLIP_META_PATH
        self._data: dict[str, dict[str, Any]] = self._load()

    def _load(self) -> dict[str, dict[str, Any]]:
        if not self.path.exists():
            return {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return {str(k): dict(v) for k, v in raw.items() if isinstance(v, dict)}
        except Exception as exc:
            log.warning("Clip metadata file %s is unreadable: %s", self.path, exc)
        return {}

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self._data, indent=None), encoding="utf-8")
        tmp.replace(self.path)

    def get(self, slug: str) -> dict[str, Any]:
        entry = self._data.get(slug) or {}
        return {
            "favorite": bool(entry.get("favorite", False)),
            "tags": list(entry.get("tags") or []),
            "notes": str(entry.get("notes") or ""),
            "audio_mix": dict(entry.get("audio_mix") or {}),
            "catbox_url": str(entry.get("catbox_url") or ""),
            "catbox_sig": str(entry.get("catbox_sig") or ""),
        }

    def get_catbox_url(self, slug: str, sig: str = "") -> Optional[str]:
        entry = self._data.get(slug) or {}
        url = str(entry.get("catbox_url") or "").strip()
        if not url:
            return None
        if sig and str(entry.get("catbox_sig") or "") != sig:
            return None
        return url

    def set_catbox_url(self, slug: str, url: str, sig: str) -> None:
        entry = dict(self._data.get(slug) or {})
        entry["catbox_url"] = str(url).strip()
        entry["catbox_sig"] = str(sig)
        self._data[slug] = entry
        self._save()

    def clear_catbox_url(self, slug: str) -> None:
        entry = self._data.get(slug)
        if not entry or ("catbox_url" not in entry and "catbox_sig" not in entry):
            return
        entry = dict(entry)
        entry.pop("catbox_url", None)
        entry.pop("catbox_sig", None)
        self._data[slug] = entry
        self._save()

    def is_favorite(self, slug: str) -> bool:
        return bool((self._data.get(slug) or {}).get("favorite", False))

    def set_favorite(self, slug: str, favorite: bool) -> dict[str, Any]:
        entry = dict(self._data.get(slug) or {})
        entry["favorite"] = bool(favorite)
        self._data[slug] = entry
        self._save()
        return self.get(slug)

    def set_tags(self, slug: str, tags: list[str], notes: Optional[str] = None) -> dict[str, Any]:
        entry = dict(self._data.get(slug) or {})
        clean: list[str] = []
        for t in tags:
            val = " ".join(str(t or "").split())[:32]
            if val and val.lower() not in {x.lower() for x in clean}:
                clean.append(val)
        entry["tags"] = clean[:12]
        if notes is not None:
            entry["notes"] = str(notes)[:500]
        self._data[slug] = entry
        self._save()
        return self.get(slug)

    def set_notes(self, slug: str, notes: str) -> dict[str, Any]:
        entry = dict(self._data.get(slug) or {})
        entry["notes"] = str(notes)[:500]
        self._data[slug] = entry
        self._save()
        return self.get(slug)

    def favorite_slugs(self) -> set[str]:
        return {slug for slug, entry in self._data.items() if entry.get("favorite")}

    def set_audio_mix(self, slug: str, mix: dict[str, Any]) -> dict[str, Any]:
        entry = dict(self._data.get(slug) or {})
        entry["audio_mix"] = dict(mix)
        self._data[slug] = entry
        self._save()
        return self.get(slug)

    def on_clip_renamed(self, old_slug: str, new_slug: str) -> None:
        if old_slug == new_slug or old_slug not in self._data:
            return
        self._data[new_slug] = self._data.pop(old_slug)
        self._save()

    def on_clip_deleted(self, slug: str) -> None:
        if slug in self._data:
            self._data.pop(slug, None)
            self._save()


def select_clips_for_cleanup(
    clips: dict[str, Path],
    *,
    max_storage_gb: float = 0.0,
    max_clip_age_days: int = 0,
    protect_favorites: bool = True,
    metadata: Optional[ClipMetadataStore] = None,
    now: Optional[float] = None,
) -> list[str]:
    """Return ordered slugs to delete to satisfy storage quota & age limits.

    Pure decision logic so it can be unit-tested thoroughly without touching disk.
    """
    now_ts = time.time() if now is None else now
    entries: list[tuple[float, int, str, bool]] = []
    total_bytes = 0

    for slug, path in clips.items():
        try:
            st = path.stat()
        except OSError:
            continue
        fav = metadata.is_favorite(slug) if metadata else False
        total_bytes += st.st_size
        entries.append((st.st_mtime, st.st_size, slug, fav))

    # Oldest first
    entries.sort(key=lambda item: item[0])
    to_delete: list[str] = []
    deleted_set: set[str] = set()

    # 1. Age limit
    if max_clip_age_days and max_clip_age_days > 0:
        cutoff = now_ts - (max_clip_age_days * 86400.0)
        for mtime, size, slug, fav in entries:
            if protect_favorites and fav:
                continue
            if mtime < cutoff:
                to_delete.append(slug)
                deleted_set.add(slug)
                total_bytes -= size

    # 2. Size quota
    if max_storage_gb and max_storage_gb > 0:
        limit_bytes = int(max_storage_gb * 1024 * 1024 * 1024)
        for mtime, size, slug, fav in entries:
            if total_bytes <= limit_bytes:
                break
            if slug in deleted_set:
                continue
            if protect_favorites and fav:
                continue
            to_delete.append(slug)
            deleted_set.add(slug)
            total_bytes -= size

    return to_delete


async def enforce_storage_quota(
    clips: dict[str, Path],
    storage_cfg: Any,
    metadata: Optional[ClipMetadataStore],
    delete_clip_cb: Callable[[str], Coroutine[Any, Any, None]],
) -> list[str]:
    """Run auto-cleanup when enabled and delete clips exceeding quota."""
    if not storage_cfg or not getattr(storage_cfg, "auto_cleanup_enabled", False):
        return []
    victims = select_clips_for_cleanup(
        clips,
        max_storage_gb=float(getattr(storage_cfg, "max_storage_gb", 0.0) or 0.0),
        max_clip_age_days=int(getattr(storage_cfg, "max_clip_age_days", 0) or 0),
        protect_favorites=bool(getattr(storage_cfg, "protect_favorites", True)),
        metadata=metadata,
    )
    removed: list[str] = []
    for slug in victims:
        try:
            await delete_clip_cb(slug)
            removed.append(slug)
        except Exception as exc:
            log.warning("Auto-cleanup could not delete %s: %s", slug, exc)
    if removed:
        log.info("Storage auto-cleanup removed %d old clip(s)", len(removed))
    return removed


# ── External Audio / SFX Library (for Editor audio layering) ─────────────────

_SAFE_AUDIO_ID = re.compile(r"[^A-Za-z0-9._-]+")


def sanitize_audio_filename(name: str) -> Optional[str]:
    p = Path(name or "")
    ext = p.suffix.lower()
    if ext not in ALLOWED_AUDIO_EXTS:
        return None
    stem = _SAFE_AUDIO_ID.sub("-", p.stem.strip()).strip("-_.")[:64]
    if not stem:
        stem = f"audio-{int(time.time())}"
    return f"{stem}{ext}"


async def probe_audio_duration(path: Path) -> float:
    """Duration in seconds of an audio-only file via ffprobe."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffprobe", "-v", "error", "-show_entries", "format=duration",
            "-of", "csv=p=0", str(path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=10)
        if proc.returncode == 0 and out:
            val = float(out.decode(errors="replace").strip().splitlines()[0])
            return round(val, 3) if val > 0 else 0.0
    except Exception:
        pass
    meta = await probe_media(path)
    return float(meta.get("duration", 0.0)) if meta else 0.0


class AudioLibraryStore:
    """Stores user-imported music & sound effects for Editor audio tracks."""

    def __init__(self, directory: Optional[Path] = None) -> None:
        self.directory = directory or AUDIO_LIBRARY_DIR

    def _entries(self) -> list[Path]:
        if not self.directory.is_dir():
            return []
        files = [
            p for p in self.directory.iterdir()
            if p.is_file() and p.suffix.lower() in ALLOWED_AUDIO_EXTS and not p.name.startswith(".")
        ]
        files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        return files

    def resolve(self, asset_id: str) -> Optional[Path]:
        if not asset_id or "/" in asset_id or "\\" in asset_id or asset_id.startswith("."):
            return None
        cand = self.directory / asset_id
        if cand.is_file() and cand.suffix.lower() in ALLOWED_AUDIO_EXTS:
            return cand
        return None

    async def list_assets(self) -> list[dict[str, Any]]:
        assets: list[dict[str, Any]] = []
        for path in self._entries():
            try:
                st = path.stat()
            except OSError:
                continue
            dur = await probe_audio_duration(path)
            assets.append({
                "id": path.name,
                "name": path.stem,
                "ext": path.suffix.lower().lstrip("."),
                "size": st.st_size,
                "duration": dur,
                "url": f"/api/audio-library/{path.name}",
            })
        return assets

    async def save_upload(self, filename: str, data: bytes) -> dict[str, Any]:
        safe = sanitize_audio_filename(filename)
        if not safe:
            raise ValueError(
                f"Unsupported audio format. Allowed: {', '.join(sorted(ALLOWED_AUDIO_EXTS))}"
            )
        if not data:
            raise ValueError("Audio file is empty")
        self.directory.mkdir(parents=True, exist_ok=True)
        target = self.directory / safe
        if target.exists():
            stem, ext = target.stem, target.suffix
            n = 2
            while (self.directory / f"{stem}-{n}{ext}").exists():
                n += 1
            target = self.directory / f"{stem}-{n}{ext}"
        target.write_bytes(data)
        dur = await probe_audio_duration(target)
        return {
            "id": target.name,
            "name": target.stem,
            "ext": target.suffix.lower().lstrip("."),
            "size": len(data),
            "duration": dur,
            "url": f"/api/audio-library/{target.name}",
        }

    def delete(self, asset_id: str) -> bool:
        path = self.resolve(asset_id)
        if not path:
            return False
        path.unlink(missing_ok=True)
        return True
