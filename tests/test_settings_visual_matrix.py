"""Render the compact island across scale/clock/blank-width combinations."""
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ['NETEASEFLIGHT_HOME'] = tempfile.mkdtemp(prefix='nf_visual_matrix_')
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from PySide6.QtCore import Qt
from PySide6.QtGui import QImage, QPainter, QColor
from PySide6.QtWidgets import QApplication
from nf.config import CONFIG
from nf.ui.overlay import Overlay
from nf.ui.sync_engine import SyncEngine


def main():
    app = QApplication([])
    for k,v in {'window.style':'island', 'window.show_text':False,
                'window.x':150, 'window.y':16, 'window.blank_width':120,
                'window.blank_clock':True, 'window.bg_opacity':1.,
                'window.color_from_cover':False, 'window.accent_color':'#FA5C5C',
                'window.blank_clock_follow_accent':False,
                'window.blank_clock_color':'#FFFFFF', 'window.blank_clock_fade_ms':0,
                'lyric.enabled':False}.items():
        CONFIG.set(k,v,save=False)
    with patch.object(Overlay, '_ensure_spectrum'), patch.object(Overlay, '_poll'):
        win = Overlay(SyncEngine())
        win._contrast_alpha = 1.
        win._should_blank = lambda: True
        win._blank_clock_text = lambda: '12:34:56'
        win._blank_clock_want = True
        win._blank_clock_at = 0.
        win._clock_ramp_at = 0.
        sheet = QImage(900, 720, QImage.Format_ARGB32_Premultiplied)
        sheet.fill(QColor('#10233e'))
        count = 0
        for scale, width, height in ((.3,195,25),(.45,292,37),(.9,584,74)):
            for blank in (0, 2, 120, 317):
                for paused in (False, True):
                    win._should_blank = lambda paused=paused: paused
                    for k,v in {'window.width':width,'window.height':height,
                                'window.scale':scale,'window.blank_width':blank,
                                'window.corner_ratio':.45,'window.blank_clock_scale':.42,
                                'window.blank_clock_seconds':True}.items():
                        CONFIG.set(k,v,save=False)
                    win._blank_morph = 1. if paused else 0.
                    win._blank_morph_anim = False
                    win.apply_config()
                    win._sync_capsule_window()
                    win._blank_clock_want = paused
                    geom = win.geometry()
                    win.apply_config()
                    assert win.geometry() == geom, 'no-op Apply moved geometry'
                    img = QImage(win.width(), win.height(), QImage.Format_ARGB32_Premultiplied)
                    img.fill(Qt.transparent)
                    painter = QPainter(img)
                    painter.setRenderHint(QPainter.Antialiasing)
                    win._paint_island(painter)
                    painter.end()
                    alpha = sum(img.pixelColor(x,y).alpha() > 10
                                for y in range(img.height()) for x in range(img.width()))
                    assert bool(alpha) == (not paused or blank > 0), (scale,blank,paused,alpha)
                    # All non-zero paused widths must retain the configured visual centre.
                    if alpha:
                        if paused:
                            assert win.width() >= win._blank_width_px(), 'long paused capsule clipped'
                        row = img.height() // 2
                        xs = [x for x in range(img.width()) if img.pixelColor(x,row).alpha() > 10]
                        if xs:
                            assert abs((xs[0]+xs[-1])/2 - (win.width()-1)/2) <= 1.5
                    p = QPainter(sheet)
                    col, row = count % 3, count // 3
                    # Label each rendered state without changing its pixel scale.
                    p.setPen(QColor('white'))
                    p.drawText(col*300+4,row*90+13,f'{scale:g} / blank={blank} / pause={paused}')
                    p.drawImage(col*300+4,row*90+16,img.scaled(290,65,Qt.KeepAspectRatio,Qt.SmoothTransformation))
                    p.end()
                    count += 1
        output = ROOT / '.devdata' / 'settings-matrix.png'
        output.parent.mkdir(exist_ok=True)
        assert sheet.save(str(output))
        win.close()
    app.quit()
    print('PASS',count,'render combinations: scaling, zero/short/long blank, clock, stable centre/no-op save')

if __name__ == '__main__': main()
