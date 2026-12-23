"""Measure the first visible lyric row and its clearance during an upward push."""
import os
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
profile = tempfile.TemporaryDirectory()
os.environ["NETEASEFLIGHT_HOME"] = profile.name
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtGui import QFontDatabase, QImage
from PySide6.QtWidgets import QApplication, QWidget

from nf.config import CONFIG
from nf.ui.lyric_window import LyricWindow


def set_options(options):
    for key, value in options.items():
        CONFIG.set(key, value, save=False)


def ink_top(window):
    dpr = window.devicePixelRatioF()
    image = QImage(round(window.width() * dpr), round(window.height() * dpr),
                   QImage.Format_RGBA8888_Premultiplied)
    image.setDevicePixelRatio(dpr)
    image.fill(Qt.transparent)
    window.render(image)
    alpha = bytes(image.constBits())[3::4]
    for row in range(image.height()):
        start = row * image.width()
        if max(alpha[start:start + image.width()]) > 8:
            return window.y() + row / dpr
    raise AssertionError("No rendered lyric pixels")


class TopmostLyricSpacing(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        # The Windows offscreen plugin can start without any installed fonts.
        # Register a real bold face to avoid measuring Qt's missing-glyph box.
        fonts = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"
        candidates = (fonts / "msyhbd.ttc", fonts / "segoeuib.ttf",
                      Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"))
        for path in candidates:
            font_id = QFontDatabase.addApplicationFont(str(path)) if path.is_file() else -1
            if font_id >= 0:
                cls.family = QFontDatabase.applicationFontFamilies(font_id)[0]
                cls.addClassCleanup(QFontDatabase.removeApplicationFont, font_id)
                break
        else:
            families = QFontDatabase.families()
            if not families:
                raise RuntimeError("A real font is required to check visible lyric spacing")
            cls.family = families[0]

    def setUp(self):
        set_options({"window.always_on_top": True, "window.animations_off": False,
                     "window.font_family": self.family,
                     "lyric.follow": True, "lyric.align_horizontal": False,
                     "lyric.size": 30, "lyric.scale": 1., "lyric.pad_y": 13,
                     "lyric.gradient": False, "lyric.width": 300, "lyric.gap": 0, "lyric.position_display": None,
                     "lyric.x": -1, "lyric.y": -1})
        self.island = QWidget(None, Qt.FramelessWindowHint)
        self.screen = self.island.screen().geometry()
        self.island.setGeometry(self.screen.center().x() - 55, self.screen.top() + 16, 110, 36)
        self.lyric = LyricWindow(self.island)
        self.addCleanup(self.island.close)
        self.addCleanup(self.lyric.close)
        self.lyric.set_pair("Hear me out,", "容我把话说完", cue=(1, 0))

    def position(self, inset):
        self.island.move(self.island.x(), self.screen.top() + inset)
        self.lyric.apply_geometry(snap_follow=True)
        return ink_top(self.lyric) - (self.island.y() + self.island.height())

    def test_resting_ink_tracks_small_top_insets(self):
        for inset in (16, 10):
            with self.subTest(inset=inset):
                self.assertAlmostEqual(self.position(inset), inset, delta=2.)

    def test_custom_gap_remains_additive(self):
        before = self.position(16)
        CONFIG.set("lyric.gap", 9, save=False)
        self.assertAlmostEqual(self.position(16) - before, 9, delta=1.)

    def test_middle_of_screen_does_not_introduce_a_large_gap(self):
        mid = self.screen.height() // 2
        CONFIG.set("window.always_on_top", False, save=False)
        legacy = self.position(mid)
        CONFIG.set("window.always_on_top", True, save=False)
        self.assertLessEqual(self.position(mid), legacy + 1.)

    def test_disabled_topmost_and_saved_vertical_position(self):
        set_options({"window.always_on_top": False, "lyric.gap": 7})
        self.position(10)
        self.assertEqual(self.lyric.y(), self.island.y() + self.island.height() + 7)
        saved_y = self.screen.top() + 180
        saved_x = self.screen.left() + 10
        for align in (False, True):
            with self.subTest(align=align):
                set_options({"window.always_on_top": True, "lyric.follow": False,
                             "lyric.align_horizontal": align, "lyric.y": saved_y, "lyric.x": saved_x})
                self.position(16)
                self.assertEqual(self.lyric.y(), saved_y)
                expected_x = (self.island.x() + (self.island.width() - self.lyric.width()) // 2
                              if align else saved_x)
                self.assertEqual(self.lyric.x(), expected_x)

    def test_visible_pixels_stay_clear_of_the_island_while_changing_cues(self):
        self.position(10)
        initial = self.lyric.geometry()
        self.lyric.set_pair("Next lyric", "下一句", cue=(1, 1))
        self.assertTrue(self.lyric._anim_active)
        for frame in range(25):
            self.lyric._anim_from = self.lyric._anim_to * frame / 24.
            with self.subTest(frame=frame):
                self.assertEqual(self.lyric.geometry(), initial)
                self.assertGreaterEqual(ink_top(self.lyric),
                                        self.island.y() + self.island.height() + 3.)


if __name__ == "__main__":
    unittest.main()
