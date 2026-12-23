"""Pause morph must keep its fast timer; seconds must trigger a new frame."""
import os, sys, tempfile
from pathlib import Path
from unittest.mock import patch
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
temp=tempfile.TemporaryDirectory()
os.environ['NETEASEFLIGHT_HOME']=temp.name
os.environ.setdefault('QT_QPA_PLATFORM','offscreen')
from PySide6.QtWidgets import QApplication
from nf.config import CONFIG
from nf.ui import overlay
from nf.ui.overlay import Overlay
from nf.ui.sync_engine import SyncEngine

app=QApplication([])
CONFIG.set('window.style','island',save=False)
CONFIG.set('window.blank_clock',True,save=False)
CONFIG.set('window.blank_width',120,save=False)
CONFIG.set('window.blank_clock_seconds',True,save=False)
CONFIG.set('window.island_fps',250,save=False)
w=Overlay(SyncEngine());w.engine.poll=lambda:False
w._apply_island_fps()
assert w._island_fps_want<=120
w.show();app.processEvents()
w._ensure_spectrum=lambda:None
w._should_blank=lambda:True
w._blank_morph=0.;w._blank_morph_anim=True
w._blank_morph_want=1.;w._blank_morph_from=0.
w._blank_morph_at=__import__('time').perf_counter()
w._sync_island_timer(playing=False,busy=True)
fast=w._island_timer.interval()
# A 60 Hz screen (including Qt's offscreen display) has a 16 ms target.
target_hz = max(30, min(120, round(w.screen().refreshRate())))
assert w._island_fps_now == target_hz and fast == int(1000 / target_hz), (fast, target_hz)
for _ in range(5):
    w._island_tick()
    assert w._island_timer.interval()==fast,'idle cadence overrode the active morph'
w._blank_morph=1.;w._blank_morph_anim=False
w._blank_clock_text=lambda:'12:00:00'
w._blank_painted=False
w._island_tick()
assert w._blank_clock_stamp=='12:00:00'
w._blank_clock_text=lambda:'12:00:01'
w._island_tick()
assert w._blank_clock_stamp=='12:00:01','seconds did not request redraw'
assert w._island_timer.interval()<=100,'seconds refresh is delayed too long'
CONFIG.set('window.blank_clock_seconds',False,save=False)
w._blank_clock_text=lambda:'12:00'
w._island_tick()
assert w._blank_clock_stamp=='12:00'

# Exercise real compact-island ticking with no 60 ms UI timer, so reaching the
# paused state, waking its high-rate timer and the final repaint are verified.
CONFIG.set('window.blank_width',120,save=False)
CONFIG.set('window.blank_width_anim_ms',260,save=False)
CONFIG.set('window.anim_scale',1.0,save=False)
CONFIG.set('window.animations_off',False,save=False)
w._blank_morph=w._blank_morph_from=w._blank_morph_want=0.
w._blank_morph_anim=False
clock=[100.0]
want=[True]
w._should_blank=lambda:want[0]
with patch.object(overlay.time,'monotonic',lambda:clock[0]), patch('nf.ui.motion.now',lambda:clock[0]):
    w._island_tick()
    assert w._blank_morph_anim and w._island_timer.interval()==fast
    start=w._blank_morph_at
    span=w._blank_morph_span/1000.0
    values=[]
    for k in (0.,.1,.2,.3,.4,.5,.6,.7,.8,.9,1.001):
        clock[0]=start+span*k
        w._island_tick()
        values.append(w._blank_morph)
        assert abs(w._blank_clock_fade()-w._blank_morph)<1e-9
    speeds=[b-a for a,b in zip(values,values[1:])]
    assert values[0]==0. and values[-1]==1. and min(speeds)>0.,values
    assert speeds[0]<speeds[1]<speeds[2]<speeds[3]<speeds[4],speeds
    assert speeds[5]>speeds[6]>speeds[7]>speeds[8]>speeds[9],speeds

    # Reverse while the time is fading out. The first frame of the new
    # direction uses the currently drawn shape and time opacity.
    want[0]=False
    w._island_tick()
    clock[0]+=w._blank_morph_span/2000.0
    w._island_tick()
    middle=w._blank_morph
    assert 0.<middle<1.
    want[0]=True
    w._island_tick()
    assert w._blank_morph==middle and w._blank_clock_fade()==middle

    CONFIG.set('window.blank_width',0,save=False)
    clock[0]+=w._blank_morph_span/1000.0+.01
    w._island_tick()
    assert w._blank_morph==1. and not w.isVisible()
    want[0]=False
    w._tick()
    assert w._blank_morph==1. and w._blank_morph_anim and w.isVisible()
w.release_resources();app.quit()
print('PASS pause morph nonlinear cadence, reversal, hidden resume and seconds refresh')
