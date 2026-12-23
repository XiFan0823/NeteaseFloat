"""界面通用组件：封面绘制、背景生成、悬停淡入淡出的控制条。"""
from __future__ import annotations

import logging

from PySide6.QtCore import (QEasingCurve, QPropertyAnimation, QRectF, Qt,
                            Property)
from PySide6.QtGui import (QBrush, QColor, QImage, QLinearGradient, QPainter,
                           QPainterPath, QPen, QPixmap)
from PySide6.QtWidgets import QGraphicsOpacityEffect, QWidget

log = logging.getLogger(__name__)


# ------------------------------------------------------------------ 图片处理
def qimage_from_bytes(data: bytes) -> QImage:
    try:
        from .image_decode import decode_image
        img = decode_image(data)
    except Exception:
        return QImage()
    return img


def rounded_pixmap(pix: QPixmap, size: int, radius: int = 6,
                   border: bool = False) -> QPixmap:
    """把封面裁成圆角正方形。

    border=True 时沿边缘画一圈极细的半透明白描边。
    作用是让深色封面在浅色桌面/背景上不"糊边" —— 圆角处的
    抗锯齿边缘如果没有描边，看上去会像被啃掉一块。
    """
    if pix.isNull():
        return pix
    scaled = pix.scaled(size, size, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
    x = max(0, (scaled.width() - size) // 2)
    y = max(0, (scaled.height() - size) // 2)
    cropped = scaled.copy(x, y, size, size)

    out = QPixmap(size, size)
    out.fill(Qt.transparent)
    p = QPainter(out)
    p.setRenderHint(QPainter.Antialiasing, True)
    p.setRenderHint(QPainter.SmoothPixmapTransform, True)
    from .continuous_corners import continuous_rounded_path
    path = continuous_rounded_path(QRectF(0, 0, size, size), radius)
    p.setClipPath(path)
    p.drawPixmap(0, 0, cropped)

    if border:
        p.setClipping(False)
        # 描边要画在路径内侧，线宽取 1px（高 DPI 下也保持细腻）
        pen = QPen(QColor(255, 255, 255, 60))
        pen.setWidthF(1.0)
        p.setPen(pen)
        p.setBrush(Qt.NoBrush)
        inset = 0.5
        inner = continuous_rounded_path(
            QRectF(inset, inset, size - 2 * inset, size - 2 * inset),
            max(0.0, radius - inset))
        p.drawPath(inner)

    p.end()
    return out


# 占位封面的缓存：(size, color) -> QPixmap。
#
# **必须有这个缓存**：实测剖析发现没封面时 `placeholder_cover` 被**每帧**
# 重新生成（QPixmap + QPainter + QPainterPath + 字体排版 + drawText），
# 在单帧 190µs 里占了约 70µs（三分之一）。
# 它是纯函数（同样入参总给同样结果），所以缓存是安全的。
_PLACEHOLDER_CACHE: dict = {}


def placeholder_cover(size: int, color: str = "#2A2E3A") -> QPixmap:
    """没有封面时画一个音符占位图（带缓存）。"""
    key = (int(size), str(color))
    hit = _PLACEHOLDER_CACHE.get(key)
    if hit is not None and not hit.isNull():
        return hit
    pm = QPixmap(size, size)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing, True)
    path = QPainterPath()
    path.addRoundedRect(QRectF(0, 0, size, size), 6, 6)
    p.fillPath(path, QColor(color))
    p.setPen(QColor(255, 255, 255, 90))
    f = p.font()
    f.setPointSize(max(10, int(size * 0.36)))
    p.setFont(f)
    p.drawText(QRectF(0, 0, size, size), Qt.AlignCenter, "♪")
    p.end()
    # 简单限长，避免极端情况下（用户反复改缩放）无限增长
    if len(_PLACEHOLDER_CACHE) > 32:
        _PLACEHOLDER_CACHE.clear()
    _PLACEHOLDER_CACHE[key] = pm
    return pm


# ------------------------------------------------------------------ 背景生成
def make_glass_background(w: int, h: int, base_color: str = "#12141A",
                          radius: int = 14) -> QPixmap:
    """毛玻璃风格底：深色渐变 + 顶部高光，圆角。"""
    pm = QPixmap(max(1, w), max(1, h))
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing, True)
    path = QPainterPath()
    path.addRoundedRect(QRectF(0, 0, w, h), radius, radius)

    base = QColor(base_color)
    grad = QLinearGradient(0, 0, 0, h)
    top = QColor(base)
    top.setAlpha(235)
    bot = QColor(base).darker(140)
    bot.setAlpha(235)
    grad.setColorAt(0.0, top)
    grad.setColorAt(1.0, bot)
    p.fillPath(path, QBrush(grad))

    hl = QLinearGradient(0, 0, 0, max(2.0, h * 0.42))
    hl.setColorAt(0.0, QColor(255, 255, 255, 28))
    hl.setColorAt(1.0, QColor(255, 255, 255, 0))
    p.setClipPath(path)
    p.fillRect(QRectF(0, 0, w, h * 0.42), QBrush(hl))
    p.end()
    return pm


def make_cover_background(image: QImage, w: int, h: int, radius: int = 14,
                          blur: bool = True, dim: int = 170) -> QPixmap:
    """用封面图生成背景：放大裁切 + 模糊 + 压暗。"""
    pm = QPixmap(max(1, w), max(1, h))
    pm.fill(Qt.transparent)
    if image.isNull():
        return pm

    src = QPixmap.fromImage(image).scaled(
        w, h, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
    x = max(0, (src.width() - w) // 2)
    y = max(0, (src.height() - h) // 2)
    src = src.copy(x, y, w, h)

    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing, True)
    path = QPainterPath()
    path.addRoundedRect(QRectF(0, 0, w, h), radius, radius)
    p.setClipPath(path)

    if blur:
        # 缩小再放大 = 廉价模糊，比真高斯模糊快一个数量级
        small = src.scaled(max(8, w // 16), max(8, h // 16),
                           Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
        src = small.scaled(w, h, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
    p.drawPixmap(0, 0, src)
    p.fillPath(path, QColor(0, 0, 0, dim))
    p.end()
    return pm


def make_image_background(path: str, w: int, h: int, radius: int = 14,
                          dim: int = 90) -> QPixmap:
    """用用户自定义图片生成背景。"""
    pm = QPixmap(max(1, w), max(1, h))
    pm.fill(Qt.transparent)
    from pathlib import Path
    from .image_decode import decode_image
    try:
        src = QPixmap.fromImage(decode_image(Path(path).read_bytes(), max_side=max(512, w, h)))
    except OSError:
        src = QPixmap()
    if src.isNull():
        return pm
    src = src.scaled(w, h, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
    x = max(0, (src.width() - w) // 2)
    y = max(0, (src.height() - h) // 2)
    src = src.copy(x, y, w, h)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing, True)
    path = QPainterPath()
    path.addRoundedRect(QRectF(0, 0, w, h), radius, radius)
    p.setClipPath(path)
    p.drawPixmap(0, 0, src)
    if dim > 0:
        p.fillPath(path, QColor(0, 0, 0, dim))
    p.end()
    return pm


def scale_alpha(pm: QPixmap, factor: float) -> QPixmap:
    """整体缩放一张图的 alpha（0.0~1.0）。

    用途：让背景层有自己独立的不透明度，而封面与文字保持完全不透明。
    直接把 factor 烘进像素里，绘制时就不需要额外的合成操作。
    """
    factor = max(0.0, min(1.0, float(factor)))
    if pm.isNull() or factor >= 0.999:
        return pm
    if factor <= 0.001:
        out = QPixmap(pm.size())
        out.fill(Qt.transparent)
        return out

    out = QPixmap(pm.size())
    out.fill(Qt.transparent)
    p = QPainter(out)
    p.setRenderHint(QPainter.SmoothPixmapTransform, True)
    p.setOpacity(factor)
    p.drawPixmap(0, 0, pm)
    p.end()
    return out


# ------------------------------------------------------------------ 淡入淡出
class HoverFade(QWidget):
    """靠 QGraphicsOpacityEffect 做淡入淡出的容器，用于控制条。

    注意：QGraphicsOpacityEffect 会与阴影/模糊类 effect 互斥，
    所以这个容器只用于需要整体淡入淡出的控件组。
    """

    def __init__(self, parent=None, duration: int = 170):
        super().__init__(parent)
        self._effect = QGraphicsOpacityEffect(self)
        self._effect.setOpacity(1.0)
        self.setGraphicsEffect(self._effect)

        self._anim = QPropertyAnimation(self, b"fadeOpacity", self)
        self._anim.setDuration(duration)
        self._anim.setEasingCurve(QEasingCurve.InOutQuad)

    def _get_fade(self) -> float:
        return float(self._effect.opacity())

    def _set_fade(self, value: float) -> None:
        self._effect.setOpacity(max(0.0, min(1.0, float(value))))

    fadeOpacity = Property(float, _get_fade, _set_fade)

    def fade_to(self, target: float) -> None:
        target = max(0.0, min(1.0, target))
        if abs(self._get_fade() - target) < 0.01:
            return
        self._anim.stop()
        self._anim.setStartValue(self._get_fade())
        self._anim.setEndValue(target)
        self._anim.start()
