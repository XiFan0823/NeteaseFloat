"""Running display changes keep the island centered on its current screen."""
import ctypes
from ctypes import wintypes
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
HOME = tempfile.TemporaryDirectory()
os.environ["NETEASEFLIGHT_HOME"] = HOME.name
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint, QRect, QTimer
from PySide6.QtGui import QFontDatabase, QFontInfo, QGuiApplication, QRegion, QTextLayout
from PySide6.QtWidgets import QApplication, QWidget
from nf.config import CONFIG
from nf.ui.overlay import Overlay
from nf.ui.sync_engine import SyncEngine


def check_native_mask(win):
    user32 = ctypes.WinDLL("user32")
    gdi32 = ctypes.WinDLL("gdi32")
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.GetWindowRgn.argtypes = [wintypes.HWND, wintypes.HRGN]
    gdi32.CreateRectRgn.argtypes = [ctypes.c_int] * 4
    gdi32.CreateRectRgn.restype = wintypes.HRGN
    gdi32.PtInRegion.argtypes = [wintypes.HRGN, ctypes.c_int, ctypes.c_int]
    gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    rect = wintypes.RECT()
    hwnd = int(win.winId())
    assert user32.GetWindowRect(hwnd, ctypes.byref(rect))
    region = gdi32.CreateRectRgn(0, 0, 0, 0)
    assert region
    try:
        assert user32.GetWindowRgn(hwnd, region) in (2, 3), "window region is missing"
        width = rect.right - rect.left
        y = (rect.bottom - rect.top) // 2
        inset = round(5 * win.devicePixelRatioF())
        assert all(gdi32.PtInRegion(region, x, y) for x in (inset, width - inset - 1))
    finally:
        gdi32.DeleteObject(region)


def move_lyric_from_system(app, lyrics, position):
    """Move the temporary lyric window the way Windows can after a mode switch."""
    if app.platformName() != "windows":
        lyrics.move(position)
        return
    user32 = ctypes.WinDLL("user32")
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND,
                                    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                    wintypes.UINT]
    hwnd = int(lyrics.winId())
    rect = wintypes.RECT()
    assert user32.GetWindowRect(hwnd, ctypes.byref(rect))
    delta = position - lyrics.pos()
    dpr = lyrics.devicePixelRatioF()
    flags = 0x0001 | 0x0004 | 0x0010  # NOSIZE | NOZORDER | NOACTIVATE
    assert user32.SetWindowPos(hwnd, None, rect.left + round(delta.x() * dpr),
                              rect.top + round(delta.y() * dpr), 0, 0, flags)
    app.processEvents()
    assert (lyrics.pos() - position).manhattanLength() <= 2, (lyrics.pos(), position)


def check_display_handoff(app):
    CONFIG.set("window.style", "island", save=False)
    CONFIG.set("window.width", 311, save=False)
    CONFIG.set("window.height", 39, save=False)
    CONFIG.set("window.no_text_width", 0, save=False)
    CONFIG.set("window.show_text", True, save=False)
    CONFIG.set("window.blank_when_idle", False, save=False)
    CONFIG.set("lyric.enabled", True, save=False)
    CONFIG.set("lyric.follow", True, save=False)

    engine = SyncEngine()
    engine.poll = lambda: False
    win = Overlay(engine)
    lyrics = win._ensure_lyric_window()
    assert lyrics is not None
    win.show()
    app.processEvents()
    lyrics.show()
    for timer in win.findChildren(QTimer) + lyrics.findChildren(QTimer):
        timer.stop()
    try:
        current = win._current_screen_signature()
        assert current is not None
        center = current[1] + current[3] // 2
        top = current[2] + 16
        # A completed panel collapse leaves the wide animation host in place.
        # Simulate Windows resizing it before our next screen-change check.
        old_center = center - 150
        win.setGeometry(old_center - 390 // 2, top, 390, 179)
        win._collapse_host_target = QRect(old_center - 311 // 2, top, 311, 39)
        win.resize(210, 179)
        # A stale native mask may expose just the end of the old capsule.
        if app.platformName() == 'windows':
            win.setMask(QRegion(160, 0, 50, 39))
        lyrics.move(old_center - lyrics.width() // 2, top + 46)
        lyrics._follow_to = QPoint(lyrics.x() - 15, lyrics.y())
        lyrics._follow_timer.start()
        win._screen_signature = (*current[:3], current[3] - 300, *current[4:])
        with patch.object(win, "_update_window_mask", wraps=win._update_window_mask) as mask:
            win._check_screen_geometry()
        assert win._collapse_host_target is None, "previous panel host survived display change"
        assert (win.width(), win.height()) == (311, 39), win.geometry()
        assert abs(win.x() + win.width() // 2 - center) <= 1, win.geometry()
        assert abs(lyrics.x() + lyrics.width() // 2 - center) <= 1, lyrics.geometry()
        assert lyrics._follow_to is None and not lyrics._follow_timer.isActive()
        assert mask.call_count, "native clip was not rebuilt"
        if app.platformName() == 'windows':
            region = win.mask()
            assert all(region.contains(QPoint(x, win.height() // 2))
                       for x in (5, win.width() - 6)), region.boundingRect()
            check_native_mask(win)

        # The display geometry can settle before Windows finishes moving the
        # independent lyric window. Its owner does not move a second time.
        aligned = QPoint(lyrics.pos())
        island_geometry = QRect(win.geometry())
        displaced = QPoint(current[1] + current[3] - lyrics.width() // 2,
                           current[2] + current[4] - lyrics.height())
        move_lyric_from_system(app, lyrics, displaced)
        assert (lyrics.pos() - aligned).manhattanLength() > 100
        assert win._screen_signature == win._current_screen_signature()
        win._check_screen_geometry()
        assert lyrics.pos() == aligned, (lyrics.pos(), aligned)
        assert win.geometry() == island_geometry
        assert lyrics._follow_to is None and not lyrics._follow_timer.isActive()

        # Changing only DPR still invalidates the host's old pixel geometry.
        CONFIG.set("lyric.follow", False, save=False)
        independent_pos = QPoint(current[1] + 35, current[2] + 95)
        CONFIG.set("lyric.x", independent_pos.x(), save=False)
        CONFIG.set("lyric.y", independent_pos.y(), save=False)
        lyrics.move(independent_pos)
        win._collapse_host_target = QRect(win.geometry())
        win._screen_signature = (*current[:-1], current[-1] + .25)
        with patch.object(win, "_update_window_mask", wraps=win._update_window_mask) as mask:
            win._check_screen_geometry()
        assert win._collapse_host_target is None and mask.call_count
        assert lyrics.pos() == independent_pos, (lyrics.pos(), independent_pos)
        win._check_screen_geometry()
        assert lyrics.pos() == independent_pos, (lyrics.pos(), independent_pos)

        # On a smaller mode, the free lyrics were horizontally aligned with
        # the island. Keep that alignment through repeated mode changes.
        old_area = QRect(*current[1:5])
        old_area.setWidth(current[3] - 300)
        old_x = old_area.x() + old_area.width() // 2 - lyrics.width() // 2
        CONFIG.set("lyric.x", old_x, save=False)
        CONFIG.set("lyric.y", independent_pos.y(), save=False)
        CONFIG.set("lyric.position_display", [current[0], *old_area.getRect(), lyrics.width(),
                                               old_x, independent_pos.y()],
                   save=False)
        lyrics.move(old_x, independent_pos.y())
        win._screen_signature = (current[0], *old_area.getRect(), current[-1])
        win._check_screen_geometry()
        aligned = QPoint(lyrics.pos())
        assert lyrics.x() + lyrics.width() // 2 == center, (lyrics.geometry(), win.geometry())
        assert lyrics.y() == independent_pos.y()
        move_lyric_from_system(app, lyrics, aligned + QPoint(-90, 65))
        win._check_screen_geometry()
        assert lyrics.pos() == aligned
        assert CONFIG.get("lyric.x") == old_x and not CONFIG.get("lyric.follow")

        # The same saved placement must survive a narrow mode and return to its
        # exact original alignment. Use a nonzero monitor origin as well.
        areas = [QRect(-1700, 60, width, 900) for width in (1600, 1100, 1800, 1600)]
        base = areas[0]
        preferred_y = base.y() + 95
        preferred_x = base.x() + base.width() // 2 - lyrics.width() // 2 + 24
        CONFIG.set("lyric.x", preferred_x, save=False)
        CONFIG.set("lyric.y", preferred_y, save=False)
        CONFIG.set("lyric.position_display", ["Other display", *base.getRect(), lyrics.width(),
                                               preferred_x, preferred_y], save=False)
        area = base
        screen = SimpleNamespace(name=lambda: "Other display", availableGeometry=lambda: area)
        with patch.object(QGuiApplication, "screens", return_value=[screen]):
            for area in areas:
                lyrics.apply_geometry()
                assert lyrics.x() + lyrics.width() // 2 == area.x() + area.width() // 2 + 24
                assert lyrics.y() == preferred_y
        assert CONFIG.get("lyric.x") == preferred_x and CONFIG.get("lyric.y") == preferred_y

        # Defer a display change during animation, then rebase both the
        # expanded panel and the compact destination once the panel arrives.
        win._island_rect_before = QRect(old_center - 311 // 2, top, 311, 39)
        win._expanded = True
        win._expand_anim = True
        win._quick_panel = QWidget(win)
        old_panel = QRect(old_center - 390 // 2, top, 390, 179)
        win.setGeometry(old_panel)
        old_signature = (*current[:3], current[3] - 300, *current[4:])
        win._screen_signature = old_signature
        win._check_screen_geometry()
        assert win._screen_signature == old_signature and win.geometry() == old_panel
        win._expand_anim = False
        win._check_screen_geometry()
        target = win._island_rect_before
        assert win._expanded and win.size() == old_panel.size()
        assert abs(win.x() + win.width() // 2 - center) <= 1, win.geometry()
        assert abs(target.x() + target.width() // 2 - center) <= 1, target
        assert win._quick_panel.geometry() == win.rect()
    finally:
        win._quick_panel = None
        win._expanded = False
        win._expand_anim = False
        win.release_resources()
        win.close()
        lyrics.close()
        engine.close()


def check_horizontal_lyric_alignment(app):
    # Reproduce the installed placement: the independent window used to keep
    # x=558 at 1920px, so its center was 27px left of the island.
    display = r"\\.\DISPLAY1"
    area = QRect(0, 0, 1920, 1392)
    screen = SimpleNamespace(name=lambda: display, availableGeometry=lambda: area,
                             devicePixelRatio=lambda: 1.0, geometry=lambda: area)
    for key, value in {
        "window.x": 805, "window.y": 16, "window.width": 311, "window.height": 39,
        "window.screen_w": 1920, "lyric.x": 558, "lyric.y": 48, "lyric.width": 750,
        "lyric.position_display": [display, 0, 0, 1920, 1392, 750, 558, 48],
        "lyric.follow": False, "lyric.align_horizontal": True,
    }.items():
        CONFIG.set(key, value, save=False)
    original_anchor = list(CONFIG.get("lyric.position_display"))

    with patch.object(QGuiApplication, "screens", return_value=[screen]):
        for widths in ((1920, 2560, 1280, 1920), (1920,)):
            engine = SyncEngine()
            engine.poll = lambda: False
            win = Overlay(engine)
            lyrics = win._ensure_lyric_window()
            assert lyrics is not None
            try:
                win.show()
                lyrics.show()
                app.processEvents()
                for timer in win.findChildren(QTimer) + lyrics.findChildren(QTimer):
                    timer.stop()
                with patch.object(win, "screen", return_value=screen):
                    # Offscreen Qt provides an 800px monitor. Seed the observed
                    # starting window before testing against the 1920px display.
                    win.setGeometry(805, 16, 311, 39)
                    win._screen_signature = win._current_screen_signature()
                    lyrics.apply_geometry()
                    for width in widths:
                        area = QRect(0, 0, width, 1392)
                        win._check_screen_geometry()
                        cap_width = win._capsule_width()
                        island_center = win.x() + win._capsule_x(cap_width) + cap_width / 2
                        assert abs(lyrics.x() + lyrics.width() / 2 - island_center) <= 1, (
                            width, lyrics.geometry(), island_center)
                        assert lyrics.y() == 48, lyrics.geometry()

                        # Windows can relocate just the lyric window after the
                        # screen signature has already been sampled.
                        aligned = QPoint(lyrics.pos())
                        move_lyric_from_system(app, lyrics, aligned + QPoint(-27, 44))
                        win._check_screen_geometry()
                        assert lyrics.pos() == aligned, (width, lyrics.pos(), aligned)
                        assert CONFIG.get("lyric.follow") is False
                        assert CONFIG.get("lyric.align_horizontal") is True
                        assert CONFIG.get("lyric.position_display") == original_anchor
            finally:
                win.release_resources()
                win.close()
                lyrics.close()
                engine.close()


def check_lyric_reset():
    from nf.app import Application
    from nf.ui.settings_dialog import SettingsDialog

    engine = SyncEngine()
    engine.poll = lambda: False
    win = Overlay(engine)
    lyrics = win._ensure_lyric_window()
    try:
        area = win.screen().availableGeometry()
        CONFIG.set("lyric.follow", False, save=False)
        CONFIG.set("lyric.align_horizontal", False, save=False)
        CONFIG.set("lyric.x", area.x() + 10, save=False)
        CONFIG.set("lyric.y", area.y() + 120, save=False)
        lyrics.apply_geometry()
        assert lyrics.y() == area.y() + 120
        Application._reset_positions(SimpleNamespace(overlay=win), "lyric")
        assert lyrics.y() == area.y() + 16
        assert lyrics.x() == area.x() + (area.width() - lyrics.width()) // 2
        assert CONFIG.get("lyric.x") == lyrics.x() and CONFIG.get("lyric.y") == lyrics.y()
        settings = SettingsDialog()
        try:
            field = next(f for page in settings.pages for f in page.fields
                         if f.key == "lyric.align_horizontal")
            field.widget.setChecked(True)
            settings._collect()
            assert CONFIG.get("lyric.align_horizontal") is True
        finally:
            settings.close()
    finally:
        win.release_resources()
        win.close()
        lyrics.close()
        engine.close()


def main():
    app = QApplication([])
    family = 'Resource Han Rounded CN' if '--rounded-font' in sys.argv else ''
    CONFIG.set('window.font_family', family, save=False)
    win = Overlay(SyncEngine())
    win.engine.poll = lambda: False
    lyrics = win._ensure_lyric_window() if family else None

    def check_fonts():
        if lyrics is None:
            return
        for font in (win._cached_font(30, True), lyrics._font(38)):
            info = QFontInfo(font)
            assert info.family() == family and info.bold(), (info.family(), info.styleName())
            layout = QTextLayout('晚风把星光吹进梦里 夜風に吹かれて Softly', font)
            layout.beginLayout()
            layout.createLine().setLineWidth(1200)
            layout.endLayout()
            runs = layout.glyphRuns()
            assert runs and all(run.rawFont().familyName() == family and all(run.glyphIndexes())
                                for run in runs)

    check_fonts()
    if family:
        # Force the same font database rebuild that can follow display changes.
        font_events = []
        app.fontDatabaseChanged.connect(lambda: font_events.append(True))
        arial = Path(os.environ['WINDIR']) / 'Fonts' / 'arial.ttf'
        font_id = QFontDatabase.addApplicationFont(str(arial))
        assert font_id >= 0 and QFontDatabase.removeApplicationFont(font_id)
        assert font_events
        check_fonts()
    win.show()
    app.processEvents()
    current = win._current_screen_signature()
    assert current is not None
    win._screen_signature = (current[0], current[1], current[2],
                             current[3] - 100, current[4], current[5])
    win.move(current[1] + 20, win.y())
    win._check_screen_geometry()
    expected = current[1] + (current[3] - win.width()) // 2
    assert win.x() == expected, (win.x(), expected)
    assert win._anchor_cx == win.x() + win.width() // 2
    assert CONFIG.get('window.font_family') == family
    check_fonts()
    win.release_resources()
    win.close()
    check_display_handoff(app)
    check_horizontal_lyric_alignment(app)
    check_lyric_reset()
    app.quit()
    print("screen recenter OK" + ("; rounded Chinese, Japanese, English preserved" if family else ""))


if __name__ == "__main__":
    main()
