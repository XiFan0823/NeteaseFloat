"""Ordinary line changes still slide upward; only seek jumps snap."""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
temporary = tempfile.TemporaryDirectory()
os.environ["NETEASEFLIGHT_HOME"] = temporary.name
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication
from nf.config import CONFIG
from nf.ui import motion
from nf.ui.lyric_window import LyricWindow
from nf.ui.overlay import Overlay
from nf.ui.sync_engine import SyncEngine, Snapshot, State


def main():
    CONFIG.set("lyric.anim_ms", 320, save=False)
    app = QApplication([])
    engine = SyncEngine()
    engine.poll = lambda: False
    win = Overlay(engine)
    lyric = LyricWindow(win)
    lyric.set_pair("第一句", "第二句")
    lyric.set_pair("第二句", "第三句")
    assert lyric._anim_active
    lyric._anim_at = motion.now() - lyric._anim_ms / 2000.0
    lyric.tick()
    assert 0 < lyric._anim_from < lyric._anim_to
    lyric._anim_at = motion.now() - lyric._anim_ms / 1000.0 - 0.1
    lyric.tick()
    assert not lyric._anim_active and lyric._line1 == "第二句"
    lyric._snap_next = True
    lyric.set_pair("第十句", "第十一句")
    assert not lyric._anim_active and lyric._line1 == "第十句"

    # 经由 Overlay 的正常轮询路径检查：进度即使一次补正 3 秒，
    # 只跨一行仍要滚动；跨多行的真正大跳才直接落位。
    CONFIG.set("lyric.enabled", True, save=False)
    CONFIG.set("window.style", "island", save=False)
    s = Snapshot()
    s.state = State.READY
    s.is_playing = True
    s.song_id = 72
    s.name = "测试歌曲"
    s.lines = [(0.0, "第一句"), (3.0, "第二句"),
               (6.0, "第三句"), (9.0, "第四句")]
    s.trans = []
    s.message = ""
    s.index = 0
    s.position = 0.0
    engine.snapshot = lambda: s
    engine.position = lambda: s.position
    engine._lyric_has_lines = True
    engine._no_lyric_resolved = False
    win._lyric_win = lyric
    lyric.clear()
    win.show()
    win._snap = s
    win._sync_lyric_window()
    assert lyric._line1 == "第一句"
    s.index, s.position = 1, 3.1
    win._sync_lyric_window()
    assert lyric._anim_active and lyric._line1 == "第二句"
    lyric.settle()
    s.index, s.position = 3, 9.2
    win._sync_lyric_window()
    assert not lyric._anim_active and lyric._line1 == "第四句"
    win._lyric_win = None
    lyric.close()
    win.close()
    app.quit()
    print("normal lyric push and seek snap OK")


if __name__ == "__main__":
    main()
