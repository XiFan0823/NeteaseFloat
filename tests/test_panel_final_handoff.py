"""The last expansion image should match the live panel that takes over."""
import os
import sys
import time
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
_home = tempfile.TemporaryDirectory()
os.environ["NETEASEFLIGHT_HOME"] = _home.name
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication
from nf.config import CONFIG
from nf.ui.overlay import Overlay
from nf.ui.sync_engine import Snapshot, State, SyncEngine


def check_handoff(app, *, missed_refresh_frame):
    CONFIG.set("window.style", "island", save=False)
    CONFIG.set("lyric.enabled", False, save=False)
    CONFIG.set("window.expand_ms", 300, save=False)
    snap = Snapshot()
    snap.state = State.READY
    snap.song_id = 1
    snap.name = "展开交接测试"
    snap.artist = "测试歌手"
    snap.is_playing = False
    snap.duration = 300.0
    snap.position = 65.0
    engine = SyncEngine()
    engine.snapshot = lambda: snap
    engine.poll = lambda: False
    position = [65.0]
    engine.position = lambda: position[0]
    engine.raw_position = lambda *, expected_song_id: position[0] if expected_song_id == snap.song_id else None
    engine.is_playing_now = lambda: False
    win = Overlay(engine)
    win.show()
    app.processEvents()
    win.preload_panel()
    win._expand_panel()
    first = win._expand_pm.toImage().convertToFormat(QImage.Format_RGBA8888)
    position[0] = 66.1
    win._expand_clock_on = True
    duration = win._expand_duration / win._expand_rate
    if not missed_refresh_frame:
        win._expand_at = time.perf_counter() - duration * .93
        win._expand_step()
        app.processEvents()
        assert win._expand_snapshot_fresh

    final_snapshots = []
    repaint = win.repaint

    def remember_last_frame():
        if win._expand_anim and win._expand_k >= 1.0:
            final_snapshots.append(win._expand_pm.toImage().convertToFormat(QImage.Format_RGBA8888))
        repaint()

    win.repaint = remember_last_frame

    win._expand_clock_on = True
    win._expand_at = time.perf_counter() - duration - .05
    win._expand_step()
    app.processEvents()
    assert win._quick_panel.isVisible()
    old, = final_snapshots
    assert bytes(first.constBits()) != bytes(old.constBits()), \
        "末帧仍使用展开开始时的旧时间"
    new = win._snapshot_panel(win._quick_panel).toImage().convertToFormat(
        QImage.Format_RGBA8888)
    assert old.size() == new.size()
    a, b = bytes(old.constBits()), bytes(new.constBits())
    changed = sum(any(abs(x-y) > 4 for x, y in zip(a[i:i+4], b[i:i+4]))
                  for i in range(0, len(a), 4))
    ratio = changed / (old.width() * old.height())
    print("expand handoff changed pixel ratio", round(ratio, 4),
          "after a dropped refresh frame" if missed_refresh_frame else "with regular frame delivery")
    assert ratio < .02, "末帧截图与实时面板差异超过 2%"
    win.release_resources()
    win.close()
    engine.close()


def main():
    app = QApplication([])
    for missed_refresh_frame in (False, True):
        check_handoff(app, missed_refresh_frame=missed_refresh_frame)
    app.quit()


if __name__ == "__main__":
    main()
