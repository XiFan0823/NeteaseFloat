"""Capture actual overlay/snapshot/live-panel handoffs, without showing windows."""
import json
import math
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
os.environ['QT_QPA_PLATFORM']='windows'
if '--dpr' in sys.argv:
    os.environ['QT_SCALE_FACTOR']=sys.argv[sys.argv.index('--dpr')+1]
temp=tempfile.TemporaryDirectory()
os.environ['NETEASEFLIGHT_HOME']=temp.name
from PySide6.QtCore import QBuffer, QIODevice, QPoint, QRectF, Qt
from PySide6.QtGui import QColor, QImage, QPainter, QRegion
from PySide6.QtWidgets import QApplication, QWidget
from nf.config import CONFIG
from nf.netease import Lyrics, SongInfo
from nf.ui.overlay import Overlay
from nf.ui.sync_engine import State, SyncEngine


def capture(w):
    dpr=w.devicePixelRatioF()
    image=QImage(math.ceil(w.width()*dpr),math.ceil(w.height()*dpr),QImage.Format_ARGB32_Premultiplied)
    image.setDevicePixelRatio(dpr)
    image.fill(Qt.transparent)
    w.render(image,QPoint(),QRegion(w.rect()),QWidget.DrawWindowBackground|QWidget.DrawChildren|QWidget.IgnoreMask)
    return image


def difference(a,b):
    assert a.size()==b.size()
    aa,bb=bytes(a.constBits()),bytes(b.constBits())
    coords=[((i//4)%a.width(),(i//4)//a.width()) for i in range(0,len(aa),4) if aa[i:i+4]!=bb[i:i+4]]
    return {'changed_pixels':len(coords),
            'difference_bbox':([min(x for x,y in coords),min(y for x,y in coords),max(x for x,y in coords),max(y for x,y in coords)] if coords else None),
            'changed_alpha_pixels':sum(x!=y for x,y in zip(aa[3::4],bb[3::4])),
            'max_alpha_delta':max(abs(x-y) for x,y in zip(aa[3::4],bb[3::4])),
            'max_premultiplied_rgba_delta':max(abs(x-y) for x,y in zip(aa,bb))}


class TestBackdrop:
    def __init__(self, window):
        self.window = window
        self.image = QImage(1024, 576, QImage.Format_RGB32)
        self.image.fill(QColor('#213050'))
        with QPainter(self.image) as painter:
            colors = ('#5774c7', '#ddb780', '#2f6872', '#532c6d', '#bd6076')
            for y in range(0, self.image.height(), 23):
                for x in range(0, self.image.width(), 27):
                    painter.fillRect(x, y, 24, 20, QColor(colors[(x//27 + y//23) % len(colors)]))

    def image_for(self, rect, capture_rect=None, path=None):
        placement = QRectF(-self.window.x(), -self.window.y(), 2048, 1152)
        from nf.ui.liquid_glass import lens_outline, prepare_texture
        frame = prepare_texture(self.image, placement.width(), placement.height(),
                                CONFIG.get('window.liquid_glass_blur', .55),
                                rect.translated(-placement.topLeft()),
                                CONFIG.get('window.liquid_glass_strength', .55),
                                lens_outline(path) if path is not None else ())
        return frame, placement

    def close(self):
        pass

    def geometry_changed(self):
        pass


def make_window(normal=False, glass=False):
    engine=SyncEngine()
    engine.poll=lambda:False
    engine.is_playing_now=lambda:False
    engine._is_playing=False
    engine._nstate=False
    if normal:
        engine.song=SongInfo(song_id=9900,name='Frozen title',artists='Artist',duration_ms=240000)
        engine.lyrics=Lyrics(song_id=9900,lines=[(0.,'Frozen lyric'),(100.,'Later lyric')])
        engine._index=0
        engine._lyric_has_lines=True
        engine._no_lyric_resolved=False
        engine.state=State.READY
        engine.position=lambda:72.
        engine.raw_position=lambda expected_song_id=None:72.
        engine.is_playing_now=lambda:True
        engine._is_playing=True
        img=QImage(40,40,QImage.Format_ARGB32_Premultiplied)
        img.fill(Qt.cyan)
        buf=QBuffer();buf.open(QIODevice.WriteOnly);img.save(buf,'PNG')
        engine.cover=bytes(buf.data());engine.cover_rev+=1
    with patch.object(Overlay,'_ensure_spectrum'):
        w=Overlay(engine)
    if glass:
        from nf.ui.liquid_glass import LiquidGlass
        w._glass_backdrop=TestBackdrop(w)
        w._glass_material=LiquidGlass()
    for timer in (w._poll_timer,w._ui_timer,w._island_timer,w._screen_check_timer,w._background_contrast.timer):
        timer.stop()
    # Exercise production painting/layout while the native top-level stays hidden.
    w.isVisible=lambda:True
    w.show=lambda:None
    w.raise_=lambda:None
    w._contrast_alpha=1.
    w._blank_clock_text=lambda:'12:34'
    w._should_blank=lambda:not normal
    w._blank_morph=w._blank_morph_want=0. if normal else 1.
    if normal:
        from nf.ui.island import BandEnvelope
        w._band_env=BandEnvelope(6)
        w._band_env.values=[.10,.20,.08,.12,.03,.18]
        w._snap=engine.snapshot()
        w._maybe_rebuild_cover()
    w.preload_panel()
    w._quick_panel.isVisible=lambda:True
    return w,engine


def main():
    app=QApplication([])
    glass='--glass' in sys.argv
    strength=float(sys.argv[sys.argv.index('--strength')+1]) if '--strength' in sys.argv else .55
    opacity=float(sys.argv[sys.argv.index('--glass-opacity')+1]) if '--glass-opacity' in sys.argv else 1.0
    cover_ratio=float(sys.argv[sys.argv.index('--cover-ratio')+1]) if '--cover-ratio' in sys.argv else .60
    for key,value in {'window.style':'island','window.width':311,'window.height':39,
                      'window.x':300,'window.y':40,'window.scale':.48,
                      'window.show_text':False,'window.blank_when_idle':True,
                      'window.cover_ratio':cover_ratio,
                      'window.blank_width':120,'window.blank_clock':True,
                      'window.corner_ratio':.45,'window.expand_scale':.65,
                      'window.bg_opacity':1.,'window.opacity':1.,
                      'window.liquid_glass_enabled':glass,'window.liquid_glass_strength':strength,
                      'window.liquid_glass_opacity':opacity,
                      'window.animations_off':False,'window.anim_scale':1.,
                      'lyric.enabled':False}.items():
        CONFIG.set(key,value,save=False)
    results=[]
    normal='--normal' in sys.argv
    for radius in ((1.,) if '--one' in sys.argv else (0.,.25,.6,1.,1.4)):
        CONFIG.set('window.panel_radius',radius,save=False)
        w,engine=make_window(normal,glass)
        try:
            w._expand_panel();w._expand_timer.stop()
            w._expand_k=1.
            before=capture(w)
            w._expand_at-=10
            w._expand_step();w._expand_timer.stop()
            after=capture(w)
            delta=difference(before,after)
            results.append({'radius':radius,'dpr':w.devicePixelRatioF(),'direction':'expand',**delta})
            if delta['changed_alpha_pixels'] or (normal and radius==1.0):
                out=ROOT/'.devdata'
                out.mkdir(exist_ok=True)
                prefix='glass' if glass else 'continuous'
                before.save(str(out/f'{prefix}-expand-before-r{radius}-dpr{w.devicePixelRatioF()}-normal{normal}.png'))
                after.save(str(out/f'{prefix}-expand-after-r{radius}-dpr{w.devicePixelRatioF()}-normal{normal}.png'))
            w._collapse_panel();w._expand_timer.stop();w._expand_k=1.
            before=capture(w)
            w._finish_collapse()
            after=capture(w)
            delta=difference(before,after)
            results.append({'radius':radius,'dpr':w.devicePixelRatioF(),'direction':'collapse',**delta})
            if normal and radius==1. and delta['changed_pixels']:
                out=ROOT/'.devdata';out.mkdir(exist_ok=True)
                before.save(str(out/f'continuous-collapse-before-dpr{w.devicePixelRatioF()}-normal.png'))
                after.save(str(out/f'continuous-collapse-after-dpr{w.devicePixelRatioF()}-normal.png'))
            assert not QWidget.isVisible(w), 'native top-level became visible'
            # Zero-length paused target remains fully transparent.
            w._expand_panel();w._expand_timer.stop();w._expand_at-=10;w._expand_step();w._expand_timer.stop()
            CONFIG.set('window.blank_width',0,save=False)
            CONFIG.set('window.blank_clock',False,save=False)
            w._should_blank=lambda:True
            w._collapse_panel();w._expand_timer.stop();w._expand_k=1.
            image=capture(w)
            assert not any(bytes(image.constBits())[3::4]), 'zero-length target left a visible outline'
            CONFIG.set('window.blank_width',120,save=False)
            CONFIG.set('window.blank_clock',True,save=False)
        finally:
            w.release_resources();w.close();engine.close();app.processEvents()
    print(json.dumps(results),flush=True)
    assert not any(row['changed_alpha_pixels'] for row in results), 'actual handoff changed silhouette alpha'
    assert not any(row['changed_pixels'] for row in results), 'handoff changed rendered content'
    print('PASS actual snapshot/live handoff alpha, five radii, zero-length target; all native windows stayed hidden; normal=',normal)


if __name__=='__main__':
    main()
