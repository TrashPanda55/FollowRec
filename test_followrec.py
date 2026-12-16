"""Unit tests for FollowRec's monitor lookup, debounce, hotkey parsing and letterbox math.

Uses the layout from the spec (logical coordinates at 100% scaling):
  Laptop (primary)  0,0,1280,800
  Left            -1920,-395,0,685
  Right            1920,-395,3840,685
Run: python -m pytest -q
"""
import pytest

from followrec import (MOD_ALT, MOD_CONTROL, MOD_SHIFT, Debouncer, Monitor, letterbox_geometry,
                       monitor_at, nearest_monitor, parse_hotkey, resolve_monitor)

LEFT = Monitor(1, r"\\.\DISPLAY2", -1920, -395, 0, 685)
LAPTOP = Monitor(2, r"\\.\DISPLAY1", 0, 0, 1280, 800, primary=True)
RIGHT = Monitor(3, r"\\.\DISPLAY3", 1920, -395, 3840, 685)
MONITORS = [LEFT, LAPTOP, RIGHT]


# ---------------------------------------------------------------- monitor lookup

@pytest.mark.parametrize("x,y,expected", [
    (640, 400, LAPTOP),        # laptop centre
    (0, 0, LAPTOP),            # laptop top-left corner (inclusive)
    (1279, 799, LAPTOP),       # laptop bottom-right pixel
    (-1, 0, LEFT),             # one pixel left of the laptop
    (-1920, -395, LEFT),       # left monitor top-left corner
    (-1, 684, LEFT),           # left monitor bottom-right pixel
    (1920, -395, RIGHT),       # right monitor top-left corner
    (3839, 684, RIGHT),        # right monitor bottom-right pixel
    (2500, 300, RIGHT),
])
def test_monitor_at_hits(x, y, expected):
    assert monitor_at(MONITORS, x, y) == expected


@pytest.mark.parametrize("x,y", [
    (1280, 400),     # right edge of laptop is exclusive; gap between laptop and right monitor
    (1500, 0),       # gap 1280..1920
    (1919, 600),     # last gap column
    (-500, 685),     # below left monitor (bottom exclusive)
    (-500, -396),    # above left monitor
    (100, 800),      # below laptop
    (3840, 0),       # right of right monitor
    (500, -10),      # above laptop
])
def test_monitor_at_gaps_return_none(x, y):
    assert monitor_at(MONITORS, x, y) is None


def test_resolve_monitor_keeps_last_in_gap():
    assert resolve_monitor(MONITORS, 1500, 0, LAPTOP) == LAPTOP
    assert resolve_monitor(MONITORS, 1500, 0, RIGHT) == RIGHT
    assert resolve_monitor(MONITORS, 1500, 0, None) is None
    assert resolve_monitor(MONITORS, 2000, 0, LAPTOP) == RIGHT  # a real hit wins


def test_nearest_monitor_for_start_in_gap():
    assert nearest_monitor(MONITORS, 1300, 400) == LAPTOP   # 21 px from laptop edge
    assert nearest_monitor(MONITORS, 1900, 400) == RIGHT    # 20 px from right monitor
    assert nearest_monitor(MONITORS, -100, 700) == LEFT     # just below the left monitor
    assert nearest_monitor(MONITORS, 640, 400) == LAPTOP


def test_monitor_geometry():
    assert (LAPTOP.width, LAPTOP.height) == (1280, 800)
    assert (LEFT.width, LEFT.height) == (1920, 1080)
    assert LAPTOP.label() == "#2 DISPLAY1 1280x800 primary"


# ---------------------------------------------------------------- debounce

def test_debounce_switches_after_delay():
    d = Debouncer(LAPTOP.index, 0.25)
    assert d.update(RIGHT.index, 0.00) == LAPTOP.index
    assert d.update(RIGHT.index, 0.10) == LAPTOP.index
    assert d.update(RIGHT.index, 0.249) == LAPTOP.index
    assert d.update(RIGHT.index, 0.25) == RIGHT.index
    assert d.update(RIGHT.index, 0.30) == RIGHT.index


def test_debounce_brief_visit_does_not_switch():
    d = Debouncer(LAPTOP.index, 0.25)
    d.update(RIGHT.index, 0.0)
    d.update(RIGHT.index, 0.2)
    assert d.update(LAPTOP.index, 0.21) == LAPTOP.index   # back before 250 ms: reset
    assert d.update(RIGHT.index, 0.30) == LAPTOP.index    # timer restarts here
    assert d.update(RIGHT.index, 0.50) == LAPTOP.index
    assert d.update(RIGHT.index, 0.55) == RIGHT.index


def test_debounce_new_candidate_restarts_timer():
    d = Debouncer(LAPTOP.index, 0.25)
    d.update(RIGHT.index, 0.0)
    assert d.update(LEFT.index, 0.2) == LAPTOP.index      # different candidate
    assert d.update(LEFT.index, 0.3) == LAPTOP.index      # only 100 ms on LEFT
    assert d.update(LEFT.index, 0.45) == LEFT.index


def test_debounce_gap_is_no_information():
    d = Debouncer(LAPTOP.index, 0.25)
    assert d.update(None, 0.0) == LAPTOP.index
    assert d.update(None, 5.0) == LAPTOP.index            # long time in a gap: stay
    d.update(RIGHT.index, 6.0)
    assert d.update(None, 6.1) == LAPTOP.index            # crossing a gap mid-debounce
    assert d.update(RIGHT.index, 6.3) == RIGHT.index      # candidate timer kept from 6.0


def test_debounce_zero_delay_switches_immediately():
    d = Debouncer(LAPTOP.index, 0)
    assert d.update(LEFT.index, 1.0) == LEFT.index


def test_debounce_from_polled_positions():
    """Simulate 20 Hz polling of a cursor drag from the laptop across the gap to RIGHT."""
    d = Debouncer(LAPTOP.index, 0.25)
    path = [(1000, 400), (1270, 400), (1600, 300), (1950, 300)] + [(2000, 300)] * 8
    seen = []
    for i, (x, y) in enumerate(path):
        hit = monitor_at(MONITORS, x, y)
        seen.append(d.update(hit.index if hit else None, i * 0.05))
    first_right = seen.index(RIGHT.index)
    # Cursor reaches RIGHT at poll 3 (t=0.15); switch is due at t>=0.40, i.e. poll 8.
    assert first_right == 8
    assert all(s == LAPTOP.index for s in seen[:8])


# ---------------------------------------------------------------- hotkey

def test_parse_hotkey():
    assert parse_hotkey("ctrl+alt+r") == (MOD_CONTROL | MOD_ALT, ord("R"))
    assert parse_hotkey("Ctrl + Shift + F9") == (MOD_CONTROL | MOD_SHIFT, 0x78)
    assert parse_hotkey("f10") == (0, 0x79)
    assert parse_hotkey("alt+1") == (MOD_ALT, ord("1"))


@pytest.mark.parametrize("bad", ["", "r", "ctrl+", "hyper+r", "ctrl+alt+nope"])
def test_parse_hotkey_rejects(bad):
    with pytest.raises(ValueError):
        parse_hotkey(bad)


# ---------------------------------------------------------------- letterbox

def test_letterbox_laptop_gets_side_bars():
    assert letterbox_geometry(1280, 800) == (1728, 1080, 96, 0, 1.35)


def test_letterbox_1080p_is_identity():
    assert letterbox_geometry(1920, 1080) == (1920, 1080, 0, 0, 1.0)


def test_letterbox_physical_laptop_1920x1200():
    nw, nh, x0, y0, scale = letterbox_geometry(1920, 1200)
    assert (nw, nh, x0, y0) == (1728, 1080, 96, 0)


def test_letterbox_portrait_and_ultrawide():
    assert letterbox_geometry(1080, 1920)[:4] == (608, 1080, 656, 0)
    assert letterbox_geometry(3440, 1440)[:4] == (1920, 804, 0, 138)


# ---------------------------------------------------------------- layout changes

from followrec import CursorTracker, layout_signature  # noqa: E402


class FakeEnv:
    def __init__(self, monitors, cursor):
        self.monitors, self.cursor = monitors, cursor

    def enumerate(self):
        return list(self.monitors)

    def pos(self):
        return self.cursor


def make_tracker(env, debounce=0.25, locked=None):
    return CursorTracker(env.enumerate(), debounce, locked, enumerate_fn=env.enumerate,
                         cursor_fn=env.pos)


def test_tracker_follows_cursor_by_device():
    env = FakeEnv(MONITORS, (640, 400))
    t = make_tracker(env)
    assert t.active == LAPTOP
    env.cursor = (2500, 300)
    t.poll_once(0.0)
    t.poll_once(0.3)
    assert t.active == RIGHT


def test_tracker_picks_up_monitors_added_after_start():
    """The reported bug: started with only the laptop, external monitors connected later."""
    laptop_only = [Monitor(1, LAPTOP.device, 0, 0, 1280, 800, primary=True)]
    env = FakeEnv(laptop_only, (640, 400))
    t = make_tracker(env)
    env.cursor = (2500, 300)
    t.poll_once(0.0)
    t.poll_once(1.0)
    assert t.active.device == LAPTOP.device          # unknown space: stays on the laptop
    env.monitors = MONITORS                          # displays come back
    assert t.check_layout() is True
    assert t.layout_version == 1
    assert t.active == RIGHT                         # re-anchored to the cursor at once
    assert t.check_layout() is False                 # unchanged layout: no new version
    env.cursor = (-500, 0)
    t.poll_once(2.0)
    t.poll_once(2.3)
    assert t.active == LEFT


def test_tracker_survives_monitor_removed():
    env = FakeEnv(MONITORS, (2500, 300))
    t = make_tracker(env)
    assert t.active == RIGHT
    env.monitors = [LEFT, LAPTOP]
    env.cursor = (640, 400)                          # Windows moves the cursor off the gone screen
    assert t.check_layout() is True
    assert t.active == LAPTOP


def test_tracker_lock_by_device_survives_renumbering():
    env = FakeEnv([LAPTOP, RIGHT], (640, 400))
    t = make_tracker(env, locked=RIGHT)
    assert t.active == RIGHT
    env.monitors = MONITORS                          # LEFT added: RIGHT is now #3, not #2
    t.check_layout()
    env.cursor = (-500, 0)
    t.poll_once(0.0)
    t.poll_once(1.0)
    assert t.active.device == RIGHT.device


def test_layout_signature_ignores_numbering_only():
    renumbered = [Monitor(9, m.device, m.left, m.top, m.right, m.bottom) for m in MONITORS]
    assert layout_signature(renumbered) == layout_signature(MONITORS)
    moved = [LEFT, LAPTOP, Monitor(3, RIGHT.device, 1280, 0, 3200, 1080)]
    assert layout_signature(moved) != layout_signature(MONITORS)
