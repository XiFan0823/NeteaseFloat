"""The independent lyric window must fade in once during collapse."""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
home = tempfile.TemporaryDirectory()
os.environ["NETEASEFLIGHT_HOME"] = home.name
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint, QRect
from PySide6.QtWidgets import QApplication
from nf.config import CONFIG
from nf.ui.overlay import Overlay
from nf.ui.sync_engine import Snapshot, State, SyncEngine


class LyricStub:
    def __init__(self):
        self.visible = False
        self.shows = 0
        self.opacity = 1.0

    def isVisible(self): return self.visible
    def apply_geometry(self): pass
    def settle(self): pass
    def hide(self): self.visible = False
    def setWindowOpacity(self, value): self.opacity = value
    def show(self):
        self.shows += 1
        self.visible = True


def check_lyric_fade(app):
    CONFIG.set("lyric.follow", True, save=False)
    CONFIG.set("lyric.gap", 6, save=False)
    win = Overlay(SyncEngine())
    lyric = LyricStub()
    win._lyric_win = lyric
    lyric.visible = True
    win._expanded = True
    win._expand_anim = True
    win._expand_dir = 1
    win._tick_lyric_window()
    assert lyric.isVisible(), 'the ordinary lyric tick must leave the transition fade alone'
    win._expanded = win._expand_anim = False
    lyric.visible = False
    win._collapse_show_lyric = True
    win._collapse_target = QRect(100, 100, 300, 40)
    win._collapse_lyric_revealed = False
    win._animate_collapse_lyric(0.60)
    assert lyric.shows == 0
    win._animate_collapse_lyric(0.62)
    assert lyric.shows == 1 and lyric.opacity == 0
    # The same displayed phase must have the same opacity in either direction.
    # Verify the whole ramp, including early frames, independently of show count.
    from nf.ui import motion
    opacities = []
    for k in (.625, .65, .72, .81, .90, .98):
        win._animate_collapse_lyric(k)
        assert lyric.shows == 1 and 0 < lyric.opacity < 1
        assert abs(lyric.opacity - (1.0 - motion.flow((1.0-k)/win.PANEL_LYRIC_FADE))) < 1e-8
        opacities.append(lyric.opacity)
    assert opacities == sorted(opacities) and opacities[0] < .01 and opacities[-1] > .99
    win._animate_collapse_lyric(1.0)
    assert lyric.shows == 1 and lyric.opacity == 1
    win._finish_collapse()
    assert lyric.shows == 1 and lyric.opacity == 1
    win._lyric_win = None
    win.release_resources()
    win.close()
    win.engine.close()


def check_collapse_alignment(app, *, follow, lyrics_at_open=True):
    CONFIG.set("window.style", "island", save=False)
    CONFIG.set("window.blank_when_idle", False, save=False)
    CONFIG.set("lyric.enabled", True, save=False)
    CONFIG.set("lyric.follow", follow, save=False)
    CONFIG.set("lyric.align_horizontal", not follow, save=False)
    CONFIG.set("lyric.width", 220, save=False)
    CONFIG.set("lyric.x", 90, save=False)
    CONFIG.set("lyric.y", 125, save=False)
    CONFIG.set("lyric.position_display", None, save=False)
    engine = SyncEngine()
    engine.poll = lambda: False
    snap = Snapshot(state=State.READY, song_id=42, index=1, is_playing=True)
    engine.snapshot = lambda: snap
    win = Overlay(engine)
    try:
        win.show()
        win._lyric_pair_now = lambda: ("", "")
        lyric = None
        if lyrics_at_open:
            lyric = win._ensure_lyric_window()
            lyric.show()
        app.processEvents()
        win._expand_panel()
        win._expand_timer.stop()
        win._expand_anim = False
        win._quick_panel.begin(win.width(), win.height())
        if lyric is not None:
            lyric.hide()
            # Windows can move the detached lyrics separately while hidden.
            lyric.move(22, 29)
        win._lyric_pair_now = lambda: ("歌词", "Lyric")
        win._collapse_panel()
        win._expand_timer.stop()
        lyric = win._lyric_win
        assert lyric is not None, "new lyrics should already be prepared for the collapse fade"
        target = win._collapse_target
        expected_x = target.x() + (target.width() - lyric.width()) // 2
        expected_y = target.bottom() + 1 + 6 if follow else 125
        if follow and CONFIG.get("window.always_on_top", True):
            from PySide6.QtGui import QFontMetrics
            metrics = QFontMetrics(lyric._font(lyric.line_px()))
            inset = lyric._pad()[1] + metrics.ascent() - metrics.capHeight()
            expected_y -= max(0, inset - max(0, target.y() - win.screen().geometry().top()))
        expected = QPoint(expected_x, expected_y)
        assert lyric.pos() == expected, (follow, lyric.pos(), expected)
        assert not lyric.isVisible(), "lyrics should stay hidden until the reveal"
        win._animate_collapse_lyric(.62)
        assert lyric.pos() == expected and lyric.isVisible()
        win._finish_collapse()
        assert lyric.pos() == expected and lyric.isVisible()
    finally:
        win.release_resources()
        win.close()
        engine.close()


def main():
    app = QApplication([])
    check_lyric_fade(app)
    for follow in (True, False):
        check_collapse_alignment(app, follow=follow)
    check_collapse_alignment(app, follow=False, lyrics_at_open=False)
    app.quit()
    print("Collapse aligns both lyric modes before the reveal and keeps the same position at handoff")


if __name__ == "__main__":
    main()
