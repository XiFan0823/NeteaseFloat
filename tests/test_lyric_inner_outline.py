"""Compare actual Qt lyric frames, including the alpha mask of O-shaped glyphs."""
import os
import sys
import tempfile
from itertools import groupby
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
temporary = tempfile.TemporaryDirectory()
os.environ["NETEASEFLIGHT_HOME"] = temporary.name
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFontDatabase, QImage, QPainter
from PySide6.QtWidgets import QApplication, QWidget

from nf.config import CONFIG
from nf.ui.lyric_window import LyricWindow


def render(window, dark, amount):
    window._contrast_alpha = 0 if dark else amount
    window._dark_contrast_alpha = amount if dark else 0
    dpr = window.devicePixelRatioF()
    image = QImage(round(window.width() * dpr), round(window.height() * dpr),
                   QImage.Format_RGBA8888_Premultiplied)
    image.setDevicePixelRatio(dpr)
    image.fill(Qt.transparent)
    with QPainter(image) as painter:
        painter.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform)
        window._paint(painter)
    return bytes(image.constBits()), image.width()


def inspect_lines(pixels, width, dpr):
    # Each line is a single O. The center scanline cuts through its counter
    # and the neighboring empty space on both sides.
    alpha = pixels[3::4]
    rows = range(len(alpha) // width)
    ranges = [list(group) for ink, group in groupby(
        rows, lambda y: any(alpha[y * width:(y + 1) * width])) if ink]
    assert len(ranges) == 2, "The original and translation must both be visible"
    lines = []
    for ys in ranges:
        y = ys[len(ys) // 2]
        start = y * width
        row = alpha[start:start + width]
        ink = [x for x, a in enumerate(row) if a]
        hole = [start + x for x in range(ink[0], ink[-1]) if row[x] == 0]
        assert len(hole) > 4 * dpr, "The chosen font must have an open counter"
        radius = max(1, round(dpr))
        core = []
        for y in ys[radius:-radius]:
            for x in range(ink[0], ink[-1] + 1):
                i = y * width + x
                if all(alpha[i + dy * width + dx] == 255
                       for dy in range(-radius, radius + 1)
                       for dx in range(-radius, radius + 1)):
                    core.append(i)
        assert core, "The glyph needs fully opaque pixels away from its contour"
        lines.append((range(ys[0] * width, (ys[-1] + 1) * width), hole, core))
    return lines


def check_frames(window, dark, *, moving):
    plain, width = render(window, dark, 0)
    lines = [] if moving else inspect_lines(plain, width, window.devicePixelRatioF())
    sign = -1 if dark else 1
    last_change = 0
    for amount in (.25, .6, 1.):
        painted, _ = render(window, dark, amount)
        a, b = plain[3::4], painted[3::4]
        if a != b:
            outside = sum(aa == 0 and bb != 0 for aa, bb in zip(a, b))
            holes = sum(b[i] != 0 for _, hole, _ in lines for i in hole)
            raise AssertionError(f"Inner edge changed glyph coverage at {amount=}: "
                                 f"{outside} newly painted, {holes} inside O counters, "
                                 f"max alpha delta {max(abs(x-y) for x, y in zip(a,b))}")
        # Premultiplied red measures tint strength even on a faded scroll layer.
        tint = [sign * (new - old) for old, new in zip(plain[::4], painted[::4])]
        assert min(tint) >= -1, "Edge colors moved in the wrong direction"
        total = sum(tint)
        assert total > last_change + 20, "The edge must visibly strengthen throughout the fade"
        last_change = total
        for span, hole, core in lines:
            assert max(tint[i] for i in span) > 2, "One lyric line did not get an edge"
            assert all(not b[i] for i in hole), "Stroke spilled into a glyph counter"
            assert all(plain[4*i:4*i+4] == painted[4*i:4*i+4] for i in core), (
                "The solid interior changed color")


def main():
    app = QApplication.instance() or QApplication([])
    font = QFontDatabase.addApplicationFont(str(ROOT / "nf/assets/fonts/NotoSansSC.ttf"))
    assert font >= 0
    CONFIG.set("window.font_family", QFontDatabase.applicationFontFamilies(font)[0], save=False)
    CONFIG.set("window.animations_off", False, save=False)
    CONFIG.set("lyric.size", 48, save=False)
    CONFIG.set("lyric.trans_scale", .85, save=False)
    CONFIG.set("lyric.width", 330, save=False)
    host = QWidget()
    for scale in (.85, 1.4):
        CONFIG.set("lyric.scale", scale, save=False)
        for dark in (True, False):
            window = LyricWindow(host)
            try:
                window._background_contrast.timer.stop()
                colors = ("#9ccfe1", "#d1deea") if dark else ("#222c44", "#3b415c")
                window._live_text_colors = lambda: tuple(QColor(c) for c in colors)
                window.set_pair("O", "O", cue=(1, 0))
                window.apply_geometry()
                check_frames(window, dark, moving=False)
                window.set_pair("O88", "88O", cue=(1, 1))
                assert window._anim_active
                window._anim_from = .38 * window._anim_to
                layers = window._push_layers()
                assert all(0 < opacity < 1 for _, opacity in layers)
                check_frames(window, dark, moving=True)
            finally:
                window._background_contrast.close()
                window.close()
    print(f"PASS lyric inner edge: both lines, counters, three fade levels, "
          f"two lyric scales, scroll, DPR {host.devicePixelRatioF():g}")
    app.quit()


if __name__ == "__main__":
    main()
