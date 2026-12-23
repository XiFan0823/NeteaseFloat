"""Native Qt paused transitions with a visible border, including final handoff."""
import os
import sys
import tempfile
import time
import statistics
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
temp = tempfile.TemporaryDirectory()
os.environ['NETEASEFLIGHT_HOME'] = temp.name
os.environ.setdefault('QT_QPA_PLATFORM', 'windows')
from PySide6.QtWidgets import QApplication, QWidget
from PySide6.QtCore import QEventLoop, QTimer, QPoint, Qt
from PySide6.QtGui import QImage, QRegion
from nf.config import CONFIG
from nf.ui.overlay import Overlay
from nf.ui.sync_engine import SyncEngine

app = QApplication([])
for key, val in {'window.style':'island','window.width':324,'window.height':41,
                 'window.show_text':False,'window.blank_when_idle':True,
                 'window.blank_width':120,'window.blank_clock':True,'window.corner_ratio':.45,
                 'window.expand_scale':.65,'window.expand_ms':125,
                 'window.collapse_ms':125,'window.bg_opacity':1.,
                 'window.animations_off':False,'window.anim_scale':1.,
                 'window.blank_after_idle_ms':0}.items():
    CONFIG.set(key,val,save=False)
costs = []
frames = []
class Probe(Overlay):
    def paintEvent(self, event):
        before = time.perf_counter()
        super().paintEvent(event)
        if self._expand_anim:
            frames.append(before)
            costs.append((time.perf_counter()-before)*1000)

engine = SyncEngine()
engine.poll = lambda:False
engine.is_playing_now = lambda:False
engine._is_playing = False
w = Probe(engine)
w._should_blank = lambda:True
w._blank_morph = 1.
w._blank_morph_want = 1.
w._config_show = True
w.show()
w._config_show = False
w._contrast_alpha = 1.
w.preload_panel()

def pump(ms):
    loop = QEventLoop()
    QTimer.singleShot(ms,loop.quit)
    loop.exec()

def capture():
    image = QImage(w.size(),QImage.Format_ARGB32_Premultiplied)
    image.fill(Qt.transparent)
    w.render(image,QPoint(),QRegion(w.rect()),QWidget.DrawWindowBackground|QWidget.DrawChildren|QWidget.IgnoreMask)
    return image

gaps=[]
try:
    for _ in range(4):
        for action in (w._expand_panel,w._collapse_panel):
            frames.clear()
            action()
            pump(220)
            gaps.extend((b-a)*1000 for a,b in zip(frames,frames[1:]))
            assert not w._expand_anim
    w._expand_panel()
    pump(220)
    w._collapse_panel()
    w._expand_timer.stop()
    w._expand_k = 1.
    before = capture()
    w._finish_collapse()
    after = capture()
    changed = sum(before.pixel(x,y)!=after.pixel(x,y)
                  for y in range(before.height()) for x in range(before.width()))
    print('paused endpoint changed pixels',changed)
    if changed:
        points=[(x,y,before.pixelColor(x,y).getRgb(),after.pixelColor(x,y).getRgb())
                for y in range(before.height()) for x in range(before.width())
                if before.pixel(x,y)!=after.pixel(x,y)]
        print('difference bounds', min(p[0] for p in points), max(p[0] for p in points),
              min(p[1] for p in points), max(p[1] for p in points), 'samples', points[:8])
        print('target',w._collapse_capsule,'host',w._collapse_host_target,'local',w._capsule_x(w._capsule_width()),
              'width',w._capsule_width(),'cache',w._island_cache()['h'],w._island_cache()['corner'])
    def p95(values):return sorted(values)[int((len(values)-1)*.95)]
    print('border paint_ms median/p95/max',*[round(x,2) for x in (statistics.median(costs),p95(costs),max(costs))])
    print('frame_gap_ms median/p95/max',*[round(x,2) for x in (statistics.median(gaps),p95(gaps),max(gaps))])
    assert changed == 0, 'paused final frame differs from the settled island'
    assert p95(gaps) < 35
    # Pausing inside the panel with a zero-width destination must also fade
    # the outline, then remove both the native window and its click target.
    w._expand_panel()
    pump(220)
    CONFIG.set('window.blank_width',0,save=False)
    CONFIG.set('window.blank_clock',False,save=False)
    w._collapse_panel()
    w._expand_timer.stop()
    w._expand_k = 1.
    invisible = capture()
    assert not any(invisible.pixelColor(x,y).alpha() for y in range(invisible.height()) for x in range(invisible.width()))
    w._finish_collapse()
    assert not w.isVisible() and w._pause_auto_hidden
    print('PASS native paused transitions and identical endpoint')
finally:
    w.release_resources()
    w.close()
    engine.close()
