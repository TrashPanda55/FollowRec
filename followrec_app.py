"""FollowRec desktop app: record, review and trim, then export a polished video.

The window is HTML (ui/) shown by pywebview in the WebView2 runtime that ships with
Windows 11. Python does all the work: capture and cursor tracking on the engine thread
(session.py), rendering on a render thread (polish.py). The page talks to Python through
pywebview's JS bridge (the Api class) and polls Api.poll() for status.

Accepts the console recorder's options where they make sense, for example
FollowRec.exe --hotkey ctrl+alt+f9. --duration N records N seconds without review, saves and
exits (used for testing). build.cmd turns this into FollowRec.exe.
"""
from __future__ import annotations

import ctypes
import datetime as dt
import json
import os
import queue
import re
import secrets
import shutil
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# A windowed exe has no console: make stray prints harmless before anything else runs.
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w")

import followrec as fr  # noqa: E402
import polish  # noqa: E402
import session  # noqa: E402
import shell_ui  # noqa: E402
import updater  # noqa: E402
from version import __version__  # noqa: E402

APP = "FollowRec"
DATA_DIR = Path(os.environ.get("USERPROFILE", str(Path.home()))) / ".followrec"
RESTORED_SIZE = (1080, 760)


def resource(name: str) -> Path:
    """Path to a bundled file, both from source and inside the PyInstaller bundle."""
    return Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent)) / name


def unblock_bundle(root: Path | None = None) -> int:
    """Remove the "downloaded from the internet" mark (the Zone.Identifier stream) from the
    app's own files. A zip extracted with Explorer passes the mark on to every file, and .NET
    then refuses to load Python.Runtime.dll, so the window can never open. Returns how many
    files were unblocked; only runs in the built app unless a folder is given."""
    if root is None:
        if not getattr(sys, "frozen", False):
            return 0
        root = Path(sys.executable).parent
    count = 0
    for dirpath, _, files in os.walk(root):
        for name in files:
            try:
                os.remove(os.path.join(dirpath, name) + ":Zone.Identifier")
                count += 1
            except OSError:
                pass  # no mark, or a file we can't change
    return count


# --------------------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------------------

DEFAULTS = {
    "effects": polish.Effects().to_dict(),
    "mic": False,
    "mic_device": "",
    "webcam": False,
    "webcam_index": 0,
    "review": True,
    "minimize": False,
    "monitor": "",  # "" follows the cursor, else a device name such as \\.\DISPLAY1
    "out_dir": str(fr.DEFAULT_OUT_DIR),
    "key_start": "ctrl+alt+r",  # start and stop on the same keys makes one toggle
    "key_stop": "ctrl+alt+r",
    "key_mute": "ctrl+alt+m",
    "countdown": 3,  # seconds shown on screen before recording starts; 0 = none
    "open_after_save": False,
    "tray_icon": True,
    "check_updates": True,  # look for a new GitHub release once a day
    "skip_version": "",  # "Skip this version" on the update banner
    "last_update_check": 0.0,
}

HOTKEY_NAMES = ("start", "stop", "mute")
HOTKEY_TITLES = {"start": "Start recording", "stop": "Stop recording", "mute": "Mute microphone"}
_MOD_ORDER = ("ctrl", "alt", "shift", "win")
_KEY_LABELS = {"pageup": "PgUp", "pagedown": "PgDn", "printscreen": "PrtSc", "scrolllock": "ScrLk",
               "delete": "Del", "insert": "Ins"}


def normalize_hotkey(spec: str) -> str:
    """'Alt + Ctrl+R' -> 'ctrl+alt+r'; '' stays '' (no shortcut). Raises ValueError."""
    spec = (spec or "").strip().lower()
    if not spec:
        return ""
    fr.parse_hotkey(spec)
    parts = [p.strip() for p in spec.split("+") if p.strip()]
    alias = {"control": "ctrl", "windows": "win"}
    mods = {alias.get(p, p) for p in parts[:-1]}
    return "+".join([m for m in _MOD_ORDER if m in mods] + [parts[-1]])


def hotkey_label(spec: str) -> str:
    """'ctrl+alt+f9' -> 'Ctrl+Alt+F9'."""
    out = []
    for p in (spec or "").split("+"):
        p = p.strip().lower()
        if not p:
            continue
        if p in _KEY_LABELS:
            out.append(_KEY_LABELS[p])
        elif len(p) == 1 or (p[0] == "f" and p[1:].isdigit()):
            out.append(p.upper())
        else:
            out.append(p.capitalize())
    return "+".join(out)


class Settings:
    def __init__(self, path: Path):
        self.path = path
        self.data = json.loads(json.dumps(DEFAULTS))
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
            for k in DEFAULTS:
                if k in saved:
                    self.data[k] = saved[k]
            self.data["effects"] = polish.Effects.from_dict({**DEFAULTS["effects"], **saved.get("effects", {})}).to_dict()
        except (OSError, ValueError, TypeError):
            pass

    def save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.data, indent=2), encoding="utf-8")
            tmp.replace(self.path)
        except OSError:
            pass

    def set(self, key: str, value) -> None:
        """key is 'mic' or 'effects.zoom'. Values are checked against the defaults' types."""
        if key.startswith("effects."):
            name = key.split(".", 1)[1]
            if name not in DEFAULTS["effects"]:
                raise ValueError(f"unknown setting {key}")
            default = DEFAULTS["effects"][name]
            value = coerce(value, default)
            if name == "zoom":
                value = min(3.0, max(1.2, value))
            elif name == "cursor_size":
                value = 0.0 if value <= 0 else min(3.0, max(0.75, value))  # 0 = automatic
            elif name == "background_style" and value not in polish.BACKGROUNDS:
                raise ValueError("unknown background")
            elif name == "webcam_corner" and value not in ("tl", "tr", "bl", "br"):
                raise ValueError("unknown corner")
            self.data["effects"][name] = value
        else:
            if key not in DEFAULTS or key == "effects":
                raise ValueError(f"unknown setting {key}")
            value = coerce(value, DEFAULTS[key])
            if key == "countdown":
                value = min(10, max(0, value))
            elif key.startswith("key_"):
                value = normalize_hotkey(value)
            self.data[key] = value
        self.save()


def coerce(value, default):
    if isinstance(default, bool):
        return bool(value)
    if isinstance(default, int):
        return int(value)
    if isinstance(default, float):
        return float(value)
    return str(value)


# --------------------------------------------------------------------------------------
# Local media server (the review player streams the session's screen.mp4 from here)
# --------------------------------------------------------------------------------------

class MediaServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, ui_dir: Path):
        super().__init__(("127.0.0.1", 0), MediaHandler)
        self.ui_dir = ui_dir.resolve()
        self.media: dict[str, Path] = {}  # token -> session folder
        self.thread = threading.Thread(target=self.serve_forever, daemon=True)
        self.thread.start()

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"

    def publish(self, folder: Path) -> str:
        token = secrets.token_urlsafe(16)
        self.media = {token: folder}  # only the session under review is reachable
        return token


class MediaHandler(BaseHTTPRequestHandler):
    TYPES = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
             ".js": "text/javascript; charset=utf-8", ".svg": "image/svg+xml",
             ".mp4": "video/mp4", ".ico": "image/x-icon", ".png": "image/png"}

    def log_message(self, *args) -> None:
        pass

    def resolve(self) -> Path | None:
        path = self.path.split("?", 1)[0]
        m = re.fullmatch(r"/ui/([A-Za-z0-9_.-]+)", path)
        if m:
            p = (self.server.ui_dir / m.group(1)).resolve()
            return p if p.parent == self.server.ui_dir and p.is_file() else None
        m = re.fullmatch(r"/media/([A-Za-z0-9_-]+)/(screen\.mp4|webcam\.mp4)", path)
        if m and m.group(1) in self.server.media:
            p = self.server.media[m.group(1)] / m.group(2)
            return p if p.is_file() else None
        return None

    def do_GET(self) -> None:
        p = self.resolve()
        if p is None:
            self.send_error(404)
            return
        size = p.stat().st_size
        start, end = 0, size - 1
        rng = self.headers.get("Range")
        m = re.fullmatch(r"bytes=(\d*)-(\d*)", rng or "")
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1))
                end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
            else:
                start = max(0, size - int(m.group(2)))
            if start > end:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.end_headers()
                return
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        else:
            self.send_response(200)
        self.send_header("Content-Type", self.TYPES.get(p.suffix, "application/octet-stream"))
        self.send_header("Content-Length", str(end - start + 1))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            with open(p, "rb") as f:
                f.seek(start)
                left = end - start + 1
                while left > 0:
                    chunk = f.read(min(256 * 1024, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass


# --------------------------------------------------------------------------------------
# Global shortcuts
# --------------------------------------------------------------------------------------

class Hotkeys(threading.Thread):
    """RegisterHotKey on one thread with a message loop. apply() swaps the whole set of
    shortcuts at once and reports which ones Windows refused."""

    WM_HOTKEY, WM_APPLY, WM_QUIT = 0x0312, 0x8001, 0x0012

    def __init__(self):
        super().__init__(daemon=True)
        self.ready = threading.Event()
        self._tid = 0
        self._pending: list = []
        self._actions: dict[int, object] = {}
        self._errors: dict[str, str] = {}
        self._done = threading.Event()
        self._lock = threading.Lock()

    def run(self) -> None:
        u32 = fr._user32
        self._tid = fr._kernel32.GetCurrentThreadId()
        msg = fr.wintypes.MSG()
        u32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)  # create this thread's queue
        self.ready.set()
        try:
            while u32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == self.WM_HOTKEY:
                    fn = self._actions.get(msg.wParam)
                    if fn:
                        try:
                            fn()
                        except Exception:
                            pass
                elif msg.message == self.WM_APPLY:
                    self._register()
        finally:
            self._unregister()

    def _register(self) -> None:
        with self._lock:
            bindings = list(self._pending)
        self._unregister()
        errors = {}
        for i, (mods, vk, names, fn) in enumerate(bindings, start=1):
            if fr._user32.RegisterHotKey(None, i, mods | fr.MOD_NOREPEAT, vk):
                self._actions[i] = fn
            else:
                err = ctypes.get_last_error()
                text = "Taken by another app" if err == 1409 else f"Windows refused it (error {err})"
                for n in names:
                    errors[n] = text
        self._errors = errors
        self._done.set()

    def _unregister(self) -> None:
        for i in list(self._actions):
            fr._user32.UnregisterHotKey(None, i)
        self._actions = {}

    def apply(self, bindings: list) -> dict:
        """bindings: [(mods, vk, names, callback)]. Returns {name: error} for refused ones."""
        self.ready.wait(2)
        with self._lock:
            self._pending = bindings
        self._done.clear()
        fr._user32.PostThreadMessageW(self._tid, self.WM_APPLY, 0, 0)
        self._done.wait(2)
        return dict(self._errors)

    def stop(self) -> None:
        if self._tid:
            fr._user32.PostThreadMessageW(self._tid, self.WM_QUIT, 0, 0)


# --------------------------------------------------------------------------------------
# Engine: capture and recording on one thread
# --------------------------------------------------------------------------------------

class Engine(threading.Thread):
    def __init__(self, ctrl: "Controller"):
        super().__init__(daemon=True)
        self.ctrl = ctrl
        self.commands: queue.Queue = queue.Queue()
        self.stop_recording = threading.Event()
        self.exe: str | None = None
        self.tracker: fr.CursorTracker | None = None

    def run(self) -> None:
        args = self.ctrl.args
        try:
            monitors = fr.enumerate_monitors()
            if not monitors:
                raise RuntimeError("no monitors found")
            self.exe = fr.ffmpeg_exe()
            self.tracker = fr.CursorTracker(monitors, args.debounce_ms / 1000.0, None)
            self.apply_lock(self.ctrl.settings.data["monitor"])
            capture = fr.Capture(args.backend, self.tracker, log=lambda _m: None,
                                 on_change=lambda mons, name: self.ctrl.on_displays(mons, name))
        except Exception as exc:
            self.ctrl.on_fatal(f"{type(exc).__name__}: {exc}")
            return
        self.tracker.start()
        cursor = fr.CursorRenderer()
        self.ctrl.on_displays(self.tracker.monitors, capture.name, first=True)
        try:
            while True:
                try:
                    cmd, payload = self.commands.get(timeout=0.5)
                except queue.Empty:
                    capture.ensure()  # pick up display changes while idle
                    continue
                if cmd == "quit":
                    break
                if cmd == "lock":
                    self.apply_lock(payload)
                    continue
                if cmd != "start":
                    continue
                self.stop_recording.clear()
                self.ctrl.on_started()
                try:
                    sess = session.record_session(
                        self.exe, capture, self.tracker, cursor, DATA_DIR, self.stop_recording.is_set,
                        fps=args.fps, hotkeys=self.ctrl.hotkey_combos,
                        mic_muted=lambda: self.ctrl.muted, status=self.ctrl.on_status,
                        log=lambda _m: None, **payload)
                    self.ctrl.on_recorded(sess)
                except Exception as exc:
                    self.ctrl.on_record_error(f"{type(exc).__name__}: {exc}")
        finally:
            self.tracker.stop()
            capture.close()

    def apply_lock(self, device: str) -> None:
        if self.tracker:
            self.tracker.locked_device = device or None
            self.tracker.reset()


# --------------------------------------------------------------------------------------
# Controller: the state machine behind the window
# --------------------------------------------------------------------------------------

class Controller:
    # starting -> ready -> (countdown ->) arming -> recording -> saving -> (review ->)
    # rendering -> ready
    def __init__(self, args, server: MediaServer):
        self.args, self.server = args, server
        self.settings = Settings(DATA_DIR / "settings.json")
        if args.out_dir != fr.DEFAULT_OUT_DIR:
            self.settings.data["out_dir"] = str(args.out_dir)
        if normalize_hotkey(args.hotkey) != DEFAULTS["key_start"]:  # --hotkey for this run only
            self.settings.data["key_start"] = self.settings.data["key_stop"] = normalize_hotkey(args.hotkey)
        self.lock = threading.RLock()
        self.state = "starting"
        self.status: dict = {}
        self.monitors: list[dict] = []
        self.backend = ""
        self.fatal = ""
        self.toasts: list[dict] = []
        self._toast_id = 0
        self.review: dict | None = None
        self.render_info: dict | None = None
        self.render_cancel = threading.Event()
        self.last_path: Path | None = self._find_last()
        self.close_after = False
        self.stop_pending = False
        self.window = None
        self.hotkeys = Hotkeys()
        self.hotkey_errors: dict[str, str] = {}
        self.hotkey_combos: list[tuple[int, int]] = []
        self.muted = False
        self.countdown_end: float | None = None
        self.shell = shell_ui.ShellUi(on_stop=self.stop_key, on_mute=self.toggle_mute,
                                      on_show=lambda: self.show_window())
        self._tray_key = None
        self.engine = Engine(self)
        self._title = ""
        self.update = {"state": "idle", "show": False}  # what the page sees
        self._update_info: dict | None = None  # full release info, download URL included
        self._update_cancel = threading.Event()

    # ---------------------------------------------------------------- helpers
    @property
    def out_dir(self) -> Path:
        return Path(self.settings.data["out_dir"])

    def _find_last(self) -> Path | None:
        try:
            files = sorted(self.out_dir.glob("FollowRec_*.mp4"), key=lambda p: p.stat().st_mtime)
            files = [f for f in files if not f.name.endswith(".part.mp4")]
            return files[-1] if files else None
        except OSError:
            return None

    def toast(self, text: str, kind: str = "info", action: str | None = None) -> None:
        with self.lock:
            self._toast_id += 1
            self.toasts.append({"id": self._toast_id, "text": text, "kind": kind, "action": action})

    def set_title(self, title: str) -> None:
        if self.window and title != self._title:
            self._title = title
            try:
                self.window.set_title(title)
            except Exception:
                pass

    def show_window(self) -> None:
        """Bring the window back, maximized (it opens maximized too)."""
        if not self.window:
            return
        try:
            self.window.show()
        except Exception:
            pass
        bring_to_front()

    def hotkey_bindings(self):
        """Settings -> [(mods, vk, names, callback)], plus {name: error} for unusable keys."""
        s = self.settings.data
        combos: dict[tuple[int, int], list[str]] = {}
        errors = {}
        for name in HOTKEY_NAMES:
            spec = s[f"key_{name}"]
            if not spec:
                continue
            try:
                combos.setdefault(fr.parse_hotkey(spec), []).append(name)
            except ValueError as exc:
                errors[name] = str(exc)
        out = []
        for (mods, vk), names in combos.items():
            if "start" in names and "stop" in names:
                fn = self.toggle
            elif "start" in names:
                fn = self.start_key
            elif "stop" in names:
                fn = self.stop_key
            else:
                fn = self.toggle_mute
            out.append((mods, vk, names, fn))
        return out, errors

    def apply_hotkeys(self, paused: bool = False) -> None:
        bindings, errors = self.hotkey_bindings()
        errors.update(self.hotkeys.apply([] if paused else bindings))
        with self.lock:
            self.hotkey_errors = {} if paused else errors
            self.hotkey_combos = [(m, v) for m, v, _, _ in bindings]

    def update_tray(self) -> None:
        """Show the notification-area icon while a recording is starting, running or saving."""
        with self.lock:
            s, st = self.settings.data, self.state
            show = bool(s["tray_icon"]) and st in ("countdown", "arming", "recording", "saving")
            tip = {"countdown": "FollowRec: starting soon", "arming": "FollowRec: starting",
                   "saving": "FollowRec: saving"}.get(st, "")
            if st == "recording":
                tip = f"FollowRec: recording {fr.fmt_time(self.status.get('elapsed', 0))}"
            if self.muted and st != "saving":
                tip += " (mic muted)"
            stop = hotkey_label(s["key_stop"])
            if st in ("countdown", "arming", "recording"):
                tip += f"\nClick{' or ' + stop if stop else ''} to stop"
            key = (show, tip, self.muted, bool(s["mic"]))
            if key == self._tray_key:
                return
            self._tray_key = key
        self.shell.tray(*key)

    def countdown_rect(self):
        """Monitor to show the countdown on: the locked one, else the one under the cursor."""
        t = self.engine.tracker
        mon = None
        if t and t.monitors:
            if t.locked_device:
                mon = next((m for m in t.monitors if m.device == t.locked_device), None)
            if mon is None:
                mon = fr.nearest_monitor(t.monitors, *(fr.get_cursor_pos() or (0, 0)))
        if mon is None:
            return (0, 0, 1920, 1080), 1.0
        return (mon.left, mon.top, mon.right, mon.bottom), mon.dpi / 96

    # ---------------------------------------------------------------- engine callbacks
    def on_displays(self, monitors, backend: str, first: bool = False) -> None:
        with self.lock:
            self.monitors = [{"device": m.device, "index": m.index, "primary": m.primary,
                              "label": f"Monitor {m.index}" + (" (main)" if m.primary else ""),
                              "size": f"{m.width}\u00d7{m.height}"} for m in monitors]
            self.backend = backend
            if first and self.state == "starting":
                self.state = "ready"
                if self.args.duration or self.args.start_now:
                    threading.Timer(0.3, self.toggle).start()
            elif not first:
                self.toast(f"Displays changed: {len(monitors)} monitor{'s' if len(monitors) != 1 else ''} found")

    def on_fatal(self, text: str) -> None:
        with self.lock:
            self.state, self.fatal = "fatal", text

    def on_started(self) -> None:
        """The engine took the start command; devices (mic, webcam) are still opening."""
        with self.lock:
            self.status = {"elapsed": 0, "monitor": "", "dropped": 0}
            if self.args.duration:
                self.close_after = True  # test mode: record, save, exit
            if (self.close_after and not self.args.duration) or self.stop_pending:
                self.engine.stop_recording.set()  # closed or stopped while starting

    def on_capturing(self) -> None:
        """The first frame is about to be grabbed: only now is it really recording."""
        with self.lock:
            if self.engine.stop_recording.is_set():
                self.state = "saving"
                return
            self.state = "recording"
        self.update_tray()
        if self.settings.data["minimize"] and self.window:
            try:
                self.window.minimize()
            except Exception:
                pass
        if self.args.duration:
            threading.Timer(self.args.duration, self.toggle).start()

    def on_status(self, info: dict) -> None:
        if info["phase"] == "started":
            self.on_capturing()
            return
        with self.lock:
            if info["phase"] == "recording":
                self.status = {"elapsed": info["elapsed"], "monitor": info["monitor"].label(),
                               "monitor_index": info["monitor"].index, "dropped": info["dropped"],
                               "mic_level": info.get("mic_level"), "webcam": info.get("webcam")}
                if self.state == "recording":
                    self.set_title(f"\u25cf REC {fr.fmt_time(info['elapsed'])} - {APP}")
            elif info["phase"] == "finalizing" and self.state == "recording":
                self.state = "saving"
        self.update_tray()

    def on_recorded(self, sess: Path) -> None:
        with self.lock:
            self.muted = False
        ev = polish.load_events(sess)
        for w in ev.get("warnings", []):
            self.toast(w, "warn")
        duration = ev["frames"] / ev["fps"]
        if ev["frames"] == 0:  # stopped while the mic or camera was still opening
            with self.lock:
                self.set_title(APP)
                self.state = "ready"
            self.update_tray()
            self.toast("Stopped before any video was captured, so nothing was saved.")
            self.finish_close_if_needed()
            return
        with self.lock:
            self.set_title(APP)
            if self.settings.data["review"] and not self.close_after and not self.args.duration:
                token = self.server.publish(sess)
                self.review = {"session": sess, "duration": duration, "fps": ev["fps"],
                               "url": f"{self.server.base}/media/{token}/screen.mp4",
                               "clicks": [round(c[0] / ev["fps"], 2) for c in ev["clicks"]],
                               "monitors": monitor_runs_for_ui(ev)}
                self.state = "review"
                review = True
            else:
                review = False
        self.update_tray()
        if review:
            self.show_window()
        else:
            self.start_render(sess, 0.0, None)

    def on_record_error(self, text: str) -> None:
        with self.lock:
            self.state = "ready"
            self.muted = False
            self.set_title(APP)
        self.update_tray()
        self.toast(f"Recording failed: {text}", "error")
        self.finish_close_if_needed()

    # ---------------------------------------------------------------- actions
    def toggle(self) -> None:
        with self.lock:
            if self.state == "ready":
                self.muted = False
                secs = self.settings.data["countdown"]
                if secs > 0 and not (self.args.duration or self.args.start_now):
                    self.state = "countdown"
                    self.countdown_end = time.monotonic() + secs
                    rect, scale = self.countdown_rect()
                    stop = hotkey_label(self.settings.data["key_stop"])
                    self.shell.start_countdown(secs, rect, scale, f"{stop} cancels" if stop else "",
                                               self._countdown_done)
                else:
                    self._arm()
            elif self.state == "countdown":
                self.state = "ready"
                self.countdown_end = None
                self.shell.cancel_countdown()
                self.toast("Countdown cancelled.")
            elif self.state == "recording":
                self.state = "saving"
                self.engine.stop_recording.set()
            elif self.state == "arming":
                # Stop pressed while the mic or camera is still opening: stop at the first frame.
                self.stop_pending = True
                self.engine.stop_recording.set()
            elif self.state == "review":
                self.toast("Export or discard this recording first.")
            elif self.state == "rendering":
                self.toast("Still saving the last recording. Try again when it finishes.")
        self.update_tray()

    def _arm(self) -> None:
        """Hand the start to the engine (call with the lock held)."""
        s = self.settings.data
        self.state = "arming"
        self.stop_pending = False
        self.engine.commands.put(("start", {
            "mic": s["mic"], "mic_device": s["mic_device"] or None,
            "webcam": s["webcam"], "webcam_index": s["webcam_index"]}))

    def _countdown_done(self) -> None:
        with self.lock:
            if self.state != "countdown":
                return
            self.countdown_end = None
            self._arm()
        self.update_tray()

    def start_key(self) -> None:
        if self.state == "ready":
            self.toggle()

    def stop_key(self) -> None:
        if self.state in ("countdown", "arming", "recording"):
            self.toggle()

    def toggle_mute(self) -> None:
        with self.lock:
            if not self.settings.data["mic"]:
                text = "Turn on the microphone to use mute."
            elif self.state not in ("countdown", "arming", "recording"):
                text = "Mute works while recording."
            else:
                self.muted = not self.muted
                text = "Microphone muted" if self.muted else "Microphone on"
        self.toast(text)
        self.update_tray()

    def start_render(self, sess: Path, start: float, end: float | None, copy: bool = False) -> None:
        stamp = sess.name
        out = self.out_dir / f"FollowRec_{stamp}.mp4"
        n = 2
        while out.exists():
            out = self.out_dir / f"FollowRec_{stamp}_{n}.mp4"
            n += 1
        effects = polish.Effects.from_dict(self.settings.data["effects"])
        with self.lock:
            self.state = "rendering"
            self.review = None
            self.server.media = {}
            self.render_cancel.clear()
            self.render_info = {"progress": 0.0, "started": time.monotonic(), "file": out.name}
        self.update_tray()
        threading.Thread(target=self._render, args=(sess, out, effects, start, end, copy), daemon=True).start()

    def _render(self, sess, out, effects, start, end, copy=False) -> None:
        def progress(frac):
            with self.lock:
                if self.render_info:
                    self.render_info["progress"] = frac
        try:
            path = polish.render(sess, out, effects, self.engine.exe, start, end, progress=progress,
                                 cancelled=self.render_cancel.is_set, log=lambda _m: None)
            if path:
                with self.lock:
                    self.last_path = path
                if not copy:
                    self.toast(f"Saved {path.name}", "success", action="show")
                elif copy_files_to_clipboard([path]):
                    self.toast(f"Saved and copied {path.name}. Paste it into a chat, an email or a folder.",
                               "success", action="show")
                else:
                    self.toast(f"Saved {path.name}, but couldn't copy it: another app is using the "
                               "clipboard. Try Copy last.", "error")
                if self.settings.data["open_after_save"] and not self.close_after:
                    import subprocess
                    subprocess.Popen(["explorer", "/select,", str(path)])
                session.prune_sessions(DATA_DIR, protect=sess)
            else:
                self.toast("Export cancelled. The recording is kept; nothing was saved.")
                with self.lock:
                    token = self.server.publish(sess)
                    ev = polish.load_events(sess)
                    self.review = {"session": sess, "duration": ev["frames"] / ev["fps"], "fps": ev["fps"],
                                   "url": f"{self.server.base}/media/{token}/screen.mp4",
                                   "clicks": [round(c[0] / ev["fps"], 2) for c in ev["clicks"]],
                                   "monitors": monitor_runs_for_ui(ev)}
                    self.state = "review"
                    self.render_info = None
                return
        except Exception as exc:
            self.toast(f"Export failed: {type(exc).__name__}: {exc}", "error")
        with self.lock:
            self.state = "ready"
            self.render_info = None
        self.finish_close_if_needed()

    def finish_close_if_needed(self) -> None:
        if self.close_after and self.window:
            threading.Thread(target=self.window.destroy, daemon=True).start()

    # ---------------------------------------------------------------- updates
    def startup_updates(self) -> None:
        """Background: tidy up after an update, report it, then the daily check."""
        if "--updated" in sys.argv:
            self.toast(f"Updated to FollowRec {__version__}.", "success")
        elif "--update-failed" in sys.argv:
            self.toast(f"The update didn't finish, so you're still on {__version__}. "
                       f"Details are in {updater.LOG}.", "error")
        updater.cleanup()
        time.sleep(4)
        s = self.settings.data
        due = time.time() - float(s.get("last_update_check") or 0) > 20 * 3600
        if s["check_updates"] and due and updater.app_dir() and not self.args.duration:
            self.check_updates(manual=False)

    def check_updates(self, manual: bool = True) -> None:
        with self.lock:
            if self.update["state"] in ("checking", "downloading", "installing"):
                return
            self.update = {**self.update, "state": "checking", "error": ""}
        try:
            info = updater.check()
        except (updater.UpdateError, ValueError) as exc:
            updater.log(f"check failed: {exc}")
            with self.lock:
                self.update = {"state": "error" if manual else "idle", "show": False, "error": str(exc)}
            return
        self.settings.data["last_update_check"] = time.time()
        self.settings.save()
        with self.lock:
            self._update_info = info
            if not info["newer"]:
                self.update = {"state": "current", "show": False, "checked": time.time()}
                return
            skipped = info["version"] == self.settings.data["skip_version"]
            self.update = {"state": "available", "show": manual or not skipped, "version": info["version"],
                           "notes": info["notes"][:4000], "page": info["page"],
                           "size_mb": round(info["size"] / 2**20), "blocked": updater.can_install()}

    def install_update(self) -> None:
        with self.lock:
            info = self._update_info
            if self.update["state"] != "available" or not info:
                return
            if self.state != "ready":
                self.toast("Finish what you're recording or saving, then update.")
                return
            reason = updater.can_install()
            if reason:
                self.toast(f"{reason} Opening the release page instead.")
                os.startfile(info["page"])
                return
            self._update_cancel.clear()
            self.update = {**self.update, "state": "downloading", "progress": 0.0}
        threading.Thread(target=self._install, args=(info,), daemon=True, name="update").start()

    def _install(self, info: dict) -> None:
        app = updater.app_dir()
        stage = updater.staging_dir(app)

        def progress(done, total):
            with self.lock:
                self.update["progress"] = done / total if total else 0.0
        try:
            zp = updater.download(info, stage, progress, self._update_cancel.is_set)
            with self.lock:
                self.update["state"] = "installing"
            new = updater.extract(zp, stage)
            zp.unlink(missing_ok=True)
            with self.lock:
                if self.state != "ready":  # a recording started meanwhile: try again later
                    raise updater.UpdateError("A recording started, so the update waits. Click Update again when done.")
                updater.log(f"install: {__version__} -> {info['version']}")
                updater.launch_finisher(new, app)
                self.state = "updating"
            self.toast(f"Restarting into FollowRec {info['version']}…")
            time.sleep(0.6)
            if self.window:
                self.window.destroy()
        except (updater.UpdateError, OSError) as exc:
            cancelled = self._update_cancel.is_set()
            updater.log(f"install failed: {exc!r}")
            shutil.rmtree(stage, ignore_errors=True)
            with self.lock:
                self.update = {**self.update, "state": "available", "show": not cancelled,
                               "error": "" if cancelled else str(exc)}

    def dismiss_update(self) -> None:
        with self.lock:
            if self.update["state"] == "downloading":
                self._update_cancel.set()
            self.update = {**self.update, "show": False, "error": ""}

    def skip_update(self) -> None:
        with self.lock:
            v = self.update.get("version", "")
            self.update = {**self.update, "show": False}
        if v:
            self.settings.set("skip_version", v)

    def on_closing(self) -> bool:
        """pywebview closing handler: False keeps the window open while we finish saving."""
        with self.lock:
            if self.state == "countdown":
                self.state = "ready"
                self.countdown_end = None
                self.shell.cancel_countdown()
            busy = self.state in ("arming", "recording", "saving", "review", "rendering")
            if not busy or self.close_after:
                return not busy or self.state == "fatal"
            self.close_after = True
            state = self.state
            if state == "arming":
                self.stop_pending = True
        if state in ("recording", "arming"):
            self.engine.stop_recording.set()
        elif state == "review":
            sess = self.review["session"]
            self.start_render(sess, 0.0, None)  # never lose a recording on close
        self.toast("Saving your recording, then closing.")
        return False


def monitor_runs_for_ui(ev: dict) -> list[dict]:
    """Monitor spans for the trim timeline: [{start, end, label}] in seconds."""
    fps, out = ev["fps"], []
    for i, m in enumerate(ev["frame_mon"]):
        label = ev["monitors"][m]["label"].split(" ")[0] if m >= 0 else "-"
        if out and out[-1]["m"] == m:
            out[-1]["end"] = (i + 1) / fps
        else:
            out.append({"m": m, "start": i / fps, "end": (i + 1) / fps, "label": label})
    return [{"start": round(o["start"], 3), "end": round(o["end"], 3), "label": o["label"]} for o in out]


# --------------------------------------------------------------------------------------
# JS bridge
# --------------------------------------------------------------------------------------

class Api:
    """Every public method is callable from the page as window.pywebview.api.<name>()."""

    def __init__(self, ctrl: Controller):
        self._c = ctrl

    def init(self) -> dict:
        c = self._c
        return {"settings": c.settings.data, "hotkeys": self._hotkeys(), "hotkey_errors": c.hotkey_errors,
                "hotkey_titles": HOTKEY_TITLES, "backgrounds": polish.BACKGROUNDS, "mics": session.list_microphones(),
                "last": c.last_path.name if c.last_path else "", "version": __version__,
                "can_update": updater.app_dir() is not None}

    def poll(self) -> dict:
        c = self._c
        with c.lock:
            toasts, c.toasts = c.toasts, []
            r = None
            if c.render_info:
                ri = c.render_info
                el = time.monotonic() - ri["started"]
                p = ri["progress"]
                r = {"progress": p, "file": ri["file"],
                     "eta": (el / p - el) if p > 0.03 else None}
            review = None
            if c.review:
                review = {k: v for k, v in c.review.items() if k != "session"}
            cd = None
            if c.state == "countdown" and c.countdown_end:
                cd = max(1, int(-(-(c.countdown_end - time.monotonic()) // 1)))
            return {"state": c.state, "status": c.status, "monitors": c.monitors,
                    "countdown": cd, "muted": c.muted, "hotkeys": self._hotkeys(),
                    "hotkey_errors": c.hotkey_errors,
                    "backend": c.backend, "fatal": c.fatal, "toasts": toasts, "render": r,
                    "review": review, "closing": c.close_after,
                    "last": c.last_path.name if c.last_path else "",
                    "out_dir": str(c.out_dir), "update": dict(c.update)}

    def _hotkeys(self) -> dict:
        s = self._c.settings.data
        return {n: hotkey_label(s[f"key_{n}"]) for n in HOTKEY_NAMES}

    def toggle(self) -> None:
        self._c.toggle()

    def toggle_mute(self) -> None:
        self._c.toggle_mute()

    def pause_hotkeys(self, paused: bool) -> None:
        """While the page records a new shortcut, so pressing the old one doesn't fire it."""
        self._c.apply_hotkeys(paused=bool(paused))

    def set_hotkey(self, name: str, spec: str) -> dict:
        c = self._c
        if name not in HOTKEY_NAMES:
            return {"ok": False, "error": "Unknown shortcut"}
        try:
            norm = normalize_hotkey(spec)
        except ValueError as exc:
            c.apply_hotkeys()
            return {"ok": False, "error": f"That shortcut won't work: {exc}"}
        s = c.settings.data
        for other in HOTKEY_NAMES:
            if norm and other != name and {name, other} != {"start", "stop"} and s[f"key_{other}"] == norm:
                c.apply_hotkeys()
                return {"ok": False, "error": f"{hotkey_label(norm)} is already the "
                                              f"{HOTKEY_TITLES[other].lower()} shortcut."}
        s[f"key_{name}"] = norm
        c.settings.save()
        c.apply_hotkeys()
        return {"ok": True, "settings": s, "hotkeys": self._hotkeys(), "hotkey_errors": c.hotkey_errors}

    def set(self, key: str, value) -> dict:
        c = self._c
        if key.startswith("key_"):
            return {"ok": False, "error": "Use set_hotkey for shortcuts"}
        try:
            c.settings.set(key, value)
        except (ValueError, TypeError) as exc:
            return {"ok": False, "error": str(exc)}
        if key == "monitor":
            c.engine.commands.put(("lock", c.settings.data["monitor"]))
        if key in ("tray_icon", "mic"):
            c.update_tray()
        return {"ok": True, "settings": c.settings.data}

    def export(self, start: float, end: float, copy: bool = False) -> None:
        c = self._c
        with c.lock:
            if c.state != "review" or not c.review:
                return
            sess, dur = c.review["session"], c.review["duration"]
        start = max(0.0, float(start))
        end = float(end)
        c.start_render(sess, start, None if end >= dur - 0.02 else end, bool(copy))
        c.show_window()

    def preview(self, with_sprites: bool = False) -> dict | None:
        """Effect plans for the session under review, so the player can draw the zoom, cursor,
        rings, shortcuts, background and webcam live. Called again when a setting that changes
        a plan (zoom, smoothing, idle hide) changes."""
        c = self._c
        with c.lock:
            if not c.review:
                return None
            sess, url = c.review["session"], c.review["url"]
            effects = polish.Effects.from_dict(c.settings.data["effects"])
        try:
            ev = polish.load_events(sess)
            out = {"plan": polish.preview_plan(ev, effects), "webcam": None}
            cam = ev.get("webcam")
            if cam and cam.get("file") == "webcam.mp4" and (sess / cam["file"]).exists():
                out["webcam"] = url.rsplit("/", 1)[0] + "/webcam.mp4"
            if with_sprites:
                out["sprites"] = polish.preview_sprites(polish.load_sprites(sess / "cursors.npz"))
            return out
        except Exception as exc:  # the plain video still plays; the export is unaffected
            return {"error": f"{type(exc).__name__}: {exc}"}

    def discard(self) -> None:
        c = self._c
        with c.lock:
            if c.state != "review":
                return
            c.review = None
            c.server.media = {}
            c.state = "ready"
        c.toast("Recording discarded.")
        c.show_window()

    def cancel_render(self) -> None:
        self._c.render_cancel.set()

    def open_folder(self) -> None:
        d = self._c.out_dir
        d.mkdir(parents=True, exist_ok=True)
        os.startfile(d)

    def show_last(self) -> None:
        p = self._c.last_path
        if p and p.exists():
            import subprocess
            subprocess.Popen(["explorer", "/select,", str(p)])
        else:
            self.open_folder()

    def copy_last(self) -> None:
        p = self._c.last_path
        if not (p and p.exists()):
            self._c.toast("There's no saved video to copy yet.")
        elif copy_files_to_clipboard([p]):
            self._c.toast(f"Copied {p.name}. Paste it into a chat, an email or a folder.", "success")
        else:
            self._c.toast("Couldn't copy the video: another app is using the clipboard. Try again.", "error")

    def play_last(self) -> None:
        p = self._c.last_path
        if p and p.exists():
            os.startfile(p)

    def choose_folder(self) -> dict:
        c = self._c
        import webview
        try:
            picked = c.window.create_file_dialog(webview.FileDialog.FOLDER, directory=str(c.out_dir))
        except Exception:
            picked = None
        if picked:
            c.settings.set("out_dir", picked[0])
            with c.lock:
                c.last_path = c._find_last()
        return {"settings": c.settings.data}

    def check_updates(self) -> None:
        threading.Thread(target=self._c.check_updates, daemon=True, name="update-check").start()

    def install_update(self) -> None:
        self._c.install_update()

    def dismiss_update(self) -> None:
        self._c.dismiss_update()

    def skip_update(self) -> None:
        self._c.skip_update()

    def open_release(self) -> None:
        os.startfile(self._c.update.get("page") or updater.RELEASES_PAGE)

    def refresh_mics(self) -> list:
        return session.list_microphones()


# --------------------------------------------------------------------------------------
# Window plumbing
# --------------------------------------------------------------------------------------

def _app_windows() -> list:
    """Top-level FollowRec windows: pywebview (WinForms) windows titled 'FollowRec' or
    '... - FollowRec'. Explorer windows on the FollowRec folder are skipped by class."""
    u32 = fr._user32
    found = []
    proc = ctypes.WINFUNCTYPE(fr.wintypes.BOOL, fr.wintypes.HWND, fr.wintypes.LPARAM)

    def cb(h, _):
        title, cls = ctypes.create_unicode_buffer(128), ctypes.create_unicode_buffer(128)
        u32.GetWindowTextW(h, title, 128)
        u32.GetClassNameW(h, cls, 128)
        if cls.value.startswith("WindowsForms10") and (title.value == APP or title.value.endswith(" - " + APP)):
            found.append(h)
        return True

    u32.EnumWindows(proc(cb), 0)
    return found


def _own_window():
    pid = os.getpid()
    for h in _app_windows():
        owner = fr.wintypes.DWORD()
        fr._user32.GetWindowThreadProcessId(h, ctypes.byref(owner))
        if owner.value == pid:
            return h
    return None


def _work_area(hmon):
    """(left, top, right, bottom) of a monitor's work area in physical pixels, and its scale."""
    mi = fr._MONITORINFOEXW()
    mi.cbSize = ctypes.sizeof(mi)
    fr._user32.GetMonitorInfoW(hmon, ctypes.byref(mi))
    dx, dy = ctypes.c_uint(96), ctypes.c_uint(96)
    try:
        ctypes.WinDLL("shcore").GetDpiForMonitor(fr.wintypes.HMONITOR(hmon), 0, ctypes.byref(dx), ctypes.byref(dy))
    except OSError:
        pass
    w = mi.rcWork
    return (w.left, w.top, w.right, w.bottom), dx.value / 96


def initial_size(size):
    """Logical window size that fits the primary monitor's work area (taskbar excluded)."""
    u32 = fr._user32
    u32.MonitorFromPoint.restype = fr.wintypes.HMONITOR
    (l, t, r, b), scale = _work_area(u32.MonitorFromPoint(fr.wintypes.POINT(0, 0), 1))
    return min(size[0], int((r - l) / scale) - 16), min(size[1], int((b - t) / scale) - 16)


def bring_to_front() -> None:
    pid = os.getpid()
    for h in _app_windows():
        owner = fr.wintypes.DWORD()
        fr._user32.GetWindowThreadProcessId(h, ctypes.byref(owner))
        if owner.value == pid:
            fr._user32.ShowWindow(h, 3)  # SW_SHOWMAXIMIZED
            fr._user32.SetForegroundWindow(h)


def copy_files_to_clipboard(paths: list[Path]) -> bool:
    """Put files on the clipboard the way File Explorer's Copy does (CF_HDROP), so they paste
    into Teams, Outlook, chat apps or a folder as the file itself. True if it worked."""
    import struct
    from ctypes import wintypes as wt

    u32 = ctypes.WinDLL("user32", use_last_error=True)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.GlobalAlloc.argtypes, k32.GlobalAlloc.restype = [wt.UINT, ctypes.c_size_t], wt.HGLOBAL
    k32.GlobalLock.argtypes, k32.GlobalLock.restype = [wt.HGLOBAL], ctypes.c_void_p
    k32.GlobalUnlock.argtypes = [wt.HGLOBAL]
    k32.GlobalFree.argtypes = [wt.HGLOBAL]
    u32.OpenClipboard.argtypes = [wt.HWND]
    u32.SetClipboardData.argtypes, u32.SetClipboardData.restype = [wt.UINT, wt.HANDLE], wt.HANDLE
    u32.RegisterClipboardFormatW.argtypes, u32.RegisterClipboardFormatW.restype = [wt.LPCWSTR], wt.UINT

    def global_bytes(data: bytes):
        h = k32.GlobalAlloc(0x0042, len(data))  # GMEM_MOVEABLE | GMEM_ZEROINIT
        if not h:
            return None
        ctypes.memmove(k32.GlobalLock(h), data, len(data))
        k32.GlobalUnlock(h)
        return h

    names = "".join(str(Path(p).resolve()) + "\0" for p in paths) + "\0"
    # DROPFILES: offset of the name list, drop point (unused), fNC, fWide = wide-char names
    drop = struct.pack("<IiiII", 20, 0, 0, 0, 1) + names.encode("utf-16-le")
    effect = struct.pack("<I", 1)  # DROPEFFECT_COPY: pasting in a folder copies, not moves

    for _ in range(10):  # another app may hold the clipboard for a moment
        if u32.OpenClipboard(None):
            break
        time.sleep(0.05)
    else:
        return False
    try:
        u32.EmptyClipboard()
        ok = False
        for fmt, data in ((15, drop), (u32.RegisterClipboardFormatW("Preferred DropEffect"), effect)):
            h = global_bytes(data)
            if h and u32.SetClipboardData(fmt, h):
                ok = ok or fmt == 15  # CF_HDROP; the clipboard owns the memory now
            elif h:
                k32.GlobalFree(h)
        return ok
    finally:
        u32.CloseClipboard()


def already_running() -> bool:
    """True if another FollowRec window is open; brings that window to the front."""
    k32, u32 = fr._kernel32, fr._user32
    k32.CreateMutexW.restype = fr.wintypes.HANDLE
    main.mutex = k32.CreateMutexW(None, False, "Local\\FollowRecApp")  # held until exit
    if ctypes.get_last_error() != 183:  # ERROR_ALREADY_EXISTS
        return False
    for h in _app_windows():
        u32.ShowWindow(h, 3)  # SW_SHOWMAXIMIZED
        u32.SetForegroundWindow(h)
        break
    return True


def error_box(text: str) -> None:
    fr._user32.MessageBoxW(None, text, APP, 0x10)


def main() -> int:
    if already_running():
        return 0
    parser = fr.build_parser()
    try:
        args, _ = parser.parse_known_args()
        fr.parse_hotkey(args.hotkey)
        if not 1 <= args.fps <= 120 or args.debounce_ms < 0:
            raise ValueError("--fps must be 1..120 and --debounce-ms >= 0")
    except (SystemExit, ValueError) as exc:
        error_box(f"Invalid options: {exc}\n\n{parser.format_usage()}")
        return 2

    unblock_bundle()  # before pywebview loads .NET
    fr.set_dpi_awareness()  # before any window exists, so capture coordinates are physical
    fr._winmm.timeBeginPeriod(1)
    import webview

    server = MediaServer(resource("ui"))
    ctrl = Controller(args, server)
    ctrl.hotkeys.start()
    ctrl.apply_hotkeys()
    ctrl.shell.start()
    ctrl.engine.start()

    width, height = initial_size(RESTORED_SIZE)  # the size it takes when un-maximized
    window = webview.create_window(
        APP, f"{server.base}/ui/index.html", js_api=Api(ctrl), width=width,
        height=height, min_size=(420, 560), background_color="#151519", text_select=False,
        maximized=True)
    ctrl.window = window
    window.events.closing += ctrl.on_closing
    threading.Thread(target=ctrl.startup_updates, daemon=True, name="update-start").start()
    try:
        webview.start(private_mode=True, icon=str(resource("followrec.ico")))
    finally:
        ctrl.hotkeys.stop()
        ctrl.shell.stop()
        ctrl.engine.stop_recording.set()
        ctrl.engine.commands.put(("quit", None))
        fr._winmm.timeEndPeriod(1)
    return 0


def finish_update_main() -> int:
    """FollowRec.exe --finish-update <app dir> --wait-pid <pid>: see updater.py."""
    argv = sys.argv
    try:
        app = Path(argv[argv.index("--finish-update") + 1])
        pid = int(argv[argv.index("--wait-pid") + 1])
    except (ValueError, IndexError):
        return 2
    return updater.finish_update(app, pid)


if __name__ == "__main__":
    code = finish_update_main() if "--finish-update" in sys.argv else main()
    # Recordings are finalized by now; skip teardown (dxcam COM objects can crash at exit).
    os._exit(code)
