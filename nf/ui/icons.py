"""界面图标：用 SVG 源码直接渲染，免去二进制资源文件。"""
from __future__ import annotations

from functools import lru_cache

from PySide6.QtCore import QByteArray, QSize, Qt
from PySide6.QtGui import QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer

_COLOR = "#FFFFFF"


def _svg(body: str, color: str = _COLOR, size: int = 24) -> str:
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {size} {size}" '
            f'width="{size}" height="{size}" fill="{color}">{body}</svg>')


PLAY = "M8 5.14v13.72a1 1 0 0 0 1.54.84l10.3-6.86a1 1 0 0 0 0-1.68L9.54 4.3A1 1 0 0 0 8 5.14z"
PAUSE = ("M8 4h3.2v16H8zM12.8 4H16v16h-3.2z")
NEXT = ("M6 5.5v13l9-6.5-9-6.5zM16.5 5h2v14h-2z")
PREV = ("M18 5.5v13l-9-6.5 9-6.5zM5.5 5h2v14h-2z")
CLOSE = ("M6.4 5.3 12 10.9l5.6-5.6 1.1 1.1L13.1 12l5.6 5.6-1.1 1.1L12 13.1l-5.6 5.6"
         "-1.1-1.1L10.9 12 5.3 6.4z")
SETTINGS = ("M12 8.4A3.6 3.6 0 1 0 12 15.6 3.6 3.6 0 0 0 12 8.4zm0 5.6a2 2 0 1 1 0-4 "
            "2 2 0 0 1 0 4z M19.4 13l1.7 1.3-1.6 2.8-2-.8a7.4 7.4 0 0 1-1.7 1l-.3 2.1h-3.2"
            "l-.3-2.1a7.4 7.4 0 0 1-1.7-1l-2 .8-1.6-2.8L7.4 13a7.5 7.5 0 0 1 0-2l-1.7-1.3"
            " 1.6-2.8 2 .8a7.4 7.4 0 0 1 1.7-1l.3-2.1h3.2l.3 2.1a7.4 7.4 0 0 1 1.7 1l2-.8"
            " 1.6 2.8L19.4 11a7.5 7.5 0 0 1 0 2z")
MINIMIZE = "M5 11.2h14v1.6H5z"
LOCK = ("M12 2a5 5 0 0 0-5 5v3H5.5v12h13V10H17V7a5 5 0 0 0-5-5zm0 2a3 3 0 0 1 3 3v3H9V7"
        "a3 3 0 0 1 3-3z")
FOLDER = ("M3 5.5h6.2l1.8 2h10v11H3v-13z")


@lru_cache(maxsize=64)
def _pixmap(body: str, color: str, size: int) -> QPixmap:
    renderer = QSvgRenderer(QByteArray(_svg(body, color, 24).encode("utf-8")))
    pm = QPixmap(size, size)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing, True)
    renderer.render(p)
    p.end()
    return pm


def icon(body: str, color: str = _COLOR, size: int = 20) -> QIcon:
    return QIcon(_pixmap(body, color, size))


def pixmap(body: str, color: str = _COLOR, size: int = 20) -> QPixmap:
    return _pixmap(body, color, size)


def app_icon(size: int = 64) -> QIcon:
    """应用/托盘图标：圆角方块 + 音符。"""
    pm = QPixmap(size, size)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing, True)
    from PySide6.QtCore import QRectF
    from PySide6.QtGui import QColor, QPainterPath
    path = QPainterPath()
    path.addRoundedRect(QRectF(0, 0, size, size), size * 0.24, size * 0.24)
    p.fillPath(path, QColor("#FA5C5C"))
    p.setPen(QColor("#FFFFFF"))
    f = p.font()
    f.setPointSizeF(size * 0.52)
    f.setBold(True)
    p.setFont(f)
    p.drawText(QRectF(0, -size * 0.04, size, size), Qt.AlignCenter, "♪")
    p.end()
    return QIcon(pm)


PLAY_ICON = PLAY
PAUSE_ICON = PAUSE
NEXT_ICON = NEXT
PREV_ICON = PREV
CLOSE_ICON = CLOSE
SETTINGS_ICON = SETTINGS
MINIMIZE_ICON = MINIMIZE
LOCK_ICON = LOCK
FOLDER_ICON = FOLDER
