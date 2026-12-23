"""Ready cross-track lyrics must enter without waiting behind a full old push."""
import json
import importlib.util
import os
from pathlib import Path
import statistics
import sys
import tempfile
import time
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ['QT_QPA_PLATFORM'] = 'offscreen'
temp = tempfile.TemporaryDirectory()
os.environ['NETEASEFLIGHT_HOME'] = temp.name

from PySide6.QtGui import QColor
from PySide6.QtWidgets import QApplication
from nf.config import CONFIG
from nf.netease import SongInfo
from nf.ui.lyric_window import LyricWindow

if '--baseline' in sys.argv:
    before = ROOT / 'backup-lyric-ready-latency-20261105' / 'lyric_window.py'
    spec = importlib.util.spec_from_file_location('nf.ui._lyric_latency_baseline', before)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    LyricWindow = module.LyricWindow


def measure(app, fraction, direction, scale=1.):
    CONFIG.set('window.anim_scale', scale, save=False)
    overlay = SimpleNamespace(engine=SimpleNamespace(song=SongInfo(song_id=1, name='old')),
        _snap=SimpleNamespace(song_id=1, transition_direction=1), _blank_morph=0,
        _colors=lambda:(QColor('#ee3344'), QColor('#ee3344')))
    w = LyricWindow(overlay)
    visible = []
    ink_bounds = {}
    start = None
    draw = w._draw_cached_strip

    def record_paint(painter, point, strip, old=False):
        draw(painter, point, strip, old)
        if not old and w._cue == (2,0) and not visible and start is not None:
            key = strip.cacheKey()
            if key not in ink_bounds:
                image = strip.toImage()
                data = bytes(image.constBits())
                stride = image.bytesPerLine()
                rows = [y for y in range(image.height())
                        if any(data[y*stride:(y+1)*stride])]
                ink_bounds[key] = (rows[0], rows[-1]) if rows else None
            bounds = ink_bounds[key]
            if (bounds is not None and painter.opacity() > .001
                    and point.y()+bounds[1] >= 0 and point.y()+bounds[0] < w.height()):
                visible.append((time.monotonic()-start)*1000)

    w._draw_cached_strip = record_paint
    try:
        w.set_pair('Old original', 'Old translation', cue=(1,0))
        w.apply_geometry()
        w._text_strip()
        w.show()
        app.processEvents()
        w.set_pair('Old next line', 'Old next translation', cue=(1,1))
        w._anim_at -= fraction * w._anim_ms * scale / 1000
        w.tick()
        overlay.engine.song = SongInfo(song_id=2, name='new')
        overlay._snap = SimpleNamespace(song_id=2, transition_direction=direction)
        overlay._colors = lambda:(QColor('#23c3d4'), QColor('#23c3d4'))
        start = time.monotonic()
        w.set_pair('NEW TRACK READY', 'New translation ready', cue=(2,0))
        first = None
        settled = None
        while settled is None or not visible:
            app.processEvents()
            now = time.monotonic()
            if w._cue == (2,0) and first is None:
                first = (now-start)*1000
                assert w._anim_direction == direction
            if w._cue == (2,0) and not w._anim_active and settled is None:
                settled = (now-start)*1000
            assert now-start < 4, 'latest ready track never appeared'
            time.sleep(.002)
        return {'fraction':fraction, 'direction':direction, 'scale':scale,
                'assigned_ms':round(first,1), 'first_ms':round(visible[0],1),
                'settled_ms':round(settled,1)}
    finally:
        w._background_contrast.close()
        w.close()
        app.processEvents()


def main():
    app = QApplication([])
    for key,value in {'lyric.follow':False, 'lyric.width':750, 'lyric.anim_ms':420,
                      'lyric.color_mode':'bar', 'lyric.gradient':False,
                      'window.animations_off':False}.items():
        CONFIG.set(key,value,save=False)
    samples = [measure(app, fraction, direction)
               for direction in (1,-1) for fraction in (0., .25, .75)]
    samples += [measure(app, 0., 1, scale) for scale in (.5,2.)]
    for row in samples:
        print(json.dumps(row), flush=True)
    mean = statistics.mean(row['first_ms'] for row in samples)
    worst = max(row['first_ms'] for row in samples)
    print(f'Latest ready lyric actually drawn inside window: average={mean:.1f}ms maximum={worst:.1f}ms')
    if '--measure' not in sys.argv and '--baseline' not in sys.argv:
        assert max(row['assigned_ms'] for row in samples) < 140, samples
        for row in samples:
            # A previous-track lyric enters from above the native canvas. Its
            # ink reaches the visible area partway through the retained push.
            travel = 420*.85*.36*row['scale'] if row['direction'] < 0 else 0
            assert row['first_ms'] < 160+travel, row
        print('PASS: bounded queue; actual painted entry; both directions and full normal animation retained')


if __name__ == '__main__':
    main()
