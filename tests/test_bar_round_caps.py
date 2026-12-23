"""Thin spectrum bars retain antialiased end caps at native pixel scale."""
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ['QT_QPA_PLATFORM'] = 'offscreen'
temporary = tempfile.TemporaryDirectory()
os.environ['NETEASEFLIGHT_HOME'] = temporary.name

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QImage, QPainter
from nf.ui.island import paint_bars


def render(dpr, physical_width, physical_height, ratio=.5, *, painter_scale=1.0,
           reference=False, gradient=False):
    image = QImage(25, 25, QImage.Format_ARGB32_Premultiplied)
    image.setDevicePixelRatio(dpr)
    image.fill(Qt.transparent)
    logical_per_pixel = 1 / (dpr * painter_scale)
    x = 9.2 * logical_per_pixel
    y = 10.0 * logical_per_pixel
    width = physical_width * logical_per_pixel
    height = physical_height * logical_per_pixel
    top = QColor('#ff8070') if gradient else QColor('white')
    bottom = QColor('#88aaff') if gradient else None
    with QPainter(image) as painter:
        painter.setRenderHint(QPainter.Antialiasing)
        painter.scale(painter_scale, painter_scale)
        if reference:
            painter.setPen(Qt.NoPen)
            painter.setBrush(top)
            radius = min(width * ratio, height * .5, width * .5)
            painter.drawRoundedRect(QRectF(x, y, width, height), radius, radius)
        else:
            paint_bars(painter, x + width, y + height / 2, [height], top,
                       bar_w=width, corner_ratio=ratio, color2=bottom)
    return image


def coverage(image):
    pixels = image.constBits()
    return [sum(pixels[y * image.bytesPerLine() + 3:(y + 1) * image.bytesPerLine():4])
            for y in range(image.height())]


def main():
    for dpr, scale in ((1., 1.), (1.25, 1.), (1.5, 1.), (2., 1.), (1.25, .8)):
        narrow = coverage(render(dpr, 1.05, 4., painter_scale=scale))
        square = coverage(render(dpr, 1.05, 4., ratio=0., painter_scale=scale))
        assert all(value == 0 for value in narrow[:10] + narrow[14:]), narrow
        assert narrow[10] < .77 * square[10] and narrow[13] < .77 * square[13], (dpr, narrow)
        assert abs(narrow[11] - square[11]) <= 5 and abs(narrow[12] - square[12]) <= 5
        # The lowest bar still rounds both ends within its original box.
        dot = coverage(render(dpr, 2.1, 2.1, painter_scale=scale))
        box = coverage(render(dpr, 2.1, 2.1, ratio=0., painter_scale=scale))
        assert sum(dot) < .88 * sum(box)
        assert all(value == 0 for value in dot[:10] + dot[13:]), dot
    for ratio, width in ((0., 1.05), (.3, 1.05), (.5, 4.)):
        image = render(1., width, 5., ratio)
        assert image == render(1., width, 5., ratio, reference=True), (ratio, width)
    gradient = render(1., 2., 7., gradient=True)
    assert gradient.pixelColor(10, 11).red() > gradient.pixelColor(10, 11).blue()
    assert gradient.pixelColor(10, 15).blue() > gradient.pixelColor(10, 15).red()
    print('PASS narrow end coverage, short bars, fixed bounds, all DPRs, square/partial settings and gradient')


if __name__ == '__main__':
    main()
