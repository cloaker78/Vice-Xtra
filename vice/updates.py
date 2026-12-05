"""
Update check, is there a newer Vice release on GitHub?

Deliberately quiet: at most one request a day, nothing is shown unless the
release is strictly newer than what is installed, and every failure path is
silent. Only fetch_latest touches the network; the rest is pure so the
version comparison and the note summarising are testable without it.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path
from typing import Optional
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from . import __version__
from .runtime import actual_home_dir

log = logging.getLogger("vice.updates")

GITHUB_REPO = "cloaker78/Vice-Xtra"
RELEASES_URL = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
COMMITS_URL = f"https://api.github.com/repos/{GITHUB_REPO}/commits/main"
TARBALL_URL = f"https://github.com/{GITHUB_REPO}/archive/refs/heads/main.tar.gz"
RELEASE_PAGE = f"https://github.com/{GITHUB_REPO}"
CACHE_PATH = actual_home_dir() / ".local" / "share" / "vice" / "update.json"
INSTALLED_COMMIT_PATH = actual_home_dir() / ".local" / "share" / "vice" / "installed_commit.txt"
REPO_DIR_PATH = actual_home_dir() / ".local" / "share" / "vice" / "repo_dir.txt"

# Check every 6 hours (ETag makes repeat calls free against GitHub's 60/hr limit).
CHECK_INTERVAL = 6 * 60 * 60
NOTE_LIMIT = 3
NOTE_CHARS = 110

_VERSION_RE = re.compile(r"^\s*v?(\d+(?:\.\d+)*)")
# The release notes lead each item with a bold title: "- **Thing.** detail".
_BOLD_LEAD_RE = re.compile(r"^\s*[-*]\s+\*\*(.+?)\*\*")
_BULLET_RE = re.compile(r"^\s*[-*]\s+(.+)")
_MD_NOISE_RE = re.compile(r"[`*_]|\[(.+?)\]\(.+?\)")
# "(#121)" means nothing out of the context of the full release notes.
_ISSUE_REF_RE = re.compile(r"\s*\(#\d+\)")


def parse_version(text: str) -> Optional[tuple[int, ...]]:
    """Turn "v2.4.0" or "2.4" into a comparable tuple, or None."""
    match = _VERSION_RE.match(str(text or ""))
    if not match:
        return None
    return tuple(int(part) for part in match.group(1).split("."))


def is_newer(candidate: str, installed: str) -> bool:
    """Whether *candidate* is a release worth telling the user about.

    Equal, older and unparseable all return False, which is what keeps a
    development build (ahead of the newest tag) quiet.
    """
    new, have = parse_version(candidate), parse_version(installed)
    if new is None or have is None:
        return False
    return new > have


def summarize_notes(body: str, limit: int = NOTE_LIMIT) -> list[str]:
    """A few short lines from a release body, for the notice card."""
    leads: list[str] = []
    bullets: list[str] = []
    for raw in (body or "").splitlines():
        lead = _BOLD_LEAD_RE.match(raw)
        if lead:
            leads.append(lead.group(1))
            continue
        bullet = _BULLET_RE.match(raw)
        if bullet:
            bullets.append(bullet.group(1))
    lines = leads or bullets
    out = []
    for line in lines[:limit]:
        clean = _ISSUE_REF_RE.sub("", _MD_NOISE_RE.sub(r"\1", line)).strip().rstrip(".")
        if not clean:
            continue
        if len(clean) > NOTE_CHARS:
            clean = clean[:NOTE_CHARS].rsplit(" ", 1)[0] + "…"
        out.append(clean)
    return out


def fetch_latest(etag: Optional[str] = None, timeout: float = 8.0) -> Optional[dict]:
    """Latest published release, or None.

    None covers every uninteresting outcome: unchanged since the cached
    etag, a draft or prerelease, no network, a rate limit, malformed JSON.
    The caller never has to handle an exception.
    """
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": f"vice/{__version__}",
    }
    if etag:
        headers["If-None-Match"] = etag
    try:
        with urlopen(Request(RELEASES_URL, headers=headers), timeout=timeout) as resp:
            if getattr(resp, "status", 200) == 304:
                return None
            data = json.loads(resp.read().decode("utf-8"))
            new_etag = resp.headers.get("ETag")
    except Exception as exc:
        log.debug("Update check failed: %s", exc)
        return None

    if not isinstance(data, dict) or data.get("draft") or data.get("prerelease"):
        return None
    version = str(data.get("tag_name") or "").lstrip("vV")
    if not parse_version(version):
        return None
    return {
        "version": version,
        "url": data.get("html_url") or RELEASE_PAGE,
        "notes": summarize_notes(data.get("body") or ""),
        "etag": new_etag,
    }


class UpdateCache:
    """Last known release plus when it was fetched, so a restart does not
    mean another request."""

    def __init__(self, path: Optional[Path] = None) -> None:
        self.path = path or CACHE_PATH

    def load(self) -> dict:
        try:
            data = json.loads(self.path.read_text())
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def save(self, data: dict) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(data))
            tmp.replace(self.path)
        except OSError as exc:
            log.debug("Could not write the update cache: %s", exc)

    def stale(self, now: Optional[float] = None,
              interval: float = CHECK_INTERVAL) -> bool:
        checked = self.load().get("checked_at")
        if not isinstance(checked, (int, float)):
            return True
        return (now if now is not None else time.time()) - checked >= interval


def installed_repo_dir() -> Optional[Path]:
    """Return the local Vice-Xtra git checkout directory if known."""
    try:
        if REPO_DIR_PATH.exists():
            p = Path(REPO_DIR_PATH.read_text(encoding="utf-8").strip())
            if p.is_dir() and (p / ".git").exists():
                return p
    except OSError:
        pass
    pkg_root = Path(__file__).resolve().parent.parent
    if (pkg_root / ".git").exists():
        return pkg_root
    return None


def local_commit() -> Optional[str]:
    """Return the currently installed git commit SHA (full 40-char), or None."""
    try:
        if INSTALLED_COMMIT_PATH.exists():
            sha = INSTALLED_COMMIT_PATH.read_text(encoding="utf-8").strip()
            if re.fullmatch(r"[0-9a-fA-F]{7,40}", sha):
                return sha.lower()
    except OSError:
        pass
    repo = installed_repo_dir()
    if repo is not None:
        try:
            out = subprocess.check_output(
                ["git", "-C", str(repo), "rev-parse", "HEAD"],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=3,
            ).strip()
            if re.fullmatch(r"[0-9a-fA-F]{7,40}", out):
                return out.lower()
        except Exception:
            pass
    return None


def record_installed_commit(sha: str, repo_dir: Optional[Path] = None) -> None:
    try:
        INSTALLED_COMMIT_PATH.parent.mkdir(parents=True, exist_ok=True)
        if sha:
            INSTALLED_COMMIT_PATH.write_text(sha.strip().lower() + "\n", encoding="utf-8")
        if repo_dir is not None:
            REPO_DIR_PATH.write_text(str(repo_dir) + "\n", encoding="utf-8")
    except OSError as exc:
        log.debug("Could not record installed commit: %s", exc)


def fetch_latest_commit(etag: Optional[str] = None, timeout: float = 8.0) -> Optional[dict]:
    """Latest commit on cloaker78/Vice-Xtra `main`, or None."""
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": f"vice-xtra/{__version__}",
    }
    if etag:
        headers["If-None-Match"] = etag
    try:
        with urlopen(Request(COMMITS_URL, headers=headers), timeout=timeout) as resp:
            if getattr(resp, "status", 200) == 304:
                return None
            data = json.loads(resp.read().decode("utf-8"))
            new_etag = resp.headers.get("ETag")
    except Exception as exc:
        log.debug("Commit update check failed: %s", exc)
        return None
    if not isinstance(data, dict):
        return None
    sha = str(data.get("sha") or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{7,40}", sha):
        return None
    commit_obj = data.get("commit") if isinstance(data.get("commit"), dict) else {}
    raw_msg = str(commit_obj.get("message") or "").strip()
    first_line = raw_msg.splitlines()[0].strip() if raw_msg else f"Update {sha[:7]}"
    return {
        "version": f"{__version__}+{sha[:7]}",
        "commit": sha,
        "url": data.get("html_url") or f"https://github.com/{GITHUB_REPO}/commits/main",
        "notes": [first_line[:NOTE_CHARS]],
        "etag": new_etag,
        "kind": "commit",
    }


def available(
    cache: dict,
    installed: str = __version__,
    installed_commit: Optional[str] = None,
) -> Optional[dict]:
    """The payload the UI should be given, or None when there is nothing to
    report. Shape: {version, url, notes, [commit, kind]}."""
    if cache.get("kind") == "commit" and cache.get("commit"):
        remote_sha = str(cache["commit"]).strip().lower()
        cur_sha = (installed_commit if installed_commit is not None else local_commit()) or ""
        if cur_sha and remote_sha.startswith(cur_sha) or (cur_sha and cur_sha.startswith(remote_sha)):
            return None
        if not cur_sha:
            # Unknown local commit: avoid nagging unless user explicitly recorded one
            return None
        return {
            "version": str(cache.get("version") or f"{installed}+{remote_sha[:7]}"),
            "commit": remote_sha,
            "kind": "commit",
            "url": cache.get("url") or f"https://github.com/{GITHUB_REPO}/commits/main",
            "notes": list(cache.get("notes") or []),
            "can_auto_install": True,
        }
    version = str(cache.get("version") or "")
    if not is_newer(version, installed):
        return None
    return {
        "version": version,
        "url": cache.get("url") or RELEASE_PAGE,
        "notes": list(cache.get("notes") or []),
    }


def install_github_update(
    *,
    repo_dir: Optional[Path] = None,
    python_exe: Optional[str] = None,
    timeout: float = 180.0,
) -> dict:
    """Pull the latest Vice-Xtra from GitHub and reinstall into the active Python venv.

    Uses ``git pull --ff-only`` when a clean local checkout is present, otherwise
    downloads the ``main`` tarball directly from GitHub.
    """
    py = python_exe or sys.executable
    repo = repo_dir or installed_repo_dir()
    src_dir: Optional[Path] = None
    tmp_dir: Optional[Path] = None
    new_sha = ""

    try:
        if repo is not None and (repo / ".git").exists():
            # Pull only if working tree is clean so we never clobber local edits.
            status = subprocess.run(
                ["git", "-C", str(repo), "status", "--porcelain"],
                capture_output=True, text=True, timeout=10,
            )
            if status.returncode == 0 and not status.stdout.strip():
                pull = subprocess.run(
                    ["git", "-C", str(repo), "pull", "--ff-only", "origin", "main"],
                    capture_output=True, text=True, timeout=60,
                )
                if pull.returncode == 0:
                    src_dir = repo
                    head = subprocess.run(
                        ["git", "-C", str(repo), "rev-parse", "HEAD"],
                        capture_output=True, text=True, timeout=5,
                    )
                    if head.returncode == 0:
                        new_sha = head.stdout.strip().lower()

        if src_dir is None:
            tmp_dir = Path(tempfile.mkdtemp(prefix="vice_update_"))
            tar_path = tmp_dir / "main.tar.gz"
            req = Request(TARBALL_URL, headers={"User-Agent": f"vice-xtra/{__version__}"})
            with urlopen(req, timeout=45) as resp, open(tar_path, "wb") as out_f:
                shutil.copyfileobj(resp, out_f)
            with tarfile.open(tar_path, "r:gz") as tf:
                tf.extractall(tmp_dir, filter="data")
            extracted = [p for p in tmp_dir.iterdir() if p.is_dir()]
            if not extracted:
                raise RuntimeError("Downloaded GitHub archive was empty")
            src_dir = extracted[0]
            latest = fetch_latest_commit()
            if latest and latest.get("commit"):
                new_sha = str(latest["commit"])

        # Install into the running Python environment (skipping build isolation
        # when setuptools is already available, matching cachyos-setup.sh).
        has_sb = subprocess.run(
            [py, "-c", "import setuptools.build_meta"],
            capture_output=True, timeout=10,
        ).returncode == 0
        pip_cmd = [py, "-m", "pip", "install", "--no-deps"]
        if has_sb:
            pip_cmd.append("--no-build-isolation")
        pip_cmd.append(str(src_dir))
        res = subprocess.run(pip_cmd, capture_output=True, text=True, timeout=timeout)
        if res.returncode != 0:
            err = (res.stderr or res.stdout or "pip install failed").strip()[-400:]
            raise RuntimeError(f"Package install failed: {err}")

        if new_sha:
            record_installed_commit(new_sha, repo if src_dir == repo else None)
        return {
            "ok": True,
            "commit": new_sha[:7] if new_sha else "",
            "source": "git" if src_dir == repo else "tarball",
        }
    finally:
        if tmp_dir is not None:
            shutil.rmtree(tmp_dir, ignore_errors=True)
