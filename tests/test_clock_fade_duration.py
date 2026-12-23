"""The paused clock can finish before or after the island's width transition."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
profile = tempfile.TemporaryDirectory()
os.environ.update(NETEASEFLIGHT_HOME=profile.name, QT_QPA_PLATFORM='offscreen')
from PySide6.QtWidgets import QApplication
from nf.config import CONFIG
from nf.ui import motion
from nf.ui.overlay import Overlay
from nf.ui.sync_engine import SyncEngine


class ClockFadeDuration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        for key, value in dict(style='island', blank_clock=True, blank_width=120,
                               blank_width_anim_ms=260, blank_clock_fade_ms=800,
                               anim_scale=1., animations_off=False).items():
            CONFIG.set('window.' + key, value, save=False)
        self.win = Overlay(SyncEngine())
        self.addCleanup(self.win.release_resources)
        self.win.engine.poll = lambda: False
        self.win._ensure_spectrum = lambda: None
        self.win._blank_morph = self.win._blank_morph_want = 0.
        self.win._blank_morph_anim = False

    def step(self, paused, seconds):
        self.win._update_blank_morph(paused, now=10. + seconds)
        return self.win._blank_clock_fade()

    def test_fade_continues_after_width_and_repaints_both_endpoints(self):
        win = self.win
        win.show()
        win._clock_ramp_at = 0.
        win._should_blank = lambda: True
        with patch.object(motion, 'now') as clock, patch.object(win, 'update') as draw:
            for ms, alpha in [(0, 0.), (400, .5), (801, 1.)]:
                clock.return_value = 10. + ms/1000.
                draw.reset_mock()
                win._island_tick()
                self.assertAlmostEqual(win._blank_clock_fade(), alpha)
                self.assertTrue(draw.called)
                if ms == 400:
                    self.assertEqual(win._blank_morph, 1.)
                    self.assertGreater(win._island_fps_now, win.BLANK_FPS)
            self.assertEqual(win._island_fps_now, win.BLANK_FPS)
            win._should_blank = lambda: False
            for ms, alpha in [(0, 1.), (400, .5), (801, 0.)]:
                clock.return_value = 12. + ms/1000.
                draw.reset_mock()
                win._island_tick()
                self.assertAlmostEqual(win._blank_clock_fade(), alpha)
                self.assertTrue(draw.called)

    def test_clock_can_finish_before_width(self):
        CONFIG.set('window.blank_clock_fade_ms', 80, save=False)
        self.assertEqual(self.step(True, 0.), 0.)
        self.assertAlmostEqual(self.step(True, .04), .5)
        self.assertEqual(self.step(True, .09), 1.)
        self.assertLess(self.win._blank_morph, 1.)

    def test_reverse_from_last_opacity_and_respect_global_switch(self):
        CONFIG.set('window.anim_scale', .5, save=False)
        self.step(True, 0.)
        self.assertAlmostEqual(self.step(True, .2), .5)
        self.assertAlmostEqual(self.step(False, .2), .5)
        self.assertLess(self.step(False, .3), .5)
        CONFIG.set('window.animations_off', True, save=False)
        self.assertEqual(self.step(False, .31), 0.)
        self.assertEqual(self.step(True, .32), 1.)

    def test_zero_matches_width_and_instant_width_still_allows_custom_fade(self):
        CONFIG.set('window.blank_clock_fade_ms', 0, save=False)
        for seconds in (0., .08, .3):
            self.assertEqual(self.step(True, seconds), self.win._blank_morph)
        CONFIG.set('window.blank_width_anim_ms', 0, save=False)
        CONFIG.set('window.blank_clock_fade_ms', 800, save=False)
        self.assertEqual(self.step(False, 1.), 1.)
        self.assertEqual(self.win._blank_morph, 0.)
        self.assertAlmostEqual(self.step(False, 1.4), .5)


if __name__ == '__main__':
    unittest.main(verbosity=2)
