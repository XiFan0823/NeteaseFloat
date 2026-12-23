"""Real lyric parsing -> engine -> overlay -> animated instrumental round trip."""
import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
temp = tempfile.TemporaryDirectory()
os.environ['NETEASEFLIGHT_HOME'] = temp.name
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QApplication
from nf import netease
from nf.config import CONFIG
from nf.ui.overlay import Overlay
from nf.ui.sync_engine import State, SyncEngine

app = QApplication([])
for key, value in {'window.style': 'island', 'window.blank_when_idle': False,
                   'lyric.enabled': True, 'lyric.color_mode': 'bar',
                   'lyric.anim_ms': 420, 'window.animations_off': False}.items():
    CONFIG.set(key, value, save=False)
engine = SyncEngine()
engine._nstate = False
engine.poll = lambda: False
# Exercise transitions during playback. A paused overlay intentionally settles
# on the new cue immediately instead of scrolling.
engine._apply_playing(True)
with patch.object(Overlay, '_ensure_spectrum'):
    w = Overlay(engine)
for timer in (w._poll_timer, w._ui_timer, w._island_timer, w._screen_check_timer):
    timer.stop()
w._config_show = True
w.show()
w._config_show = False
palette = [QColor('#ff6060'), QColor('#ffc080')]
w._colors = lambda: (palette[1], palette[0])
w.gradient_pair = lambda base, amount=None: (palette[0], palette[1])
pure_entered = threading.Event()
pure_release = threading.Event()
payloads = {
    1: {'code': 200, 'lrc': {'lyric': '[00:00.00]First sample line\n[00:20.00]Second sample line'}},
    2: {'code': 200, 'pureMusic': True, 'lrc': {'version': 1, 'lyric': ''}},
    3: {'code': 200, 'lrc': {'lyric': '[00:00.00]A new sample line\n[00:20.00]Another sample line'}},
    4: {'code': 200, 'pureMusic': True, 'lrc': {'version': 1, 'lyric': ''}},
}

def request(*args, **kwargs):
    sid = int(kwargs['params']['id'])
    if sid == 2:
        pure_entered.set()
        assert pure_release.wait(3)
    return SimpleNamespace(status_code=200, json=lambda: payloads[sid])

def refresh():
    w._snap = engine.snapshot()
    w._sync_lyric_window()

def wait_state(expected):
    deadline = time.monotonic() + 2
    while engine.state is not expected:
        assert time.monotonic() < deadline, (engine.state, engine.message)
        time.sleep(.002)
    refresh()

try:
    with patch.object(netease.requests, 'get', side_effect=request), \
         patch.object(netease, 'fetch_cover', return_value=None), \
         patch.object(netease, 'needs_translation_refresh', return_value=False):
        engine._load_track('normal A', '', {'id': 1})
        wait_state(State.READY)
        lw = w._lyric_win
        lw._text_strip()
        old_colors = tuple(c.name() for c in lw.text_colors())
        assert lw._line1 == 'First sample line' and lw.isVisible()
        engine._load_track('instrumental B', '', {'id': 2})
        assert pure_entered.wait(1)
        palette[:] = [QColor('#40c0ff'), QColor('#90efff')]
        # Mimic a palette arriving while the new track's lyrics are unresolved.
        for _ in range(100):
            refresh()
            lw._strip_key = lw._old_strip_key = None
            lw._text_strip()
            assert tuple(c.name() for c in lw.text_colors()) == old_colors
            assert lw._line1 == 'First sample line'
        pure_release.set()
        wait_state(State.NO_LYRIC)
        assert engine.lyrics.is_instrumental and not engine._asset_retries.get('lyrics')
        assert lw.isVisible() and lw._line1 == '纯音乐，请欣赏'
        assert lw._old1 == 'First sample line' and lw._anim_active
        started = lw._anim_at
        for _ in range(100):
            refresh()
        assert lw._anim_at == started and lw._pending_pair is None
        lw.settle()

        engine._load_track('normal C', '', {'id': 3})
        palette[:] = [QColor('#b070ff'), QColor('#e0b0ff')]
        wait_state(State.READY)
        assert lw._anim_active and lw._old1 == '纯音乐，请欣赏'
        assert lw._line1 == 'A new sample line'
        lw.settle()

        engine._load_track('instrumental B', '', {'id': 2})
        wait_state(State.NO_LYRIC)
        assert lw._anim_active and lw._line1 == '纯音乐，请欣赏'
        lw.settle()
        engine._load_track('instrumental D', '', {'id': 4})
        palette[:] = [QColor('#40ff90'), QColor('#b0ffd0')]
        wait_state(State.NO_LYRIC)
        assert lw.isVisible() and not lw._anim_active
        assert lw._cue[0] == 4 and lw._line1 == '纯音乐，请欣赏'
        assert tuple(c.name() for c in lw.text_colors()) != old_colors
        cache = json.loads(netease._lyric_cache_file(2).read_text(encoding='utf-8'))
        assert cache.get('pureMusic') is True
    print('PASS normal/instrumental bidirectional scroll, repeated polls, waiting colors, pure-to-pure recolor, real API schema/cache')
finally:
    pure_release.set()
    w.release_resources()
    if w._lyric_win:
        w._lyric_win.close()
    w.close()
    engine.close()
