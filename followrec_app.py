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

APP = "FollowRec"
DATA_DIR = Path(os.environ.get("USERPROFILE", str(Path.home()))) / ".followrec"
MAIN_SIZE = (460, 800)
REVIEW_SIZE = (1080, 760)


def resource(name: str) -> Path:
    """Path to a bundled file, both from source and inside the PyInstaller bundle."""
    return Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent)) / name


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
}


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
                value = min(3.0, max(0.75, value))
            elif name == "background_style" and value not in polish.BACKGROUNDS:
                raise ValueError("unknown background")
            elif name == "webcam_corner" and value not in ("tl", "tr", "bl", "br"):
                raise ValueError("unknown corner")
            self.data["effects"][name] = value
        else:
            if key not in DEFAULTS or key == "effects":
                raise ValueError(f"unknown setting {key}")
            self.data[key] = coerce(value, DEFAULTS[key])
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
        m = re.fullmatch(r"/media/([A-Za-z0-9_-]+)/(screen\.mp4)", path)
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
                        fps=args.fps, hotkey=self.ctrl.hotkey_spec, status=self.ctrl.on_status,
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
    # starting -> ready -> arming -> recording -> saving -> (review ->) rendering -> ready
    def __init__(self, args, hotkey_spec, server: MediaServer):
        self.args, self.hotkey_spec, self.server = args, hotkey_spec, server
        self.settings = Settings(DATA_DIR / "settings.json")
        if args.out_dir != fr.DEFAULT_OUT_DIR:
            self.settings.data["out_dir"] = str(args.out_dir)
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
        self.hotkey_error = ""
        self.engine = Engine(self)
        self._title = ""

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

    def show_window(self, size=None) -> None:
        if not self.window:
            return
        try:
            self.window.restore()
            if size and not fit_window(size):
                self.window.resize(*size)
            self.window.show()
        except Exception:
            pass
        bring_to_front()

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

    def on_recorded(self, sess: Path) -> None:
        ev = polish.load_events(sess)
        for w in ev.get("warnings", []):
            self.toast(w, "warn")
        duration = ev["frames"] / ev["fps"]
        if ev["frames"] == 0:  # stopped while the mic or camera was still opening
            with self.lock:
                self.set_title(APP)
                self.state = "ready"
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
        if review:
            self.show_window(REVIEW_SIZE)
        else:
            self.start_render(sess, 0.0, None)

    def on_record_error(self, text: str) -> None:
        with self.lock:
            self.state = "ready"
            self.set_title(APP)
        self.toast(f"Recording failed: {text}", "error")
        self.finish_close_if_needed()

    # ---------------------------------------------------------------- actions
    def toggle(self) -> None:
        with self.lock:
            if self.state == "ready":
                s = self.settings.data
                self.state = "arming"
                self.stop_pending = False
                self.engine.commands.put(("start", {
                    "mic": s["mic"], "mic_device": s["mic_device"] or None,
                    "webcam": s["webcam"], "webcam_index": s["webcam_index"]}))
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

    def start_render(self, sess: Path, start: float, end: float | None) -> None:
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
        threading.Thread(target=self._render, args=(sess, out, effects, start, end), daemon=True).start()

    def _render(self, sess, out, effects, start, end) -> None:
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
                self.toast(f"Saved {path.name}", "success", action="show")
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

    def on_closing(self) -> bool:
        """pywebview closing handler: False keeps the window open while we finish saving."""
        with self.lock:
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
        hotkey = "+".join(p.strip().capitalize() for p in c.args.hotkey.split("+"))
        return {"settings": c.settings.data, "hotkey": hotkey, "hotkey_error": c.hotkey_error,
                "backgrounds": polish.BACKGROUNDS, "mics": session.list_microphones(),
                "last": c.last_path.name if c.last_path else ""}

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
            return {"state": c.state, "status": c.status, "monitors": c.monitors,
                    "backend": c.backend, "fatal": c.fatal, "toasts": toasts, "render": r,
                    "review": review, "closing": c.close_after,
                    "last": c.last_path.name if c.last_path else "",
                    "out_dir": str(c.out_dir)}

    def toggle(self) -> None:
        self._c.toggle()

    def set(self, key: str, value) -> dict:
        c = self._c
        try:
            c.settings.set(key, value)
        except (ValueError, TypeError) as exc:
            return {"ok": False, "error": str(exc)}
        if key == "monitor":
            c.engine.commands.put(("lock", c.settings.data["monitor"]))
        return {"ok": True, "settings": c.settings.data}

    def export(self, start: float, end: float) -> None:
        c = self._c
        with c.lock:
            if c.state != "review" or not c.review:
                return
            sess, dur = c.review["session"], c.review["duration"]
        start = max(0.0, float(start))
        end = float(end)
        c.start_render(sess, start, None if end >= dur - 0.02 else end)
        c.show_window(MAIN_SIZE)

    def discard(self) -> None:
        c = self._c
        with c.lock:
            if c.state != "review":
                return
            c.review = None
            c.server.media = {}
            c.state = "ready"
        c.toast("Recording discarded.")
        c.show_window(MAIN_SIZE)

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


def fit_window(size) -> bool:
    """Resize our window to a logical size, shrunk to fit and moved inside its monitor's work
    area. Done in physical pixels with SetWindowPos so DPI scaling cannot push it off screen."""
    h = _own_window()
    if not h:
        return False
    u32 = fr._user32
    u32.MonitorFromWindow.restype = fr.wintypes.HMONITOR
    (l, t, r, b), scale = _work_area(u32.MonitorFromWindow(h, 2))
    w, hh = min(int(size[0] * scale), r - l), min(int(size[1] * scale), b - t)
    rect = fr.wintypes.RECT()
    u32.GetWindowRect(h, ctypes.byref(rect))
    x = min(max(rect.left, l), r - w)
    y = min(max(rect.top, t), b - hh)
    u32.SetWindowPos(h, None, x, y, w, hh, 0x0014)  # SWP_NOZORDER | SWP_NOACTIVATE
    return True


def bring_to_front() -> None:
    pid = os.getpid()
    for h in _app_windows():
        owner = fr.wintypes.DWORD()
        fr._user32.GetWindowThreadProcessId(h, ctypes.byref(owner))
        if owner.value == pid:
            fr._user32.ShowWindow(h, 9)  # SW_RESTORE
            fr._user32.SetForegroundWindow(h)


def already_running() -> bool:
    """True if another FollowRec window is open; brings that window to the front."""
    k32, u32 = fr._kernel32, fr._user32
    k32.CreateMutexW.restype = fr.wintypes.HANDLE
    main.mutex = k32.CreateMutexW(None, False, "Local\\FollowRecApp")  # held until exit
    if ctypes.get_last_error() != 183:  # ERROR_ALREADY_EXISTS
        return False
    for h in _app_windows():
        u32.ShowWindow(h, 9)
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
        hotkey_spec = fr.parse_hotkey(args.hotkey)
        if not 1 <= args.fps <= 120 or args.debounce_ms < 0:
            raise ValueError("--fps must be 1..120 and --debounce-ms >= 0")
    except (SystemExit, ValueError) as exc:
        error_box(f"Invalid options: {exc}\n\n{parser.format_usage()}")
        return 2

    fr.set_dpi_awareness()  # before any window exists, so capture coordinates are physical
    fr._winmm.timeBeginPeriod(1)
    import webview

    server = MediaServer(resource("ui"))
    ctrl = Controller(args, hotkey_spec, server)
    hotkey = fr.HotkeyListener(*hotkey_spec, ctrl.toggle)
    hotkey.start()
    hotkey.ready.wait(2)
    if hotkey.error:
        ctrl.hotkey_error = hotkey.error
    ctrl.engine.start()

    width, height = initial_size(MAIN_SIZE)
    window = webview.create_window(
        APP, f"{server.base}/ui/index.html", js_api=Api(ctrl), width=width,
        height=height, min_size=(420, 560), background_color="#151519", text_select=False)
    window.events.shown += lambda: fit_window((width, height))
    ctrl.window = window
    window.events.closing += ctrl.on_closing
    try:
        webview.start(private_mode=True, icon=str(resource("followrec.ico")))
    finally:
        hotkey.stop()
        ctrl.engine.stop_recording.set()
        ctrl.engine.commands.put(("quit", None))
        fr._winmm.timeEndPeriod(1)
    return 0


if __name__ == "__main__":
    code = main()
    # Recordings are finalized by now; skip teardown (dxcam COM objects can crash at exit).
    os._exit(code)
