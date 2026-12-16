"""In-app updates from the GitHub releases of FollowRec. No admin rights needed.

How an update runs:
1. check() asks the GitHub API for the latest release and compares its tag with __version__.
2. download() streams the release zip next to the app folder and checks its size and the
   SHA-256 digest GitHub publishes for it. extract() unpacks it, refusing unsafe paths.
3. launch_finisher() starts the NEW FollowRec.exe from that staging folder with
   --finish-update, and the running app exits.
4. finish_update() (in the new exe) waits for the old process to exit, renames the app folder
   to FollowRec.old, copies the new one into its place, starts it and exits. Any failure puts
   the old folder back and starts it again. The app path never changes, so shortcuts and
   taskbar pins keep working.
5. cleanup() (in the new app) deletes the staging and .old folders.

The handoff in step 3 is a contract between releases: keep --finish-update <app dir>
--wait-pid <pid> working in every future version.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
import zipfile
from pathlib import Path

from version import __version__

REPO = "TrashPanda55/FollowRec"
API_LATEST = f"https://api.github.com/repos/{REPO}/releases/latest"
# Testing only: point at a local copy of the release JSON. Downloads may then also come from
# http://127.0.0.1, but the size and SHA-256 checks still apply.
TEST_API = os.environ.get("FOLLOWREC_UPDATE_API", "")
RELEASES_PAGE = f"https://github.com/{REPO}/releases/latest"
ASSET_RE = re.compile(r"^FollowRec-v[\d.]+-win64\.zip$")
MAX_ZIP = 600 * 2**20
EXE = "FollowRec.exe"
STAGING = "FollowRec.update"  # sibling of the app folder: same drive, so renames are atomic
USER_AGENT = f"FollowRec/{__version__} (+https://github.com/{REPO})"
LOG = Path(os.environ.get("USERPROFILE", str(Path.home()))) / ".followrec" / "update.log"


class UpdateError(Exception):
    pass


def log(text: str) -> None:
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {text}\n")
    except OSError:
        pass


def parse_version(tag: str) -> tuple[int, ...]:
    """'v1.2.0' -> (1, 2, 0). Raises ValueError for anything else."""
    m = re.fullmatch(r"v?(\d+(?:\.\d+){0,3})", (tag or "").strip())
    if not m:
        raise ValueError(f"not a version: {tag!r}")
    return tuple(int(p) for p in m.group(1).split("."))


def is_newer(tag: str, current: str = __version__) -> bool:
    a, b = parse_version(tag), parse_version(current)
    n = max(len(a), len(b))
    return a + (0,) * (n - len(a)) > b + (0,) * (n - len(b))


def app_dir() -> Path | None:
    """The folder holding FollowRec.exe, or None when running from source."""
    if not getattr(sys, "frozen", False):
        return None
    return Path(sys.executable).resolve().parent


def can_install() -> str:
    """'' if this copy can update itself, else the reason it can't."""
    d = app_dir()
    if d is None:
        return "Running from source: update with git pull instead."
    if d.name.lower().endswith(".old") or d.parent.name == STAGING:
        return "This copy is mid-update."
    probe = d.parent / f".followrec-write-test-{os.getpid()}"
    try:
        probe.mkdir()
        probe.rmdir()
    except OSError:
        return f"Can't write to {d.parent}."
    return ""


def _get(url: str, timeout: float = 15, method: str = "GET"):
    req = urllib.request.Request(url, method=method,
                                 headers={"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"})
    return urllib.request.urlopen(req, timeout=timeout)  # system proxy and Windows certificate store


def release_info(data: dict) -> dict:
    """The parts of a GitHub release we use. Raises UpdateError if it has no usable zip."""
    tag = data.get("tag_name") or ""
    parse_version(tag)
    asset = next((a for a in data.get("assets") or [] if ASSET_RE.match(a.get("name", ""))), None)
    if data.get("draft") or data.get("prerelease"):
        raise UpdateError("latest release is a draft or prerelease")
    if not asset:
        raise UpdateError(f"release {tag} has no FollowRec zip")
    digest = asset.get("digest") or ""
    sha = digest[7:].lower() if digest.startswith("sha256:") else ""
    return {"version": tag.lstrip("v"), "tag": tag, "notes": (data.get("body") or "").strip(),
            "page": data.get("html_url") or RELEASES_PAGE, "url": asset.get("browser_download_url", ""),
            "name": asset["name"], "size": int(asset.get("size") or 0), "sha256": sha}


def parse_sha256_file(text: str) -> str:
    """'<64 hex>  FollowRec-v1.2.0-win64.zip' (sha256sum format) -> the hash, or ''."""
    word = (text.split() or [""])[0].lower()
    return word if re.fullmatch(r"[0-9a-f]{64}", word) else ""


def tag_from_url(url: str) -> str:
    """https://github.com/<repo>/releases/tag/v1.2.0 -> 'v1.2.0', else ''."""
    m = re.search(r"/releases/tag/(v?\d+(?:\.\d+){0,3})/?$", url or "")
    return m.group(1) if m else ""


def _latest_from_web() -> dict:
    """Same info without the API, whose anonymous limit (60 an hour per address) is soon used
    up behind a shared office address. /releases/latest redirects to the newest tag, release
    files have predictable URLs, and each release carries <zip>.sha256 beside the zip."""
    with _get(RELEASES_PAGE, method="HEAD") as r:
        tag = tag_from_url(r.geturl())
    if not tag:
        raise UpdateError("Couldn't find the latest release on GitHub.")
    name = f"FollowRec-{tag}-win64.zip"
    base = f"https://github.com/{REPO}/releases/download/{tag}/"
    try:
        with _get(base + name + ".sha256") as r:
            sha = parse_sha256_file(r.read(4096).decode("ascii", "replace"))
    except OSError:
        sha = ""  # download() refuses without a checksum
    try:
        with _get(base + name, method="HEAD") as r:
            size = int(r.headers.get("Content-Length") or 0)
    except (OSError, ValueError):
        size = 0
    return {"version": tag.lstrip("v"), "tag": tag, "notes": "",
            "page": f"https://github.com/{REPO}/releases/tag/{tag}", "url": base + name,
            "name": name, "size": size, "sha256": sha}


def check() -> dict:
    """Latest release info, plus 'newer': whether it beats this version. Raises on failure."""
    try:
        with _get(TEST_API or API_LATEST) as r:
            info = release_info(json.loads(r.read(2_000_000)))
    except (OSError, ValueError) as exc:
        if TEST_API:
            raise UpdateError(f"Test release info failed: {exc}") from exc
        log(f"API check failed ({exc}); trying the releases page")
        try:
            info = _latest_from_web()
        except OSError as exc2:
            raise UpdateError(f"Couldn't reach GitHub ({exc2.__class__.__name__}).") from exc2
    info["newer"] = is_newer(info["tag"])
    return info


def staging_dir(base: Path | None = None) -> Path:
    base = base or app_dir()
    return base.parent / STAGING


def download(info: dict, dest: Path, progress=lambda done, total: None, cancel=lambda: False) -> Path:
    """Download the release zip to dest/<name>, checking size and SHA-256. Returns the path."""
    if not re.fullmatch(r"[0-9a-f]{64}", info.get("sha256", "")):
        raise UpdateError("GitHub gave no checksum for this download, so it can't be verified.")
    local = TEST_API and info["url"].startswith("http://127.0.0.1:")
    if not (info["url"].startswith("https://") or local) or not 0 < info["size"] <= MAX_ZIP:
        raise UpdateError("The download looks wrong; update by hand from the release page.")
    dest.mkdir(parents=True, exist_ok=True)
    out = dest / info["name"]
    part = out.with_suffix(".part")
    h, done = hashlib.sha256(), 0
    try:
        with _get(info["url"], timeout=30) as r, part.open("wb") as f:
            while True:
                if cancel():
                    raise UpdateError("cancelled")
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                done += len(chunk)
                if done > info["size"]:
                    raise UpdateError("The download is bigger than GitHub said it would be.")
                h.update(chunk)
                f.write(chunk)
                progress(done, info["size"])
    except OSError as exc:
        part.unlink(missing_ok=True)
        raise UpdateError(f"Download failed ({exc.__class__.__name__}).") from exc
    except UpdateError:
        part.unlink(missing_ok=True)
        raise
    if done != info["size"] or h.hexdigest() != info["sha256"]:
        part.unlink(missing_ok=True)
        raise UpdateError("The download didn't match GitHub's checksum, so it wasn't installed.")
    part.replace(out)
    return out


def extract(zip_path: Path, dest: Path) -> Path:
    """Unpack the release zip into dest; returns dest/FollowRec, which must hold FollowRec.exe."""
    target = dest / "FollowRec"
    if target.exists():
        shutil.rmtree(target)
    root = dest.resolve()
    with zipfile.ZipFile(zip_path) as z:
        for m in z.infolist():
            name = m.filename.replace("\\", "/")
            p = (root / name).resolve()
            if not name.startswith("FollowRec/") or os.path.isabs(name) or ".." in name.split("/") \
                    or root not in p.parents:
                raise UpdateError(f"The zip has an unexpected file: {m.filename}")
        z.extractall(root)
    if not (target / EXE).is_file():
        raise UpdateError("The zip doesn't contain FollowRec.exe.")
    return target


def launch_finisher(new_dir: Path, app: Path) -> None:
    """Start the new exe to swap folders once this process exits."""
    flags = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    subprocess.Popen([str(new_dir / EXE), "--finish-update", str(app), "--wait-pid", str(os.getpid())],
                     cwd=str(new_dir.parent), creationflags=flags, close_fds=True)


# ------------------------------------------------------------------------- new exe side

def _wait_pid(pid: int, timeout: float) -> bool:
    import ctypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = ctypes.c_void_p
    h = k32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
    if not h:
        return True  # already gone
    try:
        return k32.WaitForSingleObject(ctypes.c_void_p(h), int(timeout * 1000)) == 0
    finally:
        k32.CloseHandle(ctypes.c_void_p(h))


def _retry(fn, attempts: int = 40, delay: float = 0.25):
    """Antivirus and the old process's last handles can hold files for a moment."""
    for i in range(attempts):
        try:
            return fn()
        except OSError:
            if i == attempts - 1:
                raise
            time.sleep(delay)


def _start(exe: Path, *args: str) -> None:
    subprocess.Popen([str(exe), *args], cwd=str(exe.parent), creationflags=0x00000008, close_fds=True)


def finish_update(app: Path, wait_pid: int) -> int:
    """Run by the new exe from the staging folder. Returns a process exit code."""
    new = Path(sys.executable).resolve().parent
    app = app.resolve()
    old = app.with_name(app.name + ".old")
    log(f"finish: {new} -> {app} (waiting for pid {wait_pid})")
    if new == app or new.parent != app.parent / STAGING:
        log("finish: refused, unexpected folders")
        return 3
    if not _wait_pid(wait_pid, 60):
        log("finish: old app still running after 60 s")
        _start(app / EXE, "--update-failed")
        return 4
    try:
        if old.exists():
            _retry(lambda: shutil.rmtree(old))
        _retry(lambda: app.rename(old))
    except OSError as exc:
        log(f"finish: couldn't move the old app aside: {exc!r}")
        _start(app / EXE, "--update-failed")
        return 5
    try:
        shutil.copytree(new, app)
    except OSError as exc:
        log(f"finish: copy failed, restoring: {exc!r}")
        try:
            if app.exists():
                _retry(lambda: shutil.rmtree(app))
            _retry(lambda: old.rename(app))
        except OSError as exc2:
            log(f"finish: RESTORE FAILED, the old app is at {old}: {exc2!r}")
            return 6
        _start(app / EXE, "--update-failed")
        return 5
    log("finish: done")
    _start(app / EXE, "--updated")
    return 0


def cleanup(app: Path | None = None) -> None:
    """Delete leftovers of a finished update. Safe to call on every start."""
    app = app or app_dir()
    if app is None:
        return
    for p in (app.with_name(app.name + ".old"), app.parent / STAGING):
        if p.exists():
            for _ in range(20):  # the finisher may still be exiting
                shutil.rmtree(p, ignore_errors=True)
                if not p.exists():
                    break
                time.sleep(1)
