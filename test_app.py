"""Tests for the app's settings rules, shortcut handling and automatic cursor size."""
from pathlib import Path

import pytest

import followrec_app as app
import polish


def test_normalize_hotkey():
    assert app.normalize_hotkey("Alt + Ctrl+R") == "ctrl+alt+r"
    assert app.normalize_hotkey("shift+control+F9") == "ctrl+shift+f9"
    assert app.normalize_hotkey("") == ""
    with pytest.raises(ValueError):
        app.normalize_hotkey("r")
    with pytest.raises(ValueError):
        app.normalize_hotkey("ctrl+nope")


def test_hotkey_label():
    assert app.hotkey_label("ctrl+alt+r") == "Ctrl+Alt+R"
    assert app.hotkey_label("ctrl+shift+f10") == "Ctrl+Shift+F10"
    assert app.hotkey_label("win+pageup") == "Win+PgUp"
    assert app.hotkey_label("") == ""


def test_settings_rules(tmp_path):
    s = app.Settings(tmp_path / "settings.json")
    s.set("countdown", 99)
    assert s.data["countdown"] == 10
    s.set("countdown", -3)
    assert s.data["countdown"] == 0
    s.set("effects.cursor_size", 0)
    assert s.data["effects"]["cursor_size"] == 0.0
    s.set("effects.cursor_size", 9)
    assert s.data["effects"]["cursor_size"] == 3.0
    s.set("key_mute", "Shift+Ctrl+M")
    assert s.data["key_mute"] == "ctrl+shift+m"
    with pytest.raises(ValueError):
        s.set("key_start", "m")
    assert app.Settings(tmp_path / "settings.json").data["countdown"] == 0  # saved


def test_auto_cursor_size():
    # 32 px cursor on a 1080p screen shown ~1:1 -> enlarged to 48 px
    assert polish.auto_cursor_size(32, 1.0) == pytest.approx(1.5)
    # 4K at 150%: 48 px cursor shrunk to half -> grows more to stay readable
    assert polish.auto_cursor_size(48, 0.5) == pytest.approx(2.0)
    # never smaller than on screen, never huge
    assert polish.auto_cursor_size(96, 1.0) == 1.0
    assert polish.auto_cursor_size(8, 0.25) == 3.0
    assert polish.Effects().cursor_size == 0.0


def test_unblock_bundle_removes_the_download_mark(tmp_path):
    marked = tmp_path / "_internal" / "Python.Runtime.dll"
    marked.parent.mkdir()
    marked.write_bytes(b"dll")
    clean = tmp_path / "FollowRec.exe"
    clean.write_bytes(b"exe")
    with open(str(marked) + ":Zone.Identifier", "w") as f:
        f.write("[ZoneTransfer]\nZoneId=3\n")
    assert app.unblock_bundle(tmp_path) == 1
    assert not Path(str(marked) + ":Zone.Identifier").exists()
    assert marked.read_bytes() == b"dll" and clean.read_bytes() == b"exe"


def test_unblock_bundle_does_nothing_from_source():
    assert app.unblock_bundle() == 0


class FakeCtrl:
    def __init__(self, last):
        self.last_path, self.toasts = last, []

    def toast(self, text, kind="info", action=None):
        self.toasts.append((kind, text))


def test_copy_last_copies_the_last_video(tmp_path, monkeypatch):
    video = tmp_path / "FollowRec_1.mp4"
    video.write_bytes(b"mp4")
    copied = []
    monkeypatch.setattr(app, "copy_files_to_clipboard", lambda paths: copied.extend(paths) or True)
    c = FakeCtrl(video)
    app.Api(c).copy_last()
    assert copied == [video] and c.toasts[0][0] == "success"


def test_copy_last_without_a_video_or_clipboard_says_so(tmp_path, monkeypatch):
    monkeypatch.setattr(app, "copy_files_to_clipboard", lambda paths: False)
    c = FakeCtrl(None)
    app.Api(c).copy_last()
    video = tmp_path / "FollowRec_1.mp4"
    video.write_bytes(b"mp4")
    c.last_path = video
    app.Api(c).copy_last()
    assert [k for k, _ in c.toasts] == ["info", "error"]
