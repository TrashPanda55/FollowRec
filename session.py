"""Record a FollowRec session: the clean screen video plus everything the polish step needs.

A session is a folder holding:
    screen.mp4     the followed monitor, letterboxed into a fixed canvas, without the cursor
    events.json    per-frame monitor and cursor position, clicks, shortcut keys, timings
    cursors.npz    the cursor shapes seen, so polish.py can redraw them at any size
    webcam.mp4     optional, 360x360 square, one frame per screen frame
    mic.wav        optional, 48 kHz mono

Only modifier shortcuts (Ctrl, Alt or Win plus a key) are logged, never plain typing.
"""
from __future__ import annotations

import ctypes
import datetime as dt
import json
import queue
import shutil
import threading
import time
import wave
from pathlib import Path

import followrec as fr

SOURCE_MAX = (2560, 1600)  # the clean source never exceeds this; bigger monitors are scaled
WEBCAM_SIZE = 360
KEEP_SESSIONS = 10


# --------------------------------------------------------------------------------------
# Pure helpers (tested)
# --------------------------------------------------------------------------------------

def source_size(monitors) -> tuple[int, int]:
    """A canvas big enough for the largest monitor, capped at SOURCE_MAX, even dimensions."""
    w = max((m.width for m in monitors), default=fr.OUT_W)
    h = max((m.height for m in monitors), default=fr.OUT_H)
    w, h = max(w, fr.OUT_W), max(h, fr.OUT_H)
    scale = min(1.0, SOURCE_MAX[0] / w, SOURCE_MAX[1] / h)
    return int(w * scale) // 2 * 2, int(h * scale) // 2 * 2


_KEY_NAMES = {0x08: "Backspace", 0x09: "Tab", 0x0D: "Enter", 0x1B: "Esc", 0x20: "Space",
              0x21: "PgUp", 0x22: "PgDn", 0x23: "End", 0x24: "Home", 0x25: "\u2190",
              0x26: "\u2191", 0x27: "\u2192", 0x28: "\u2193", 0x2C: "PrtSc", 0x2D: "Ins",
              0x2E: "Del", 0xBA: ";", 0xBB: "=", 0xBC: ",", 0xBD: "-", 0xBE: ".", 0xBF: "/",
              0xC0: "`", 0xDB: "[", 0xDC: "\\", 0xDD: "]", 0xDE: "'"}
SHORTCUT_KEYS = ([*range(0x30, 0x3A), *range(0x41, 0x5B), *range(0x70, 0x88)]
                 + list(_KEY_NAMES))  # digits, letters, F1-F24, named keys; never the numpad


def key_name(vk: int) -> str:
    if 0x30 <= vk <= 0x39 or 0x41 <= vk <= 0x5A:
        return chr(vk)
    if 0x70 <= vk <= 0x87:
        return f"F{vk - 0x6F}"
    return _KEY_NAMES.get(vk, f"0x{vk:02X}")


def shortcut_label(ctrl: bool, alt: bool, shift: bool, win: bool, vk: int) -> str | None:
    """'Ctrl+Shift+S' for a shortcut, None for plain typing (no Ctrl, Alt or Win held)."""
    if not (ctrl or alt or win):
        return None
    parts = [n for n, on in (("Ctrl", ctrl), ("Alt", alt), ("Shift", shift), ("Win", win)) if on]
    return "+".join(parts + [key_name(vk)])


def screen_to_source(entry: dict, x: float, y: float) -> tuple[float, float] | None:
    """Map a screen point to source-canvas pixels for a monitor entry, None if outside it."""
    if not (entry["left"] <= x < entry["left"] + entry["width"]
            and entry["top"] <= y < entry["top"] + entry["height"]):
        return None
    fx = (x - entry["left"]) * entry["fw"] / entry["width"]
    fy = (y - entry["top"]) * entry["fh"] / entry["height"]
    return entry["x0"] + fx * entry["s"], entry["y0"] + fy * entry["s"]


# --------------------------------------------------------------------------------------
# Input logging: clicks and shortcuts
# --------------------------------------------------------------------------------------

class InputLogger(threading.Thread):
    """Polls mouse buttons and modifier shortcuts about 125 times a second."""

    def __init__(self, ignore=()):
        super().__init__(daemon=True)
        self.clicks: list[tuple[float, str, int, int]] = []  # (perf time, button, x, y)
        self.keys: list[tuple[float, str]] = []
        self._ignore = set(ignore or ())  # the app's own hotkeys as (RegisterHotKey mods, vk)
        self._halt = threading.Event()
        self._gaks = fr._user32.GetAsyncKeyState
        self._gaks.restype = ctypes.c_short

    def _down(self, vk: int) -> bool:
        return bool(self._gaks(vk) & 0x8000)

    def run(self) -> None:
        down = self._down
        prev_buttons = {vk: down(vk) for vk in (1, 2, 4)}
        prev_keys: set[int] = set()
        while not self._halt.is_set():
            now = time.perf_counter()
            for vk, name in ((1, "left"), (2, "right"), (4, "middle")):
                d = down(vk)
                if d and not prev_buttons[vk]:
                    pos = fr.get_cursor_pos()
                    if pos:
                        self.clicks.append((now, name, pos[0], pos[1]))
                prev_buttons[vk] = d
            ctrl, alt = down(0x11), down(0x12)
            win = down(0x5B) or down(0x5C)
            if ctrl or alt or win:
                shift = down(0x10)
                held = {vk for vk in SHORTCUT_KEYS if down(vk)}
                for vk in held - prev_keys:
                    mods = ((fr.MOD_CONTROL if ctrl else 0) | (fr.MOD_ALT if alt else 0)
                            | (fr.MOD_SHIFT if shift else 0) | (fr.MOD_WIN if win else 0))
                    if (mods, vk) in self._ignore:
                        continue
                    self.keys.append((now, shortcut_label(ctrl, alt, shift, win, vk)))
                prev_keys = held
            else:
                prev_keys = set()
            time.sleep(0.008)

    def stop(self) -> None:
        self._halt.set()
        self.join(1)


# --------------------------------------------------------------------------------------
# Microphone and webcam
# --------------------------------------------------------------------------------------

def list_microphones() -> list[str]:
    """Full names of WASAPI input devices (MME truncates names to 31 characters)."""
    try:
        import sounddevice as sd
        apis = sd.query_hostapis()
        wasapi = next((i for i, a in enumerate(apis) if "WASAPI" in a["name"]), None)
        names = [d["name"] for d in sd.query_devices()
                 if d["max_input_channels"] > 0 and (wasapi is None or d["hostapi"] == wasapi)]
        return list(dict.fromkeys(names))
    except Exception:
        return []


class MicRecorder:
    """Writes a microphone to a 16-bit mono WAV. first_sample_time is in perf_counter seconds."""

    RATE = 48000

    def __init__(self, path: Path, device_name: str | None = None, muted=lambda: False):
        import sounddevice as sd
        self.path = path
        self.muted = muted  # called per audio block: True writes silence
        self.first_sample_time: float | None = None
        self.level = 0.0
        self.error: str | None = None
        self._q: queue.Queue = queue.Queue()
        self._wav = wave.open(str(path), "wb")
        self._wav.setnchannels(1)
        self._wav.setsampwidth(2)
        self._wav.setframerate(self.RATE)
        self._writer = threading.Thread(target=self._write, daemon=True)
        self._writer.start()
        device, extra = None, None
        if device_name:
            apis = sd.query_hostapis()
            for i, d in enumerate(sd.query_devices()):
                if d["name"] == device_name and d["max_input_channels"] > 0 \
                        and "WASAPI" in apis[d["hostapi"]]["name"]:
                    device, extra = i, sd.WasapiSettings(auto_convert=True)
                    break
        try:
            self._stream = sd.InputStream(samplerate=self.RATE, channels=1, dtype="int16",
                                          device=device, extra_settings=extra,
                                          callback=self._callback)
        except Exception:
            if device is None:
                raise
            self._stream = sd.InputStream(samplerate=self.RATE, channels=1, dtype="int16",
                                          callback=self._callback)  # fall back to the default
        self._stream.start()

    def _callback(self, indata, frames, time_info, status) -> None:
        if self.first_sample_time is None:
            lag = time_info.currentTime - time_info.inputBufferAdcTime
            if not 0 <= lag < 1:
                lag = frames / self.RATE
            self.first_sample_time = time.perf_counter() - lag
        if self.muted():
            self._q.put(bytes(len(bytes(indata))))
            self.level = 0.0
            return
        self._q.put(bytes(indata))
        peak = int(abs(indata.astype("int32")).max()) if len(indata) else 0
        self.level = max(peak / 32768.0, self.level * 0.85)

    def _write(self) -> None:
        while True:
            chunk = self._q.get()
            if chunk is None:
                return
            self._wav.writeframes(chunk)

    def close(self) -> None:
        try:
            self._stream.stop()
            self._stream.close()
        finally:
            self._q.put(None)
            self._writer.join(5)
            self._wav.close()


class WebcamGrabber(threading.Thread):
    """Keeps the newest webcam frame, mirrored and cropped to a square."""

    def __init__(self, index: int = 0):
        super().__init__(daemon=True)
        self.index = index
        self.latest = None
        self.error: str | None = None
        self._halt = threading.Event()

    def run(self) -> None:
        import cv2
        cap = cv2.VideoCapture(self.index, cv2.CAP_DSHOW)
        try:
            if not cap.isOpened():
                self.error = f"camera {self.index} could not be opened"
                return
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)
            fails = 0
            while not self._halt.is_set():
                ok, frame = cap.read()
                if not ok:
                    fails += 1
                    if fails > 50:
                        self.error = "camera stopped sending frames"
                        return
                    time.sleep(0.02)
                    continue
                fails = 0
                h, w = frame.shape[:2]
                side = min(h, w)
                y0, x0 = (h - side) // 2, (w - side) // 2
                sq = cv2.resize(frame[y0:y0 + side, x0:x0 + side], (WEBCAM_SIZE, WEBCAM_SIZE),
                                interpolation=cv2.INTER_AREA)
                self.latest = cv2.flip(sq, 1)
        finally:
            cap.release()

    def stop(self) -> None:
        self._halt.set()
        self.join(3)


# --------------------------------------------------------------------------------------
# The recorder
# --------------------------------------------------------------------------------------

def new_session_dir(data_dir: Path) -> Path:
    root = data_dir / "sessions"
    root.mkdir(parents=True, exist_ok=True)
    stamp = f"{dt.datetime.now():%Y-%m-%d_%H-%M-%S}"
    path, n = root / stamp, 1
    while path.exists():
        n += 1
        path = root / f"{stamp}_{n}"
    path.mkdir()
    return path


def prune_sessions(data_dir: Path, keep: int = KEEP_SESSIONS, protect: Path | None = None) -> None:
    root = data_dir / "sessions"
    if not root.is_dir():
        return
    dirs = sorted((d for d in root.iterdir() if d.is_dir()), key=lambda d: d.stat().st_mtime,
                  reverse=True)
    for d in dirs[keep:]:
        if protect and d.resolve() == protect.resolve():
            continue
        shutil.rmtree(d, ignore_errors=True)


def record_session(exe: str, capture: fr.Capture, tracker: fr.CursorTracker,
                   cursor: fr.CursorRenderer, data_dir: Path, stop_requested, *, fps: int = 30,
                   mic: bool = False, mic_device: str | None = None, webcam: bool = False,
                   webcam_index: int = 0, hotkeys=(), mic_muted=lambda: False,
                   status=lambda info: None, log=print) -> Path:
    """Record until stop_requested(); always finalizes. Returns the session folder."""
    import cv2
    import numpy as np

    sess = new_session_dir(data_dir)
    sw, sh = source_size(tracker.monitors)
    warnings: list[str] = []
    writer = fr.FFmpegWriter(exe, sess / "screen.mp4", fps, 18, "veryfast", size=(sw, sh),
                             extra=("-g", str(fps * 2)))
    cam = cam_writer = None
    if webcam:
        cam = WebcamGrabber(webcam_index)
        cam.start()
        cam_writer = fr.FFmpegWriter(exe, sess / "webcam.mp4", fps, 23, "veryfast",
                                     size=(WEBCAM_SIZE, WEBCAM_SIZE), extra=("-g", str(fps * 2)))
    recorder = None
    if mic:
        try:
            recorder = MicRecorder(sess / "mic.wav", mic_device, mic_muted)
        except Exception as exc:
            warnings.append(f"Microphone unavailable: {exc}")
            log(warnings[-1])
    inputs = InputLogger(hotkeys)
    inputs.start()

    entries: list[dict] = []
    entry_ids: dict[tuple, int] = {}
    frame_mon: list[int] = []
    cursor_log: list = []
    cam_ok: list[int] = []
    black_cam = np.zeros((WEBCAM_SIZE, WEBCAM_SIZE, 3), np.uint8)

    def entry_for(mon: fr.Monitor, fw: int, fh: int) -> int:
        k = (mon.device, mon.left, mon.top, mon.width, mon.height, fw, fh)
        if k not in entry_ids:
            nw, nh, x0, y0, s = fr.letterbox_geometry(fw, fh, sw, sh)
            entry_ids[k] = len(entries)
            entries.append({"device": mon.device, "label": mon.label(), "left": mon.left,
                            "top": mon.top, "width": mon.width, "height": mon.height,
                            "fw": fw, "fh": fh, "x0": x0, "y0": y0, "nw": nw, "nh": nh,
                            "s": nw / fw})
        return entry_ids[k]

    tracker.reset()
    interval = 1.0 / fps
    written = dropped = 0
    canvas = None
    cur_entry = -1
    last_status = 0.0
    status({"phase": "started"})  # devices are open: frames start now
    t0 = time.perf_counter()
    log(f"Recording session -> {sess}")

    def log_frame() -> None:
        frame_mon.append(cur_entry)
        sample = cursor.sample()
        pt = None
        if sample and cur_entry >= 0:
            src = screen_to_source(entries[cur_entry], sample[0], sample[1])
            if src:
                pt = [round(src[0], 1), round(src[1], 1), sample[2]]
        cursor_log.append(pt)
        if cam_writer:
            frame = cam.latest
            cam_ok.append(0 if frame is None else 1)
            cam_writer.write(black_cam if frame is None else frame)

    try:
        while not stop_requested():
            due = int((time.perf_counter() - t0) / interval)
            while canvas is not None and written < due:  # fell behind: repeat the last frame
                writer.write(canvas)
                log_frame()
                written += 1
                dropped += 1
            mon = tracker.active
            frame = capture.grab(mon)
            if frame is not None:
                fh, fw = frame.shape[:2]
                cur_entry = entry_for(mon, fw, fh)
                e = entries[cur_entry]
                canvas = np.zeros((sh, sw, 3), np.uint8)
                if (e["nw"], e["nh"]) == (fw, fh):
                    canvas[e["y0"]:e["y0"] + fh, e["x0"]:e["x0"] + fw] = frame
                else:
                    interp = cv2.INTER_AREA if e["s"] < 1 else cv2.INTER_LINEAR
                    canvas[e["y0"]:e["y0"] + e["nh"], e["x0"]:e["x0"] + e["nw"]] = \
                        cv2.resize(frame, (e["nw"], e["nh"]), interpolation=interp)
            elif canvas is None:
                canvas = np.zeros((sh, sw, 3), np.uint8)
            writer.write(canvas)
            log_frame()
            written += 1
            now = time.perf_counter()
            if now - last_status >= 0.25:
                last_status = now
                status({"phase": "recording", "monitor": mon, "elapsed": now - t0,
                        "frames": written, "dropped": dropped,
                        "mic_level": recorder.level if recorder else None,
                        "webcam": None if not cam else ("error" if cam.error else
                                                        "live" if cam.latest is not None else "starting")})
            sleep = t0 + written * interval - time.perf_counter()
            if sleep > 0:
                time.sleep(sleep)
    finally:
        status({"phase": "finalizing"})
        inputs.stop()
        if recorder:
            try:
                recorder.close()
            except Exception as exc:
                warnings.append(f"Microphone error: {exc}")
        if cam:
            cam.stop()
            if cam.error:
                warnings.append(f"Webcam: {cam.error}")
        rc = writer.close()
        cam_rc = cam_writer.close() if cam_writer else 0

    if rc != 0 or not (sess / "screen.mp4").exists():
        raise RuntimeError(f"ffmpeg failed (exit {rc}): {writer.stderr_text()}")

    n = written
    clicks = []
    for t, button, x, y in inputs.clicks:
        fi = int((t - t0) * fps)
        if 0 <= fi < n and frame_mon[fi] >= 0:
            src = screen_to_source(entries[frame_mon[fi]], x, y)
            if src:
                clicks.append([fi, round(src[0], 1), round(src[1], 1), button])
    keys = [[int((t - t0) * fps), label] for t, label in inputs.keys if 0 <= (t - t0) * fps < n]

    mic_info = None
    if recorder and recorder.first_sample_time is not None and (sess / "mic.wav").exists():
        mic_info = {"file": "mic.wav", "offset": round(recorder.first_sample_time - t0, 4)}
    cam_info = None
    if cam_writer and cam_rc == 0 and any(cam_ok):
        cam_info = {"file": "webcam.mp4", "size": WEBCAM_SIZE, "ok": cam_ok}

    used = {pt[2] for pt in cursor_log if pt}
    arrays = {}
    for k in used:
        color, alpha, invert, hx, hy = cursor.sprite(k)
        arrays[f"c{k}"] = color.astype(np.uint8)
        arrays[f"a{k}"] = (alpha[:, :, 0] * 255).astype(np.uint8)
        arrays[f"i{k}"] = invert
        arrays[f"h{k}"] = np.array([hx, hy], np.int32)
    np.savez_compressed(sess / "cursors.npz", **arrays)

    events = {"version": 1, "fps": fps, "frames": n, "source": [sw, sh],
              "started": dt.datetime.now().isoformat(timespec="seconds"),
              "dropped": dropped, "monitors": entries, "frame_mon": frame_mon,
              "cursor": cursor_log, "clicks": clicks, "keys": keys,
              "mic": mic_info, "webcam": cam_info, "warnings": warnings}
    (sess / "events.json").write_text(json.dumps(events, separators=(",", ":")), encoding="utf-8")
    log(f"Session saved: {n} frames ({n / fps:.1f} s), {dropped} dropped, {len(clicks)} clicks, "
        f"{len(keys)} shortcuts" + (f". {'; '.join(warnings)}" if warnings else ""))
    return sess
