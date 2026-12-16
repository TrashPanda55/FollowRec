"""FollowRec: record whichever monitor the mouse cursor is on, into one continuous MP4.

The recorder polls the cursor about 20 times a second. When the cursor has been on another
monitor for the debounce time (250 ms by default), it hard-cuts to that monitor. Every
frame is scaled to fit a fixed 1920x1080 H.264 MP4, letterboxed with black bars where the
aspect ratio differs, and the mouse cursor is drawn in.

Capture uses dxcam (DXGI Desktop Duplication) and falls back to mss (GDI). Encoding uses the
ffmpeg binary bundled with the imageio-ffmpeg package. Nothing needs admin rights.

    python followrec.py                  # wait for Ctrl+Alt+R to start and stop
    python followrec.py --list           # print detected monitors and exit
    python followrec.py --duration 5     # start now, record 5 seconds, exit
"""
from __future__ import annotations

import argparse
import ctypes
import datetime as dt
import os
import queue
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path

OUT_W, OUT_H = 1920, 1080
POLL_HZ = 20
DEFAULT_OUT_DIR = Path(os.environ.get("USERPROFILE", str(Path.home()))) / "Videos" / "FollowRec"

# This console recorder writes video only. The desktop app (followrec_app.py) records the
# microphone through session.py and muxes it in when it renders the final video (polish.py).


# --------------------------------------------------------------------------------------
# Pure logic (no Windows calls): monitor lookup, debounce, hotkey parsing, letterbox math.
# --------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Monitor:
    index: int  # 1-based, numbered left to right
    device: str  # for example \\.\DISPLAY1
    left: int
    top: int
    right: int
    bottom: int
    primary: bool = False
    dpi: int = 96

    @property
    def width(self) -> int:
        return self.right - self.left

    @property
    def height(self) -> int:
        return self.bottom - self.top

    def contains(self, x: int, y: int) -> bool:
        # Right and bottom edges are exclusive, as in Windows RECTs.
        return self.left <= x < self.right and self.top <= y < self.bottom

    def label(self) -> str:
        name = self.device.replace("\\\\.\\", "")
        extra = " primary" if self.primary else ""
        return f"#{self.index} {name} {self.width}x{self.height}{extra}"

    def describe(self) -> str:
        scale = round(self.dpi * 100 / 96)
        return (f"{self.label():<34} rect=({self.left},{self.top},{self.right},{self.bottom})"
                f"  dpi={self.dpi} ({scale}%)")


def monitor_at(monitors: list[Monitor], x: int, y: int) -> Monitor | None:
    """Return the monitor containing (x, y), or None if the point is in a gap."""
    for m in monitors:
        if m.contains(x, y):
            return m
    return None


def resolve_monitor(monitors: list[Monitor], x: int, y: int, last: Monitor | None) -> Monitor | None:
    """Like monitor_at, but a point in a gap between monitors keeps the last monitor."""
    return monitor_at(monitors, x, y) or last


def nearest_monitor(monitors: list[Monitor], x: int, y: int) -> Monitor:
    """The monitor containing (x, y), else the one whose rectangle is closest to it."""
    hit = monitor_at(monitors, x, y)
    if hit:
        return hit

    def dist2(m: Monitor) -> int:
        dx = max(m.left - x, 0, x - (m.right - 1))
        dy = max(m.top - y, 0, y - (m.bottom - 1))
        return dx * dx + dy * dy

    return min(monitors, key=dist2)


class Debouncer:
    """Switch to a new value only after it has been observed continuously for delay_s.

    update(None, ...) means "no information" (cursor in a gap) and changes nothing.
    """

    def __init__(self, initial, delay_s: float):
        self.active = initial
        self.delay_s = max(0.0, delay_s)
        self._candidate = None
        self._since = 0.0

    def update(self, observed, now: float):
        if observed is None:
            return self.active
        if observed == self.active:
            self._candidate = None
            return self.active
        if observed != self._candidate:
            self._candidate, self._since = observed, now
        if now - self._since >= self.delay_s:
            self.active, self._candidate = observed, None
        return self.active


MOD_ALT, MOD_CONTROL, MOD_SHIFT, MOD_WIN, MOD_NOREPEAT = 0x1, 0x2, 0x4, 0x8, 0x4000
_MODS = {"ctrl": MOD_CONTROL, "control": MOD_CONTROL, "alt": MOD_ALT, "shift": MOD_SHIFT,
         "win": MOD_WIN, "windows": MOD_WIN}
_NAMED_KEYS = {"space": 0x20, "pause": 0x13, "insert": 0x2D, "delete": 0x2E, "home": 0x24,
               "end": 0x23, "pageup": 0x21, "pagedown": 0x22, "scrolllock": 0x91,
               "printscreen": 0x2C}


def parse_hotkey(spec: str) -> tuple[int, int]:
    """Parse 'ctrl+alt+r' into (RegisterHotKey modifiers, virtual-key code)."""
    parts = [p.strip().lower() for p in spec.split("+") if p.strip()]
    if not parts:
        raise ValueError("empty hotkey")
    mods = 0
    for p in parts[:-1]:
        if p not in _MODS:
            raise ValueError(f"unknown modifier {p!r} (use ctrl, alt, shift, win)")
        mods |= _MODS[p]
    key = parts[-1]
    if len(key) == 1 and key.isalnum():
        vk = ord(key.upper())
    elif key.startswith("f") and key[1:].isdigit() and 1 <= int(key[1:]) <= 24:
        vk = 0x70 + int(key[1:]) - 1
    elif key in _NAMED_KEYS:
        vk = _NAMED_KEYS[key]
    else:
        raise ValueError(f"unknown key {key!r}")
    if mods == 0 and not key.startswith("f"):
        raise ValueError("add Ctrl, Alt, Shift or Win to a letter, digit or key like Space")
    return mods, vk


def letterbox_geometry(w: int, h: int, out_w: int = OUT_W, out_h: int = OUT_H):
    """Fit w x h inside out_w x out_h keeping aspect. Returns (new_w, new_h, x0, y0, scale)."""
    scale = min(out_w / w, out_h / h)
    nw, nh = min(out_w, round(w * scale)), min(out_h, round(h * scale))
    return nw, nh, (out_w - nw) // 2, (out_h - nh) // 2, scale


# --------------------------------------------------------------------------------------
# Windows plumbing (ctypes). Private WinDLL handles so we never clash with argtypes that
# dxcam or mss set on ctypes.windll.
# --------------------------------------------------------------------------------------

if sys.platform == "win32":
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _winmm = ctypes.WinDLL("winmm")


class _MONITORINFOEXW(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT),
                ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD),
                ("szDevice", wintypes.WCHAR * 32)]


class _CURSORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("flags", wintypes.DWORD),
                ("hCursor", wintypes.HANDLE), ("ptScreenPos", wintypes.POINT)]


class _ICONINFO(ctypes.Structure):
    _fields_ = [("fIcon", wintypes.BOOL), ("xHotspot", wintypes.DWORD),
                ("yHotspot", wintypes.DWORD), ("hbmMask", wintypes.HBITMAP),
                ("hbmColor", wintypes.HBITMAP)]


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG),
                ("biHeight", wintypes.LONG), ("biPlanes", wintypes.WORD),
                ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG),
                ("biYPelsPerMeter", wintypes.LONG), ("biClrUsed", wintypes.DWORD),
                ("biClrImportant", wintypes.DWORD)]


def set_dpi_awareness() -> str:
    """Make the process per-monitor DPI aware so all coordinates are physical pixels."""
    try:
        _user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
        _user32.SetProcessDpiAwarenessContext.argtypes = [wintypes.HANDLE]
        if _user32.SetProcessDpiAwarenessContext(wintypes.HANDLE(-4)):  # PER_MONITOR_AWARE_V2
            return "per-monitor v2"
    except AttributeError:
        pass
    try:
        if ctypes.WinDLL("shcore").SetProcessDpiAwareness(2) == 0:
            return "per-monitor"
    except OSError:
        pass
    _user32.SetProcessDPIAware()
    return "system (per-monitor unavailable)"


def enumerate_monitors() -> list[Monitor]:
    """EnumDisplayMonitors -> list of Monitor, numbered 1..n from left to right."""
    found = []
    proc_t = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HMONITOR, wintypes.HDC,
                                ctypes.POINTER(wintypes.RECT), wintypes.LPARAM)
    try:
        get_dpi = ctypes.WinDLL("shcore").GetDpiForMonitor
    except (OSError, AttributeError):
        get_dpi = None

    def callback(hmon, _hdc, _rect, _lparam):
        mi = _MONITORINFOEXW()
        mi.cbSize = ctypes.sizeof(mi)
        if _user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
            dpi = 96
            if get_dpi:
                dx, dy = wintypes.UINT(), wintypes.UINT()
                if get_dpi(hmon, 0, ctypes.byref(dx), ctypes.byref(dy)) == 0:
                    dpi = dx.value
            r = mi.rcMonitor
            found.append((r.left, r.top, r.right, r.bottom, mi.szDevice, bool(mi.dwFlags & 1), dpi))
        return True

    _user32.EnumDisplayMonitors.argtypes = [wintypes.HDC, ctypes.c_void_p, proc_t, wintypes.LPARAM]
    _user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(_MONITORINFOEXW)]
    if not _user32.EnumDisplayMonitors(None, None, proc_t(callback), 0):
        raise OSError(ctypes.get_last_error(), "EnumDisplayMonitors failed")
    found.sort(key=lambda f: (f[0], f[1]))
    return [Monitor(i + 1, dev, l, t, r, b, prim, dpi)
            for i, (l, t, r, b, dev, prim, dpi) in enumerate(found)]


def get_cursor_pos() -> tuple[int, int] | None:
    pt = wintypes.POINT()
    if not _user32.GetCursorPos(ctypes.byref(pt)):
        return None  # for example while the secure desktop (lock screen, UAC) is showing
    return pt.x, pt.y


class CursorRenderer:
    """Renders the current system cursor (real shape, cached per handle) onto output frames."""

    CANVAS = 128

    def __init__(self):
        import numpy as np
        self.np = np
        self._cache: dict[int, tuple | None] = {}
        u, g = _user32, _gdi32
        u.GetCursorInfo.argtypes = [ctypes.POINTER(_CURSORINFO)]
        u.GetIconInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ICONINFO)]
        u.GetDC.restype = wintypes.HDC
        u.GetDC.argtypes = [wintypes.HWND]
        u.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
        u.DrawIconEx.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int, wintypes.HANDLE,
                                 ctypes.c_int, ctypes.c_int, wintypes.UINT, wintypes.HBRUSH,
                                 wintypes.UINT]
        g.CreateCompatibleDC.restype = wintypes.HDC
        g.CreateCompatibleDC.argtypes = [wintypes.HDC]
        g.CreateDIBSection.restype = wintypes.HBITMAP
        g.CreateDIBSection.argtypes = [wintypes.HDC, ctypes.c_void_p, wintypes.UINT,
                                       ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE,
                                       wintypes.DWORD]
        g.SelectObject.restype = wintypes.HGDIOBJ
        g.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
        g.DeleteObject.argtypes = [wintypes.HGDIOBJ]
        g.DeleteDC.argtypes = [wintypes.HDC]

    def current(self):
        """(screen_x, screen_y, sprite) for the visible cursor, or None."""
        ci = _CURSORINFO()
        ci.cbSize = ctypes.sizeof(ci)
        if not _user32.GetCursorInfo(ctypes.byref(ci)) or not (ci.flags & 1) or not ci.hCursor:
            return None
        key = int(ci.hCursor)
        if key not in self._cache:
            try:
                self._cache[key] = self._render(ci.hCursor)
            except Exception:
                self._cache[key] = None
        sprite = self._cache[key] or self._fallback()
        return ci.ptScreenPos.x, ci.ptScreenPos.y, sprite

    def sample(self):
        """(screen_x, screen_y, shape_key) for the visible cursor, or None. The shape is
        rendered and cached on first sight; sprite(shape_key) returns it later."""
        ci = _CURSORINFO()
        ci.cbSize = ctypes.sizeof(ci)
        if not _user32.GetCursorInfo(ctypes.byref(ci)) or not (ci.flags & 1) or not ci.hCursor:
            return None
        key = int(ci.hCursor)
        if key not in self._cache:
            try:
                self._cache[key] = self._render(ci.hCursor)
            except Exception:
                self._cache[key] = None
        return ci.ptScreenPos.x, ci.ptScreenPos.y, key

    def sprite(self, key: int):
        return self._cache.get(key) or self._fallback()

    def _render(self, hcursor):
        np, n = self.np, self.CANVAS
        info = _ICONINFO()
        if not _user32.GetIconInfo(hcursor, ctypes.byref(info)):
            return None
        hot_x, hot_y = info.xHotspot, info.yHotspot
        for hbm in (info.hbmMask, info.hbmColor):
            if hbm:
                _gdi32.DeleteObject(hbm)
        screen = _user32.GetDC(None)
        mem = _gdi32.CreateCompatibleDC(screen)
        bmi = _BITMAPINFOHEADER(ctypes.sizeof(_BITMAPINFOHEADER), n, -n, 1, 32, 0, 0, 0, 0, 0, 0)
        bits = ctypes.c_void_p()
        hbmp = _gdi32.CreateDIBSection(mem, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
        try:
            if not hbmp:
                return None
            old = _gdi32.SelectObject(mem, hbmp)
            buf = (ctypes.c_ubyte * (n * n * 4)).from_address(bits.value)
            shots = []
            for bg in (0, 255):  # draw on black and on white to recover alpha and XOR pixels
                ctypes.memset(bits, bg, n * n * 4)
                _user32.DrawIconEx(mem, 0, 0, hcursor, 0, 0, 0, None, 0x0003)  # DI_NORMAL
                _gdi32.GdiFlush()
                shots.append(np.frombuffer(buf, np.uint8).reshape(n, n, 4)[:, :, :3].astype(np.float32))
            _gdi32.SelectObject(mem, old)
        finally:
            if hbmp:
                _gdi32.DeleteObject(hbmp)
            _gdi32.DeleteDC(mem)
            _user32.ReleaseDC(None, screen)
        on_black, on_white = shots
        diff = (on_white - on_black).mean(axis=2)
        invert = diff < -64  # XOR pixels (for example the text I-beam): invert what is below
        alpha = np.clip(1.0 - diff / 255.0, 0.0, 1.0)
        alpha[invert] = 0.0
        safe = np.where(alpha > 1e-3, alpha, 1.0)[:, :, None]
        color = np.clip(on_black / safe, 0, 255)
        visible = (alpha > 0.02) | invert
        ys, xs = np.nonzero(visible)
        if len(xs) == 0:
            return None
        y1, x1 = ys.max() + 1, xs.max() + 1  # crop right/bottom, keep hotspot origin
        return (color[:y1, :x1], alpha[:y1, :x1, None], invert[:y1, :x1], hot_x, hot_y)

    def _fallback(self):
        """A plain white arrow with a black outline, used if the real cursor can't be read."""
        if "arrow" not in self.__dict__:
            import cv2
            np = self.np
            img = np.zeros((24, 16), np.uint8)
            pts = np.array([[0, 0], [0, 17], [4, 13], [7, 20], [10, 19], [7, 12], [12, 12]], np.int32)
            cv2.fillPoly(img, [pts], 255)
            alpha = (img > 0).astype(np.float32)
            color = np.full((24, 16, 3), 255, np.float32)
            outline = cv2.dilate(img, np.ones((3, 3), np.uint8)) - img
            color[outline > 0] = 0
            alpha[outline > 0] = 1.0
            self.arrow = (color, alpha[:, :, None], np.zeros((24, 16), bool), 0, 0)
        return self.arrow

    @staticmethod
    def blend(canvas, sprite, x: int, y: int, clip) -> None:
        """Draw sprite with its hotspot at (x, y), limited to clip=(x0, y0, x1, y1)."""
        color, alpha, invert, hx, hy = sprite
        h, w = alpha.shape[:2]
        left, top = x - hx, y - hy
        cx0, cy0 = max(left, clip[0]), max(top, clip[1])
        cx1, cy1 = min(left + w, clip[2]), min(top + h, clip[3])
        if cx0 >= cx1 or cy0 >= cy1:
            return
        sx0, sy0 = cx0 - left, cy0 - top
        sx1, sy1 = sx0 + (cx1 - cx0), sy0 + (cy1 - cy0)
        roi = canvas[cy0:cy1, cx0:cx1]
        a = alpha[sy0:sy1, sx0:sx1]
        mixed = roi.astype("float32") * (1.0 - a) + color[sy0:sy1, sx0:sx1] * a
        inv = invert[sy0:sy1, sx0:sx1]
        mixed[inv] = 255.0 - mixed[inv]
        roi[:] = mixed.astype("uint8")


# --------------------------------------------------------------------------------------
# Capture backends
# --------------------------------------------------------------------------------------

class DxcamBackend:
    """DXGI Desktop Duplication through dxcam, one camera per monitor. Frames are BGR."""

    name = "dxcam"

    def __init__(self, monitors: list[Monitor], refresh: bool = False):
        import dxcam
        # The module-level factory dxcam.create() uses (DXFactory() again only logs a warning).
        factory = getattr(dxcam, "__factory", None) or dxcam.DXFactory()
        if refresh:
            # dxcam enumerates outputs once, at import. After a display change, drop every
            # camera and re-run that enumeration so new or moved monitors are found.
            factory.clean_up()
            type(factory)._camera_instances.clear()
            factory.__init__()
        where = {}
        for d, outputs in enumerate(factory.outputs):
            for o, out in enumerate(outputs):
                where[str(out.devicename)] = (d, o)
        self.cams = {}
        try:
            for m in monitors:
                if m.device not in where:
                    raise RuntimeError(f"dxcam has no output for {m.device}")
                d, o = where[m.device]
                cam = dxcam.create(device_idx=d, output_idx=o, output_color="BGR")
                if cam is None:
                    raise RuntimeError(f"dxcam.create returned None for {m.device}")
                self.cams[m.device] = cam
                if self._grab_retry(m) is None:
                    raise RuntimeError(f"no frame from {m.device} within 2 s")
        except Exception:
            self.close()
            raise

    def _grab_retry(self, m: Monitor, timeout: float = 2.0):
        end = time.perf_counter() + timeout
        while time.perf_counter() < end:
            frame = self.grab(m)
            if frame is not None:
                return frame
            time.sleep(0.02)
        return None

    def grab(self, m: Monitor):
        # new_frame_only=False returns dxcam's cached last frame when the screen is static.
        cam = self.cams.get(m.device)
        return cam.grab(new_frame_only=False) if cam else None

    def close(self) -> None:
        for cam in self.cams.values():
            try:
                cam.release()
            except Exception:
                pass
        self.cams = {}


class MssBackend:
    """GDI capture through mss. Must be used from the thread that created it."""

    name = "mss"

    def __init__(self, monitors: list[Monitor], refresh: bool = False):
        import mss
        import numpy as np
        self.np = np
        self.sct = getattr(mss, "MSS", None)() if hasattr(mss, "MSS") else mss.mss()
        for m in monitors:
            if self.grab(m) is None:
                raise RuntimeError(f"mss returned no frame for {m.device}")

    def grab(self, m: Monitor):
        shot = self.sct.grab({"left": m.left, "top": m.top, "width": m.width, "height": m.height})
        return self.np.asarray(shot)[:, :, :3]  # BGRA -> BGR view

    def close(self) -> None:
        self.sct.close()


def open_backend(choice: str, monitors: list[Monitor], log=print, refresh: bool = False):
    errors = []
    for name, cls in (("dxcam", DxcamBackend), ("mss", MssBackend)):
        if choice not in ("auto", name):
            continue
        try:
            return cls(monitors, refresh)
        except Exception as exc:  # report and try the next backend
            errors.append(f"{name}: {type(exc).__name__}: {exc}")
            if choice == "auto":
                log(f"  {name} unavailable ({exc}); trying the next backend")
    raise RuntimeError("no capture backend could start:\n  " + "\n  ".join(errors))


# --------------------------------------------------------------------------------------
# Encoder
# --------------------------------------------------------------------------------------

# ffmpeg never gets a console window of its own (matters when running as a windowed exe).
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def ffmpeg_exe() -> str:
    import imageio_ffmpeg
    exe = imageio_ffmpeg.get_ffmpeg_exe()
    probe = subprocess.run([exe, "-hide_banner", "-encoders"], capture_output=True, text=True,
                           timeout=30, stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
    if "libx264" not in probe.stdout:
        raise RuntimeError(f"{exe} has no libx264 encoder")
    return exe


class FFmpegWriter:
    """Pipes raw BGR frames to ffmpeg (libx264) from a writer thread."""

    def __init__(self, exe: str, path: Path, fps: int, crf: int, preset: str,
                 size: tuple[int, int] = (OUT_W, OUT_H), audio: dict | None = None,
                 extra: tuple = ()):
        """audio, if given: {"path": wav, "seek": s, "delay": s}. The track is padded or cut
        to the video's length, delayed by "delay" seconds after skipping "seek" seconds."""
        self.path = path
        cmd = [exe, "-hide_banner", "-loglevel", "error", "-y",
               "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{size[0]}x{size[1]}",
               "-framerate", str(fps), "-i", "-"]
        if audio:
            if audio.get("seek", 0) > 0:
                cmd += ["-ss", f"{audio['seek']:.3f}"]
            cmd += ["-i", str(audio["path"]), "-map", "0:v", "-map", "1:a"]
            delay_ms = max(0, round(audio.get("delay", 0) * 1000))
            cmd += ["-af", (f"adelay={delay_ms}:all=1," if delay_ms else "") + "apad",
                    "-shortest", "-c:a", "aac", "-b:a", "160k"]
        else:
            cmd += ["-an"]
        cmd += ["-c:v", "libx264", "-preset", preset, "-crf", str(crf), *extra,
                "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(path)]
        # New process group: a console Ctrl+C reaches only us, so we can finalize cleanly.
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | _NO_WINDOW
        self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.PIPE, creationflags=flags)
        self.stderr_tail: deque[str] = deque(maxlen=20)
        self._err_thread = threading.Thread(target=self._drain_stderr, daemon=True)
        self._err_thread.start()
        self.error: str | None = None
        self.q: queue.Queue = queue.Queue(maxsize=8)
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        time.sleep(0.2)
        if self.proc.poll() is not None:
            self._err_thread.join(1)
            raise RuntimeError("ffmpeg exited at startup: " + self.stderr_text())

    def _drain_stderr(self) -> None:
        for line in iter(self.proc.stderr.readline, b""):
            self.stderr_tail.append(line.decode("utf-8", "replace").rstrip())

    def stderr_text(self) -> str:
        return " | ".join(self.stderr_tail) or f"exit code {self.proc.returncode}"

    def _run(self) -> None:
        while True:
            frame = self.q.get()
            if frame is None:
                return
            try:
                self.proc.stdin.write(frame.data)
            except (BrokenPipeError, OSError) as exc:
                self.error = f"ffmpeg pipe closed ({exc}): {self.stderr_text()}"
                return

    def write(self, frame) -> None:
        while self.error is None:
            try:
                self.q.put(frame, timeout=0.5)
                return
            except queue.Full:
                continue
        raise RuntimeError(self.error)

    def close(self) -> int:
        """Flush, close stdin so ffmpeg writes the moov atom, and wait for it."""
        if self.error is None:
            self.q.put(None)
        self._thread.join(30)
        try:
            self.proc.stdin.close()
        except OSError:
            pass
        try:
            rc = self.proc.wait(timeout=120)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            rc = self.proc.wait()
        self._err_thread.join(2)
        return rc


# --------------------------------------------------------------------------------------
# Threads: cursor tracking and global hotkey
# --------------------------------------------------------------------------------------

def layout_signature(monitors: list[Monitor]) -> tuple:
    return tuple((m.device, m.left, m.top, m.right, m.bottom) for m in monitors)


class CursorTracker(threading.Thread):
    """Polls GetCursorPos at POLL_HZ and maintains the debounced active monitor.

    Also re-reads the monitor layout every LAYOUT_CHECK_S, so monitors that are plugged in,
    woken up or rearranged after startup are followed. layout_version counts the changes.
    Monitors are tracked by device name, which stays stable when the numbering shifts.
    """

    LAYOUT_CHECK_S = 2.0

    def __init__(self, monitors: list[Monitor], debounce_s: float, locked: Monitor | None,
                 enumerate_fn=None, cursor_fn=None):
        super().__init__(daemon=True)
        self.monitors, self.debounce_s = monitors, debounce_s
        self.locked_device = locked.device if locked else None
        self.layout_version = 0
        self._enumerate = enumerate_fn or enumerate_monitors
        self._cursor = cursor_fn or get_cursor_pos
        self._lock = threading.Lock()
        self._stop_evt = threading.Event()
        self._recheck = threading.Event()
        self.reset()

    def _start_device(self, monitors: list[Monitor]) -> str:
        if self.locked_device and any(m.device == self.locked_device for m in monitors):
            return self.locked_device
        return nearest_monitor(monitors, *(self._cursor() or (0, 0))).device

    def reset(self) -> None:
        """Start a recording on the monitor the cursor is on now, with no debounce delay."""
        with self._lock:
            self._debouncer = Debouncer(self._start_device(self.monitors), self.debounce_s)

    @property
    def active(self) -> Monitor:
        with self._lock:
            device, monitors = self._debouncer.active, self.monitors
        return next((m for m in monitors if m.device == device), monitors[0])

    def is_locked(self) -> bool:
        return self.locked_device is not None and any(
            m.device == self.locked_device for m in self.monitors)

    def check_layout(self) -> bool:
        """Re-enumerate monitors; adopt the new layout if it changed. Returns True on change."""
        try:
            new = self._enumerate()
        except OSError:
            return False
        if not new or layout_signature(new) == layout_signature(self.monitors):
            return False
        with self._lock:
            self.monitors = new
            self._debouncer = Debouncer(self._start_device(new), self.debounce_s)
            self.layout_version += 1
        return True

    def request_layout_check(self) -> None:
        """Ask for a layout check on the next poll (for example after a capture error)."""
        self._recheck.set()

    def poll_once(self, now: float) -> None:
        if self.is_locked():
            return
        pos = self._cursor()
        if pos is None:
            return
        with self._lock:
            hit = monitor_at(self.monitors, *pos)  # None in a gap: keep the last monitor
            self._debouncer.update(hit.device if hit else None, now)

    def run(self) -> None:
        period = 1.0 / POLL_HZ
        next_check = time.monotonic() + self.LAYOUT_CHECK_S
        while not self._stop_evt.wait(period):
            if self._recheck.is_set() or time.monotonic() >= next_check:
                self._recheck.clear()
                next_check = time.monotonic() + self.LAYOUT_CHECK_S
                self.check_layout()
            self.poll_once(time.perf_counter())

    def stop(self) -> None:
        self._stop_evt.set()


class Capture:
    """The capture backend for the tracker's current layout; rebuilt when the layout changes.

    Use it only from one thread (mss needs that). grab() never raises: on a capture error it
    asks the tracker to re-check the layout and returns None, so the last frame is repeated.
    """

    RETRY_S = 1.0

    def __init__(self, choice: str, tracker: CursorTracker, log=print, on_change=None):
        self.choice, self.tracker, self.log, self.on_change = choice, tracker, log, on_change
        self.backend = None
        self.version = -1
        self._broken = False
        self._next_try = 0.0
        self.ensure(raise_errors=True)

    @property
    def name(self) -> str:
        return self.backend.name if self.backend else "none"

    def ensure(self, raise_errors: bool = False) -> None:
        if (not self._broken and self.backend is not None
                and self.version == self.tracker.layout_version):
            return
        if not raise_errors and time.monotonic() < self._next_try:
            return
        version, monitors = self.tracker.layout_version, self.tracker.monitors
        rebuilding = self.version != -1
        if self.backend is not None:
            self.backend.close()
            self.backend = None
        try:
            self.backend = open_backend(self.choice, monitors, self.log, refresh=rebuilding)
        except Exception as exc:
            self._next_try = time.monotonic() + self.RETRY_S
            if raise_errors:
                raise
            self.log(f"Capture restart failed, retrying: {exc}")
            return
        self.version, self._broken = version, False
        if rebuilding:
            self.log("Displays changed: " + ", ".join(m.label() for m in monitors))
            if self.on_change:
                self.on_change(monitors, self.backend.name)

    def grab(self, mon: Monitor):
        self.ensure()
        if self.backend is None:
            return None
        try:
            return self.backend.grab(mon)
        except Exception:
            self._broken = True  # rebuild on the next grab, even if the layout is the same
            self.tracker.request_layout_check()
            return None

    def close(self) -> None:
        if self.backend is not None:
            self.backend.close()
            self.backend = None


class HotkeyListener(threading.Thread):
    """RegisterHotKey on its own thread with a message loop; calls on_press for WM_HOTKEY."""

    WM_HOTKEY, WM_QUIT = 0x0312, 0x0012

    def __init__(self, mods: int, vk: int, on_press):
        super().__init__(daemon=True)
        self.mods, self.vk, self.on_press = mods, vk, on_press
        self.ready = threading.Event()
        self.error: str | None = None
        self._tid = 0

    def run(self) -> None:
        self._tid = _kernel32.GetCurrentThreadId()
        if not _user32.RegisterHotKey(None, 1, self.mods | MOD_NOREPEAT, self.vk):
            err = ctypes.get_last_error()
            self.error = (f"RegisterHotKey failed (error {err}"
                          + (", already registered by another app" if err == 1409 else "") + ")")
            self.ready.set()
            return
        self.ready.set()
        msg = wintypes.MSG()
        try:
            while _user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == self.WM_HOTKEY:
                    self.on_press()
        finally:
            _user32.UnregisterHotKey(None, 1)

    def stop(self) -> None:
        if self._tid:
            _user32.PostThreadMessageW(self._tid, self.WM_QUIT, 0, 0)


# --------------------------------------------------------------------------------------
# Recording
# --------------------------------------------------------------------------------------

class Compositor:
    """Letterboxes a monitor frame into a fresh 1920x1080 BGR canvas and draws the cursor."""

    def __init__(self, cursor: CursorRenderer | None):
        import cv2
        import numpy as np
        self.cv2, self.np, self.cursor = cv2, np, cursor

    def compose(self, frame, mon: Monitor):
        np, cv2 = self.np, self.cv2
        h, w = frame.shape[:2]
        nw, nh, x0, y0, scale = letterbox_geometry(w, h)
        canvas = np.zeros((OUT_H, OUT_W, 3), np.uint8)
        if (nw, nh) == (w, h):
            canvas[y0:y0 + nh, x0:x0 + nw] = frame
        else:
            interp = cv2.INTER_AREA if scale < 1 else cv2.INTER_LINEAR
            canvas[y0:y0 + nh, x0:x0 + nw] = cv2.resize(frame, (nw, nh), interpolation=interp)
        if self.cursor:
            cur = self.cursor.current()
            if cur:
                sx, sy, sprite = cur
                # Map screen -> frame pixels (frame may differ from rect, e.g. rotated) -> canvas.
                fx = (sx - mon.left) * w / mon.width
                fy = (sy - mon.top) * h / mon.height
                ox, oy = x0 + int(fx * scale), y0 + int(fy * scale)
                CursorRenderer.blend(canvas, sprite, ox, oy, (x0, y0, x0 + nw, y0 + nh))
        return canvas


def fmt_time(seconds: float) -> str:
    s = int(seconds)
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


def console_status(info: dict) -> None:
    """Default status sink for record(): one rewriting console line."""
    if info["phase"] == "recording":
        line = (f"[REC] {info['monitor'].label():<30} {fmt_time(info['elapsed'])}  "
                f"frames {info['frames']}  dropped {info['dropped']}")
        sys.stdout.write("\r" + line.ljust(78))
        sys.stdout.flush()
    elif info["phase"] == "finalizing":
        sys.stdout.write("\n")
        print("Finalizing MP4...")


def record(args, exe, capture: Capture, tracker: CursorTracker, compositor: Compositor,
           stop_requested, status=console_status, log=print) -> Path:
    """Record until stop_requested() or args.duration; always finalizes the MP4.

    status(info) gets {"phase": "recording", "monitor", "elapsed", "frames", "dropped", "path"}
    about 4 times a second, then {"phase": "finalizing", "path"} once.
    """
    args.out_dir.mkdir(parents=True, exist_ok=True)
    path = args.out_dir / f"FollowRec_{dt.datetime.now():%Y-%m-%d_%H-%M-%S}.mp4"
    writer = FFmpegWriter(exe, path, args.fps, args.crf, args.preset)
    tracker.reset()
    interval = 1.0 / args.fps
    max_frames = round(args.duration * args.fps) if args.duration else None
    written = dropped = 0
    last_canvas = None
    last_status = 0.0
    t0 = time.perf_counter()
    log(f"Recording -> {path}")
    try:
        while not stop_requested():
            if max_frames is not None and written >= max_frames:
                break
            # Keep the video timeline real-time: if we fell behind, repeat the last frame.
            due = int((time.perf_counter() - t0) / interval)
            while last_canvas is not None and written < due and (max_frames is None or written < max_frames):
                writer.write(last_canvas)
                written += 1
                dropped += 1
            if max_frames is not None and written >= max_frames:
                break
            mon = tracker.active
            frame = capture.grab(mon)
            if frame is not None:
                last_canvas = compositor.compose(frame, mon)
            elif last_canvas is None:
                last_canvas = compositor.np.zeros((OUT_H, OUT_W, 3), compositor.np.uint8)
            writer.write(last_canvas)
            written += 1
            now = time.perf_counter()
            if now - last_status >= 0.25:
                last_status = now
                status({"phase": "recording", "monitor": mon, "elapsed": now - t0,
                        "frames": written, "dropped": dropped, "path": path})
            sleep = t0 + written * interval - time.perf_counter()
            if sleep > 0:
                time.sleep(sleep)
    finally:
        elapsed = time.perf_counter() - t0
        status({"phase": "finalizing", "path": path})
        rc = writer.close()
    if rc != 0 or not path.exists():
        raise RuntimeError(f"ffmpeg failed (exit {rc}): {writer.stderr_text()}")
    log(f"Saved {path}  ({written} frames, {written / args.fps:.1f} s video, "
          f"{elapsed:.1f} s wall, {dropped} dropped, {path.stat().st_size / 1e6:.1f} MB)")
    return path


# --------------------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0],
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--list", action="store_true", help="print detected monitors and exit")
    p.add_argument("--monitor-lock", type=int, metavar="N",
                   help="always record monitor N (numbering from --list)")
    p.add_argument("--debounce-ms", type=int, default=250,
                   help="time the cursor must stay on a new monitor before cutting (default 250)")
    p.add_argument("--fps", type=int, default=30, help="output frame rate (default 30)")
    p.add_argument("--hotkey", default="ctrl+alt+r", help="start/stop hotkey (default ctrl+alt+r)")
    p.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR,
                   help=f"output folder (default {DEFAULT_OUT_DIR})")
    p.add_argument("--duration", type=float, metavar="SEC",
                   help="start immediately, stop after SEC seconds and exit")
    p.add_argument("--start-now", action="store_true", help="start recording immediately")
    p.add_argument("--backend", choices=("auto", "dxcam", "mss"), default="auto",
                   help="capture backend (default auto: dxcam, then mss)")
    p.add_argument("--crf", type=int, default=23, help="x264 quality, lower is better (default 23)")
    p.add_argument("--preset", default="veryfast", help="x264 preset (default veryfast)")
    p.add_argument("--no-cursor", action="store_true", help="do not draw the cursor")
    return p


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if sys.platform != "win32":
        print("FollowRec runs on Windows only.")
        return 2
    if not 1 <= args.fps <= 120:
        parser.error("--fps must be between 1 and 120")
    if args.debounce_ms < 0:
        parser.error("--debounce-ms must be >= 0")
    try:
        mods, vk = parse_hotkey(args.hotkey)
    except ValueError as exc:
        parser.error(f"--hotkey: {exc}")

    awareness = set_dpi_awareness()  # before anything else touches coordinates
    monitors = enumerate_monitors()
    print(f"DPI awareness: {awareness}. Monitors (virtual-desktop pixels):")
    for m in monitors:
        print("  " + m.describe())
    if args.list:
        return 0
    if not monitors:
        print("No monitors found.")
        return 1
    locked = None
    if args.monitor_lock is not None:
        locked = next((m for m in monitors if m.index == args.monitor_lock), None)
        if locked is None:
            parser.error(f"--monitor-lock must be 1..{len(monitors)}")
        print(f"Locked to {locked.label()}")

    try:
        exe = ffmpeg_exe()
    except Exception as exc:
        print(f"Cannot start: ffmpeg is unavailable: {exc}")
        return 1
    tracker = CursorTracker(monitors, args.debounce_ms / 1000.0, locked)
    try:
        backend = Capture(args.backend, tracker)
    except Exception as exc:
        print(f"Cannot start: {exc}")
        return 1
    print(f"Capture backend: {backend.name}. Encoder: {Path(exe).name}")

    _winmm.timeBeginPeriod(1)  # 1 ms sleep granularity for steady frame pacing
    tracker.start()
    toggle = threading.Event()
    quit_evt = threading.Event()
    hotkey = HotkeyListener(mods, vk, toggle.set)
    hotkey.start()
    hotkey.ready.wait(2)
    if hotkey.error:
        print(f"Cannot start: hotkey {args.hotkey!r}: {hotkey.error}. Try --hotkey with another key.")
        tracker.stop()
        backend.close()
        return 1

    def on_sigint(_sig, _frame):
        if quit_evt.is_set():
            raise KeyboardInterrupt  # second Ctrl+C: give up immediately
        quit_evt.set()

    # A parent that launched us with Ctrl+C disabled passes that on; turn it back on.
    _kernel32.SetConsoleCtrlHandler(None, False)
    signal.signal(signal.SIGINT, on_sigint)
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, on_sigint)  # Ctrl+Break behaves like Ctrl+C
    compositor = Compositor(None if args.no_cursor else CursorRenderer())
    once = args.duration is not None
    start_now = once or args.start_now
    exit_code = 0
    try:
        while not quit_evt.is_set():
            if not start_now:
                print(f"Ready. Press {args.hotkey} to start recording, Ctrl+C to quit.")
                while not (toggle.is_set() or quit_evt.is_set()):
                    time.sleep(0.05)
                if quit_evt.is_set():
                    break
            toggle.clear()
            start_now = False
            try:
                record(args, exe, backend, tracker, compositor,
                       lambda: toggle.is_set() or quit_evt.is_set())
            except Exception as exc:  # the MP4 was already finalized in record()'s finally
                print(f"Recording failed: {type(exc).__name__}: {exc}")
                exit_code = 1
                break
            toggle.clear()
            if once:
                break
    finally:
        hotkey.stop()
        tracker.stop()
        backend.close()
        _winmm.timeEndPeriod(1)
    return exit_code


if __name__ == "__main__":
    code = main()
    # Every MP4 is finalized and ffmpeg has exited by now. Skip interpreter teardown: dxcam's
    # comtypes/D3D objects can crash (0xC0000409) when garbage-collected at shutdown.
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(code)
