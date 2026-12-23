"""A click never detaches lyrics from the island or rewrites their position."""

import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
profile = tempfile.TemporaryDirectory()
os.environ["NETEASEFLIGHT_HOME"] = profile.name
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint, QPointF, QRect, Qt
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QApplication, QWidget
from nf.config import CONFIG
from nf.ui.lyric_window import LyricWindow


def event(x, y, *, button=Qt.LeftButton, buttons=Qt.LeftButton):
    return SimpleNamespace(button=lambda: button, buttons=lambda: buttons,
                           globalPosition=lambda: QPointF(x, y))


def check_locked_playback():
    area = QRect(0, 0, 1920, 1392)
    screen = SimpleNamespace(name=lambda: "DP", geometry=lambda: area,
                             availableGeometry=lambda: area, devicePixelRatio=lambda: 1.)
    island = QWidget(None, Qt.FramelessWindowHint)
    island.setGeometry(795, 16, 330, 151)  # larger transparent panel host
    island._collapse_host_target = QRect(805, 16, 311, 36)
    for key, value in {
        "window.lock_position": True, "window.always_on_top": True,
        "lyric.width": 750, "lyric.follow": True, "lyric.align_horizontal": True,
        "lyric.gradient": False,
        "lyric.x": 603, "lyric.y": 68, "lyric.gap": 0, "lyric.scale": .9,
        "lyric.position_display": ["DP", 0, 0, 1920, 1392, 750, 603, 68],
    }.items():
        CONFIG.set(key, value, save=False)
    window = LyricWindow(island)
    try:
        with (patch.object(island, "screen", return_value=screen),
              patch.object(QGuiApplication, "screens", return_value=[screen]),
              patch.object(QGuiApplication, "screenAt", return_value=screen)):
            window.set_pair("Start", "第一句", cue=(1, 0))
            window.apply_geometry(snap_follow=True)
            start = window.pos()
            assert start.x() == 585 and start.y() <= 52, start
            with patch.object(CONFIG, "save") as save:
                window.mousePressEvent(event(960, start.y() + 22))
                window.mouseMoveEvent(event(1849, 182))
                window.mouseReleaseEvent(event(1849, 182, buttons=Qt.NoButton))
                assert window.pos() == start, (start, window.pos())
                assert window.testAttribute(Qt.WA_TransparentForMouseEvents)
                assert window.windowFlags() & Qt.WindowTransparentForInput
                for i, width in enumerate((1920, 2560, 1280, 1920) * 8):
                    area.setWidth(width)
                    island._collapse_host_target.moveLeft(width // 2 - 155)
                    window.set_pair(str(i), "换行", cue=(1, i + 1))
                    window.apply_geometry(snap_follow=True)
                    window.move(1474, 160)  # late shell relocation
                    window.check_follow_position()
                    assert window.pos() == QPoint(width // 2 - 375, start.y()), window.geometry()
                assert CONFIG.get("lyric.follow") and CONFIG.get("lyric.align_horizontal")
                assert CONFIG.get("lyric.position_display")[-2:] == [603, 68]
                save.assert_not_called()

            CONFIG.set("window.lock_position", False, save=False)
            window.reload_config()
            assert not window.testAttribute(Qt.WA_TransparentForMouseEvents)
            assert not (window.windowFlags() & Qt.WindowTransparentForInput)
            for interruption in ("lock", "lost", "screen", "hide", "missing-release"):
                with patch.object(CONFIG, "save") as save:
                    window.show()
                    window.mousePressEvent(event(960, 80))
                    window.mouseMoveEvent(event(1000, 98))
                    assert window.pos() == start + QPoint(0, 18), window.pos()
                    if interruption == "lock":
                        CONFIG.set("window.lock_position", True, save=False)
                        window.reload_config()
                        assert window.isVisible() and window.windowFlags() & Qt.WindowTransparentForInput
                    elif interruption == "lost":
                        window.mouseMoveEvent(event(1100, 110, buttons=Qt.NoButton))
                    elif interruption == "screen":
                        area.setWidth(1280)
                    elif interruption == "hide":
                        window.hide()
                    else:
                        window.check_follow_position()
                        assert window._drag_from is None
                    window.mouseReleaseEvent(event(1000, 98, buttons=Qt.NoButton))
                    area.setWidth(1920)
                    CONFIG.set("window.lock_position", False, save=False)
                    window.reload_config()
                    assert window.pos() == start, (interruption, window.pos())
                    assert CONFIG.get("lyric.follow") and CONFIG.get("lyric.align_horizontal")
                    save.assert_not_called()

            window.mousePressEvent(event(960, 80))
            window.mouseMoveEvent(event(1000, 98))
            window.mouseReleaseEvent(event(1000, 98, buttons=Qt.NoButton))
            CONFIG.load()
            assert not CONFIG.get("lyric.follow") and CONFIG.get("lyric.align_horizontal")
            assert CONFIG.get("lyric.y") == start.y() + 18
            CONFIG.set("lyric.align_horizontal", False, save=False)
            CONFIG.set("lyric.x", 1474, save=False)
            CONFIG.set("lyric.y", 160, save=False)
            anchor = ["DP", 0, 0, 1920, 1392, 750, 1474, 160]
            CONFIG.set("lyric.position_display", anchor, save=False)
            window.apply_geometry()
            assert window.pos() == QPoint(1170, 160), window.pos()
            assert CONFIG.get("lyric.position_display") == anchor
            window.mousePressEvent(event(1500, 170))
            window.mouseMoveEvent(event(1800, 230))
            window.mouseReleaseEvent(event(1800, 230, buttons=Qt.NoButton))
            assert window.pos() == QPoint(1170, 220)
            assert CONFIG.get("lyric.position_display")[-2:] == [1170, 220]
    finally:
        window.close()
        island.close()


def check_horizontal_alignment():
    island = QWidget()
    island.setGeometry(230, 16, 140, 39)
    window = LyricWindow(island)
    CONFIG.set("lyric.follow", False, save=False)
    CONFIG.set("lyric.align_horizontal", True, save=False)
    CONFIG.set("lyric.width", 320, save=False)
    CONFIG.set("lyric.x", 100, save=False)
    CONFIG.set("lyric.y", 120, save=False)
    try:
        window.apply_geometry(snap_follow=True)
        assert window.x() + window.width() // 2 == island.x() + island.width() // 2
        start = window.pos()
        assert start.y() == 120
        with patch.object(window, "save_position", wraps=window.save_position) as save:
            window.mousePressEvent(event(300, 130))
            window.mouseMoveEvent(event(340, 130))
            window.mouseReleaseEvent(event(340, 130, buttons=Qt.NoButton))
            assert window.pos() == start
            save.assert_not_called()

            window.mousePressEvent(event(300, 130))
            window.mouseMoveEvent(event(340, 158))
            assert window.pos() == start + QPoint(0, 28)
            window.mouseReleaseEvent(event(340, 158, buttons=Qt.NoButton))
            save.assert_called_once_with()
            assert CONFIG.get("lyric.y") == 148
            assert CONFIG.get("lyric.align_horizontal") is True
            assert CONFIG.get("lyric.follow") is False

        island.move(island.x() + 37, island.y() + 12)
        window.check_follow_position()
        assert window.pos() == start + QPoint(37, 28)
    finally:
        window.close()
        island.close()


def main():
    app = QApplication([])
    window = LyricWindow(None)
    window.resize(320, 90)  # leave room to drag on the 800px offscreen display
    start = QPoint(200, 100)
    window.move(start)
    CONFIG.set("lyric.follow", True, save=False)
    try:
        with patch.object(window, "save_position", wraps=window.save_position) as save:
            window.mousePressEvent(event(250, 125))
            window.mouseMoveEvent(event(251, 126))
            assert window.pos() == start
            window.mouseReleaseEvent(event(251, 126, buttons=Qt.NoButton))
            assert CONFIG.get("lyric.follow") is True
            save.assert_not_called()

            window._follow_to = start + QPoint(15, 5)
            window._follow_timer.start()
            window.mousePressEvent(event(250, 125))
            window.mouseMoveEvent(event(270, 136))
            moved = start + QPoint(20, 11)
            assert window.pos() == moved
            assert not window._follow_timer.isActive() and window._follow_to is None
            window.mouseReleaseEvent(event(270, 136, button=Qt.RightButton))
            save.assert_not_called()
            window.mouseReleaseEvent(event(270, 136, buttons=Qt.NoButton))
            save.assert_called_once_with()
            assert CONFIG.get("lyric.follow") is False
            assert (CONFIG.get("lyric.x"), CONFIG.get("lyric.y")) == (moved.x(), moved.y())

            CONFIG.set("lyric.follow", True, save=False)
            window.mousePressEvent(event(270, 136))
            window.mouseMoveEvent(event(269, 137))
            window.mouseReleaseEvent(event(269, 137, buttons=Qt.NoButton))
            assert window.pos() == moved
            assert CONFIG.get("lyric.follow") is True
            save.assert_called_once_with()

            window.mousePressEvent(event(270, 136))
            window.mouseMoveEvent(event(280, 146))
            window.mouseMoveEvent(event(270, 136))
            window.mouseReleaseEvent(event(270, 136, buttons=Qt.NoButton))
            assert window.pos() == moved
            assert CONFIG.get("lyric.follow") is True
            save.assert_called_once_with()
        check_horizontal_alignment()
        check_locked_playback()
    finally:
        window.close()
        app.quit()
    print("PASS locked playback, interrupted drags, screen changes, alignment and saved bounds")


if __name__ == "__main__":
    main()
