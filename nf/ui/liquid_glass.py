"""Paint a screen-aligned glass lens inside the current window outline.

The lens uses the current window contour and a convex bevel. The optical
model was informed by anuero/LiquidGlass and sohumsuthar/liquid-glass.
"""

from array import array
from dataclasses import dataclass
from functools import lru_cache
from math import asin, atan, ceil, exp, floor, sin, sqrt, tan
from operator import itemgetter

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import (QBrush, QColor, QImage, QLinearGradient, QPainter,
                           QPainterPath, QPen, QTransform)

from ..config import CONFIG


def glass_enabled():
    return bool(CONFIG.get("window.bg_enabled", True)
                and CONFIG.get("window.liquid_glass_enabled", False))


def lens_outline(path):
    """Flatten the symmetric island contour into local logical pixels."""
    polygons = path.toSubpathPolygons(QTransform.fromScale(2, 2))
    if not polygons:
        return ()
    rect = path.boundingRect()
    return tuple((round(point.x() / 2 - rect.x(), 2), round(point.y() / 2 - rect.y(), 2))
                 for point in polygons[0])


def _bevel_shift(depth):
    # The derivative of the convex profile falls to zero at the clear center.
    surface = (1.0 - (1.0 - depth) ** 4) ** .25
    slope = min(6.0, ((1.0 - depth) / max(.05, surface)) ** 3)
    angle = atan(slope)
    transmitted = asin(sin(angle) / 1.52)
    return (.29 + .76 * surface) * tan(angle - transmitted)


_BEVEL_SHIFTS = tuple(_bevel_shift(i / 128) for i in range(129))


def _nearest_edges(outline, xs, ys, step_x, step_y, bevel, center_x, center_y):
    """Find the closest contour segment only within the narrow optical band."""
    nearest = [[None] * len(xs) for _ in ys]
    bevel2 = bevel * bevel
    for (ax, ay), (bx, by) in zip(outline, (*outline[1:], outline[0])):
        dx, dy = bx - ax, by - ay
        length2 = dx * dx + dy * dy
        if length2 == 0:
            continue
        x0 = max(0, ceil((min(ax, bx) - bevel) / step_x - .5))
        x1 = min(len(xs), floor((max(ax, bx) + bevel) / step_x + .5))
        y0 = max(0, ceil((min(ay, by) - bevel) / step_y - .5))
        y1 = min(len(ys), floor((max(ay, by) + bevel) / step_y + .5))
        if x0 >= x1 or y0 >= y1:
            continue
        inverse_length2 = 1.0 / length2
        normal_x, normal_y = -dy, dx
        if normal_x * (center_x - ax) + normal_y * (center_y - ay) < 0:
            normal_x, normal_y = -normal_x, -normal_y
        x_components = [(x, xs[x] - ax, (xs[x] - ax) * dx * inverse_length2)
                        for x in range(x0, x1)]
        for y in range(y0, y1):
            row = nearest[y]
            py = ys[y] - ay
            y_projection = py * dy * inverse_length2
            for x, px, x_projection in x_components:
                projection = x_projection + y_projection
                if projection < 0.0:
                    projection = 0.0
                elif projection > 1.0:
                    projection = 1.0
                vx, vy = px - projection * dx, py - projection * dy
                distance2 = vx * vx + vy * vy
                if distance2 >= bevel2:
                    continue
                previous = row[x]
                if previous is None or distance2 < previous[0]:
                    if vx * normal_x + vy * normal_y <= 0.0:
                        # The antialiased silhouette also samples just outside the contour.
                        vx, vy = normal_x, normal_y
                    row[x] = distance2, vx, vy
    return nearest


@lru_cache(maxsize=6)
def _identity_samples(width, height):
    # Opposing pixels select symmetric positions in the 2× source grid.
    source_xs = [2 * x + int(x < width // 2) for x in range(width)]
    return tuple((2 * y + int(y < height // 2)) * width * 2 + x
                 for y in range(height) for x in source_xs)


@lru_cache(maxsize=6)
def _sample_pixels(width, height, logical_width, logical_height, strength, outline):
    """Build an inverse map into a 2× supersampled source image."""
    short = min(logical_width, logical_height)
    bevel = min(short * .29, 10.0 + short * .038, 18.0)
    if not outline:
        path = QPainterPath()
        radius = min(short * .25, 24.0)
        path.addRoundedRect(QRectF(0, 0, logical_width, logical_height), radius, radius)
        outline = lens_outline(path)
    step_x, step_y = logical_width / width, logical_height / height
    xs = [(x + .5) * step_x for x in range(width // 2)]
    ys = [(y + .5) * step_y for y in range(height // 2)]
    nearest = _nearest_edges(outline, xs, ys, step_x, step_y, bevel,
                             logical_width / 2, logical_height / 2)
    source_w, source_h = width * 2, height * 2
    samples = list(_identity_samples(width, height))
    ref = strength / .55
    scale_x, scale_y = 2.0 / step_x, 2.0 / step_y
    for y, row in enumerate(nearest):
        for x, edge in enumerate(row):
            if edge is None:
                continue
            distance2, vx, vy = edge
            depth = sqrt(distance2) / bevel
            shift = min(.82, _BEVEL_SHIFTS[round(depth * 128)] * ref) * bevel
            if shift == 0.0:
                continue
            normal_scale = shift / sqrt(vx * vx + vy * vy)
            sx = max(0, min(source_w - 1, int((xs[x] + vx * normal_scale) * scale_x)))
            sy = max(0, min(source_h - 1, int((ys[y] + vy * normal_scale) * scale_y)))
            top = sy * source_w
            bottom = (source_h - 1 - sy) * source_w
            mirror_x = source_w - 1 - sx
            samples[y * width + x] = top + sx
            samples[y * width + width - 1 - x] = top + mirror_x
            samples[(height - 1 - y) * width + x] = bottom + sx
            samples[(height - 1 - y) * width + width - 1 - x] = bottom + mirror_x
    return itemgetter(*samples)


@dataclass(frozen=True)
class GlassTexture:
    image: QImage
    lens: QRectF | None = None
    refracted: QImage | None = None


def _refract(image, placement, lens, strength, outline, atlas_limit):
    # Use a smaller refraction raster while the contour moves. Scene sampling
    # and the antialiased outline keep their exact coordinates.
    max_width, max_height = atlas_limit or (288, 144)
    width = min(max_width, ceil(lens.width() / 32) * 32)
    height = min(max_height, ceil(lens.height() / 16) * 16)
    source = QImage(width * 2, height * 2, QImage.Format_ARGB32_Premultiplied)
    source.fill(Qt.transparent)
    with QPainter(source) as painter:
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        painter.scale(source.width() / lens.width(), source.height() / lens.height())
        painter.translate(-lens.x(), -lens.y())
        painter.drawImage(placement, image)
    sample = _sample_pixels(width, height, max(.01, round(lens.width(), 2)),
                            max(.01, round(lens.height(), 2)), strength, outline)
    pixels = array('I', sample(source.constBits().cast('I'))).tobytes()
    return QImage(pixels, width, height, width * 4, QImage.Format_ARGB32_Premultiplied).copy()


@lru_cache(maxsize=16)
def _gaussian_taps(sigma):
    radius = ceil(3 * sigma)
    samples = [(0, 1.0)]
    scale = -.5 / sigma ** 2
    for shift in range(1, radius + 1):
        weight = exp(scale * shift ** 2)
        samples.extend(((-shift, weight), (shift, weight)))
    return radius, tuple(samples)


def _soften_axis(image, sigma, horizontal):
    """Filter premultiplied colors and alpha with a separable Gaussian."""
    width, height = image.width(), image.height()
    if sigma < .2 or (width if horizontal else height) <= 1:
        return image
    pad, taps = _gaussian_taps(sigma)
    image_format = (QImage.Format_ARGB32_Premultiplied if image.hasAlphaChannel()
                    else QImage.Format_RGB32)
    padded = QImage(width + 2 * pad if horizontal else width,
                    height if horizontal else height + 2 * pad, image_format)
    # Extend the first and last pixel rows so filtering never introduces a dark
    # or transparent border at the physical edge of the capture.
    with QPainter(padded) as painter:
        painter.setCompositionMode(QPainter.CompositionMode_Source)
        if horizontal:
            painter.drawImage(QRectF(pad, 0, width, height), image, QRectF(image.rect()))
            painter.drawImage(QRectF(0, 0, pad, height), image, QRectF(0, 0, 1, height))
            painter.drawImage(QRectF(pad + width, 0, pad, height), image,
                              QRectF(width - 1, 0, 1, height))
        else:
            painter.drawImage(QRectF(0, pad, width, height), image, QRectF(image.rect()))
            painter.drawImage(QRectF(0, 0, width, pad), image, QRectF(0, 0, width, 1))
            painter.drawImage(QRectF(0, pad + height, width, pad), image,
                              QRectF(0, height - 1, width, 1))

    result = QImage(width, height, image_format)
    target = QRectF(0, 0, width, height)
    with QPainter(result) as painter:
        painter.setCompositionMode(QPainter.CompositionMode_Source)
        weight_so_far = 0
        for shift, weight in taps:
            offset = pad + shift
            weight_so_far += weight
            painter.setOpacity(weight / weight_so_far)
            source = QRectF(offset, 0, width, height) if horizontal else QRectF(0, offset, width, height)
            painter.drawImage(target, padded, source)
    return result


def prepare_texture(image, width, height, blur, lens=None, strength=0.0, outline=(),
                    *, atlas_limit=None):
    """Preserve the clear default and filter the strongest blur in a finer raster."""
    spacing = 1.0 + 9.0 * blur ** 6
    raster_spacing = min(spacing, 3.0)
    w = min(image.width(), max(1, round(width / raster_spacing))) if blur else image.width()
    h = min(image.height(), max(1, round(height / raster_spacing))) if blur else image.height()
    if w != image.width() or h != image.height():
        image = image.scaled(w, h, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
    sigma = (spacing - raster_spacing) * 1.15
    if sigma > 0 and width > 0 and height > 0:
        image = _soften_axis(image, sigma * w / width, horizontal=True)
        image = _soften_axis(image, sigma * h / height, horizontal=False)
    if lens is None or not lens.isValid() or strength <= .001:
        return GlassTexture(image)
    warped = _refract(image, QRectF(0, 0, width, height), lens, strength, outline, atlas_limit)
    return GlassTexture(image, QRectF(lens), warped)


class LiquidGlass:
    def __init__(self):
        self.clear()

    def clear(self):
        self._texture_key = None
        self._texture = None
        self._blend_buffer = None

    def _prepared_texture(self, image, placement, path, blur, strength):
        local = path.boundingRect().translated(-placement.topLeft())
        key = (image.cacheKey(), placement.size(), local, path, blur, strength)
        if key != self._texture_key:
            self._texture_key = key
            self._texture = prepare_texture(image, placement.width(), placement.height(),
                                            blur, local, strength, lens_outline(path))
        return self._texture

    def _paint_blended_sample(self, painter, rect, source, placement, sample_rect, blend):
        # Crossfade premultiplied pixels once so opaque desktop pixels stay opaque.
        dpr = painter.device().devicePixelRatioF()
        width = min(1024, ceil(rect.width() * dpr))
        height = min(512, ceil(rect.height() * dpr))
        scratch = self._blend_buffer
        if scratch is None or scratch.width() != width or scratch.height() != height:
            self._blend_buffer = scratch = QImage(width, height, QImage.Format_ARGB32_Premultiplied)
        scratch.fill(Qt.transparent)
        with QPainter(scratch) as mix:
            mix.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            mix.scale(width / rect.width(), height / rect.height())
            mix.translate(-rect.x(), -rect.y())
            mix.drawImage(placement, source.image)
            mix.setCompositionMode(QPainter.CompositionMode_Source)
            mix.setOpacity(blend)
            mix.drawImage(sample_rect, source.refracted)
        painter.drawImage(rect, scratch)

    def _paint_sample(self, painter, path, rect, source, placement):
        painter.save()
        try:
            painter.setClipPath(path, Qt.IntersectClip)
            painter.setClipRect(placement, Qt.IntersectClip)
            warp = source.refracted
            if warp is None:
                painter.drawImage(placement, source.image)
                return
            sample_rect = source.lens.translated(placement.topLeft())
            error = max(abs(rect.left() - sample_rect.left()), abs(rect.top() - sample_rect.top()),
                        abs(rect.right() - sample_rect.right()), abs(rect.bottom() - sample_rect.bottom()))
            # Keep the texture anchored to the desktop while the lens changes
            # size. Blend the newest matching warp in as the geometry settles.
            blend = max(0.0, min(1.0, 1.0 - (error - .5) / 9.5))
            if blend <= 0.0:
                painter.drawImage(placement, source.image)
            elif blend >= 1.0 and sample_rect.contains(rect):
                painter.drawImage(sample_rect, warp)
            else:
                self._paint_blended_sample(painter, rect, source, placement, sample_rect, blend)
        finally:
            painter.restore()

    def paint(self, painter, path, backdrop, strength, offset_x=0.0, offset_y=0.0,
              *, blur=.55, tint=.08):
        rect = path.boundingRect()
        if rect.isEmpty() or painter.opacity() <= 0:
            return
        painter.save()
        try:
            painter.setRenderHint(painter.RenderHint.Antialiasing)
            painter.setRenderHint(painter.RenderHint.SmoothPixmapTransform)
            if backdrop is not None and (blur > 0 or strength > 0):
                source, placement = backdrop
                placement = QRectF(placement).translated(-offset_x, -offset_y)
                if placement.intersects(rect) and (isinstance(source, GlassTexture) or not source.isNull()):
                    if not isinstance(source, GlassTexture):
                        source = self._prepared_texture(source, placement, path, blur, strength)
                    self._paint_sample(painter, path, rect, source, placement)

            if tint > 0.0:
                painter.fillPath(path, QColor(255, 255, 255, round(tint * 255)))

            # Light lands mainly on the top rim, with a weaker reflection below.
            # Paint at display resolution so the narrow rim stays antialiased.
            rim_light = QLinearGradient(rect.left(), rect.top(), rect.left(), rect.bottom())
            rim_light.setColorAt(0.0, QColor(255, 255, 255, round(93 + 112 * strength)))
            rim_light.setColorAt(.15, QColor(255, 255, 255, round(21 + 26 * strength)))
            rim_light.setColorAt(.44, QColor(255, 255, 255, 12))
            rim_light.setColorAt(.74, QColor(255, 255, 255, 12))
            rim_light.setColorAt(1.0, QColor(255, 255, 255, round(48 + 60 * strength)))
            painter.setClipPath(path, Qt.IntersectClip)
            painter.strokePath(path, QPen(QBrush(rim_light), 1.25 + strength * .25))
        finally:
            painter.restore()
