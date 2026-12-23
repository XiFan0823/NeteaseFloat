"""Transparent rounded expansion and monotonic collapse footprint."""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
home = tempfile.TemporaryDirectory()
os.environ["NETEASEFLIGHT_HOME"] = home.name
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QApplication
from nf.config import CONFIG
from nf.ui.overlay import Overlay
from nf.ui.sync_engine import Snapshot, State, SyncEngine


def main():
    CONFIG.set("window.style", "island", save=False)
    CONFIG.set("window.blank_when_idle", False, save=False)
    CONFIG.set("lyric.enabled", False, save=False)
    CONFIG.set("window.expand_ms", 300, save=False)
    CONFIG.set("window.collapse_ms", 300, save=False)
    app = QApplication([])
    snap = Snapshot(state=State.READY, song_id=1, name="圆角检查", is_playing=True)
    engine = SyncEngine()
    engine.snapshot = lambda: snap
    engine.poll = lambda: False
    win = Overlay(engine)
    win.show()
    app.processEvents()
    win._expand_panel()
    app.processEvents()
    expanded = win.geometry()
    assert win.mask().isEmpty(), "展开时的原生大位图掩码会拖慢合成"
    for k in (0.0, .25, .5, .75, 1.0):
        win._expand_k = k
        win.repaint()
        im = win.grab().toImage()
        for x, y in ((0, 0), (im.width() - 1, 0),
                     (0, im.height() - 1),
                     (im.width() - 1, im.height() - 1)):
            assert im.pixelColor(x, y).alpha() == 0, (k, x, y)

    win._expand_anim = False
    win._expanded = True
    win._quick_panel.begin(win.width(), win.height())
    win._collapse_panel()
    win._expand_timer.stop()
    win._island_timer.stop()
    assert win.geometry() == expanded
    footprints = []
    for k in (0.0, .2, .4, .6, .8, .99):
        win._expand_k = k
        win.repaint()
        app.processEvents()
        im = win.grab().toImage()
        y = max(2, int(win._collapse_target.height() // 2))
        xs = [x for x in range(im.width())
              if im.pixelColor(x, y).alpha() > 32]
        assert xs, (k, "empty frame")
        footprints.append((min(xs), max(xs)))
        assert win.geometry() == expanded, "收回期间窗口几何被其它路径改动"
    lefts = [x for x, _ in footprints]
    rights = [x for _, x in footprints]
    assert lefts == sorted(lefts) or lefts == sorted(lefts, reverse=True), footprints
    assert rights == sorted(rights) or rights == sorted(rights, reverse=True), footprints
    win._finish_collapse()
    island_mask = win.mask()
    if QGuiApplication.platformName() != 'offscreen':
        target = win._collapse_target
        anchor = QPoint(target.x() - win.x() + target.width() // 2,
                        target.y() - win.y() + target.height() // 2)
        assert not island_mask.contains(QPoint(0, 0))
        assert island_mask.contains(anchor), (anchor, island_mask.boundingRect())
        assert not island_mask.contains(QPoint(anchor.x(), win.height() - 1))
    print("collapse footprint", footprints)
    win.release_resources()
    app.quit()


if __name__ == "__main__":
    main()
