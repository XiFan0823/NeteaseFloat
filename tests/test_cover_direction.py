"""Cover flips reverse visibly, keep their axis and continue interrupted poses."""
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
NATIVE_PREVIEW = '--native-preview' in sys.argv
os.environ['QT_QPA_PLATFORM'] = 'windows' if NATIVE_PREVIEW else 'offscreen'
temp = tempfile.TemporaryDirectory()
os.environ['NETEASEFLIGHT_HOME'] = temp.name

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QImage, QPainter, QPixmap
from PySide6.QtWidgets import QApplication
from nf.config import CONFIG
from nf.netease import SongInfo
from nf.ui.cover_flip import apply_flip_pose, flip_pose
from nf.ui.overlay import Overlay
from nf.ui.sync_engine import SyncEngine
from test_cover_hue_regression import stripes


def matrix(rect, pose):
    image = QImage(2, 2, QImage.Format_ARGB32_Premultiplied)
    p = QPainter(image)
    apply_flip_pose(p, rect, pose)
    result = p.worldTransform()
    p.end()
    return result


def geometry():
    rect = QRectF(30, 20, 60, 60)
    for progress in (0., .1, .25, .49, .5, .51, .75, .9, 1.):
        plus = matrix(rect, flip_pose(progress, 1))
        minus = matrix(rect, flip_pose(progress, -1))
        center = rect.center()
        for transform in (plus, minus):
            for y in (rect.top(), center.y(), rect.bottom()):
                mapped = transform.map(QPointF(center.x(), y))
                assert abs(mapped.x()-center.x()) < 1e-8
                assert abs(mapped.y()-y) < 1e-8, 'vertical rotation axis moved'
        for x in (rect.left(), center.x(), rect.right()):
            for y in (rect.top(), center.y(), rect.bottom()):
                a = plus.map(QPointF(x,y))
                b = minus.map(QPointF(2*center.x()-x,y))
                assert abs(a.x()+b.x()-2*center.x()) < 1e-8
                assert abs(a.y()-b.y()) < 1e-8
    print('PASS: opposite directions are mirror projections about one unchanged vertical axis')


def artwork(left, right, label):
    image = QImage(100, 100, QImage.Format_ARGB32_Premultiplied)
    p = QPainter(image)
    p.fillRect(0, 0, 50, 100, QColor(left))
    p.fillRect(50, 0, 50, 100, QColor(right))
    p.setPen(Qt.white)
    f = QFont('Arial', 22)
    f.setBold(True)
    p.setFont(f)
    p.drawText(QRectF(0, 0, 100, 45), Qt.AlignCenter, label)
    p.drawText(QRectF(0, 50, 50, 45), Qt.AlignCenter, 'L')
    p.drawText(QRectF(50, 50, 50, 45), Qt.AlignCenter, 'R')
    p.end()
    return QPixmap.fromImage(image)


def frame(pm, progress, direction, transformed=True):
    image = QImage(120, 120, QImage.Format_ARGB32_Premultiplied)
    image.fill(Qt.transparent)
    p = QPainter(image)
    p.setRenderHint(QPainter.Antialiasing)
    p.setRenderHint(QPainter.SmoothPixmapTransform)
    rect = QRectF(25, 25, 70, 70)
    if transformed:
        apply_flip_pose(p, rect, flip_pose(progress, direction))
    p.drawPixmap(rect, pm, QRectF(pm.rect()))
    p.end()
    return image


def preview():
    old = artwork('#cb3362', '#284fba', 'OLD')
    new = artwork('#2aab9b', '#bb7a28', 'NEW')
    assert frame(old, 0., 1) == frame(old, 0., 1, False)
    assert frame(old, 0., -1) == frame(old, 0., 1, False)
    assert frame(new, 1., 1) == frame(new, 1., 1, False)
    assert frame(new, 1., -1) == frame(new, 1., 1, False)
    assert frame(old, .25, 1) != frame(old, .25, -1), 'rotation direction invisible'
    sequence = (0., .15, .30, .5, .70, .85, 1.)
    image = QImage(940, 290, QImage.Format_ARGB32_Premultiplied)
    image.fill(QColor('#151923'))
    p = QPainter(image)
    p.setPen(Qt.white)
    for row, direction in enumerate((1, -1)):
        y = 15 + row * 140
        p.drawText(QRectF(0, y, 100, 100), Qt.AlignCenter,
                   'NEXT\nleft -> right' if direction == 1 else 'PREV\nright -> left')
        for col, progress in enumerate(sequence):
            x = 100 + col * 120
            p.drawImage(x, y, frame(old if progress < .5 else new, progress, direction))
            p.setPen(QColor('#c0c5cc'))
            p.drawText(QRectF(x, y+112, 120, 18), Qt.AlignCenter, f'{progress:.0%}')
            p.setPen(QColor('#eeeeee'))
            p.drawLine(x+60, y+103, x+60, y+108)
    p.end()
    target = ROOT / '.devdata' / 'cover-direction-strip.png'
    target.parent.mkdir(exist_ok=True)
    assert image.save(str(target))
    print(f'PASS: visible direction, pixel-identical static endpoints; preview {target}')


def integration():
    for key, value in {'window.style':'island', 'window.blank_when_idle':False,
                       'window.animations_off':False}.items():
        CONFIG.set(key, value, save=False)
    engine = SyncEngine()
    engine.poll = lambda:False
    engine._nstate = False
    with patch.object(Overlay, '_ensure_spectrum'):
        w = Overlay(engine)
    w._config_show = True
    w.show()
    w._config_show = False
    w._should_blank = lambda:False

    def change(sid, color, direction):
        engine.song = SongInfo(song_id=sid, name=str(sid))
        engine.transition_direction = direction
        engine.cover = stripes((100,color))
        engine.cover_rev += 1
        w._snap = engine.snapshot()
        w._maybe_rebuild_cover()

    try:
        change(1, '#c32855', 1)
        change(2, '#2b57b7', 1)
        assert w._flip_active and w._flip_direction == 1
        w._flip_t = .25
        old_pose = flip_pose(.25, 1, w._flip_start_scale, w._flip_start_depth)
        engine.transition_direction = -1  # No new cover yet: active flip stays latched.
        assert w._flip_direction == 1
        change(3, '#29ab76', -1)
        assert w._flip_direction == -1
        assert flip_pose(0., -1, w._flip_start_scale, w._flip_start_depth) == old_pose
        w.preload_panel()
        panel = w._quick_panel
        panel.show()
        change(4, '#ca632d', 1)
        panel.refresh()
        assert panel._cover_fade == 0 and panel._cover_flip_direction == 1
        panel._cover_fade = .25
        old_pose = flip_pose(.25, 1, panel._cover_flip_start_scale, panel._cover_flip_start_depth)
        change(5, '#9b4cb5', -1)
        panel.refresh()
        assert panel._cover_flip_direction == -1
        assert flip_pose(0., -1, panel._cover_flip_start_scale, panel._cover_flip_start_depth) == old_pose
        panel.hide()
        w._should_blank = lambda:True
        change(6, '#2755ab', -1)
        panel.refresh()
        assert not w._flip_active
        assert panel._cover_fade == 1 and panel._cover_prev is None
        w._should_blank = lambda:False
        w._maybe_rebuild_cover()
        panel.begin(w.width(), w.height())
        assert not w._flip_active and panel._cover_fade == 1
        print('PASS: island/panel latch track direction, preserve interrupted pose, and never replay hidden updates')
    finally:
        w.release_resources()
        w.close()
        engine.close()


if __name__ == '__main__':
    app = QApplication([])
    geometry()
    preview()
    if not NATIVE_PREVIEW:
        integration()
    app.processEvents()
