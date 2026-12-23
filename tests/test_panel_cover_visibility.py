"""Paused switch while closed must not replay a cover flip at first opening."""
import os
import sys
import tempfile
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
tmp = tempfile.TemporaryDirectory()
os.environ['NETEASEFLIGHT_HOME'] = tmp.name
os.environ['QT_QPA_PLATFORM'] = 'offscreen'
from PySide6.QtWidgets import QApplication
from PySide6.QtTest import QTest
from nf.config import CONFIG
from nf.ui.overlay import Overlay
from nf.ui.sync_engine import SyncEngine
from test_cover_hue_regression import stripes

app=QApplication([])
for key,value in {'window.style':'island','window.blank_width':120,
                  'window.blank_clock':True,'window.animations_off':False}.items():
    CONFIG.set(key,value,save=False)
engine=SyncEngine()
engine.poll=lambda:False
engine.is_playing_now=lambda:False
engine._nstate=False
w=Overlay(engine)
w._should_blank=lambda:True
w._blank_morph=1.
w._config_show=True
w.show()
w._config_show=False
def cover(color):
    engine.cover=stripes((100,color))
    engine.cover_rev+=1
def finish():
    w._expand_at-=10
    w._expand_step()
    assert not w._expand_anim
try:
    cover('#dd3344')
    w.preload_panel()
    panel=w._quick_panel
    old_key=panel._cover.cacheKey()
    cover('#3344dd')  # Paused track switch with the panel closed.
    w._expand_panel()
    assert panel._cover.cacheKey()!=old_key
    assert panel._cover_fade==1 and panel._cover_prev is None
    finish()
    assert panel.isVisible() and panel._cover_fade==1
    cover('#33dd44')  # Genuine switch inside the visible panel still rotates.
    panel.refresh()
    assert panel._cover_fade==0 and panel._cover_prev is not None
    panel._cover_fade=.25
    w._collapse_panel()
    finish()
    assert panel._cover_fade==1 and panel._cover_prev is None
    w._expand_panel()  # Closing/reopening mid-flip must not resume the old flip.
    assert panel._cover_fade==1
    # Cover arrives after the opening snapshot but before the live panel begins.
    cover('#dd33dd')
    finish()
    assert panel._cover_token==('rev',engine.cover_rev)
    assert panel._cover_fade==1 and panel._cover_prev is None
    cover('#dddd33')
    panel.refresh()
    assert panel._cover_fade==0, 'visible switching animation was removed'
    print('PASS paused hidden switch, first opening, close mid-flip, late opening cover; visible switches retain rotation')
    w._refresh_snapshot()
    assert w._cover_pm is not None
    engine.cover = b'invalid PNG'
    engine.cover_rev += 1
    w._refresh_snapshot()
    assert w._cover_pm is not None
    QTest.qWait(350)
    engine.cover = None
    engine.cover_rev += 1
    w._refresh_snapshot()
    QTest.qWait(400)
    assert w._cover_pm is None, 'rapid switches across missing/corrupt covers extend the old cover'
    cover('#4488cc')
    w._refresh_snapshot()
    assert w._cover_pm is not None, 'late valid cover must still replace the placeholder'
    print('PASS compact fallback expires and recovers when a valid cover arrives')
finally:
    w.release_resources()
    w.close()
    engine.close()
