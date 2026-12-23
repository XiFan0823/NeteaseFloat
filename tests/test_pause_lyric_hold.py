"""Pause at a cue must not finish a queued next-line animation."""
import os,sys,tempfile
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
temporary = tempfile.TemporaryDirectory()
os.environ['NETEASEFLIGHT_HOME']=temporary.name
os.environ.setdefault('QT_QPA_PLATFORM','offscreen')
from PySide6.QtWidgets import QApplication
from nf.ui.overlay import Overlay
from nf.ui.lyric_window import LyricWindow
from nf.ui.quick_panel import QuickPanel
from nf.ui.sync_engine import SyncEngine,Snapshot,State

app=QApplication([])
engine=SyncEngine();engine.poll=lambda:False
engine.position=lambda:9.8
w=Overlay(engine)
lw=LyricWindow(w);w._lyric_win=lw
w._snap=Snapshot(state=State.READY,song_id=1,index=0,position=9.8,
                 lines=[(0.0,'first'),(10.0,'second')],is_playing=True)
lw.set_pair('first','second',cue=(1,0))
lw.set_pair('second','third',cue=(1,1))
assert lw._anim_active
lw._anim_k=.3
lw._pending_pair=('third','fourth',(1,2))
snap=Snapshot(state=State.READY,song_id=1,index=1,position=10.1,
              lines=w._snap.lines,is_playing=False)
engine.snapshot=lambda:replace(snap)
w.refresh_from_engine()
assert (lw._line1,lw._cue,lw._pending_pair)==('first',(1,0),None)
assert not w._snap.is_playing and w._snap.index==0
w._stabilize_paused_lyric(snap)
assert snap.index==0

# A genuine resume should release the old cue even inside the pause grace period.
w._snap = snap
resumed = replace(snap, is_playing=True, index=1)
w._stabilize_paused_lyric(resumed)
assert resumed.is_playing and resumed.index==1
assert w._pause_lyric_hold is None

# The engine's queued refresh can arrive before the next regular overlay tick.
w._snap = replace(snap, is_playing=True)
engine.snapshot = lambda: replace(snap, index=1)
panel = QuickPanel(w)
w._quick_panel = panel
panel.refresh()
assert not panel._playing_state()
with patch.object(panel, 'isVisible', return_value=True):
    w.refresh_from_engine()
    assert not w._snap.is_playing and w._snap.index==0
    assert w._pause_lyric_hold is not None
    engine.snapshot = lambda: replace(resumed)
    w.refresh_from_engine()
    assert w._snap.is_playing and panel._playing_state()
    assert w._snap.index==1 and w._pause_lyric_hold is None

    engine.snapshot = lambda: replace(snap, index=1)
    w.refresh_from_engine()
    assert not w._snap.is_playing and not panel._playing_state()
    assert w._pause_lyric_hold is not None

snap.position=11.1
snap.index=1
w._stabilize_paused_lyric(snap)
assert snap.index==1
assert w._pause_lyric_hold is None
snap.is_playing=True
w._stabilize_paused_lyric(snap)
assert snap.index==1
w.release_resources();app.quit()
print('PASS pause freezes visible lyric and seek releases hold')
