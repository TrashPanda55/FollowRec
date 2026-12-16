"""Native Windows bits that live outside the app window: the notification-area (tray) icon
shown while recording, and the on-screen countdown before a recording starts.

Both run on one thread that owns a hidden window and a message loop. Other threads talk to
it with ShellUi.tray(...), start_countdown(...) and cancel_countdown(); each call queues a
command and wakes the thread. Plain ctypes, no extra packages. Images are drawn with Pillow.
"""
from __future__ import annotations

import ctypes
import functools
import math
import queue
import threading
import time
from ctypes import wintypes as wt

_u32 = ctypes.WinDLL("user32", use_last_error=True)
_g32 = ctypes.WinDLL("gdi32", use_last_error=True)
_shell = ctypes.WinDLL("shell32", use_last_error=True)
_k32 = ctypes.WinDLL("kernel32", use_last_error=True)

LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)

WM_DESTROY, WM_TIMER, WM_COMMAND, WM_NULL = 0x0002, 0x0113, 0x0111, 0x0000
WM_LBUTTONUP, WM_RBUTTONUP, WM_CONTEXTMENU = 0x0202, 0x0205, 0x007B
WM_APP = 0x8000
WM_TRAY, WM_WAKE = WM_APP + 1, WM_APP + 2
WS_POPUP = 0x80000000
WS_EX_LAYERED, WS_EX_TRANSPARENT, WS_EX_TOPMOST = 0x80000, 0x20, 0x8
WS_EX_TOOLWINDOW, WS_EX_NOACTIVATE = 0x80, 0x08000000
NIM_ADD, NIM_MODIFY, NIM_DELETE = 0, 1, 2
NIF_MESSAGE, NIF_ICON, NIF_TIP, NIF_SHOWTIP = 0x1, 0x2, 0x4, 0x80
MF_STRING, MF_SEPARATOR, MF_CHECKED = 0x0, 0x800, 0x8
TPM_RIGHTBUTTON, TPM_RETURNCMD, TPM_NONOTIFY, TPM_BOTTOMALIGN = 0x2, 0x100, 0x80, 0x20
ULW_ALPHA = 2
TIMER_ID = 1
CMD_STOP, CMD_MUTE, CMD_SHOW = 1, 2, 3


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [("cbSize", wt.UINT), ("style", wt.UINT), ("lpfnWndProc", WNDPROC),
                ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
                ("hInstance", wt.HINSTANCE), ("hIcon", wt.HICON), ("hCursor", wt.HANDLE),
                ("hbrBackground", wt.HBRUSH), ("lpszMenuName", wt.LPCWSTR),
                ("lpszClassName", wt.LPCWSTR), ("hIconSm", wt.HICON)]


class GUID(ctypes.Structure):
    _fields_ = [("a", wt.DWORD), ("b", wt.WORD), ("c", wt.WORD), ("d", ctypes.c_ubyte * 8)]


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [("cbSize", wt.DWORD), ("hWnd", wt.HWND), ("uID", wt.UINT), ("uFlags", wt.UINT),
                ("uCallbackMessage", wt.UINT), ("hIcon", wt.HICON), ("szTip", wt.WCHAR * 128),
                ("dwState", wt.DWORD), ("dwStateMask", wt.DWORD), ("szInfo", wt.WCHAR * 256),
                ("uVersion", wt.UINT), ("szInfoTitle", wt.WCHAR * 64), ("dwInfoFlags", wt.DWORD),
                ("guidItem", GUID), ("hBalloonIcon", wt.HICON)]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG),
                ("biPlanes", wt.WORD), ("biBitCount", wt.WORD), ("biCompression", wt.DWORD),
                ("biSizeImage", wt.DWORD), ("biXPelsPerMeter", wt.LONG),
                ("biYPelsPerMeter", wt.LONG), ("biClrUsed", wt.DWORD), ("biClrImportant", wt.DWORD)]


class ICONINFO(ctypes.Structure):
    _fields_ = [("fIcon", wt.BOOL), ("xHotspot", wt.DWORD), ("yHotspot", wt.DWORD),
                ("hbmMask", wt.HBITMAP), ("hbmColor", wt.HBITMAP)]


class BLENDFUNCTION(ctypes.Structure):
    _fields_ = [("BlendOp", ctypes.c_ubyte), ("BlendFlags", ctypes.c_ubyte),
                ("SourceConstantAlpha", ctypes.c_ubyte), ("AlphaFormat", ctypes.c_ubyte)]


def _sig(dll, name, res, *args):
    f = getattr(dll, name)
    f.restype, f.argtypes = res, list(args)
    return f


H = wt.HANDLE
_sig(_u32, "DefWindowProcW", LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
_sig(_u32, "RegisterClassExW", wt.ATOM, ctypes.POINTER(WNDCLASSEXW))
_sig(_u32, "CreateWindowExW", wt.HWND, wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD, ctypes.c_int,
     ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID)
_sig(_u32, "DestroyWindow", wt.BOOL, wt.HWND)
_sig(_u32, "ShowWindow", wt.BOOL, wt.HWND, ctypes.c_int)
_sig(_u32, "PostMessageW", wt.BOOL, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
_sig(_u32, "GetMessageW", wt.BOOL, ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT)
_sig(_u32, "TranslateMessage", wt.BOOL, ctypes.POINTER(wt.MSG))
_sig(_u32, "DispatchMessageW", LRESULT, ctypes.POINTER(wt.MSG))
_sig(_u32, "SetTimer", ctypes.c_size_t, wt.HWND, ctypes.c_size_t, wt.UINT, wt.LPVOID)
_sig(_u32, "KillTimer", wt.BOOL, wt.HWND, ctypes.c_size_t)
_sig(_u32, "RegisterWindowMessageW", wt.UINT, wt.LPCWSTR)
_sig(_u32, "CreatePopupMenu", wt.HMENU)
_sig(_u32, "AppendMenuW", wt.BOOL, wt.HMENU, wt.UINT, ctypes.c_size_t, wt.LPCWSTR)
_sig(_u32, "TrackPopupMenu", wt.BOOL, wt.HMENU, wt.UINT, ctypes.c_int, ctypes.c_int, ctypes.c_int,
     wt.HWND, wt.LPVOID)
_sig(_u32, "DestroyMenu", wt.BOOL, wt.HMENU)
_sig(_u32, "SetForegroundWindow", wt.BOOL, wt.HWND)
_sig(_u32, "GetCursorPos", wt.BOOL, ctypes.POINTER(wt.POINT))
_sig(_u32, "GetDC", wt.HDC, wt.HWND)
_sig(_u32, "ReleaseDC", ctypes.c_int, wt.HWND, wt.HDC)
_sig(_u32, "UpdateLayeredWindow", wt.BOOL, wt.HWND, wt.HDC, ctypes.POINTER(wt.POINT),
     ctypes.POINTER(wt.SIZE), wt.HDC, ctypes.POINTER(wt.POINT), wt.COLORREF,
     ctypes.POINTER(BLENDFUNCTION), wt.DWORD)
_sig(_u32, "CreateIconIndirect", wt.HICON, ctypes.POINTER(ICONINFO))
_sig(_u32, "DestroyIcon", wt.BOOL, wt.HICON)
_sig(_g32, "CreateCompatibleDC", wt.HDC, wt.HDC)
_sig(_g32, "DeleteDC", wt.BOOL, wt.HDC)
_sig(_g32, "CreateDIBSection", wt.HBITMAP, wt.HDC, ctypes.c_void_p, wt.UINT,
     ctypes.POINTER(ctypes.c_void_p), H, wt.DWORD)
_sig(_g32, "CreateBitmap", wt.HBITMAP, ctypes.c_int, ctypes.c_int, wt.UINT, wt.UINT, ctypes.c_void_p)
_sig(_g32, "SelectObject", H, wt.HDC, H)
_sig(_g32, "DeleteObject", wt.BOOL, H)
_sig(_shell, "Shell_NotifyIconW", wt.BOOL, wt.DWORD, ctypes.POINTER(NOTIFYICONDATAW))
_sig(_k32, "GetModuleHandleW", wt.HMODULE, wt.LPCWSTR)


# ------------------------------------------------------------------ images

@functools.lru_cache(maxsize=32)
def _font(size: int, bold: bool = True):
    from PIL import ImageFont
    for name in (("seguisb.ttf", "segoeuib.ttf") if bold else ("segoeui.ttf",)) + ("arial.ttf",):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default()


def _dib(img):
    """32-bit top-down DIB section holding a PIL RGBA image; premultiplied for layering."""
    import numpy as np
    a = np.asarray(img.convert("RGBA"), dtype=np.uint16)
    alpha = a[..., 3:4]
    bgra = np.concatenate([a[..., 2::-1] * alpha // 255, alpha], axis=2).astype(np.uint8)
    w, h = img.size
    bmi = BITMAPINFOHEADER(ctypes.sizeof(BITMAPINFOHEADER), w, -h, 1, 32, 0, 0, 0, 0, 0, 0)
    bits = ctypes.c_void_p()
    hbm = _g32.CreateDIBSection(None, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
    if hbm and bits:
        ctypes.memmove(bits, bgra.tobytes(), w * h * 4)
    return hbm


def tray_image(muted: bool, size: int = 32):
    """Red recording dot; a white slash through it when the microphone is muted."""
    from PIL import Image, ImageDraw
    s = size * 4
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse((s * 0.12, s * 0.12, s * 0.88, s * 0.88), fill=(232, 52, 60, 255),
              outline=(255, 255, 255, 235), width=int(s * 0.06))
    if muted:
        d.line((s * 0.3, s * 0.7, s * 0.7, s * 0.3), fill=(255, 255, 255, 255), width=int(s * 0.1))
    return img.resize((size, size), Image.LANCZOS)


def make_icon(img):
    hbm = _dib(img)
    w, h = img.size
    mask = _g32.CreateBitmap(w, h, 1, 1, (ctypes.c_ubyte * (((w + 15) // 16) * 2 * h))())
    info = ICONINFO(True, 0, 0, mask, hbm)
    icon = _u32.CreateIconIndirect(ctypes.byref(info))
    _g32.DeleteObject(hbm)
    _g32.DeleteObject(mask)
    return icon


def countdown_image(remaining: float, total: int, scale: float, hint: str):
    """One frame: a dark disc with the seconds left and a ring that empties each second."""
    from PIL import Image, ImageDraw
    n = max(1, math.ceil(remaining - 1e-6))
    frac = remaining - (n - 1)                      # 1 -> 0 within the current second
    size = int(220 * scale)
    ss = 2                                          # supersample for smooth edges
    s = size * ss
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    pad = int(6 * scale * ss)
    d.ellipse((pad, pad, s - pad, s - pad), fill=(16, 16, 22, 238))
    ring = int(14 * scale * ss)
    width = max(2, int(5 * scale * ss))
    box = (ring, ring, s - ring, s - ring)
    d.ellipse(box, outline=(255, 255, 255, 40), width=width)
    if frac > 0.002:
        d.arc(box, -90, -90 + 360 * frac, fill=(240, 68, 72, 255), width=width)
    pop = 1 + 0.12 * max(0.0, (frac - 0.85) / 0.15)  # each new number pops in slightly
    f = _font(int(96 * scale * ss * round(pop, 2)))
    d.text((s / 2, s / 2 - (10 * scale * ss if hint else 0)), str(n), font=f,
           fill=(255, 255, 255, 255), anchor="mm")
    if hint:
        d.text((s / 2, s * 0.72), hint, font=_font(int(13 * scale * ss), bold=False),
               fill=(255, 255, 255, 170), anchor="mm")
    return img.resize((size, size), Image.LANCZOS)


# ------------------------------------------------------------------ the thread

class ShellUi(threading.Thread):
    """on_stop / on_mute / on_show are called on this thread from the tray icon."""

    def __init__(self, on_stop, on_mute, on_show, tooltip_app: str = "FollowRec"):
        super().__init__(daemon=True)
        self.on_stop, self.on_mute, self.on_show = on_stop, on_mute, on_show
        self.app = tooltip_app
        self.ready = threading.Event()
        self.hwnd = None
        self._q: queue.Queue = queue.Queue()
        self._proc = WNDPROC(self._wndproc)        # keep a reference for the window's lifetime
        self._icons = {}
        self._tray_on = False
        self._tray = {"visible": False, "tip": "", "muted": False, "mic": False}
        self._overlay = None
        self._cd = None                             # countdown: dict(t0, total, done, rect, ...)
        self._taskbar_created = _u32.RegisterWindowMessageW("TaskbarCreated")

    # -------------------------------------------------------------- API (any thread)
    def tray(self, visible: bool, tip: str = "", muted: bool = False, mic: bool = False) -> None:
        self._send(("tray", dict(visible=visible, tip=tip, muted=muted, mic=mic)))

    def start_countdown(self, seconds: int, rect, scale: float, hint: str, done) -> None:
        """Show the countdown centered on rect (left, top, right, bottom, physical px); call
        done() on this thread once it reaches zero and the overlay is gone."""
        self._send(("countdown", dict(total=seconds, rect=rect, scale=scale, hint=hint, done=done)))

    def cancel_countdown(self) -> None:
        self._send(("cancel", None))

    def stop(self) -> None:
        self._send(("quit", None))

    def _send(self, cmd) -> None:
        self._q.put(cmd)
        if self.hwnd:
            _u32.PostMessageW(self.hwnd, WM_WAKE, 0, 0)

    # -------------------------------------------------------------- thread
    def run(self) -> None:
        hinst = _k32.GetModuleHandleW(None)
        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.lpfnWndProc = self._proc
        wc.hInstance = hinst
        wc.lpszClassName = "FollowRecShell"
        _u32.RegisterClassExW(ctypes.byref(wc))
        self.hwnd = _u32.CreateWindowExW(WS_EX_TOOLWINDOW, "FollowRecShell", "FollowRec shell",
                                         WS_POPUP, 0, 0, 0, 0, None, None, hinst, None)
        self._hinst = hinst
        self.ready.set()
        try:  # load Pillow, numpy and fonts now so the first countdown frame is instant
            for muted in (False, True):
                self._icon(muted)
            for n in (3.0, 2.5):
                _dib(countdown_image(n, 3, 1.0, "x"))
        except Exception:
            pass
        self._drain()
        msg = wt.MSG()
        while _u32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            _u32.TranslateMessage(ctypes.byref(msg))
            _u32.DispatchMessageW(ctypes.byref(msg))
        self._set_tray_visible(False)

    def _wndproc(self, hwnd, msg, wp, lp):
        try:
            if msg == WM_WAKE:
                self._drain()
                return 0
            if msg == WM_TIMER and wp == TIMER_ID:
                self._tick()
                return 0
            if msg == WM_TRAY:
                event = lp & 0xFFFF
                if event == WM_LBUTTONUP:
                    self.on_stop()
                elif event in (WM_RBUTTONUP, WM_CONTEXTMENU):
                    self._menu()
                return 0
            if msg == self._taskbar_created and self._tray_on:  # Explorer restarted
                self._tray_on = False
                self._apply_tray()
                return 0
        except Exception:
            pass
        return _u32.DefWindowProcW(hwnd, msg, wp, lp)

    def _drain(self) -> None:
        while True:
            try:
                cmd, arg = self._q.get_nowait()
            except queue.Empty:
                return
            if cmd == "tray":
                self._tray = arg
                self._apply_tray()
            elif cmd == "countdown":
                self._begin_countdown(arg)
            elif cmd == "cancel":
                self._end_countdown(fire=False)
            elif cmd == "quit":
                self._end_countdown(fire=False)
                self._set_tray_visible(False)
                _u32.DestroyWindow(self.hwnd)
                ctypes.windll.user32.PostQuitMessage(0)
                return

    # -------------------------------------------------------------- tray
    def _nid(self) -> NOTIFYICONDATAW:
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = self.hwnd
        nid.uID = 1
        return nid

    def _icon(self, muted: bool):
        if muted not in self._icons:
            self._icons[muted] = make_icon(tray_image(muted))
        return self._icons[muted]

    def _apply_tray(self) -> None:
        t = self._tray
        if not t["visible"]:
            self._set_tray_visible(False)
            return
        nid = self._nid()
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP | NIF_SHOWTIP
        nid.uCallbackMessage = WM_TRAY
        nid.hIcon = self._icon(t["muted"])
        nid.szTip = (t["tip"] or self.app)[:127]
        _shell.Shell_NotifyIconW(NIM_MODIFY if self._tray_on else NIM_ADD, ctypes.byref(nid))
        self._tray_on = True

    def _set_tray_visible(self, on: bool) -> None:
        if not on and self._tray_on:
            nid = self._nid()
            _shell.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
            self._tray_on = False

    def _menu(self) -> None:
        m = _u32.CreatePopupMenu()
        _u32.AppendMenuW(m, MF_STRING, CMD_STOP, "Stop recording")
        if self._tray.get("mic"):
            _u32.AppendMenuW(m, MF_STRING | (MF_CHECKED if self._tray["muted"] else 0), CMD_MUTE,
                             "Mute microphone")
        _u32.AppendMenuW(m, MF_SEPARATOR, 0, None)
        _u32.AppendMenuW(m, MF_STRING, CMD_SHOW, "Show FollowRec")
        pt = wt.POINT()
        _u32.GetCursorPos(ctypes.byref(pt))
        _u32.SetForegroundWindow(self.hwnd)  # so the menu closes when you click elsewhere
        cmd = _u32.TrackPopupMenu(m, TPM_RIGHTBUTTON | TPM_RETURNCMD | TPM_NONOTIFY | TPM_BOTTOMALIGN,
                                  pt.x, pt.y, 0, self.hwnd, None)
        _u32.PostMessageW(self.hwnd, WM_NULL, 0, 0)
        _u32.DestroyMenu(m)
        if cmd == CMD_STOP:
            self.on_stop()
        elif cmd == CMD_MUTE:
            self.on_mute()
        elif cmd == CMD_SHOW:
            self.on_show()

    # -------------------------------------------------------------- countdown overlay
    def _begin_countdown(self, arg) -> None:
        self._end_countdown(fire=False)
        ex = WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
        self._overlay = _u32.CreateWindowExW(ex, "FollowRecShell", "FollowRec countdown", WS_POPUP,
                                             0, 0, 1, 1, None, None, self._hinst, None)
        self._cd = dict(arg, t0=time.perf_counter())
        self._tick()
        _u32.ShowWindow(self._overlay, 4)  # SW_SHOWNOACTIVATE
        if self._cd:
            self._cd["t0"] = time.perf_counter()  # count from when the first number is visible
        _u32.SetTimer(self.hwnd, TIMER_ID, 30, None)

    def _tick(self) -> None:
        cd = self._cd
        if not cd or not self._overlay:
            return
        remaining = cd["total"] - (time.perf_counter() - cd["t0"])
        if remaining <= 0:
            self._end_countdown(fire=True)
            return
        img = countdown_image(remaining, cd["total"], cd["scale"], cd["hint"])
        l, t, r, b = cd["rect"]
        w, h = img.size
        pos = wt.POINT(l + (r - l - w) // 2, t + (b - t - h) // 2)
        size = wt.SIZE(w, h)
        src = wt.POINT(0, 0)
        screen = _u32.GetDC(None)
        mem = _g32.CreateCompatibleDC(screen)
        hbm = _dib(img)
        old = _g32.SelectObject(mem, hbm)
        blend = BLENDFUNCTION(0, 0, 255, 1)  # AC_SRC_OVER, per-pixel alpha
        _u32.UpdateLayeredWindow(self._overlay, screen, ctypes.byref(pos), ctypes.byref(size), mem,
                                 ctypes.byref(src), 0, ctypes.byref(blend), ULW_ALPHA)
        _g32.SelectObject(mem, old)
        _g32.DeleteObject(hbm)
        _g32.DeleteDC(mem)
        _u32.ReleaseDC(None, screen)

    def _end_countdown(self, fire: bool) -> None:
        cd = self._cd
        _u32.KillTimer(self.hwnd, TIMER_ID)
        if self._overlay:
            _u32.DestroyWindow(self._overlay)
            self._overlay = None
        self._cd = None
        if fire and cd:
            # Give the compositor a frame to remove the overlay before capture starts.
            threading.Timer(0.08, cd["done"]).start()
