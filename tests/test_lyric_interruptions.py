"""Exercise actual offscreen lyric windows across interruptions and width changes."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
profile = tempfile.TemporaryDirectory()
os.environ["NETEASEFLIGHT_HOME"] = profile.name
os.environ["QT_QPA_PLATFORM"] = "offscreen"

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFontDatabase, QImage
from PySide6.QtWidgets import QApplication, QWidget
from nf.config import CONFIG
from nf.ui.lyric_window import LyricWindow


class LyricInterruptions(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        path = Path(__file__).resolve().parents[1] / "nf/assets/fonts/NotoSansSC.ttf"
        face = QFontDatabase.addApplicationFont(str(path))
        cls.family = QFontDatabase.applicationFontFamilies(face)[0]
        cls.addClassCleanup(QFontDatabase.removeApplicationFont, face)

    def setUp(self):
        for key, value in {
            "window.font_family": self.family, "window.animations_off": False,
            "window.anim_scale": 1.0, "lyric.follow": True, "lyric.align_horizontal": False,
            "lyric.width": 330, "lyric.size": 28, "lyric.gradient": False,
            "lyric.x": 20, "lyric.y": 80, "lyric.position_display": None,
        }.items():
            CONFIG.set(key, value, save=False)
        self.island = QWidget(None, Qt.FramelessWindowHint)
        center = self.island.screen().availableGeometry().center()
        self.island.setGeometry(center.x() - 48, 16, 96, 39)
        self.island._colors = lambda: (QColor(Qt.white), QColor(Qt.white))
        self.w = LyricWindow(self.island)
        self.w._background_contrast.timer.stop()
        self.addCleanup(self.island.close)
        self.addCleanup(self.w.close)
        self.addCleanup(self.w._background_contrast.close)

    def pair(self, index, text, translation="", track=1):
        self.w.set_pair(text, translation, cue=(track, index))

    def finish(self):
        self.w._anim_at -= 5.
        self.w.tick()

    def frame(self):
        dpr = self.w.devicePixelRatioF()
        image = QImage(round(self.w.width() * dpr), round(self.w.height() * dpr),
                       QImage.Format_RGBA8888_Premultiplied)
        image.setDevicePixelRatio(dpr)
        image.fill(Qt.transparent)
        self.w.render(image)
        return image

    def test_first_cue_honors_free_placement(self):
        CONFIG.set("lyric.follow", False, save=False)
        self.pair(0, "Intro")
        self.assertEqual((self.w.x(), self.w.y()), (20, 80))
        self.assertEqual(self.w.width(), self.w._want_width())
        self.assertEqual(self.w.height(), self.w._content_height())
        self.assertFalse(self.w._anim_active)

    def test_autowidth_keeps_center_on_resize_and_late_translation(self):
        CONFIG.set("lyric.width", 0, save=False)
        self.pair(0, "A")
        self.w.apply_geometry(snap_follow=True)
        before = self.w.width()
        center = self.island.geometry().center().x()
        self.pair(1, "B")
        self.pair(1, "B", "A translation wider than the original")
        self.assertGreater(self.w.width(), before)
        self.assertAlmostEqual(self.w.geometry().center().x(), center, delta=1)
        self.assertFalse(self.w._follow_timer.isActive())
        self.finish()
        self.pair(2, "C")
        self.finish()
        self.assertEqual(self.w.width(), before)
        self.assertAlmostEqual(self.w.geometry().center().x(), center, delta=1)
        self.assertFalse(self.w._follow_timer.isActive())

    def test_panel_interruption_consumes_latest_translation_once(self):
        self.pair(0, "A")
        self.pair(1, "B")
        self.pair(2, "C")
        self.pair(2, "C", "翻译")
        self.w.settle()
        self.assertEqual((self.w._cue, self.w._line2), ((1, 2), "翻译"))
        self.assertIsNone(self.w._pending_pair)
        self.assertFalse(self.w._push_timer.isActive())
        self.pair(3, "D")
        self.finish()
        self.assertEqual(self.w._cue, (1, 3))
        self.assertFalse(self.w._anim_active)

    def test_same_text_newer_cue_supersedes_queued_text(self):
        self.pair(0, "A")
        self.pair(1, "B")
        self.pair(2, "C")
        self.pair(3, "B")
        self.assertIsNone(self.w._pending_pair)
        self.finish()
        self.assertEqual(self.w._cue, (1, 3))
        self.assertFalse(self.w._anim_active)
        self.assertFalse(self.w._push_timer.isActive())

    def test_queued_cue_still_advances_if_translation_makes_rows_identical(self):
        self.pair(0, "A")
        self.pair(1, "Chorus")
        self.pair(2, "Chorus", "合唱")
        self.pair(1, "Chorus", "合唱")
        self.finish()
        self.assertEqual(self.w._cue, (1, 2))
        self.assertFalse(self.w._anim_active)

    def test_return_to_same_track_cancels_queued_switch(self):
        self.pair(0, "A")
        self.pair(1, "B")
        self.pair(0, "Other", track=2)
        self.pair(1, "B")
        self.finish()
        self.assertEqual(self.w._cue, (1, 1))
        self.assertFalse(self.w._anim_active)

    def test_pause_retains_more_visible_layer(self):
        self.pair(0, "A")
        self.pair(1, "B")
        self.pair(2, "C")
        self.w._anim_from = self.w._anim_to * .46
        (_, old_alpha), (_, new_alpha) = self.w._push_layers()
        self.assertGreater(new_alpha, old_alpha)
        self.w.freeze_for_pause()
        self.assertEqual(self.w._cue, (1, 1))
        self.assertIsNone(self.w._pending_pair)
        self.assertFalse(self.w._push_timer.isActive())

    def test_fade_does_not_dip_at_the_handover(self):
        self.pair(0, "A")
        self.pair(1, "B")
        # Both layer alphas contribute to legibility. A second ease on top
        # of the already eased position used to dim their sum below 0.69.
        for i in range(101):
            self.w._anim_from = self.w._anim_to * i / 100.
            self.assertGreaterEqual(sum(a for _, a in self.w._push_layers()), .83)

    def test_inactive_lyrics_release_cached_layers(self):
        self.w._dark_contrast_alpha = 1.
        self.pair(0, "A", "第一句")
        self.frame()
        self.pair(1, "B", "第二句")
        self.w._anim_from = self.w._anim_to * .4
        self.frame()
        self.finish()
        self.assertIsNone(self.w._old_strip)
        self.assertIsNone(getattr(self.w, "_old_dark_outline", None))
        self.assertIsNone(getattr(self.w, "_old_edged_strip", None))
        self.w.clear()
        empty = self.frame()
        self.assertFalse(any(empty.constBits()))
        self.assertIsNone(self.w._strip)
        self.assertIsNone(getattr(self.w, "_dark_outline", None))
        self.assertIsNone(getattr(self.w, "_edged_strip", None))

    def test_no_motion_stops_follow(self):
        self.pair(0, "A")
        self.w.apply_geometry(snap_follow=True)
        self.island.move(self.island.x() - 14, self.island.y() + 5)
        self.w.apply_geometry()
        self.assertTrue(self.w._follow_timer.isActive())
        CONFIG.set("window.animations_off", True, save=False)
        self.w.reload_config()
        self.assertFalse(self.w._follow_timer.isActive())
        self.assertAlmostEqual(self.w.geometry().center().x(), self.island.geometry().center().x(), delta=1)

    def test_follow_tracks_elapsed_time_even_after_missed_frames(self):
        # Leave room for a 64-DIP drag even on a 400-DIP offscreen display.
        CONFIG.set("lyric.width", 190, save=False)
        self.pair(0, "A")
        start = self.island.pos()
        def follow(interval, frames):
            self.island.move(start)
            self.w.apply_geometry(snap_follow=True)
            start_x = self.w.x()
            self.island.move(start.x() + 64, start.y())
            with patch("nf.ui.motion.frame_interval", return_value=interval), \
                    patch("nf.ui.motion.now") as now:
                now.return_value = 40.
                self.w.apply_geometry()
                self.assertEqual(self.w._follow_timer.interval(), interval)
                for elapsed in frames:
                    now.return_value = 40 + elapsed / 1000
                    self.w._follow_step()
                delta = self.w.x() - start_x
                self.assertGreater(delta, 0)
                self.assertLess(delta, 64)
                now.return_value = 40.32
                self.w._follow_step()
                self.assertEqual(self.w.x() - start_x, 64)
                self.assertFalse(self.w._follow_timer.isActive())
                return delta

        self.assertEqual(follow(16, [16, 32, 48]), follow(8, [8, 16, 24, 32, 40, 48]))
        self.assertEqual(follow(16, [16, 32, 48]), follow(8, [8, 48]))

    def test_translucent_gradient_preserves_the_inner_mask(self):
        self.w._live_text_colors = lambda: (QColor(212, 235, 249, 176), QColor(244, 246, 255, 208))
        self.pair(0, "Words", "两行")
        original = self.frame()
        self.w._dark_contrast_alpha = 1.
        outlined = self.frame()
        self.assertEqual(bytes(original.constBits())[3::4], bytes(outlined.constBits())[3::4])
        self.assertNotEqual(original, outlined)


if __name__ == "__main__":
    unittest.main(verbosity=2)
