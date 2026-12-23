"""Exercise masked snapshots, repeated collapse and pause/play dimensions."""
import os, sys, tempfile
from pathlib import Path
sys.path.insert(0, os.environ.get('TEST_SOURCE', str(Path(__file__).resolve().parents[1])))
home = tempfile.TemporaryDirectory()
os.environ['NETEASEFLIGHT_HOME'] = home.name
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from PySide6.QtCore import QPoint, QRect, Qt
from PySide6.QtGui import QPixmap, QRegion
from PySide6.QtWidgets import QApplication, QWidget
from nf.config import CONFIG
from nf.ui.overlay import Overlay
from nf.ui.sync_engine import SyncEngine, Snapshot, State

app = QApplication([])
for key, value in {'window.style':'island', 'window.width':354,
                   'window.height':44, 'window.blank_width':150,
                   'window.show_text':False, 'window.blank_clock':False,
                   'window.blank_clock_seconds':False,
                   'lyric.enabled':False}.items():
    CONFIG.set(key,value,save=False)
w = Overlay(SyncEngine())
w.engine.poll = lambda: False
w._should_blank = lambda: True
w.show(); app.processEvents()
w.setGeometry(200, 16, 354, 44)
w._blank_morph = 1.0
normal_width = w._normal_capsule_width()

def bounds(pm):
    im = pm.toImage()
    xs = [x for x in range(im.width())
          if im.pixelColor(x, 20).alpha() > 100]
    return (min(xs), max(xs)) if xs else None

def frame():
    pm = QPixmap(w.size()); pm.fill(Qt.transparent)
    w.render(pm, QPoint(), QRegion(w.rect()),
             QWidget.DrawWindowBackground | QWidget.DrawChildren | QWidget.IgnoreMask)
    return pm

for cycle in range(3):
    w._blank_morph = 1.0
    # A nonzero mask origin is essential: the old tests never exercised it.
    w.setMask(QRegion(QRect(w._capsule_x(), 0, 150, 44)))
    before = bounds(frame())
    before_screen = tuple(x+w.x() for x in before)
    w._expand_panel(); w._expand_timer.stop()
    w._expand_anim = False
    w._quick_panel.begin(w.width(), w.height())
    w._collapse_panel(); w._expand_timer.stop(); w._expand_k=1.0
    end = bounds(frame())
    assert tuple(x+w.x() for x in end) == before_screen, (cycle, before_screen, end)
    native = w.geometry()
    w._finish_collapse()
    assert w.geometry() == native, 'native window changed at handoff'
    after = bounds(frame())
    assert after == end, (cycle, end, after)
    w._blank_morph=0.0
    assert w._normal_capsule_width() == normal_width, 'compact width grew to panel width'
    assert w._island_cache()['h'] == 44
    assert bounds(frame()) is not None
    if app.platformName() != 'offscreen':
        assert w.mask().contains(QRect(w._capsule_x()+5, 10,
                                      int(normal_width)-10, 24)), 'resume content clipped by mask'
    old_target = QRect(w._collapse_host_target)
    w.move(w.x()+12, w.y()+4)
    app.processEvents()
    assert w._collapse_host_target.topLeft() == old_target.topLeft()+QPoint(12,4), (old_target,w._collapse_host_target,w.geometry())
    print('cycle',cycle,'end/live bounds',end,after,'normal width',normal_width)
latest = Snapshot(state=State.READY, song_id=1, name='latest playback')
w.engine.snapshot = lambda: latest
w._should_blank = lambda: not latest.is_playing
hidden = []
old_hide = w.hideEvent
def record_hide(event):
    hidden.append(True)
    old_hide(event)
w.hideEvent = record_hide
for playing in (True, False):
    w._expand_panel(); w._expand_timer.stop()
    assert not hidden, 'expansion hid the clock window before fading'
    w._expand_anim = False
    w._quick_panel.begin(w.width(), w.height())
    latest.is_playing = playing
    w._collapse_panel(); w._expand_timer.stop()
    assert w._blank_morph == (0.0 if playing else 1.0), 'stale collapse state'
    assert not w._blank_morph_anim
    w._expand_k=1.0
    end=bounds(frame())
    w._finish_collapse()
    assert bounds(frame()) == end, 'state handoff changes the capsule'
    assert w._snap.is_playing == playing
    print('latest playback destination',playing,'bounds',end)
# Saving a setting while the island is drawn inside the expanded host must
# replace the old offset mask with one at the new native window geometry.
w._should_blank=lambda:True
CONFIG.set('window.blank_clock_seconds',True,save=False)
w.apply_config();app.processEvents()
assert w._collapse_host_target is None
if app.platformName() != 'offscreen':
    assert w.mask().boundingRect().width() == w.width(), (w.mask().boundingRect(), w.geometry())
assert abs(w._capsule_x() + w._capsule_width() / 2 - w.width() / 2) <= 1
assert w._anchor_cx == w.x()+w.width()//2
w.hide(); w.show(); app.processEvents()
assert w._collapse_host_target is None
assert w.height() == 44
w.release_resources()
print('PASS masked repeated collapse, resume dimensions, hide/show')
