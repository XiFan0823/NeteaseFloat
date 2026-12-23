"""Cross-track direction affects rendered movement, never ordinary cue advance."""
import os
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
temporary = tempfile.TemporaryDirectory()
os.environ['NETEASEFLIGHT_HOME'] = temporary.name
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtWidgets import QApplication
from nf.config import CONFIG
from nf.netease import SongInfo
from nf.ui.lyric_window import LyricWindow

app = QApplication([])
for key, value in {'lyric.follow': False, 'lyric.x': 100, 'lyric.y': 200,
                   'lyric.width': 750, 'lyric.anim_ms': 420,
                   'window.animations_off': False}.items():
    CONFIG.set(key, value, save=False)
overlay = SimpleNamespace(engine=SimpleNamespace(song=SongInfo(song_id=1, name='A')),
    _snap=SimpleNamespace(song_id=1, transition_direction=1), _blank_morph=0,
    _colors=lambda: (QColor('#ffffff'), QColor('#80b0ff')),
    gradient_pair=lambda base, amount=None: (QColor('#80b0ff'), QColor('#d0e0ff')))
w = LyricWindow(overlay)
w.resize(750, 160)
def select(sid, direction):
    overlay.engine.song = SongInfo(song_id=sid, name=str(sid))
    overlay._snap = SimpleNamespace(song_id=sid, transition_direction=direction)

def image():
    out = QImage(w.size(), QImage.Format_ARGB32_Premultiplied)
    out.fill(Qt.transparent)
    painter = QPainter(out)
    w._paint(painter)
    painter.end()
    return out

try:
    w.set_pair('Sample A', 'Translation A', cue=(1, 0))
    for direction, sid in ((1, 2), (-1, 3), (1, 4), (-1, 5)):
        select(sid, direction)
        previous = w._line1
        w.set_pair(f'Sample {sid}', f'Translation {sid}', cue=(sid, 0))
        assert w._anim_active and w._anim_direction == direction
        assert w._old1 == previous and w.y() == 200
        # Record the actual draw positions used by _paint, rather than only
        # checking the stored direction flag.
        recorded = []
        draw = w._draw_cached_strip
        w._draw_cached_strip = lambda p, point, strip, old=False: recorded.append((old, point.y()))
        w._anim_k = .25
        w._anim_from = w._anim_to * .25
        image()
        w._draw_cached_strip = draw
        old_y = next(y for old, y in recorded if old)
        new_y = next(y for old, y in recorded if not old)
        assert old_y * direction < 0 and new_y * direction > 0, recorded
        # The final moving frame is identical to the settled text frame.
        w._anim_k = 1.
        w._anim_from = w._anim_to
        final = image()
        w._anim_active = False
        w._old1 = w._old2 = ''
        assert final == image()
        assert w.y() == 200
    # A normal cue following a previous-track transition still scrolls up.
    w.set_pair('Next sung sentence', 'Next translation', cue=(5, 1))
    assert w._anim_direction == 1
    w.settle()
    # The direction belongs to the queued destination, not whatever a later
    # snapshot happens to contain when the current push finishes.
    select(6, 1)
    w.set_pair('Track six', '', cue=(6, 0))
    select(7, -1)
    w.set_pair('Track seven', '', cue=(7, 0))
    assert w._pending_direction == -1
    select(8, 1)
    w._anim_at -= 2
    w.tick()
    assert w._line1 == 'Track seven' and w._anim_direction == -1
    # Changing the subtitle for the same cue must not restart the push.
    started = w._anim_at
    w.set_pair('Track seven', 'Late translation', cue=(7, 0))
    assert w._anim_at == started and w._anim_direction == -1
    w.reload_config()
    assert w._anim_direction == -1

    # Default free placement and its viewport both stay fixed while rolling.
    w.clear()
    CONFIG.set('lyric.x', -1, save=False)
    CONFIG.set('lyric.y', -1, save=False)
    w.set_pair('Current sentence', 'Current translation', cue=(8, 0))
    w.apply_geometry()
    stationary = w.geometry()
    w.set_pair('Next sentence', 'Next translation', cue=(8, 1))
    assert w._anim_active and w.geometry() == stationary, (stationary, w.geometry())
    w._anim_at -= 2
    w.tick()
    assert w.geometry() == stationary

    CONFIG.set('window.animations_off', True, save=False)
    w.set_pair('Instant change', '', cue=(8, 2))
    assert (w._line1, w._cue) == ('Instant change', (8, 2))
    assert not w._anim_active and not w._push_timer.isActive()
    assert w.geometry() == stationary
    print('PASS lyric direction, pixel-identical endpoints, pending translation, stable auto-placement, and no-motion geometry')
finally:
    w.close()
