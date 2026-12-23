"""Visible island accelerates and settles, keeping its top edge anchored."""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
home = tempfile.TemporaryDirectory()
os.environ["NETEASEFLIGHT_HOME"] = home.name
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication
from nf.config import CONFIG
from nf.ui.overlay import Overlay
from nf.ui.sync_engine import Snapshot, State, SyncEngine


def bounds(win):
    im = QImage(win.width(), win.height(), QImage.Format_ARGB32_Premultiplied)
    im.fill(Qt.transparent)
    win.render(im)
    xs, ys = [], []
    for y in range(im.height()):
        for x in range(im.width()):
            if im.pixelColor(x, y).alpha() > 80:
                xs.append(x)
                ys.append(y)
    assert xs
    return min(xs), min(ys), max(xs), max(ys)


def main():
    for key, value in (("window.style", "island"), ("window.show_text", False),
                       ("window.island_show_text", False), ("window.x", -1), ("window.y", -1),
                       ("window.blank_when_idle", False), ("lyric.enabled", False), ("window.width", 434),
                       ("window.bg_opacity", 0.55),
                       ("window.height", 56), ("window.scale", 0.68),
                       ("window.expand_scale", 0.65)):
        CONFIG.set(key, value, save=False)
    app = QApplication([])
    snap = Snapshot(state=State.READY, song_id=1, name="test", is_playing=True)
    engine = SyncEngine()
    engine.state = State.READY
    engine.snapshot = lambda: snap
    engine.poll = lambda: False
    engine.is_playing_now = lambda: True
    win = Overlay(engine)
    win.show()
    win.refresh_from_engine()
    app.processEvents()
    reapplied = []
    original_apply = win.apply_config
    def traced_apply(*args, **kwargs):
        reapplied.append(win.geometry())
        return original_apply(*args, **kwargs)
    win.apply_config = traced_apply
    win._expand_panel()
    assert not reapplied, "展开 showEvent 重新套用配置，导致尺寸回跳"
    win._expand_timer.stop()
    at = win._expand_at
    rate = win._expand_rate
    win._toggle_panel()
    assert win._pending_panel_toggle and win._expand_rate == rate and win._expand_at == at, \
        'a queued click must not jerk the current transition clock'
    win._pending_panel_toggle = False
    # Only the painted silhouette, without the old image crossfade.
    win._island_pm = None
    samples = []
    for k in (0.0, 0.125, 0.25, 0.375, 0.5, 0.625, 0.75, 0.875, 1.0):
        win._expand_k = k
        samples.append(bounds(win))
    left, top, right, bottom = zip(*samples)
    assert max(top) - min(top) <= 1, samples
    for series in (left, right, bottom):
        steps = [b - a for a, b in zip(series, series[1:])]
        assert all(s >= 0 for s in steps) or all(s <= 0 for s in steps), (samples, steps)
        speeds = list(map(abs, steps))
        assert speeds[0] < speeds[1] < speeds[2] < speeds[3], (samples, speeds)
        assert all(abs(a-b) <= 2 for a, b in zip(speeds, reversed(speeds))), (samples, speeds)
    assert left[0] > left[-1] and right[0] < right[-1]
    assert bottom[0] < bottom[-1]
    print("visible expansion bounds", samples)
    win.release_resources()
    app.quit()


if __name__ == "__main__":
    main()
