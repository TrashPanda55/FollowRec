"""Render a recorded FollowRec session (see session.py) into the final 1920x1080 MP4.

Effects, all optional:
    auto zoom      eases in toward each click, starting just before it, follows the cursor
                   while zoomed and eases back out after a quiet spell
    cursor         redrawn larger and smoothed, hidden when idle, pressed on clicks
    click rings    a short ring at each click
    background     the screen sits on a gradient with padding, rounded corners and a shadow
    shortcuts      Ctrl/Alt/Win shortcuts appear as key caps at the bottom
    webcam         a round bubble in a corner
    microphone     muxed in as AAC, kept in sync with the trimmed range

Rendering after the recording (instead of live) is what lets the zoom start before a click.

    python polish.py SESSION_DIR [--out file.mp4] [--start 2.5] [--end 30]
"""
from __future__ import annotations

import argparse
import json
import math
import queue
import subprocess
import threading
from dataclasses import asdict, dataclass, fields
from pathlib import Path

import followrec as fr

OUT_W, OUT_H = fr.OUT_W, fr.OUT_H

# Two-stop gradients (top-left, bottom-right). The UI shows the same values as swatches.
BACKGROUNDS = {
    "indigo": ("#1e1b4b", "#6d28d9"),
    "ocean": ("#082f49", "#0e7490"),
    "forest": ("#052e16", "#4d7c0f"),
    "ember": ("#450a0a", "#c2410c"),
    "graphite": ("#0a0a0a", "#3f3f46"),
    "paper": ("#f4f4f5", "#d4d4d8"),
}

ZOOM_LEAD_S = 0.6     # the zoom starts this long before a click
ZOOM_HOLD_S = 1.8     # and holds this long after the last click of a burst
ZOOM_MERGE_S = 1.5    # clicks closer than this (after the hold) share one zoom
ZOOM_OMEGA = 6.0      # spring stiffness of the zoom level (higher = snappier)
PAN_OMEGA = 4.5       # spring stiffness of the camera position
DEAD_ZONE = 0.28      # while zoomed, the cursor can roam this fraction of the view freely
CURSOR_OMEGA = 18.0   # cursor smoothing stiffness
IDLE_S = 2.0          # hide the cursor after this long without movement
RING_S = 0.5          # click ring duration
BADGE_S = 1.5         # how long a shortcut stays on screen
PAD = 64              # background padding around the screen, output pixels
RADIUS = 18           # rounded corner radius, output pixels
RING_BGR = (36, 191, 251)  # amber, readable on light and dark screens
AUTO_CURSOR_PX = 48   # automatic cursor size: sprite height in output pixels before zoom


def auto_cursor_size(sprite_h: int, base_unit: float) -> float:
    """Multiplier that draws a sprite_h-pixel cursor AUTO_CURSOR_PX tall in the output, so the
    pointer reads the same on a 1080p monitor and a 4K one. Never smaller than on screen."""
    if sprite_h <= 0 or base_unit <= 0:
        return 1.0
    return min(3.0, max(1.0, AUTO_CURSOR_PX / (sprite_h * base_unit)))


@dataclass
class Effects:
    auto_zoom: bool = True
    zoom: float = 1.8
    smooth_cursor: bool = True
    cursor_size: float = 0.0  # 0 = automatic, else a multiple of the on-screen size
    click_rings: bool = True
    hide_idle_cursor: bool = True
    background: bool = True
    background_style: str = "indigo"
    show_keys: bool = True
    webcam_corner: str = "br"  # tl, tr, bl, br
    webcam_size: int = 260

    @classmethod
    def from_dict(cls, d: dict) -> "Effects":
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in (d or {}).items() if k in known})

    def to_dict(self) -> dict:
        return asdict(self)


# --------------------------------------------------------------------------------------
# Planning: pure functions over the event log (tested)
# --------------------------------------------------------------------------------------

def spring(x: float, v: float, target: float, omega: float, dt: float) -> tuple[float, float]:
    """One exact step of a critically damped spring (stable for any dt)."""
    c1 = x - target
    c2 = v + omega * c1
    e = math.exp(-omega * dt)
    return target + (c1 + c2 * dt) * e, (c2 - omega * (c1 + c2 * dt)) * e


def monitor_runs(frame_mon: list[int]) -> list[tuple[int, int]]:
    """(start, end_exclusive) of the run of identical monitors each frame belongs to."""
    n = len(frame_mon)
    out = [(0, 0)] * n
    i = 0
    while i < n:
        j = i
        while j < n and frame_mon[j] == frame_mon[i]:
            j += 1
        for k in range(i, j):
            out[k] = (i, j)
        i = j
    return out


def zoom_segments(clicks, frame_mon, fps, lead_s=ZOOM_LEAD_S, hold_s=ZOOM_HOLD_S,
                  merge_s=ZOOM_MERGE_S) -> list[dict]:
    """Group clicks into zoom spans [start, end) that never cross a monitor cut."""
    n = len(frame_mon)
    runs = monitor_runs(frame_mon)
    lead, hold, merge = round(lead_s * fps), round(hold_s * fps), round(merge_s * fps)
    segs: list[dict] = []
    for c in sorted(clicks, key=lambda c: c[0]):
        f, x, y = int(c[0]), c[1], c[2]
        if not 0 <= f < n or frame_mon[f] < 0:
            continue
        run = runs[f]
        start, end = max(run[0], f - lead), min(run[1], f + hold)
        last = segs[-1] if segs else None
        if last and last["run"] == run and start <= last["end"] + merge:
            last["end"] = max(last["end"], end)
            last["clicks"].append((f, x, y))
        else:
            segs.append({"start": start, "end": end, "run": run, "clicks": [(f, x, y)]})
    return segs


def image_rect(entry: dict | None, source: tuple[int, int]) -> tuple[float, float, float, float]:
    if entry is None:
        return 0.0, 0.0, float(source[0]), float(source[1])
    return float(entry["x0"]), float(entry["y0"]), float(entry["nw"]), float(entry["nh"])


def plan_camera(frame_mon, monitors, cursor, clicks, fps, zoom, source) -> list[tuple[float, float, float]]:
    """Per frame (zoom, center_x, center_y) in source pixels, always inside the monitor image."""
    n = len(frame_mon)
    dt = 1.0 / fps
    lead = round(ZOOM_LEAD_S * fps)
    segs = zoom_segments(clicks, frame_mon, fps) if zoom > 1.001 else []
    in_seg = [False] * n
    goals: dict[int, tuple[float, float, int]] = {}
    for s in segs:
        for f in range(s["start"], s["end"]):
            in_seg[f] = True
        for f, x, y in s["clicks"]:
            goals[max(s["start"], f - lead)] = (x, y, f)
    out = []
    z = vz = vx = vy = 0.0
    cx = cy = 0.0
    goal: list[float] | None = None
    anticipate_until = -1
    prev_m = None
    for i in range(n):
        m = frame_mon[i]
        x0, y0, nw, nh = image_rect(monitors[m] if m >= 0 else None, source)
        cut = i == 0 or m != prev_m
        prev_m = m
        if i in goals:
            gx, gy, anticipate_until = goals[i]
            goal = [gx, gy]
        if not in_seg[i]:
            goal = None
        tz = zoom if in_seg[i] else 1.0
        if cut:
            z, vz = tz, 0.0
        else:
            z, vz = spring(z, vz, tz, ZOOM_OMEGA, dt)
        zz = max(z, 1.0)
        vw, vh = nw / zz, nh / zz
        if goal is not None and i > anticipate_until and cursor[i]:
            px, py = cursor[i][0], cursor[i][1]
            bx, by = vw * DEAD_ZONE, vh * DEAD_ZONE
            if px > goal[0] + bx:
                goal[0] = px - bx
            elif px < goal[0] - bx:
                goal[0] = px + bx
            if py > goal[1] + by:
                goal[1] = py - by
            elif py < goal[1] - by:
                goal[1] = py + by
        tx, ty = (goal[0], goal[1]) if goal is not None else (x0 + nw / 2, y0 + nh / 2)
        if cut:
            cx, cy, vx, vy = tx, ty, 0.0, 0.0
        else:
            cx, vx = spring(cx, vx, tx, PAN_OMEGA, dt)
            cy, vy = spring(cy, vy, ty, PAN_OMEGA, dt)
        lo_x, hi_x = x0 + vw / 2, x0 + nw - vw / 2
        lo_y, hi_y = y0 + vh / 2, y0 + nh - vh / 2
        if not lo_x <= cx <= hi_x:
            cx, vx = min(max(cx, lo_x), hi_x), 0.0
        if not lo_y <= cy <= hi_y:
            cy, vy = min(max(cy, lo_y), hi_y), 0.0
        out.append((zz, cx, cy))
    return out


def smooth_cursor(cursor, frame_mon, fps, omega=CURSOR_OMEGA):
    """Spring-smoothed cursor positions; restarts after cuts and after the cursor was hidden."""
    dt = 1.0 / fps
    out = []
    px = py = vx = vy = 0.0
    live = False
    for i, c in enumerate(cursor):
        if not c:
            out.append(None)
            live = False
            continue
        if not live or frame_mon[i] != frame_mon[i - 1]:
            px, py, vx, vy = c[0], c[1], 0.0, 0.0
            live = True
        else:
            px, vx = spring(px, vx, c[0], omega, dt)
            py, vy = spring(py, vy, c[1], omega, dt)
        out.append((px, py, c[2]))
    return out


def cursor_alpha(cursor, fps, click_frames=(), idle_s=IDLE_S, fade_out_s=0.35, fade_in_s=0.12):
    """Per-frame cursor opacity: fades out after idle_s without movement or clicks."""
    dt = 1.0 / fps
    clicks = set(click_frames)
    out = []
    alpha, still = 1.0, 0.0
    last = None
    for i, c in enumerate(cursor):
        if not c:
            out.append(0.0)
            last = None
            continue
        moved = last is None or math.hypot(c[0] - last[0], c[1] - last[1]) > 1.5 or i in clicks
        still = 0.0 if moved else still + dt
        last = c
        if still < idle_s:
            alpha = min(1.0, alpha + dt / fade_in_s)
        else:
            alpha = max(0.0, alpha - dt / fade_out_s)
        out.append(alpha)
    return out


def badge_track(keys, n, fps, show_s=BADGE_S) -> list[dict]:
    """Shortcut badges as spans {start, end, label, fade_in, fade_out}. A repeat of the same
    shortcut while it is showing becomes 'Ctrl+Z x3' instead of a new badge."""
    show = round(show_s * fps)
    spans: list[dict] = []
    for f, label in sorted(keys, key=lambda k: k[0]):
        if not 0 <= f < n:
            continue
        last = spans[-1] if spans else None
        if last and f < last["end"] and last["base"] == label:
            last["count"] += 1
            last["end"] = min(n, f + show)
            continue
        replaced = bool(last and f < last["end"])
        if replaced:
            last["end"], last["fade_out"] = f, False  # no fade: the new badge cuts in
        spans.append({"start": f, "end": min(n, f + show), "base": label, "count": 1,
                      "fade_in": not replaced, "fade_out": True})
    for s in spans:
        s["label"] = s["base"] + (f" \u00d7{s['count']}" if s["count"] > 1 else "")
    return spans


def badge_at(spans, i, fps):
    """(label, opacity) of the badge showing at frame i, or None."""
    for s in spans:
        if s["start"] <= i < s["end"]:
            a = 1.0
            if s["fade_in"]:
                a = min(a, (i - s["start"] + 1) / (0.12 * fps))
            if s["fade_out"]:
                a = min(a, (s["end"] - i) / (0.25 * fps))
            return s["label"], max(0.0, min(1.0, a))
    return None


def native_size(ev: dict) -> tuple[int, int] | None:
    """The recorded display's own size (even, for H.264) when every frame shows a display of
    the same size, else None. Without a background the video is saved at this size."""
    sizes = set()
    for m in set(ev["frame_mon"]):
        _, _, nw, nh = image_rect(ev["monitors"][m] if m >= 0 else None, tuple(ev["source"]))
        sizes.add((int(round(nw)), int(round(nh))))
    if len(sizes) != 1:
        return None
    w, h = sizes.pop()
    return (w - w % 2, h - h % 2) if w >= 16 and h >= 16 else None


def output_size(ev: dict, effects: "Effects") -> tuple[int, int]:
    """1920x1080 with a background (or when displays of different sizes were recorded);
    without one, just the recorded display at its own size."""
    if not effects.background:
        return native_size(ev) or (OUT_W, OUT_H)
    return OUT_W, OUT_H


def trim_frames(n: int, fps: int, start_s: float = 0.0, end_s: float | None = None) -> tuple[int, int]:
    f0 = min(max(0, round(start_s * fps)), max(0, n - 1))
    f1 = n if end_s is None else min(n, max(f0 + 1, round(end_s * fps)))
    return f0, f1


def audio_window(offset: float, f0: int, fps: int) -> tuple[float, float]:
    """(seek into the WAV, delay before it starts) so audio lines up with output time 0.
    offset = time of the first audio sample minus the time of the first video frame."""
    tau = f0 / fps - offset
    return max(0.0, tau), max(0.0, -tau)


# --------------------------------------------------------------------------------------
# Drawing
# --------------------------------------------------------------------------------------

def _hex_bgr(h: str):
    h = h.lstrip("#")
    return int(h[4:6], 16), int(h[2:4], 16), int(h[0:2], 16)


def make_background(style: str):
    import numpy as np
    c1, c2 = (np.array(_hex_bgr(c), np.float32) for c in BACKGROUNDS.get(style, BACKGROUNDS["indigo"]))
    yy, xx = np.mgrid[0:OUT_H, 0:OUT_W].astype(np.float32)
    t = np.clip((xx / OUT_W) * 0.62 + (yy / OUT_H) * 0.38, 0, 1)[:, :, None]
    img = c1 * (1 - t) + c2 * t
    # A soft light from the top-left keeps big flat areas from looking dead.
    glow = np.exp(-(((xx - OUT_W * 0.18) / (OUT_W * 0.55)) ** 2 + ((yy + OUT_H * 0.1) / (OUT_H * 0.8)) ** 2))
    img += (glow * 22)[:, :, None]
    img += np.random.default_rng(7).uniform(-1.6, 1.6, img.shape[:2])[:, :, None]  # dither: no banding
    return np.clip(img, 0, 255).astype(np.uint8)


def corner_alpha(r: int):
    """Anti-aliased top-left corner mask (r x r x 1), 1 inside the rounded rectangle."""
    import numpy as np
    yy, xx = np.mgrid[0:r, 0:r].astype(np.float32) + 0.5
    d = np.sqrt((xx - r) ** 2 + (yy - r) ** 2)
    a = np.clip(r - d + 0.5, 0, 1)
    a[(xx >= r) | (yy >= r)] = 1
    return a[:, :, None]


def disc_alpha(d: int, inset: float = 0.0):
    import numpy as np
    yy, xx = np.mgrid[0:d, 0:d].astype(np.float32) + 0.5
    r = d / 2 - inset
    return np.clip(r - np.sqrt((xx - d / 2) ** 2 + (yy - d / 2) ** 2) + 0.5, 0, 1)[:, :, None]


def _font(size: int):
    from PIL import ImageFont
    for name in ("seguisb.ttf", "segoeui.ttf", "arial.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default()


def render_badge(label: str):
    """Key caps on a dark pill, as (BGR float32, alpha float32 HxWx1)."""
    import numpy as np
    from PIL import Image, ImageDraw
    count = ""
    if " \u00d7" in label:
        label, count = label.split(" \u00d7")
    parts = label.split("+")
    font, small = _font(30), _font(26)
    pad, gap, cap_px, cap_h = 14, 10, 18, 50
    probe = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
    widths = [max(cap_h, probe.textbbox((0, 0), p, font=font)[2] + cap_px * 2) for p in parts]
    plus_w = probe.textbbox((0, 0), "+", font=small)[2]
    count_w = probe.textbbox((0, 0), "\u00d7" + count, font=small)[2] + gap if count else 0
    w = pad * 2 + sum(widths) + (len(parts) - 1) * (plus_w + gap * 2) + count_w
    h = pad * 2 + cap_h
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((0, 0, w - 1, h - 1), radius=h // 2 - 4, fill=(16, 16, 20, 225))
    x = pad
    for k, (p, cw) in enumerate(zip(parts, widths)):
        if k:
            d.text((x + gap, pad + cap_h / 2), "+", font=small, fill=(150, 150, 158, 235), anchor="lm")
            x += plus_w + gap * 2
        d.rounded_rectangle((x, pad, x + cw, pad + cap_h), radius=10, fill=(42, 42, 48, 240),
                            outline=(74, 74, 82, 240), width=1)  # opaque: ImageDraw replaces alpha
        d.text((x + cw / 2, pad + cap_h / 2), p, font=font, fill=(255, 255, 255, 255), anchor="mm")
        x += cw
    if count:
        d.text((x + gap, pad + cap_h / 2), "\u00d7" + count, font=small, fill=(186, 186, 194, 235),
               anchor="lm")
    arr = np.asarray(img).astype(np.float32)
    return arr[:, :, 2::-1].copy(), arr[:, :, 3:4] / 255.0


def blend(dst, color, alpha, x: int, y: int, clip=(0, 0, OUT_W, OUT_H), invert=None) -> None:
    """Alpha-blend color/alpha (float32) into uint8 dst with top-left at (x, y), clipped."""
    h, w = alpha.shape[:2]
    cx0, cy0 = max(x, clip[0]), max(y, clip[1])
    cx1, cy1 = min(x + w, clip[2]), min(y + h, clip[3])
    if cx0 >= cx1 or cy0 >= cy1:
        return
    sx, sy = cx0 - x, cy0 - y
    sl = (slice(sy, sy + cy1 - cy0), slice(sx, sx + cx1 - cx0))
    roi = dst[cy0:cy1, cx0:cx1]
    a = alpha[sl]
    mixed = roi.astype("float32") * (1.0 - a) + color[sl] * a
    if invert is not None:
        inv = invert[sl]
        mixed[inv] = 255.0 - mixed[inv]
    roi[:] = mixed.astype("uint8")


class Renderer:
    """Composes one output frame from a source frame and the plans."""

    def __init__(self, events: dict, effects: Effects, sprites: dict):
        import cv2
        import numpy as np
        self.cv2, self.np = cv2, np
        self.ev, self.fx, self.sprites = events, effects, sprites
        self.source = tuple(events["source"])
        self.W, self.H = output_size(events, effects)
        self.k = min(self.W / OUT_W, self.H / OUT_H)  # overlay scale (webcam, shortcut badge)
        self.base = make_background(effects.background_style) if effects.background else \
            np.zeros((self.H, self.W, 3), np.uint8)
        self._framed: dict[int, tuple] = {}
        self._corner = corner_alpha(RADIUS)
        self._scaled: dict[tuple, tuple] = {}
        self._badges: dict[str, tuple] = {}
        self._cam = None

    def entry(self, m: int):
        return self.ev["monitors"][m] if m >= 0 else None

    def window(self, m: int):
        """(window rect in output pixels, framed background) for monitor entry m."""
        if m in self._framed:
            return self._framed[m]
        np, cv2 = self.np, self.cv2
        _, _, nw, nh = image_rect(self.entry(m), self.source)
        if self.fx.background:
            ww, wh, wx, wy, _ = fr.letterbox_geometry(int(nw), int(nh), OUT_W - 2 * PAD, OUT_H - 2 * PAD)
            wx, wy = wx + PAD, wy + PAD
            mask = np.zeros((OUT_H, OUT_W), np.float32)
            cv2.rectangle(mask, (wx, wy + 14), (wx + ww, wy + wh + 14), 1.0, -1)
            mask = cv2.GaussianBlur(mask, (0, 0), 26)
            framed = (self.base.astype(np.float32) * (1 - 0.5 * mask[:, :, None])).astype(np.uint8)
        else:
            ww, wh, wx, wy, _ = fr.letterbox_geometry(int(nw), int(nh), self.W, self.H)
            framed = self.base
        self._framed[m] = ((wx, wy, ww, wh), framed)
        return self._framed[m]

    def sprite(self, key: int, scale: float):
        q = max(0.25, round(scale * 16) / 16)
        k = (key, q)
        if k not in self._scaled:
            cv2, np = self.cv2, self.np
            color, alpha, invert, hx, hy = self.sprites.get(key) or self.sprites[0]
            h, w = alpha.shape[:2]
            nw, nh = max(1, round(w * q)), max(1, round(h * q))
            interp = cv2.INTER_AREA if q < 1 else cv2.INTER_CUBIC
            c = np.clip(cv2.resize(color, (nw, nh), interpolation=interp), 0, 255)
            a = np.clip(cv2.resize(alpha, (nw, nh), interpolation=interp), 0, 1)
            inv = cv2.resize(invert.astype(np.uint8), (nw, nh), interpolation=cv2.INTER_NEAREST) > 0
            self._scaled[k] = (c, a.reshape(nh, nw, 1), inv, hx * q, hy * q)
        return self._scaled[k]

    def badge(self, label: str):
        if label not in self._badges:
            color, alpha = render_badge(label)
            if abs(self.k - 1) > 1e-3:
                h, w = alpha.shape[:2]
                size = (max(1, round(w * self.k)), max(1, round(h * self.k)))
                color = self.cv2.resize(color, size, interpolation=self.cv2.INTER_AREA)
                alpha = self.cv2.resize(alpha, size, interpolation=self.cv2.INTER_AREA)[:, :, None]
            self._badges[label] = (color, alpha)
        return self._badges[label]

    def cam_layers(self):
        if self._cam is None:
            np = self.np
            k = self.k
            d = int(round(int(self.fx.webcam_size) * k))
            ring, spad, drop = max(1, round(5 * k)), round(24 * k), round(8 * k)
            p = d + 2 * ring + 2 * spad
            shadow = np.zeros((p, p, 1), np.float32)
            disc = disc_alpha(d + 2 * ring)
            shadow[spad + drop:spad + drop + d + 2 * ring, spad:spad + d + 2 * ring] = disc
            shadow = self.cv2.GaussianBlur(shadow, (0, 0), 12 * k)[:, :, None] * 0.45
            ring_a = np.zeros((p, p, 1), np.float32)
            ring_a[spad:spad + d + 2 * ring, spad:spad + d + 2 * ring] = disc
            # roi * keep + add darkens with the shadow and paints the white ring in one pass.
            keep = (1 - shadow) * (1 - ring_a)
            self._cam = (d, p, spad + ring, keep, 255.0 * ring_a, disc_alpha(d), spad)
        return self._cam

    def compose(self, src, i: int, cam_plan, cursor, alpha, rings, badges, cam_frame):
        np, cv2 = self.np, self.cv2
        m = self.ev["frame_mon"][i]
        x0, y0, nw, nh = image_rect(self.entry(m), self.source)
        (wx, wy, ww, wh), framed = self.window(m)
        z, cx, cy = cam_plan[i]
        vw, vh = nw / z, nh / z
        kx, ky = ww / vw, wh / vh
        left, top = cx - vw / 2, cy - vh / 2
        if abs(z - 1.0) < 1e-3:
            ix, iy = int(round(x0)), int(round(y0))
            crop = src[iy:iy + int(nh), ix:ix + int(nw)]
            win = cv2.resize(crop, (ww, wh), interpolation=cv2.INTER_AREA if ww < nw else cv2.INTER_LINEAR)
        else:
            mat = np.float32([[kx, 0, -kx * left], [0, ky, -ky * top]])
            win = cv2.warpAffine(src, mat, (ww, wh), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
        out = framed.copy()
        out[wy:wy + wh, wx:wx + ww] = win
        if self.fx.background:
            r, a = RADIUS, self._corner
            for flip_x, flip_y in ((False, False), (True, False), (False, True), (True, True)):
                ca = a[:, ::-1] if flip_x else a
                ca = ca[::-1] if flip_y else ca
                px = wx + ww - r if flip_x else wx
                py = wy + wh - r if flip_y else wy
                roi = out[py:py + r, px:px + r]
                bg = framed[py:py + r, px:px + r]
                roi[:] = (bg * (1 - ca) + roi * ca).astype(np.uint8)
        clip = (wx, wy, wx + ww, wy + wh)
        entry = self.entry(m)
        unit = (entry["s"] if entry else 1.0) * (ww / nw) * math.sqrt(z)

        def to_out(px, py):
            return wx + (px - left) * kx, wy + (py - top) * ky

        for f, rx, ry in rings:
            p = (i - f) / (RING_S * self.ev["fps"])
            if not 0 <= p < 1:
                continue
            ox, oy = to_out(rx, ry)
            e = 1 - (1 - p) ** 3
            rad = (8 + 30 * e) * unit * 1.2
            half = int(rad + 8)
            bx0, by0 = int(ox) - half, int(oy) - half
            bx1, by1 = bx0 + 2 * half, by0 + 2 * half
            cx0, cy0, cx1, cy1 = max(bx0, clip[0]), max(by0, clip[1]), min(bx1, clip[2]), min(by1, clip[3])
            if cx0 >= cx1 or cy0 >= cy1:
                continue
            roi = out[cy0:cy1, cx0:cx1]
            center = (int(round((ox - cx0) * 4)), int(round((oy - cy0) * 4)))
            fill = roi.copy()
            cv2.circle(fill, center, int(rad * 4), RING_BGR, -1, cv2.LINE_AA, 2)
            cv2.addWeighted(fill, 0.22 * (1 - p), roi, 1 - 0.22 * (1 - p), 0, dst=roi)
            ring = roi.copy()
            cv2.circle(ring, center, int(rad * 4), RING_BGR, max(2, round(3 * unit)), cv2.LINE_AA, 2)
            cv2.addWeighted(ring, 0.9 * (1 - p), roi, 1 - 0.9 * (1 - p), 0, dst=roi)

        c = cursor[i]
        if c and alpha[i] > 0.01:
            press = 1.0
            for f, _, _ in rings:
                dtp = (i - f) / self.ev["fps"]
                if 0 <= dtp < 0.3:
                    press = min(press, 0.82 + 0.18 * (dtp / 0.3) if dtp > 0.08 else 0.82)
            size = self.fx.cursor_size
            if size <= 0:
                sprite = self.sprites.get(c[2]) or self.sprites[0]
                size = auto_cursor_size(sprite[1].shape[0], unit / math.sqrt(z))
            scale = unit * size * press
            color, a, inv, hx, hy = self.sprite(c[2], scale)
            ox, oy = to_out(c[0], c[1])
            if alpha[i] < 0.999:
                a = a * alpha[i]
            blend(out, color, a, int(round(ox - hx)), int(round(oy - hy)), clip, inv)

        if cam_frame is not None:
            d, p, off, keep, add, disc, spad = self.cam_layers()
            W, H = self.W, self.H
            margin = round(36 * self.k)
            corner = self.fx.webcam_corner
            bx = margin - spad if "l" in corner else W - margin - p + spad
            by = margin - spad if "t" in corner else H - margin - p + spad
            bx, by = max(0, min(bx, W - p)), max(0, min(by, H - p))
            roi = out[by:by + p, bx:bx + p] * keep + add
            face = cv2.resize(cam_frame, (d, d), interpolation=cv2.INTER_AREA).astype(np.float32)
            sub = roi[off:off + d, off:off + d]
            roi[off:off + d, off:off + d] = sub * (1 - disc) + face * disc
            out[by:by + p, bx:bx + p] = roi.astype(np.uint8)

        if badges is not None:
            b = badge_at(badges, i, self.ev["fps"])
            if b:
                color, a = self.badge(b[0])
                h, w = a.shape[:2]
                blend(out, color, a * b[1], (self.W - w) // 2, self.H - round(36 * self.k) - h,
                      (0, 0, self.W, self.H))
        return out


# --------------------------------------------------------------------------------------
# Pipeline
# --------------------------------------------------------------------------------------

class FrameReader:
    """Decodes a video to raw BGR frames on a background thread."""

    def __init__(self, exe: str, path: Path, size: tuple[int, int], start_frame: int, count: int, fps: int):
        cmd = [exe, "-hide_banner", "-loglevel", "error"]
        if start_frame > 0:
            cmd += ["-ss", f"{(start_frame - 0.25) / fps:.4f}"]
        cmd += ["-i", str(path), "-frames:v", str(count), "-f", "rawvideo", "-pix_fmt", "bgr24", "-"]
        self.size = size
        self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                     stdin=subprocess.DEVNULL, creationflags=fr._NO_WINDOW)
        self.q: queue.Queue = queue.Queue(maxsize=6)
        self._t = threading.Thread(target=self._run, daemon=True)
        self._t.start()

    def _run(self) -> None:
        import numpy as np
        w, h = self.size
        nbytes = w * h * 3
        try:
            while True:
                buf = self.proc.stdout.read(nbytes)
                if len(buf) < nbytes:
                    break
                self.q.put(np.frombuffer(buf, np.uint8).reshape(h, w, 3))
        finally:
            self.q.put(None)

    def read(self):
        return self.q.get()

    def close(self) -> None:
        try:
            self.proc.kill()
        except OSError:
            pass
        self.proc.wait()


def load_sprites(path: Path) -> dict:
    import numpy as np
    sprites: dict[int, tuple] = {}
    if path.exists():
        data = np.load(path)
        for name in data.files:
            if name[0] == "c":
                k = int(name[1:])
                sprites[k] = (data[name].astype(np.float32),
                              (data[f"a{k}"].astype(np.float32) / 255.0)[:, :, None],
                              data[f"i{k}"].astype(bool), *[int(v) for v in data[f"h{k}"]])
    if 0 not in sprites:
        arrow = fr.CursorRenderer.__new__(fr.CursorRenderer)
        arrow.np = np
        sprites[0] = arrow._fallback()
    return sprites


def load_events(session: Path) -> dict:
    return json.loads((session / "events.json").read_text(encoding="utf-8"))


# --------------------------------------------------------------------------------------
# Live preview: the same plans, handed to the review player, which draws them on a canvas
# --------------------------------------------------------------------------------------

def preview_plan(ev: dict, effects: Effects) -> dict:
    """Per-frame plans for the review player. Only the settings that change a plan matter
    here (zoom, smoothing, idle hide); the rest is drawing, done in the page."""
    fps, n = ev["fps"], ev["frames"]
    frame_mon, cursor_raw, clicks = ev["frame_mon"], ev["cursor"], ev["clicks"]
    cam = plan_camera(frame_mon, ev["monitors"], cursor_raw, clicks, fps,
                      effects.zoom if effects.auto_zoom else 1.0, tuple(ev["source"]))
    cursor = smooth_cursor(cursor_raw, frame_mon, fps) if effects.smooth_cursor else \
        [tuple(c) if c else None for c in cursor_raw]
    alpha = cursor_alpha(cursor_raw, fps, [c[0] for c in clicks]) if effects.hide_idle_cursor else [1.0] * n
    flat_cam, flat_cur = [], []
    for i in range(n):
        z, cx, cy = cam[i] if i < len(cam) else (1.0, 0.0, 0.0)
        flat_cam += [round(z, 4), round(cx, 1), round(cy, 1)]
        c = cursor[i] if i < len(cursor) else None
        a = alpha[i] if i < len(alpha) else 0.0
        flat_cur += [round(c[0], 1), round(c[1], 1), int(c[2]), round(a, 3)] if c else [0, 0, -1, 0]
    cam_info = ev.get("webcam")
    return {
        "fps": fps, "frames": n, "source": list(ev["source"]), "frame_mon": frame_mon,
        "monitors": [{k: m[k] for k in ("x0", "y0", "nw", "nh", "s")} for m in ev["monitors"]],
        "cam": flat_cam, "cursor": flat_cur,
        "clicks": [[int(c[0]), c[1], c[2]] for c in clicks],
        "badges": [{k: s[k] for k in ("start", "end", "label", "fade_in", "fade_out")}
                   for s in badge_track(ev["keys"], n, fps)],
        "webcam_ok": (cam_info or {}).get("ok") or [],
        "native": list(native_size(ev) or (OUT_W, OUT_H)),
        "pad": PAD, "radius": RADIUS, "ring_s": RING_S, "auto_cursor_px": AUTO_CURSOR_PX,
    }


def preview_sprites(sprites: dict) -> dict:
    """Cursor sprites as PNG data URLs: {key: {img, inv, w, h, hx, hy}}. inv is a white mask of
    the pixels the cursor inverts (the I-beam), drawn with a difference blend."""
    import base64
    import cv2
    import numpy as np

    def url(arr) -> str:
        ok, buf = cv2.imencode(".png", arr)
        return "data:image/png;base64," + base64.b64encode(buf.tobytes()).decode("ascii") if ok else ""

    out = {}
    for k, (color, alpha, invert, hx, hy) in sprites.items():
        h, w = alpha.shape[:2]
        bgra = np.dstack([np.clip(color, 0, 255), np.clip(alpha, 0, 1) * 255]).astype(np.uint8)
        inv = None
        if invert.any():
            m = np.zeros((h, w, 4), np.uint8)
            m[invert] = 255
            inv = url(m)
        out[str(k)] = {"img": url(bgra), "inv": inv, "w": w, "h": h, "hx": hx, "hy": hy}
    return out


def render(session: Path, out_path: Path, effects: Effects, exe: str, start_s: float = 0.0,
           end_s: float | None = None, progress=lambda frac: None, cancelled=lambda: False,
           crf: int = 20, preset: str = "faster", log=print) -> Path | None:
    """Render the session to out_path. Returns None if cancelled (nothing is left behind)."""
    ev = load_events(session)
    fps, n = ev["fps"], ev["frames"]
    if n == 0:
        raise RuntimeError("the recording has no frames")
    f0, f1 = trim_frames(n, fps, start_s, end_s)
    frame_mon, cursor_raw = ev["frame_mon"], ev["cursor"]
    clicks = ev["clicks"]
    cam_plan = plan_camera(frame_mon, ev["monitors"], cursor_raw, clicks, fps,
                           effects.zoom if effects.auto_zoom else 1.0, tuple(ev["source"]))
    cursor = smooth_cursor(cursor_raw, frame_mon, fps) if effects.smooth_cursor else \
        [tuple(c) if c else None for c in cursor_raw]
    alpha = cursor_alpha(cursor_raw, fps, [c[0] for c in clicks]) if effects.hide_idle_cursor else [1.0] * n
    rings = [(c[0], c[1], c[2]) for c in clicks] if effects.click_rings else []
    badges = badge_track(ev["keys"], n, fps) if effects.show_keys else None
    renderer = Renderer(ev, effects, load_sprites(session / "cursors.npz"))

    count = f1 - f0
    screen = FrameReader(exe, session / "screen.mp4", tuple(ev["source"]), f0, count, fps)
    cam = None
    cam_info = ev.get("webcam")
    if cam_info and (session / cam_info["file"]).exists():
        size = cam_info["size"]
        cam = FrameReader(exe, session / cam_info["file"], (size, size), f0, count, fps)
    audio = None
    mic = ev.get("mic")
    if mic and (session / mic["file"]).exists():
        seek, delay = audio_window(mic["offset"], f0, fps)
        audio = {"path": session / mic["file"], "seek": seek, "delay": delay}

    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_name(out_path.stem + ".part.mp4")
    writer = fr.FFmpegWriter(exe, tmp, fps, crf, preset, size=(renderer.W, renderer.H), audio=audio)
    done = 0
    ok = False
    try:
        last_cam = None
        for i in range(f0, f1):
            if cancelled():
                return None
            src = screen.read()
            if src is None:
                break
            cam_frame = None
            if cam:
                cf = cam.read()
                if cf is not None:
                    last_cam = cf
                if cam_info["ok"][i] if i < len(cam_info["ok"]) else 0:
                    cam_frame = last_cam
            writer.write(renderer.compose(src, i, cam_plan, cursor, alpha, rings, badges, cam_frame))
            done += 1
            if done % 5 == 0:
                progress(done / count)
        ok = True
    finally:
        screen.close()
        if cam:
            cam.close()
        rc = writer.close()
        if not ok or rc != 0 or done == 0:
            tmp.unlink(missing_ok=True)
    if rc != 0:
        raise RuntimeError(f"ffmpeg failed (exit {rc}): {writer.stderr_text()}")
    if done == 0:
        raise RuntimeError("no frames could be decoded from the recording")
    out_path.unlink(missing_ok=True)
    tmp.rename(out_path)
    progress(1.0)
    log(f"Rendered {out_path} ({done} frames, {done / fps:.1f} s)")
    return out_path


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Render a FollowRec session with effects.")
    p.add_argument("session", type=Path)
    p.add_argument("--out", type=Path)
    p.add_argument("--start", type=float, default=0.0)
    p.add_argument("--end", type=float)
    p.add_argument("--no-zoom", action="store_true")
    p.add_argument("--no-background", action="store_true")
    p.add_argument("--zoom", type=float, default=1.8)
    a = p.parse_args(argv)
    fx = Effects(auto_zoom=not a.no_zoom, background=not a.no_background, zoom=a.zoom)
    out = a.out or a.session / "render.mp4"
    render(a.session, out, fx, fr.ffmpeg_exe(), a.start, a.end,
           progress=lambda f: print(f"\r{f * 100:5.1f}%", end="", flush=True))
    print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
