"""Replay native playback samples through the real overlay and Qt event loop."""
from dataclasses import replace
import os
from pathlib import Path
import sys
import tempfile
import time
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ["QT_QPA_PLATFORM"] = "offscreen"
temp = tempfile.TemporaryDirectory()
os.environ["NETEASEFLIGHT_HOME"] = temp.name

from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
from nf.config import CONFIG
from nf.ui.overlay import Overlay
from nf.ui.sync_engine import Snapshot, State, SyncEngine


def wait_for(predicate, timeout, message):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and not predicate():
        QTest.qWait(20)
    assert predicate(), message


def run():
    engine = SyncEngine()
    engine.poll = lambda: False
    lyrics = [(0., "one"), (10., "two"), (10.12, "three"), (10.25, "four"),
              (18., "five")]
    state = Snapshot(state=State.READY, song_id=7, name="test", lines=lyrics,
                     position=9.8, index=0, is_playing=False)
    engine.snapshot = lambda: replace(state)
    engine.position = lambda: state.position
    with patch.object(Overlay, "_ensure_spectrum"):
        overlay = Overlay(engine)
        try:
            overlay._config_show = True
            overlay.show()
            overlay._config_show = False
            overlay.refresh_from_engine()
            wait_for(lambda: not overlay.isVisible(), 4.5, "cold start while paused")

            state.is_playing = True
            overlay.refresh_from_engine()
            wait_for(lambda: overlay.isVisible() and overlay._lyric_win.isVisible()
                     and overlay._blank_morph == 0., 2., "resume after cold start")
            lyric = overlay._lyric_win
            # Multiple short cues can arrive before the first push has finished.
            for idx in (1, 2, 3):
                state.index = idx
                state.position = lyrics[idx][0]
                overlay.refresh_from_engine()
            assert lyric._anim_active and lyric._pending_pair
            state.is_playing = False
            overlay.refresh_from_engine()
            assert not lyric._anim_active and not lyric._push_timer.isActive(), (
                "pause restarted the queued lyric animation", lyric._cue)
            assert lyric._line1 == "one", lyric._line1
            QTest.qWait(120)
            state.is_playing = True
            overlay.refresh_from_engine()
            assert overlay._snap.is_playing, "quick resume"
            QTest.qWait(600)
            state.is_playing = False
            overlay.refresh_from_engine()
            paused_at = time.monotonic()
            paused_cue = lyric._cue
            while time.monotonic() - paused_at < 1.9:
                QTest.qWait(40)
                assert lyric._cue == paused_cue and not lyric._push_timer.isActive()
            assert overlay.isVisible(), "hid before the configured two seconds"
            wait_for(lambda: not overlay.isVisible() and not lyric.isVisible(), 2.3,
                     "island and lyric window should both hide")

            state.position = 18.
            state.index = 4
            overlay.refresh_from_engine()
            assert not overlay.isVisible(), "seek while paused reopened the window"
            state.is_playing = True
            overlay.refresh_from_engine()
            wait_for(lambda: overlay.isVisible() and lyric.isVisible() and
                     lyric._line1 == "five", 2., "resume at the new cue")
        finally:
            overlay.close()
            engine.close()


if __name__ == "__main__":
    app = QApplication([])
    for key, value in {
        "window.blank_when_idle": True, "window.blank_after_idle_ms": 2000,
        "window.blank_width": 0, "window.blank_width_anim_ms": 260,
        "window.anim_scale": 1., "window.always_on_top": False,
        "lyric.enabled": True, "behavior.hide_when_fullscreen": False,
    }.items():
        CONFIG.set(key, value, save=False)
    run()
    print("PASS cold-paused startup, dense cues, quick resume, timed hide and seek")
