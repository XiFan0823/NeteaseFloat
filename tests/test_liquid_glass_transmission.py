"""Clear glass preserves the background and refracts it along its edge."""
import os
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ['QT_QPA_PLATFORM'] = 'offscreen'
with tempfile.TemporaryDirectory() as home:
    os.environ['NETEASEFLIGHT_HOME'] = home
    from nf.ui.glass_backdrop import GlassBackdrop, _Request, _Viewport, _black_rect
    from nf.ui.liquid_glass import GlassTexture, LiquidGlass, prepare_texture

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QImage, QPainter, QPainterPath
from PySide6.QtWidgets import QApplication


def main():
    app = QApplication([])
    material = LiquidGlass()
    rect = QRectF(0, 0, 180, 72)
    path = QPainterPath()
    path.addRoundedRect(rect, 20, 20)
    black = QImage(180, 72, QImage.Format_RGB32)
    black.fill(Qt.black)

    def render(backdrop, strength, background=Qt.transparent, opacity=1.0, blur=.55, tint=.08):
        image = QImage(180, 72, QImage.Format_ARGB32_Premultiplied)
        image.fill(Qt.transparent if isinstance(background, QImage) else background)
        with QPainter(image) as painter:
            if isinstance(background, QImage):
                painter.drawImage(0, 0, background)
            painter.setOpacity(opacity)
            material.paint(painter, path, backdrop, strength, blur=blur, tint=tint)
        return image

    missing = QImage(180, 72, QImage.Format_ARGB32_Premultiplied)
    missing.fill(Qt.transparent)
    white = black.copy()
    white.fill(Qt.white)
    tint_alpha = [render(None, .55, tint=tint).pixelColor(90, 36).alpha()
                  for tint in (0.0, .08, .25, .50)]
    assert tint_alpha == [0, 20, 64, 128], tint_alpha
    assert render(None, .55, tint=0.0).pixelColor(90, 0).alpha() > 0
    for strength in (0.0, .55, 1.0):
        glass = render((missing, rect), strength)
        assert glass.pixelColor(0, 0).alpha() == 0
        assert 0 < glass.pixelColor(90, 36).alpha() <= 55, strength
        for x, y in ((90, 0), (90, 2), (90, 36), (90, 71)):
            color = glass.pixelColor(x, y)
            assert color.red() == color.green() == color.blue(), color
        light = render((missing, rect), strength, Qt.white).pixelColor(90, 36)
        dark = render((missing, rect), strength, Qt.black).pixelColor(90, 36)
        assert light.red() - dark.red() >= 200, (strength, light, dark)
        captured_light = render((white, rect), strength, white).pixelColor(90, 36)
        captured_dark = render((black, rect), strength, black).pixelColor(90, 36)
        assert captured_dark.red() == captured_dark.green() == captured_dark.blue(), captured_dark
        assert captured_light.red() - captured_dark.red() >= 200, (strength, captured_light, captured_dark)
        clipped = render((black, QRectF(0, 0, 90, 72)), strength)
        fallback = render(None, strength)
        assert clipped.pixelColor(135, 36) == fallback.pixelColor(135, 36), strength

    blue = black.copy()
    blue.fill(QColor('#147fff'))
    expanded_rect = QRectF(.25, .5, 390, 178)
    expanded_source = QImage(392, 180, QImage.Format_RGB32)
    expanded_source.fill(blue.pixelColor(90, 36))
    for strength in (.25, .55, 1.0):
        frame = prepare_texture(expanded_source, 392, 180, .55, expanded_rect, strength)
        assert set(bytes(frame.refracted.constBits())[3::4]) == {255}, strength

    # Keep desktop pixels under the old crop while the capture worker catches up
    # with a growing contour. Paint the newly exposed part using the tint alone.
    view = _Viewport(1, 0, 0, 1.0, (0, 0, 500, 500))
    old_request = _Request(0, 1, (0, 0, 120, 72), 1.0)
    provider = SimpleNamespace(
        _desktop=SimpleNamespace(viewport=lambda _: view),
        _stopped=SimpleNamespace(is_set=lambda: False),
        _overlay=SimpleNamespace(isVisible=lambda: True),
        _wanted=QRectF(0, 0, 120, 72), _capture_rect=QRectF(rect),
        _outline_path=None, _moving_until=0.0,
        _timer=SimpleNamespace(isActive=lambda: True), _frame_request=old_request,
        _last_capture_at=time.monotonic(), _frame=GlassTexture(blue),
    )
    backdrop = GlassBackdrop.image_for(provider, rect, rect, path)
    assert backdrop is not None, 'Expanding beyond one edge dropped the entire desktop sample'
    moving_until = provider._moving_until
    assert moving_until > provider._last_capture_at
    GlassBackdrop.image_for(provider, rect, rect, path)
    assert provider._moving_until == moving_until, 'Stable geometry prolonged the moving atlas'
    expanding = render(backdrop, .55, tint=.30)
    assert expanding.pixelColor(90, 36).alpha() == 255
    assert expanding.pixelColor(150, 36).alpha() == 76
    assert GlassBackdrop.image_for(provider, rect.translated(200, 0)) is None
    assert provider._moving_until == 0.0, 'The steady renderer should immediately regain full detail'

    # A cheaper moving lens still refracts and preserves the entire opaque crop.
    reduced = prepare_texture(expanded_source, 392, 180, .55, expanded_rect, .55,
                              atlas_limit=(160, 80))
    assert (reduced.refracted.width(), reduced.refracted.height()) == (160, 80)
    assert set(bytes(reduced.refracted.constBits())[3::4]) == {255}
    assert (frame.refracted.width(), frame.refracted.height()) == (288, 144)

    blue_through_glass = render((blue, rect), .55).pixelColor(90, 36)
    assert blue_through_glass.blue() > blue_through_glass.green() > blue_through_glass.red()
    alpha = [render((blue, rect), .55, opacity=value).pixelColor(90, 36).alpha()
             for value in (0.0, .25, .5, 1.0)]
    assert alpha[0] == 0 and alpha == sorted(set(alpha)), alpha
    striped = black.copy()
    with QPainter(striped) as painter:
        for x in range(0, striped.width(), 8):
            painter.fillRect(x, 0, 4, striped.height(), Qt.white)
    contrasts = []
    for blur in (0.0, .55, .85, 1.0):
        sample = render((striped, rect), 0.0, striped, blur=blur)
        reds = [sample.pixelColor(x, 36).red() for x in range(64, 116)]
        contrasts.append(max(reds) - min(reds))
    assert contrasts[1] >= contrasts[0] * .8, contrasts
    assert contrasts[1] > contrasts[2] > contrasts[3], contrasts
    assert contrasts[3] < contrasts[0] * .25, contrasts

    # Strong blur should round off a sharp edge smoothly on both axes instead
    # of imposing the linear slopes of a 1/10-size texture.
    for horizontal in (False, True):
        step = QImage(192, 192, QImage.Format_RGB32)
        step.fill(Qt.black)
        with QPainter(step) as painter:
            light = QRectF(96, 0, 96, 192) if horizontal else QRectF(0, 96, 192, 96)
            painter.fillRect(light, Qt.white)
        blurred = prepare_texture(step, 192, 192, 1.0).image.scaled(
            192, 192, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
        values = [blurred.pixelColor(x, 96).red() if horizontal else blurred.pixelColor(96, x).red()
                  for x in range(192)]
        slopes = [last - first for first, last in zip(values, values[1:])]
        assert values[0] == 0 and values[-1] == 255 and min(slopes) >= 0, values
        assert sum(15 <= value <= 240 for value in values) >= 22, values
        assert max(abs(first - last) for first, last in zip(slopes, slopes[1:])) <= 5, slopes

    # Filtering uses premultiplied RGBA and extends edge pixels rather than
    # mixing uniform fills with black or transparency at the crop boundary.
    for color in (QColor('#147fff'), QColor(123, 77, 168, 181), QColor(Qt.transparent)):
        uniform = QImage(392, 180, QImage.Format_ARGB32_Premultiplied)
        uniform.fill(color)
        blurred = prepare_texture(uniform, 392, 180, 1.0).image
        assert blurred == uniform.scaled(blurred.size(), Qt.IgnoreAspectRatio, Qt.SmoothTransformation)

    colored_bars = black.copy()
    colored_bars.fill(QColor('#0020ff'))
    with QPainter(colored_bars) as painter:
        for y in range(0, colored_bars.height(), 8):
            painter.fillRect(0, y, colored_bars.width(), 4, QColor('#ff1800'))
    straight = render((colored_bars, rect), 0.0, colored_bars, blur=0.0)

    def red_minus_blue(image, x, y):
        color = image.pixelColor(x, y)
        return color.red() - color.blue()

    # A neutral tint or highlight cannot change a red stripe to blue or vice versa.
    columns = (34, 46, 58, 70, 109, 121, 133, 145)
    edge_shifts = {}
    for strength in (.55, 1.0):
        frame = prepare_texture(colored_bars, rect.width(), rect.height(), 0.0, rect, strength)
        assert frame.refracted is not None and not frame.refracted.isNull()
        refracted = render((frame, rect), strength, colored_bars, blur=0.0)
        shifts = []
        for rows in (range(3, 9), range(63, 69)):
            balances = [(red_minus_blue(straight, x, y), red_minus_blue(refracted, x, y))
                        for x in columns for y in rows]
            shifts.append(sum(a * b < 0 and min(abs(a), abs(b)) >= 48 for a, b in balances))
        assert min(shifts) >= 4, (strength, shifts)
        edge_shifts[strength] = shifts
        for x in columns:
            for y in (row for row in range(20, 52) if row % 4 in (1, 2)):
                a = red_minus_blue(straight, x, y)
                b = red_minus_blue(refracted, x, y)
                assert a * b > 0 and min(abs(a), abs(b)) >= 128, (strength, x, y, a, b)

    # Along a straight horizontal edge, the lens must bend vertically.
    gradient = QImage(180, 72, QImage.Format_RGB32)
    with QPainter(gradient) as painter:
        for x in range(180):
            painter.fillRect(x, 0, 1, 72, QColor(x, 0, 0))
    frame = prepare_texture(gradient, 180, 72, 0.0, rect, .55)
    for x in range(36, 145, 9):
        sample_x = int((x+.5) / rect.width() * frame.refracted.width())
        red = frame.refracted.pixelColor(sample_x, 4).red()
        assert abs(red-x) <= 2, (x, red)

    stale = GlassTexture(black, rect.translated(5.25, 0), white)
    for opacity, expected in ((1.0, 255), (.60, 153)):
        mid = render((stale, rect), .55, opacity=opacity, tint=0.0).pixelColor(90, 36)
        assert abs(mid.alpha()-expected) <= 1 and abs(mid.red()-128) <= 2, mid

    pixels = bytearray(b'\x00\x00\x00\xff' * 12)
    pixels[4 * 6] = 64
    assert _black_rect(pixels, 4, -2, 7, (-2, 7, 0, 10))
    assert not _black_rect(pixels, 4, -2, 7, (0, 7, 2, 10))
    print('PASS clear center, edge refraction, partial moving capture, and progressive blur',
          edge_shifts, contrasts)


if __name__ == '__main__':
    main()
