"""Loading metadata must never become a displayed or queued lyric cue."""
import os
import sys
import tempfile
import time
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
tmp = tempfile.TemporaryDirectory()
os.environ['NETEASEFLIGHT_HOME'] = tmp.name
os.environ['QT_QPA_PLATFORM'] = 'offscreen'
from PySide6.QtWidgets import QApplication
from nf.config import CONFIG
from nf.netease import Lyrics
from nf.ui.sync_engine import SyncEngine, Snapshot, State
from nf.ui.overlay import Overlay

app = QApplication([])
for key, value in {'window.style':'island', 'lyric.enabled':True,
                   'window.blank_when_idle':False}.items():
    CONFIG.set(key, value, save=False)
engine = SyncEngine()
engine.poll = lambda:False
w = Overlay(engine)
try:
    w._config_show = True
    w.show()
    w._config_show = False
    lw = w._ensure_lyric_window()
    calls = []
    original = lw.set_pair
    def record(a,b,cue=None):
        calls.append((a,b,cue))
        return original(a,b,cue=cue)
    lw.set_pair = record
    # No engine handover is available (intro, instrumental, or rapid switching).
    engine._lyric_handover = ''
    engine._no_lyric_resolved = None
    engine._lyric_has_lines = False
    engine.lyrics = Lyrics()
    lw.set_pair('previous line', 'previous translation', cue=(1,3))
    lw.show()
    w._snap = Snapshot(state=State.RESOLVING, song_id=2, name='B', message='正在加载歌词…')
    # Many refreshes must not consume a frame-count based handover deadline.
    for _ in range(100):
        w._sync_lyric_window()
    assert len(calls) == 1, calls
    assert lw._cue == (1,3) and lw._line2 == 'previous translation'
    assert not lw._anim_active and lw._pending_pair is None
    # Even if live engine flags belong to an earlier notification, use the
    # snapshot's ready lines; no intermediate text or cue is inserted.
    w._snap = Snapshot(state=State.READY, song_id=2, name='B', index=0,
                       is_playing=True,
                       lines=[(0.,'new lyric'),(20.,'next lyric')])
    w._sync_lyric_window()
    assert calls[-1] == ('new lyric','next lyric',(2,0))
    assert len(calls) == 2 and lw._pending_pair is None
    assert (lw._old1,lw._old2) == ('previous line','previous translation')
    assert lw._anim_active
    lw.settle()
    # A genuine slow request clears the old pair after the deadline, never
    # showing a loading message. Ready and instrumental results remain usable.
    w._snap = Snapshot(state=State.RESOLVING,song_id=3,name='C',message='正在加载歌词…')
    w._sync_lyric_window()
    w._pair_handover_at = time.monotonic()-1
    w._sync_lyric_window()
    assert not lw.isVisible() and not lw._line1 and lw._pending_pair is None
    w._snap = Snapshot(state=State.NO_LYRIC,song_id=3,name='C',message='纯音乐，请欣赏')
    engine._no_lyric_resolved = True
    w._sync_lyric_window()
    assert lw._line1 == '纯音乐，请欣赏' and lw.isVisible()
    w._snap = Snapshot(state=State.RESOLVING,song_id=4,name='D',message='正在加载歌词…')
    w._sync_lyric_window()
    assert lw._line1 == '纯音乐，请欣赏'
    # Empty startup has no previous pair to hold and creates no placeholder cue.
    lw.clear()
    lw.hide()
    w._sync_lyric_window()
    assert not lw.isVisible()
    assert all('加载' not in a and '匹配' not in a for a,b,cue in calls), calls
    print('PASS: fast/slow loads, 100 interim refreshes, intro/empty handover, instrumental and startup; no loading cue or extra transition')
finally:
    w.release_resources()
    if w._lyric_win: w._lyric_win.close()
    w.close()
    engine.close()
