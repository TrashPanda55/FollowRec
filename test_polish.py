"""Tests for the polish planning (zoom, cursor, badges, trim, audio) and session helpers."""
import math

import pytest

import followrec as fr
import polish
import session

FPS = 30
SOURCE = (1920, 1200)
# Two monitor entries as session.py writes them: a 16:9 one letterboxed into the 16:10
# source, and a 16:10 one that fills it.
MON_A = {"device": r"\\.\DISPLAY2", "left": -1920, "top": -395, "width": 1920, "height": 1080,
         "fw": 1920, "fh": 1080, "x0": 0, "y0": 60, "nw": 1920, "nh": 1080, "s": 1.0}
MON_B = {"device": r"\\.\DISPLAY1", "left": 0, "top": 0, "width": 1920, "height": 1200,
         "fw": 1920, "fh": 1200, "x0": 0, "y0": 0, "nw": 1920, "nh": 1200, "s": 1.0}
MONS = [MON_A, MON_B]


def still_cursor(n, x=960.0, y=600.0):
    return [[x, y, 1]] * n


# ------------------------------------------------------------------ spring
def test_spring_converges_without_overshoot():
    x, v = 0.0, 0.0
    xs = []
    for _ in range(120):
        x, v = polish.spring(x, v, 1.0, 6.0, 1 / FPS)
        xs.append(x)
    assert xs[-1] == pytest.approx(1.0, abs=1e-3)
    assert max(xs) <= 1.0 + 1e-9  # critically damped: never overshoots


def test_spring_is_stable_with_large_steps():
    x, v = 0.0, 0.0
    for _ in range(50):
        x, v = polish.spring(x, v, 5.0, 40.0, 0.5)
    assert x == pytest.approx(5.0, abs=1e-6)


# ------------------------------------------------------------------ zoom segments
def test_clicks_close_together_share_one_zoom():
    fm = [1] * 300
    segs = polish.zoom_segments([[60, 100, 100], [90, 120, 100]], fm, FPS)
    assert len(segs) == 1
    assert segs[0]["start"] == 60 - round(polish.ZOOM_LEAD_S * FPS)
    assert segs[0]["end"] == 90 + round(polish.ZOOM_HOLD_S * FPS)


def test_clicks_far_apart_get_separate_zooms():
    fm = [1] * 600
    segs = polish.zoom_segments([[60, 100, 100], [400, 120, 100]], fm, FPS)
    assert len(segs) == 2


def test_zoom_never_crosses_a_monitor_cut():
    fm = [0] * 100 + [1] * 200
    segs = polish.zoom_segments([[90, 500, 500], [110, 500, 500]], fm, FPS)
    assert len(segs) == 2  # same timing, but different monitor runs
    assert segs[0]["end"] == 100 and segs[1]["start"] == 100


def test_clicks_outside_the_recording_are_ignored():
    assert polish.zoom_segments([[-5, 1, 1], [999, 1, 1]], [1] * 100, FPS) == []


# ------------------------------------------------------------------ camera plan
def test_no_clicks_means_no_zoom():
    n = 90
    plan = polish.plan_camera([1] * n, MONS, still_cursor(n), [], FPS, 2.0, SOURCE)
    assert all(z == pytest.approx(1.0) for z, _, _ in plan)
    assert all((cx, cy) == pytest.approx((960, 600)) for _, cx, cy in plan)


def test_zoom_is_mostly_in_before_the_click_and_out_afterwards():
    n, f = 300, 60
    plan = polish.plan_camera([1] * n, MONS, still_cursor(n, 400, 300), [[f, 400, 300]], FPS, 2.0, SOURCE)
    assert plan[f][0] > 1.8  # anticipation: nearly fully zoomed when the click happens
    assert plan[f - round(polish.ZOOM_LEAD_S * FPS) - 1][0] == pytest.approx(1.0)
    assert plan[-1][0] == pytest.approx(1.0, abs=0.01)  # eased back out
    assert max(z for z, _, _ in plan) <= 2.0 + 1e-6


def test_camera_view_stays_inside_the_monitor_image():
    n = 200
    corner_clicks = [[50, 2, 62], [120, 1915, 1135]]  # near both corners of monitor A's image
    plan = polish.plan_camera([0] * n, MONS, still_cursor(n, 5, 65), corner_clicks, FPS, 2.5, SOURCE)
    for z, cx, cy in plan:
        vw, vh = 1920 / z, 1080 / z
        assert cx - vw / 2 >= -1e-6 and cx + vw / 2 <= 1920 + 1e-6
        assert cy - vh / 2 >= 60 - 1e-6 and cy + vh / 2 <= 60 + 1080 + 1e-6


def test_camera_follows_the_cursor_while_zoomed():
    n, f = 150, 30
    cur = [[600.0 + 15 * max(0, i - f), 600.0, 1] for i in range(n)]  # drifts right after the click
    plan = polish.plan_camera([1] * n, MONS, cur, [[f, 600, 600]], FPS, 2.0, SOURCE)
    assert plan[f + 45][1] > plan[f][1] + 120  # the camera pans after it
    for i in range(f, f + 45):  # and the cursor never leaves the zoomed view
        z, cx, _ = plan[i]
        assert abs(cur[i][0] - cx) < 1920 / z / 2


def test_camera_hard_cuts_with_the_monitor():
    n = 120
    fm = [0] * 60 + [1] * 60
    plan = polish.plan_camera(fm, MONS, still_cursor(n), [[40, 200, 200]], FPS, 2.0, SOURCE)
    assert plan[60][0] == pytest.approx(1.0)  # snapped, no zoom carried across the cut
    assert plan[60][1:] == pytest.approx((960, 600))


def test_zoom_off_keeps_the_full_frame():
    n = 60
    plan = polish.plan_camera([1] * n, MONS, still_cursor(n), [[10, 5, 5]], FPS, 1.0, SOURCE)
    assert all(z == 1.0 for z, _, _ in plan)


# ------------------------------------------------------------------ cursor
def test_smooth_cursor_lags_then_settles():
    cur = [[0.0, 0.0, 1]] * 5 + [[100.0, 0.0, 1]] * 40
    out = polish.smooth_cursor(cur, [1] * 45, FPS)
    assert 0 < out[5][0] < 100
    assert out[-1][0] == pytest.approx(100, abs=0.5)


def test_smooth_cursor_restarts_after_hidden_and_cuts():
    cur = [[0.0, 0.0, 1], None, [500.0, 500.0, 1], [500.0, 500.0, 1]]
    out = polish.smooth_cursor(cur, [1, 1, 1, 1], FPS)
    assert out[1] is None and out[2][:2] == (500.0, 500.0)
    out = polish.smooth_cursor([[0.0, 0.0, 1], [900.0, 0.0, 1]], [0, 1], FPS)
    assert out[1][0] == 900.0


def test_cursor_fades_when_idle_and_returns_on_movement():
    n = int(FPS * (polish.IDLE_S + 1.5))
    cur = [[100.0, 100.0, 1]] * n + [[300.0, 100.0, 1]] * 10
    a = polish.cursor_alpha(cur, FPS)
    assert a[10] == 1.0
    assert a[n - 1] == 0.0
    assert a[-1] == 1.0


def test_click_counts_as_activity():
    n = int(FPS * (polish.IDLE_S + 1.0))
    cur = [[100.0, 100.0, 1]] * n
    a = polish.cursor_alpha(cur, FPS, click_frames=[n - 5])
    assert a[-1] == 1.0


# ------------------------------------------------------------------ badges
def test_repeated_shortcut_is_counted():
    spans = polish.badge_track([[10, "Ctrl+Z"], [20, "Ctrl+Z"], [25, "Ctrl+Z"]], 300, FPS)
    assert len(spans) == 1 and spans[0]["label"] == "Ctrl+Z \u00d73"
    assert spans[0]["end"] == 25 + round(polish.BADGE_S * FPS)


def test_new_shortcut_replaces_the_old_one_without_fades():
    spans = polish.badge_track([[10, "Ctrl+C"], [20, "Ctrl+V"]], 300, FPS)
    assert spans[0]["end"] == 20 and not spans[0]["fade_out"]
    assert not spans[1]["fade_in"]
    assert polish.badge_at(spans, 15, FPS)[0] == "Ctrl+C"
    assert polish.badge_at(spans, 20, FPS) == ("Ctrl+V", 1.0)
    assert polish.badge_at(spans, 299, FPS) is None


def test_badge_fades_in_and_out():
    spans = polish.badge_track([[0, "Alt+Tab"]], 300, FPS)
    assert polish.badge_at(spans, 0, FPS)[1] < 0.5
    assert polish.badge_at(spans, 20, FPS)[1] == 1.0
    assert polish.badge_at(spans, spans[0]["end"] - 1, FPS)[1] < 0.2


# ------------------------------------------------------------------ trim and audio
def test_trim_frames_clamps():
    assert polish.trim_frames(300, FPS) == (0, 300)
    assert polish.trim_frames(300, FPS, 2.0, 5.0) == (60, 150)
    assert polish.trim_frames(300, FPS, -1, 99) == (0, 300)
    assert polish.trim_frames(300, FPS, 5.0, 5.0) == (150, 151)  # never empty


def test_audio_window_aligns_with_trim():
    # Audio started 0.2 s before the first frame: skip 0.2 s of audio at the start.
    assert polish.audio_window(-0.2, 0, FPS) == pytest.approx((0.2, 0.0))
    # Audio started 0.3 s late: delay it.
    assert polish.audio_window(0.3, 0, FPS) == pytest.approx((0.0, 0.3))
    # Trimmed to start at 2 s.
    assert polish.audio_window(-0.2, 60, FPS) == pytest.approx((2.2, 0.0))


def test_effects_from_dict_ignores_unknown_keys():
    fx = polish.Effects.from_dict({"zoom": 2.2, "nonsense": 1})
    assert fx.zoom == 2.2 and fx.auto_zoom


# ------------------------------------------------------------------ session helpers
def test_source_size_fits_largest_monitor():
    mons = [fr.Monitor(1, "a", 0, 0, 1920, 1200), fr.Monitor(2, "b", 1920, 0, 3840, 1080)]
    assert session.source_size(mons) == (1920, 1200)
    big = [fr.Monitor(1, "a", 0, 0, 3840, 2160)]
    w, h = session.source_size(big)
    assert w <= session.SOURCE_MAX[0] and h <= session.SOURCE_MAX[1] and w % 2 == 0 and h % 2 == 0
    assert w / h == pytest.approx(16 / 9, rel=0.01)


def test_screen_to_source_maps_and_rejects():
    assert session.screen_to_source(MON_A, -1920, -395) == (0, 60)
    assert session.screen_to_source(MON_A, -960, 145) == (960, 600)
    assert session.screen_to_source(MON_A, 10, 10) is None


def test_shortcut_label_never_logs_plain_typing():
    assert session.shortcut_label(False, False, False, False, ord("A")) is None
    assert session.shortcut_label(False, False, True, False, ord("A")) is None  # Shift+A is typing
    assert session.shortcut_label(True, False, True, False, ord("S")) == "Ctrl+Shift+S"
    assert session.shortcut_label(False, True, False, False, 0x09) == "Alt+Tab"
    assert session.shortcut_label(False, False, True, True, 0x53) == "Shift+Win+S"
    assert all(not 0x60 <= vk <= 0x6F for vk in session.SHORTCUT_KEYS)  # never the numpad


def test_background_presets_are_valid_colors():
    for a, b in polish.BACKGROUNDS.values():
        for c in (a, b):
            assert len(c) == 7 and c[0] == "#"
            int(c[1:], 16)


def test_preview_plan_matches_the_render_plans():
    n, fps = 90, 30
    mons = [{"x0": 0, "y0": 0, "nw": 1920, "nh": 1080, "s": 1.0, "label": "#1"}]
    cursor = [[100 + i * 5, 200, 7] if i != 50 else None for i in range(n)]
    ev = {"fps": fps, "frames": n, "source": [1920, 1080], "monitors": mons, "frame_mon": [0] * n,
          "cursor": cursor, "clicks": [[30, 250, 200, "left"]], "keys": [[10, "Ctrl+C"]]}
    fx = polish.Effects()
    p = polish.preview_plan(ev, fx)
    cam = polish.plan_camera(ev["frame_mon"], mons, cursor, ev["clicks"], fps, fx.zoom, (1920, 1080))
    assert len(p["cam"]) == 3 * n and len(p["cursor"]) == 4 * n
    assert p["cam"][30 * 3] == pytest.approx(cam[30][0], abs=1e-3)
    assert p["cursor"][50 * 4 + 2] == -1  # hidden frame
    assert p["cursor"][20 * 4 + 2] == 7
    assert p["badges"][0]["label"] == "Ctrl+C" and p["clicks"] == [[30, 250, 200]]
    off = polish.preview_plan(ev, polish.Effects(auto_zoom=False, hide_idle_cursor=False))
    assert set(off["cam"][0::3]) == {1.0} and set(off["cursor"][3::4]) <= {0, 1.0}


def test_preview_sprites_are_png_data_urls():
    np = pytest.importorskip("numpy")
    color = np.full((4, 3, 3), 200, np.float32)
    alpha = np.ones((4, 3, 1), np.float32)
    inv = np.zeros((4, 3), bool)
    inv[1, 1] = True
    out = polish.preview_sprites({0: (color, alpha, inv, 1, 2)})
    s = out["0"]
    assert s["img"].startswith("data:image/png;base64,") and s["inv"].startswith("data:image/png;base64,")
    assert (s["w"], s["h"], s["hx"], s["hy"]) == (3, 4, 1, 2)


# ------------------------------------------------------------------ output size
def size_ev(frame_mon, mons=MONS, source=SOURCE):
    return {"frame_mon": frame_mon, "monitors": mons, "source": list(source)}


def test_no_background_saves_at_the_display_size():
    fx = polish.Effects(background=False)
    assert polish.output_size(size_ev([1, 1, 1]), fx) == (1920, 1200)
    assert polish.output_size(size_ev([0, 0]), fx) == (1920, 1080)


def test_background_always_saves_1080p():
    assert polish.output_size(size_ev([1, 1]), polish.Effects(background=True)) == (1920, 1080)


def test_mixed_display_sizes_fall_back_to_1080p():
    assert polish.native_size(size_ev([0, 1, 0])) is None
    assert polish.output_size(size_ev([0, 1]), polish.Effects(background=False)) == (1920, 1080)


def test_native_size_is_even_and_uses_the_source_for_unknown_monitors():
    odd = dict(MON_B, nw=1365, nh=767)
    assert polish.native_size(size_ev([0], mons=[odd])) == (1364, 766)
    assert polish.native_size(size_ev([-1], mons=[], source=(2560, 1440))) == (2560, 1440)
