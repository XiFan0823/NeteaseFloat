"""Exercise the actual settings widget, clock and lyric consumers, offline."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
home = tempfile.TemporaryDirectory()
os.environ["NETEASEFLIGHT_HOME"] = home.name
os.environ["QT_QPA_PLATFORM"] = "offscreen"

from PySide6.QtWidgets import QApplication
from nf.config import CONFIG, Config
from nf.netease import Lyrics, SongInfo
from nf.ui.overlay import Overlay
from nf.ui.quick_panel import QuickPanel
from nf.ui.settings_dialog import SettingsDialog
from nf.ui.sync_engine import State, SyncEngine


class OffsetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.now = 100.
        clock = patch("time.monotonic", lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        for k, v in {"lyric.enabled": True, "behavior.lyric_offset_ms": 0,
                     "window.animations_off": False, "source.use_desktop_lyric": True,
                     "window.style": "island"}.items():
            CONFIG.set(k, v, save=False)
        e = self.engine = SyncEngine()
        self.addCleanup(e.close)
        e._nstate = False
        e.song = SongInfo(song_id=7, name="Test", duration_ms=60000)
        e.lyrics = Lyrics(song_id=7, lines=[(0., "one"), (5., "two"), (10., "three")],
                          trans_lines=[(0., "一"), (5., "二"), (10., "三")])
        e.state = State.READY
        e._is_playing, e._rate = True, 1.
        e._reanchor(4.975)
        o = self.overlay = Overlay(e)
        self.addCleanup(o.release_resources)
        o._poll_timer.stop()
        o._config_show = True
        o.show()
        o.refresh_from_engine()
        self.lyric = o._lyric_win
        self.assertEqual(self.lyric._cue, (7, 0))

    def test_save_retimes_all_surfaces_even_during_a_push(self):
        o, e, lw = self.overlay, self.engine, self.lyric
        dialog = SettingsDialog()
        self.addCleanup(dialog.close)
        dialog.applied.connect(o.apply_config)
        field = next(f for p in dialog.pages for f in p.fields if f.key == "behavior.lyric_offset_ms")
        def apply(ms):
            dialog.reload()
            field.widget.setValue(ms)
            self.assertTrue(dialog._on_apply())
            self.assertEqual(Config().get(field.key), ms)
        self.now += .050
        o._tick()
        self.assertTrue(lw._anim_active)
        for ms, idx in ((50, 0), (-50, 1), (3000, 0), (0, 1)):
            apply(ms)
            self.assertEqual(o._snap.index, idx)
            self.assertEqual(lw._cue, (7, idx))
            self.assertEqual(lw._line2, ("一", "二")[idx])
            self.assertEqual(o._island_lyric_text(o._snap), ("one", "two")[idx])
            self.assertFalse(lw._anim_active)
            self.assertIsNone(lw._pending_pair)
            self.assertAlmostEqual(e.raw_position(), 5.025)
        panel = o._quick_panel = QuickPanel(o)
        o._expanded = True
        panel.refresh()
        apply(50)
        self.assertEqual(panel._sub_text(panel._snap), "one")
        self.assertAlmostEqual(panel._pos_ms(), 5025.)
        o._expanded = False
        o.apply_config()
        self.assertEqual(lw._cue, (7, 0))

    def test_pause_hold_and_rollback_guard_do_not_reject_a_manual_change(self):
        e, o = self.engine, self.overlay
        self.now += .050
        o._tick()
        e._apply_playing(False)
        o._tick()
        self.assertIsNotNone(o._pause_lyric_hold)
        for ms, idx in ((50, 0), (-50, 1)):
            CONFIG.set("behavior.lyric_offset_ms", ms, save=False)
            o._tick()
            self.assertEqual(o._snap.index, idx)
            self.assertEqual(self.lyric._cue, (7, idx))
            self.now += 1.
            o._tick()
            self.assertEqual(o._snap.index, idx)
            self.assertAlmostEqual(e.raw_position(), 5.025)

    def test_deadline_uses_offset_and_never_moves_media(self):
        e, o = self.engine, self.overlay
        e._offset_correction = -.120
        for ms in (-3000, -50, 0, 50, 3000):
            CONFIG.set("behavior.lyric_offset_ms", ms, save=False)
            boundary = 5.120 + ms / 1000
            e._reanchor(boundary - .014)
            o._tick()
            self.assertEqual(e.current_index(), 0)
            self.assertIn(o._ui_timer.interval(), (14, 15))
            self.now += .015
            o._tick()
            self.assertEqual(e.current_index(), 1)
            self.assertEqual(self.lyric._cue, (7, 1))
            self.assertAlmostEqual(e.raw_position(), boundary + .001)
            self.assertEqual(o._ui_timer.interval(), 60)

    def test_same_clock_tick_rechecks_once_then_returns_to_idle(self):
        o, e = self.overlay, self.engine
        e._reanchor(4.993)
        snapshot = e.snapshot()
        with (patch('nf.ui.overlay._MEDIA_CLOCK_QUANTUM', .015625),
              patch('nf.ui.overlay.time.perf_counter', side_effect=[20., 20.007, 20.025])):
            o._schedule_lyric_boundary(snapshot)
            self.assertLessEqual(o._ui_timer.interval(), 8)
            o._schedule_lyric_boundary(snapshot)
            self.assertEqual(o._ui_timer.interval(), 4)
            o._schedule_lyric_boundary(snapshot)
            self.assertEqual(o._ui_timer.interval(), 60)

    def test_background_text_only_transition(self):
        e = self.engine
        e._waiting_for_position = True
        def observe(text):
            with patch("nf.win32_api.get_desktop_lyric_line", return_value=text):
                e._bootstrap_client_cue(self.now)
        CONFIG.set("behavior.lyric_offset_ms", 500, save=False)
        observe("one")
        self.assertEqual(e.snapshot().index, 0)
        self.now += 1.
        observe("two")
        self.assertEqual(e.snapshot().index, 0)
        self.assertEqual(e.current_index(), 0)
        self.now += .250
        e._apply_playing(False)
        self.now += 8.
        self.assertEqual(e.snapshot().index, 0)
        e._apply_playing(True)
        self.now += .251
        self.assertEqual(e.snapshot().index, 1)
        CONFIG.set("behavior.lyric_offset_ms", -50, save=False)
        self.now += 4.46
        self.assertEqual(e.snapshot().index, 2)
        self.assertFalse(e.snapshot().position_ready)
        self.assertTrue(e.snapshot().client_cue)
        self.assertEqual(e.current_index(), 2)
        e._accept_client_position(False)
        e._reanchor(4.96)
        self.assertEqual(e.snapshot().index, 1)
        self.assertTrue(e.snapshot().position_ready)


if __name__ == "__main__":
    unittest.main()
