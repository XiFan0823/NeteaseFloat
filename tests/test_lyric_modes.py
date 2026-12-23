"""Exercise both lyric transitions through the actual editor, clock and Qt paint path."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

home = tempfile.TemporaryDirectory()
os.environ.update(NETEASEFLIGHT_HOME=home.name, QT_QPA_PLATFORM="offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFontDatabase, QFontMetrics, QImage, QPainter
from PySide6.QtWidgets import QApplication, QWidget
from nf.config import CONFIG, Config
from nf.ui.lyric_window import LyricWindow
from nf.ui.settings_dialog import SettingsDialog


def render(win):
    dpr = win.devicePixelRatioF()
    image = QImage(round(win.width()*dpr), round(win.height()*dpr), QImage.Format_RGBA8888)
    image.setDevicePixelRatio(dpr)
    image.fill(Qt.transparent)
    win.render(image)
    return image


class LyricModes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        fonts = Path(__file__).resolve().parents[1]/"nf/assets/fonts"
        for face in ("Inter.ttf", "NotoSansSC.ttf"):
            if QFontDatabase.addApplicationFont(str(fonts/face)) < 0:
                raise RuntimeError(f"Missing bundled font: {face}")
        CONFIG.set("window.font_family", "Noto Sans SC", save=False)

    def setUp(self):
        self.island = QWidget(None, Qt.FramelessWindowHint)
        self.island.setGeometry(188, 16, 84, 39)
        self.addCleanup(self.island.close)
        CONFIG.set("lyric", dict(enabled=True, gradient=False, anim_ms=420, gap=0, size=30,
                                 scale=.9, pad_y=13, width=750), save=False)
        CONFIG.set("window.anim_scale", 1., save=False)

    def window(self):
        win = LyricWindow(self.island)
        self.addCleanup(win.close)
        return win

    def test_gradient_keeps_overlapping_cjk_strokes(self):
        # The variable bold face uses intersecting contours. A hole at each
        # intersection can look like a scaling issue, even on a 2x raster.
        text = "把晚霞折进信封"
        CONFIG.set("lyric.scale", 1., save=False)
        CONFIG.set("lyric.size", 26, save=False)
        win = self.window()
        win.resize(460, win._strip_h())
        with patch.object(win, "devicePixelRatioF", return_value=2.):
            colors = QColor("#907ada"), QColor("#e0dcff")
            strip = win._strip_for(text, "", "_strip", colors=colors)
            self.assertEqual(strip.devicePixelRatio(), 2.)
            self.assertEqual(strip.width(), win.width()*2)
            cached = strip.toImage().convertToFormat(QImage.Format_RGBA8888)
            # Compare alpha coverage with Qt's normal text renderer, allowing
            # a small difference for hinting and antialiasing at the edges.
            normal = QImage(cached.size(), QImage.Format_RGBA8888)
            normal.setDevicePixelRatio(2.)
            normal.fill(Qt.transparent)
            font = win._font(win.line_px())
            metrics = QFontMetrics(font)
            origin = QPointF((win.width()-metrics.horizontalAdvance(text))*.5,
                             win._pad()[1]+metrics.ascent())
            with QPainter(normal) as p:
                p.setRenderHint(QPainter.TextAntialiasing, True)
                p.setFont(font)
                p.setPen(Qt.white)
                p.drawText(origin, text)
            expected = sum(bytes(normal.constBits())[3::4])
            self.assertGreater(expected, 0)
            self.assertAlmostEqual(sum(bytes(cached.constBits())[3::4])/expected, 1., delta=.04)

    def test_editor_and_timing(self):
        dialog = SettingsDialog()
        self.addCleanup(dialog.close)
        fields = {f.key: f.widget for p in dialog.pages for f in p.fields if not f.hidden}
        mode, duration = fields["lyric.transition"], fields["lyric.anim_ms"]
        self.assertEqual([mode.itemData(i) for i in range(mode.count())], ["classic", "continuous"])
        self.assertEqual((mode.currentData(), duration.value()), ("classic", 420))
        for index, ms in [(1, 1500), (0, 80)]:
            mode.setCurrentIndex(index)
            duration.setValue(ms)
            self.assertNotEqual(CONFIG.get("lyric.transition", "classic"), mode.currentData())
            self.assertTrue(dialog._on_apply())
            disk = Config()
            self.assertEqual(disk.get("lyric.transition"), mode.currentData())
            self.assertEqual(disk.get("lyric.anim_ms"), ms)
            win = self.window()
            win.set_pair("一", "二")
            win.set_pair("二", "三")
            end = win._anim_at + ms/1000
            for offset in (-.001, .001):
                with patch("nf.ui.motion.now", return_value=end + offset):
                    win.tick()
                self.assertEqual(win._anim_active, offset < 0)

    def frames(self, before, after, mode=None):
        if mode is not None:
            CONFIG.set("lyric.transition", mode, save=False)
        win = self.window()
        win.set_pair(*before, cue=(1, 0))
        baseline = render(win)
        win.set_pair(*after, cue=(1, 1))
        frames = []
        for step in range(21):
            win._anim_from = win._anim_to * step/20
            image = render(win)
            alpha = bytes(image.constBits())[3::4]
            self.assertGreater(max(alpha), 50)
            protected = max(0, round((self.island.geometry().bottom()+4-win.y())*image.devicePixelRatio()))
            self.assertEqual(max(alpha[:protected*image.width()], default=0), 0, (mode, step))
            frames.append(image)
        win.settle()
        self.assertEqual(baseline, frames[0])
        self.assertEqual(render(win), frames[-1])
        return frames

    def test_next_line_moves_once(self):
        common = "沿着星光穿过长长的街道"
        pair = ("月", common), (common, "夜")
        legacy = self.frames(*pair)
        self.assertEqual(legacy, self.frames(*pair, "classic"))
        frames = self.frames(*pair, "continuous")
        self.assertNotEqual(legacy[10], frames[10])
        # Only the long shared line reaches beyond the central two characters.
        centers = []
        for image in frames:
            width = image.width()
            alpha = bytes(image.constBits())[3::4]
            cut = width//2 - round(40*image.devicePixelRatio())
            rows = [y for y in range(image.height()) if max(alpha[y*width:y*width+cut]) > 35]
            self.assertLessEqual(rows[-1]-rows[0], 31*image.devicePixelRatio())
            centers.append((rows[0]+rows[-1])/2)
        self.assertTrue(all(a >= b for a, b in zip(centers, centers[1:])), centers)

    def test_translation_scrolls_separately(self):
        pair = ("Early light", "清晨微光"), ("Through the trees", "穿过树梢")
        classic = self.frames(*pair, "classic")
        continuous = self.frames(*pair, "continuous")
        self.assertNotEqual(classic[10], continuous[10])

    def test_no_split_through_shared_pixel(self):
        CONFIG.set("lyric.line_gap", 0, save=False)
        CONFIG.set("lyric.trans_scale", 1., save=False)
        CONFIG.set("lyric.transition", "continuous", save=False)
        win = self.window()
        win.set_pair("初夏", "微雨", cue=(1, 0))
        win.set_pair("微雨", "放晴", cue=(1, 1))
        # Some fonts put two adjacent lines on the same physical scanline.
        pixel = 1/win.devicePixelRatioF()
        win._old_contrast_sample_lines = (QRectF(5, 0, 40, 30.2*pixel),
                                          QRectF(5, 30.4*pixel, 40, 24))
        self.assertFalse(win._can_scroll())

    def test_pause_and_apply_during_scroll(self):
        for at, cue in [(.25, (1, 0)), (.75, (1, 1))]:
            CONFIG.set("lyric.transition", "continuous", save=False)
            win = self.window()
            win.set_pair("初夏", "微雨", cue=(1, 0))
            win.set_pair("微雨", "放晴", cue=(1, 1))
            win._anim_from = at * win._anim_to
            frame = render(win)
            CONFIG.set("lyric.transition", "classic", save=False)
            win.reload_config()
            self.assertEqual(render(win), frame)
            win.set_pair("放晴", "入夜", cue=(1, 2))
            win.freeze_for_pause()
            self.assertEqual(win._cue, cue)
            self.assertIsNone(win._pending_pair)
            self.assertFalse(win._anim_active)

    def test_different_elisions_do_not_turn_into_each_other(self):
        CONFIG.set("lyric.width", 300, save=False)
        CONFIG.set("lyric.transition", "continuous", save=False)
        win = self.window()
        long = "沿着星光穿过长长的街道" * 5
        win.set_pair("夜风", long, cue=(1, 0))
        win.set_pair(long, "月色", cue=(1, 1))
        self.assertNotEqual(win._old_strip_shown[1], win._strip_shown[0])
        win._anim_from = win._anim_to * .5
        # At midpoint two different rows fade past one another.
        image = render(win)
        self.assertLess(max(bytes(image.constBits())[3::4]), 235)


if __name__ == "__main__":
    unittest.main(verbosity=2)
