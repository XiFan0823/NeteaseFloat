"""Low-frequency sampling beside visible shapes and lyric glyphs."""
import ctypes
import threading
import queue
import logging
import math
import time
from ctypes import wintypes
from typing import NamedTuple

from PySide6.QtCore import QObject, QTimer, QVariantAnimation, QEasingCurve, Signal, Qt
from PySide6.QtGui import QColor, QGuiApplication, QImage

from .colors import _srgb_to_linear, lyric_edge_color

# The solid island, panel and their transition share this inner white rim.
# Keep opacity outside the cached raster so its fade stays inexpensive.
OUTLINE_OPACITY = 0.37
OUTLINE_WIDTH_SCALE = 0.87
_ISLAND_ENTER = 13
_ISLAND_EXIT = 18


class LyricBackdrop(NamedTuple):
    lines: tuple[tuple[float, ...], ...]
    strip_key: int


_LINEAR = tuple(_srgb_to_linear(i / 255) for i in range(256))


def srgb_luminance(r, g, b):
    return .2126 * _LINEAR[r] + .7152 * _LINEAR[g] + .0722 * _LINEAR[b]


def lyric_outline_mode(lines, colors, current):
    """Choose an edge when a visible patch compromises either lyric line."""
    # Evaluate the same two possible strokes the lyric painter can draw.
    def luminances(color):
        dark = lyric_edge_color(color, dark=True)
        light = lyric_edge_color(color, dark=False)
        return tuple(srgb_luminance(*c.getRgb()[:3]) for c in (color, dark, light))

    (low, dark_low, light_low), (high, dark_high, light_high) = sorted(
        luminances(color) for color in colors)
    span = high - low
    scores = {1: 0.0, -1: 0.0}
    for line in lines:
        if not line:
            continue
        hits = {1: 0, -1: 0}
        last_hit = {}
        nearby = set()
        for index, backdrop in enumerate(line):
            # Check the part of the gradient closest in lightness to the backdrop.
            foreground = min(high, max(low, backdrop))
            position = (foreground - low) / span if span else 0.0
            dark_ink = dark_low + (dark_high - dark_low) * position
            light_ink = light_low + (light_high - light_low) * position
            a, b = sorted((foreground, backdrop))
            contrast = (b + .05) / (a + .05)
            light_edge = (light_ink + .05) / (b + .05)
            dark_edge = (a + .05) / (dark_ink + .05)
            mode = -1 if dark_edge > light_edge else 1
            if contrast < (3.6 if mode == current else 3.2):
                hits[mode] += 1
                if mode in last_hit and index - last_hit[mode] <= 6:
                    nearby.add(mode)
                last_hit[mode] = index
        for mode, count in hits.items():
            # Adjacent probes can detect one letter even on a very long line.
            if mode in nearby or count >= max(3, math.ceil(.05 * len(line))):
                scores[mode] = max(scores[mode], count / len(line))
    if not any(scores.values()):
        return 0
    if current and scores[current] and scores[current] >= .85 * max(scores.values()):
        return current
    return max(scores, key=scores.get)


def lyric_sample_points(strip, lines):
    """Physical points on the backdrop, near each line but outside its painted ink."""
    image = strip.toImage().convertToFormat(QImage.Format_Alpha8)
    pixels = image.constBits()
    stride = image.bytesPerLine()
    width, height = image.width(), image.height()
    dpr = strip.devicePixelRatio()
    # The widest lyric pen is 1.05 DIPs, centered on the already
    # antialiased ink boundary. Only its outer half covers new pixels.
    radius = max(1, math.ceil(.525 * dpr))
    rows = {}

    def protected_row(y):
        # A nonzero byte means the sample would touch either antialiasing
        # or a potential outline. Dilate just the few scanlines we examine.
        if y not in rows:
            used = 0
            for yy in range(max(0, y-radius), min(height, y+radius+1)):
                used |= int.from_bytes(pixels[yy*stride:yy*stride+width], 'little')
            blocked = used
            for dx in range(1, radius+1):
                blocked |= (used >> (8*dx)) | (used << (8*dx))
            rows[y] = blocked.to_bytes(width+radius, 'little')
        return rows[y]

    result = []
    for rect in lines:
        left = max(0, math.floor(rect.left() * dpr) - radius - 1)
        right = min(width, math.ceil(rect.right() * dpr) + radius + 2)
        top = max(0, math.floor(rect.top() * dpr))
        bottom = min(height - 1, math.ceil(rect.bottom() * dpr))
        span = right - left
        if span < 1 or bottom < top:
            result.append(())
            continue
        columns = min(span, 48, max(3, math.ceil(span / (12 * dpr))))
        inside = [round(top + (bottom-top)*fraction) for fraction in (.24, .51, .77)]
        outside = [max(0, top-radius-2), min(height-1, bottom+radius+2)]
        points = []
        for col in range(columns):
            start = left + span * col // columns
            end = left + span * (col+1) // columns
            mid = (start+end) // 2
            column = []
            for y in inside:
                row = protected_row(y)
                before = row.rfind(b'\0', start, mid+1)
                after = row.find(b'\0', mid, end)
                x = before if before >= 0 and (after < 0 or mid-before <= after-mid) else after
                if x >= 0:
                    column.append((x, y))
            # Dense or tiny glyphs need some samples just outside the ink.
            if len(column) < 2 or columns <= 4:
                for y in outside:
                    if protected_row(y)[mid] == 0:
                        column.append((mid, y))
            points.extend(column)
        result.append(tuple(dict.fromkeys(points)))
    return tuple(result)


class BitmapInfo(ctypes.Structure):
    _fields_ = [('size', wintypes.DWORD), ('width', wintypes.LONG),
                ('height', wintypes.LONG), ('planes', wintypes.WORD),
                ('bits', wintypes.WORD), ('compression', wintypes.DWORD),
                ('image_size', wintypes.DWORD), ('xppm', wintypes.LONG),
                ('yppm', wintypes.LONG), ('colors', wintypes.DWORD),
                ('important', wintypes.DWORD), ('color', wintypes.DWORD)]


def island_brightness(r, g, b):
    # Luma alone can classify a saturated blue as nearly black. Limit how
    # bright any single channel may be, without changing the lyric sampler.
    # Integer weights keep neutral greys exact at the two cutoffs.
    return max(2126 * r + 7152 * g + 722 * b, 4000 * max(r, g, b)) / 10000


def dark_background(values, was_dark=False):
    size = len(values)
    if size < 8:
        return was_dark
    # Require two thirds of the perimeter to be near black. Relax both
    # thresholds slightly while visible to avoid flicker at moving edges.
    threshold = _ISLAND_EXIT if was_dark else _ISLAND_ENTER
    near_black = sum(value < threshold for value in values)
    return near_black * 2 > size if was_dark else near_black * 3 >= size * 2


class _ScreenSampler:
    """Reuse a DIB on the worker rather than allocate GDI objects each sample."""

    def __init__(self):
        self._user = ctypes.windll.user32
        self._gdi = gdi = ctypes.windll.gdi32
        self._user.GetDC.argtypes = [wintypes.HWND]
        self._user.GetDC.restype = wintypes.HDC
        self._user.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
        gdi.CreateCompatibleDC.argtypes = [wintypes.HDC]
        gdi.CreateCompatibleDC.restype = wintypes.HDC
        gdi.CreateDIBSection.argtypes = [wintypes.HDC, ctypes.POINTER(BitmapInfo),
                                       wintypes.UINT, ctypes.POINTER(ctypes.c_void_p),
                                       wintypes.HANDLE, wintypes.DWORD]
        gdi.CreateDIBSection.restype = wintypes.HBITMAP
        gdi.SelectObject.argtypes = [wintypes.HDC, wintypes.HANDLE]
        gdi.SelectObject.restype = wintypes.HANDLE
        gdi.BitBlt.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                              ctypes.c_int, wintypes.HDC, ctypes.c_int, ctypes.c_int, wintypes.DWORD]
        gdi.DeleteObject.argtypes = [wintypes.HANDLE]
        gdi.DeleteDC.argtypes = [wintypes.HDC]
        self._memory_dc = self._bitmap = self._pixels = None
        self._width = self._height = 0

    def _reserve(self, dc, width, height):
        if width <= self._width and height <= self._height:
            return True
        gdi = self._gdi
        if self._memory_dc is None:
            self._memory_dc = gdi.CreateCompatibleDC(dc)
            if not self._memory_dc:
                return False
        width = max(self._width, (width + 31) // 32 * 32)
        height = max(self._height, (height + 31) // 32 * 32)
        info = BitmapInfo()
        info.size, info.width, info.height = 40, width, -height
        info.planes, info.bits = 1, 32
        bits = ctypes.c_void_p()
        bitmap = gdi.CreateDIBSection(dc, ctypes.byref(info), 0, ctypes.byref(bits), None, 0)
        if not bitmap or not bits.value:
            if bitmap:
                gdi.DeleteObject(bitmap)
            return False
        previous = gdi.SelectObject(self._memory_dc, bitmap)
        if not previous or previous == ctypes.c_void_p(-1).value:
            gdi.DeleteObject(bitmap)
            return False
        if self._bitmap is not None:
            gdi.DeleteObject(self._bitmap)
        self._bitmap = bitmap
        self._width, self._height = width, height
        self._pixels = ctypes.cast(bits, ctypes.POINTER(ctypes.c_uint32))
        return True

    def read(self, points, *, include_layers):
        dc = self._user.GetDC(None)
        if not dc:
            return []
        try:
            left, top = min(x for x, y in points), min(y for x, y in points)
            width = max(x for x, y in points) - left + 1
            height = max(y for x, y in points) - top + 1
            if not self._reserve(dc, width, height):
                return []
            gdi = self._gdi
            # The selected holes in the current lyric are clear of our layer.
            raster_op = 0x00CC0020 | (0x40000000 if include_layers else 0)
            blit_args = self._memory_dc, 0, 0, width, height, dc, left, top
            if not gdi.BitBlt(*blit_args, raster_op):
                if not include_layers or not gdi.BitBlt(*blit_args, 0x00CC0020):
                    # A display change can invalidate compatibility with our DC.
                    # Recreate it against the new desktop on the next read.
                    self.close()
                    return []
            gdi.GdiFlush()
            values = []
            for px, py in points:
                color = self._pixels[(py-top)*self._width + px-left]
                b, g, r = color & 255, (color >> 8) & 255, (color >> 16) & 255
                values.append(srgb_luminance(r, g, b) if include_layers
                              else island_brightness(r, g, b))
            return values
        finally:
            self._user.ReleaseDC(None, dc)

    def close(self):
        if self._memory_dc:
            self._gdi.DeleteDC(self._memory_dc)
        if self._bitmap:
            self._gdi.DeleteObject(self._bitmap)
        self._memory_dc = self._bitmap = self._pixels = None
        self._width = self._height = 0


class BackgroundContrast(QObject):
    sampled = Signal(object)

    def __init__(self, widget, *, bright_outline=False):
        super().__init__(widget)
        self.widget = widget
        self.dark = False
        self.bright = False
        self.bright_outline = bright_outline
        self._candidate_mode = 0
        self._candidate_since = self._last_observation = 0.0
        self._point_key = None
        self._line_points = ()
        self._sampling_geometry = None
        self.busy = False
        self.closed = False
        self.jobs = queue.Queue(maxsize=1)
        self.worker = None
        self.sampled.connect(self._received, Qt.QueuedConnection)
        widget._contrast_alpha = 0.0
        widget._dark_contrast_alpha = 0.0
        self.fade = QVariantAnimation(self)
        self.fade.setDuration(340)
        self.fade.setEasingCurve(QEasingCurve.InOutSine)
        self.fade.valueChanged.connect(self._changed)
        self.timer = QTimer(self)
        self.timer.setInterval(150)
        self.timer.setTimerType(Qt.PreciseTimer)
        self.timer.timeout.connect(self.sample)
        self.timer.start()

    def _changed(self, value):
        if self.closed:
            return
        w = self.widget
        value = float(value)
        white, dark = max(0.0, value), max(0.0, -value)
        if (white, dark) == (w._contrast_alpha, w._dark_contrast_alpha):
            return
        w._contrast_alpha = white
        w._dark_contrast_alpha = dark
        w.update()
        panel = getattr(w, '_quick_panel', None)
        if panel is not None and panel.isVisible():
            panel.update()

    def sample(self):
        w = self.widget
        if (self.closed or self.busy or not w.isVisible() or QGuiApplication.platformName() == 'offscreen'):
            return
        # The glass rim comes from the material and already has its own
        # backdrop. Only an opaque island or separate lyrics need this read.
        glass_active = getattr(w, '_liquid_glass_active', None)
        if not self.bright_outline and glass_active is not None and glass_active():
            return
        user = ctypes.windll.user32
        user.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
        origin = wintypes.POINT(0, 0)
        if not user.ClientToScreen(int(w.winId()), ctypes.byref(origin)):
            return
        dpr = w.devicePixelRatioF()
        points = []
        lengths = ()
        strip_key = None
        # Out-of-screen pixels are invalid, not black (multi-monitor / edge placement).
        vx, vy = user.GetSystemMetrics(76), user.GetSystemMetrics(77)
        vw, vh = user.GetSystemMetrics(78), user.GetSystemMetrics(79)
        if self.bright_outline:
            # During a push or pause morph two translated/scaled strips may
            # cover the holes in the resting glyphs. Retain the last sample.
            if w._anim_active or w._blank_amount() > .002:
                return
            strip = getattr(w, '_strip', None)
            if strip is None:
                return
            strip_key = strip.cacheKey()
            if strip_key != self._point_key:
                self._line_points = lyric_sample_points(strip, w._contrast_sample_lines)
                self._point_key = strip_key
            line_lengths = []
            for line in self._line_points:
                visible = [(origin.x+x, origin.y+y) for x, y in line
                           if vx <= origin.x+x < vx+vw and vy <= origin.y+y < vy+vh]
                points.extend(visible)
                line_lengths.append(len(visible))
            lengths = tuple(line_lengths)
            self._sampling_geometry = (w.geometry(), dpr)
        else:
            x, y, width, height = 0, 0, w.width(), w.height()
            if hasattr(w, '_capsule_width') and not getattr(w, '_expanded', False):
                width = w._capsule_width()
                x = w._capsule_x(width)
                target = getattr(w, '_collapse_host_target', None)
                if target is not None:
                    height = target.height()
            visible_rect = getattr(w, '_contrast_sample_rect', None)
            if visible_rect is not None and visible_rect.isValid():
                x, y = visible_rect.x(), visible_rect.y()
                width, height = visible_rect.width(), visible_rect.height()
            left, top = origin.x + round(x * dpr), origin.y + round(y * dpr)
            right, bottom = left + round(width * dpr), top + round(height * dpr)
            for i in range(1, 9):
                xx = round(left + (right - left) * i / 9)
                yy = round(top + (bottom - top) * i / 9)
                points.extend(((xx, top - 4), (xx, bottom + 4),
                               (left - 4, yy), (right + 4, yy)))
            points = [(px, py) for px, py in points
                      if vx <= px < vx+vw and vy <= py < vy+vh]
        if not points or (strip_key is None and len(points) < 8):
            return
        self.busy = True
        try:
            if self.worker is None:
                self.worker = threading.Thread(target=self._work, daemon=True,
                                               name='nf-background-contrast')
                self.worker.start()
            self.jobs.put_nowait((points, lengths, strip_key))
        except Exception:
            self.busy = False
            if self.worker is not None and not self.worker.is_alive():
                self.worker = None

    def _work(self):
        sampler = _ScreenSampler()
        try:
            while not self.closed:
                try:
                    job = self.jobs.get(timeout=0.5)
                except queue.Empty:
                    continue
                if job is None or self.closed:
                    break
                self._read_pixels(sampler, *job)
        finally:
            sampler.close()

    def _read_pixels(self, sampler, points, lengths, strip_key):
        try:
            values = sampler.read(points, include_layers=strip_key is not None)
        except Exception:
            logging.getLogger(__name__).exception('Background sample failed; will retry')
            values = []
        if self.closed:
            return
        try:
            if strip_key is not None:
                start = 0
                lines = []
                for length in lengths:
                    lines.append(tuple(values[start:start+length]))
                    start += length
                self.sampled.emit(LyricBackdrop(tuple(lines), strip_key))
            else:
                self.sampled.emit(values)
        except RuntimeError:
            pass

    def _received(self, values):
        self.busy = False
        if self.closed:
            return
        w = self.widget
        if self.bright_outline:
            strip = getattr(w, '_strip', None)
            if (not isinstance(values, LyricBackdrop) or not any(values.lines)
                    or strip is None or w._strip_key is None or values.strip_key != strip.cacheKey()
                    or w._anim_active or w._blank_amount() > .002):
                return
            if self._sampling_geometry is not None and self._sampling_geometry != (w.geometry(), w.devicePixelRatioF()):
                self._last_observation = 0.0
                return
            current_mode = int(self.dark) - int(self.bright)
            mode = lyric_outline_mode(values.lines, w._strip_colors, current_mode)
            now = time.monotonic()
            if mode != self._candidate_mode or now - self._last_observation > .6:
                self._candidate_mode = mode
                self._candidate_since = now
            self._last_observation = now
            if now - self._candidate_since < .30:
                return
            dark, bright = mode == 1, mode == -1
        else:
            dark, bright = dark_background(values, self.dark), False
        if (dark, bright) != (self.dark, self.bright):
            self.dark, self.bright = dark, bright
            current = w._contrast_alpha - w._dark_contrast_alpha
            target = -1.0 if bright else (1.0 if dark else 0.0)
            self.fade.stop()
            from . import motion
            if motion.animations_off():
                self._changed(target)
                return
            ms = 200 if min(current, target) < 0 else 340
            self.fade.blockSignals(True)
            try:
                self.fade.setDuration(max(80, round(ms * motion.scale())))
                self.fade.setStartValue(current)
                self.fade.setEndValue(target)
            finally:
                self.fade.blockSignals(False)
            self.fade.start()

    def close(self):
        self.closed = True
        self.timer.stop()
        self.fade.stop()
        try:
            self.jobs.put_nowait(None)
        except queue.Full:
            pass


def stroke(painter, path, widget, width=1.8):
    if getattr(widget, '_suppress_contrast', False):
        return
    widget._contrast_sample_rect = path.boundingRect()
    alpha = round(255 * getattr(widget, '_contrast_alpha', 0.0))
    if alpha:
        painter.save()
        # Draw the complete border inside the shape: no half-clipped top/bottom.
        from PySide6.QtGui import QPainterPath, QPainterPathStroker, QPainter, QImage
        import math
        # 用带抗锯齿的环形填充代替硬裁切，避免亚像素白边被切断。
        transform = painter.worldTransform()
        # 展开/缩放绘制可能带世界变换，采样分辨率必须跟随最终显示尺寸。
        dpr = painter.device().devicePixelRatioF() * max(
            math.hypot(transform.m11(), transform.m12()),
            math.hypot(transform.m21(), transform.m22()), 0.25)
        cached = getattr(widget, '_contrast_ring_cache', None)
        if cached is None or cached[0] != path or cached[1] != width or cached[3] != dpr:
            stroker = QPainterPathStroker()
            stroker.setWidth(width * OUTLINE_WIDTH_SCALE * 2)
            stroker.setJoinStyle(Qt.RoundJoin)
            ring = stroker.createStroke(path).intersected(path)
            # 亚像素细线在圆弧上覆盖多个像素，直接栅格化会出现阶梯。
            # 三倍采样后降采样，静止时复用，不随白边淡入淡出重新生成。
            rect = path.boundingRect().adjusted(-1, -1, 1, 1)
            iw = max(1, math.ceil(rect.width() * dpr))
            ih = max(1, math.ceil(rect.height() * dpr))
            image = QImage(iw * 3, ih * 3, QImage.Format_ARGB32_Premultiplied)
            image.fill(Qt.transparent)
            ip = QPainter(image)
            ip.setRenderHint(QPainter.Antialiasing, True)
            ip.scale(iw * 3 / rect.width(), ih * 3 / rect.height())
            ip.translate(-rect.left(), -rect.top())
            ip.fillPath(ring, QColor(255, 255, 255))
            ip.end()
            image = image.scaled(iw, ih, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
            cached = (QPainterPath(path), width, image, dpr, rect)
            widget._contrast_ring_cache = cached
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setOpacity(painter.opacity() * alpha / 255.0 * OUTLINE_OPACITY)
        painter.drawImage(cached[4], cached[2])
        painter.restore()
