"""Replay bright detail underneath one lyric line, including the rendered stroke."""
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
data = tempfile.TemporaryDirectory()
os.environ["NETEASEFLIGHT_HOME"] = data.name
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QFontDatabase, QImage, QPainter, QPixmap
from PySide6.QtWidgets import QApplication, QWidget
from nf.config import CONFIG
from nf.ui import background_contrast as contrast
from nf.ui.lyric_window import LyricWindow


def fixture(window, color):
    dpr = window.devicePixelRatioF()
    image = QImage(round(window.width() * dpr), round(window.height() * dpr),
                   QImage.Format_RGB32)
    image.setDevicePixelRatio(dpr)
    image.fill(QColor(color))
    return image


def detail(background, line):
    # Large block H glyphs on a dark UI. The fixture also works with Qt
    # offscreen builds that do not have the local CJK fonts installed.
    top = line.top() + line.height() * .05
    height = line.height() * .9
    advance = line.width() * .1
    with QPainter(background) as painter:
        for index in range(4):
            left = line.center().x() + (index - 2) * advance
            painter.fillRect(QRectF(left, top, advance * .19, height), Qt.white)
            painter.fillRect(QRectF(left + advance * .55, top, advance * .19, height), Qt.white)
            painter.fillRect(QRectF(left, top + height * .4, advance * .7, height * .2), Qt.white)


def observation(image, points, key):
    rows = tuple(tuple(contrast.srgb_luminance(*image.pixelColor(x, y).getRgb()[:3])
                       for x, y in line) for line in points)
    return contrast.LyricBackdrop(rows, key)


def draw(lyric, background):
    image = background.copy()
    with QPainter(image) as painter:
        lyric._paint(painter)
    return image


def screenshot_observation(path, key):
    # This optional check reads the user's original in place, and reconstructs
    # a glyph mask from its distinctive cyan foreground. No image is saved.
    image = QImage(str(path))
    assert image.size().toTuple() == (821, 186)
    lines = (QRectF(132, 68, 643, 28), QRectF(311, 107, 287, 19))
    mask = QImage(image.size(), QImage.Format_ARGB32_Premultiplied)
    mask.fill(Qt.transparent)
    for rect in lines:
        rect = rect.toAlignedRect()
        for y in range(rect.top(), rect.bottom() + 1):
            for x in range(rect.left(), rect.right() + 1):
                r, g, b, _ = image.pixelColor(x, y).getRgb()
                if 25 < r < 155 and g - r > 45 and b - g > 15 and b > 120:
                    mask.setPixelColor(x, y, Qt.white)
    points = contrast.lyric_sample_points(QPixmap.fromImage(mask), lines)
    assert len(points) == 2 and all(points)
    return observation(image, points, key)


def main():
    app = QApplication([])
    # Offscreen Qt on Windows can substitute filled rectangles for every
    # letter; use an actual shipped face when measuring spaces between glyphs.
    font = Path(__file__).resolve().parents[1] / "nf/assets/fonts/NotoSansSC.ttf"
    font_id = QFontDatabase.addApplicationFont(str(font))
    assert font_id >= 0
    CONFIG.set("window.font_family", QFontDatabase.applicationFontFamilies(font_id)[0], save=False)
    CONFIG.set("window.animations_off", True, save=False)
    host = QWidget()
    lyric = LyricWindow(host)
    cyan = QColor("#3eabd9"), QColor("#77ccf0")
    lyric._live_text_colors = lambda: cyan
    lyric.set_pair("Across the screen there is a long line", "下方简短的译文", cue=(1, 0))
    lyric.resize(640, lyric._content_height())
    strip = lyric._text_strip()
    key = strip.cacheKey()
    lines = lyric._contrast_sample_lines
    points = contrast.lyric_sample_points(strip, lines)
    assert len(points) == 2 and all(points)
    mask = strip.toImage()
    assert all(mask.pixelColor(x, y).alpha() == 0
               for row in points for x, y in row), "The sampler read the lyric itself"
    background = fixture(lyric, "#222222")
    detail(background, lines[0])

    def sample(background):
        return observation(draw(lyric, background), points, key)

    clean = sample(fixture(lyric, "#151515"))
    busy = sample(background)
    light = sample(fixture(lyric, "#f4f4f4"))
    similar = sample(fixture(lyric, "#65bada"))
    grey = sample(fixture(lyric, "#ababab"))
    detector = lyric._background_contrast
    detector.timer.stop()
    time = [10.]

    def see(frame, elapsed):
        time[0] += elapsed
        detector._received(frame)

    def settle(frame):
        for _ in range(5):
            see(frame, .16)

    def active():
        return lyric._dark_contrast_alpha > .9

    with patch("time.monotonic", side_effect=lambda: time[0]):
        settle(clean)
        assert not active() and lyric._contrast_alpha == 0
        plain = draw(lyric, background)
        see(busy, .15)
        see(busy, .15)
        assert not active(), "One brief bright detail must not switch the stroke"
        see(clean, .01)
        see(busy, .15)
        see(busy, .15)
        assert not active(), "Separate flashes must not count as one continuous change"
        settle(busy)
        assert active(), "Local white lettering underneath the first line was missed"
        outlined = draw(lyric, background)
        edge = lyric._outline_for_strip(strip, False, dark=True).toImage()
        assert all(edge.pixelColor(x, y).alpha() == 0
                   for row in points for x, y in row), "The sampler read the active stroke"
        old = bytes(plain.constBits())
        new = bytes(outlined.constBits())
        # On BGRA/RGB32 pixels, a dark stroke will attenuate all channels.
        darker = sum(old[i] - new[i] > 8 and old[i+1] - new[i+1] > 8
                     and old[i+2] - new[i+2] > 8 for i in range(0, len(old), 4))
        assert darker > 12, darker
        assert lyric._text_strip().cacheKey() == key, "Outlining rebuilt the foreground"
        clean_under_outlined_text = sample(fixture(lyric, "#151515"))
        see(clean_under_outlined_text, .15)
        assert active(), "The stroke disappeared on a single dark frame"
        settle(clean_under_outlined_text)
        assert not active(), "A stroke sampled itself and never cleared"
        settle(similar)
        assert active(), "Cyan on a similar background should get a dark edge"
        settle(clean)
        settle(grey)
        assert active(), "Similar luminance needs an edge even when the hues differ"
        settle(clean)
        settle(light)
        assert active(), "Cyan on a clean pale background should get a dark edge"
        if len(sys.argv) > 1:
            settle(clean)
            captured = screenshot_observation(Path(sys.argv[1]), key)
            settle(captured)
            assert active(), "Attached screenshot still fails to select the dark outline"
            print("PASS original screenshot replay")
    print(f"PASS black/white, cyan-on-cyan, partial lettering, dwell; {darker} darkened pixels")
    detector.close()
    lyric.close()
    app.quit()


if __name__ == "__main__":
    main()
