"""Slow/out-of-order assets, bounded bursts, hidden resume and paused geometry."""
import os
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
temp = tempfile.TemporaryDirectory()
os.environ['NETEASEFLIGHT_HOME'] = temp.name
from PySide6.QtWidgets import QApplication
from PySide6.QtGui import QColor
from nf.config import CONFIG
from nf.netease import Lyrics, SongInfo
from nf.ui.sync_engine import SyncEngine, State
from nf.ui.overlay import Overlay
from nf.latest_work import LatestWork


def wait_for(predicate, timeout=2):
    until = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < until, 'condition timed out'
        time.sleep(.002)


def tracks():
    release = threading.Event()
    entered = threading.Event()
    engine = SyncEngine()
    engine._nstate = False
    def lyric(sid):
        if sid == 1:
            entered.set()
            assert release.wait(3)
        return Lyrics(song_id=sid, lines=[(0., f'line {sid}')])
    def cover(sid, url):
        if sid == 1:
            assert release.wait(3)
        return f'cover {sid}'.encode()
    try:
        with patch('nf.netease.fetch_lyrics', side_effect=lyric), patch('nf.netease.fetch_cover', side_effect=cover), patch('nf.netease.needs_translation_refresh', return_value=False):
            started = time.perf_counter()
            engine._load_track('A', '', {'id': 1})
            assert time.perf_counter() - started < .1
            assert entered.wait(1)
            engine._load_track('B', '', {'id': 2})
            wait_for(lambda: engine.state is State.READY and engine.cover == b'cover 2')
            assert engine.snapshot().lines == [(0., 'line 2')]
            release.set()
            time.sleep(.06)
            assert engine.song.song_id == 2 and engine.cover == b'cover 2'
            assert engine.snapshot().lines == [(0., 'line 2')]
            engine._reset(State.NO_CLIENT, 'offline')
            assert not engine.cover and not engine.lyrics.lines
    finally:
        release.set()
        engine.close()
    print('PASS: a slow old song cannot block identity updates or overwrite the new assets')


def bounded_burst():
    work = LatestWork(4)
    gate = threading.Event()
    entered = []
    completed = []
    def blocked(i):
        entered.append(i)
        gate.wait(2)
    for i in range(4):
        work.submit(str(i), lambda i=i: blocked(i))
    wait_for(lambda: len(entered) == 4)
    for i in range(1000):
        work.submit('lyrics', lambda i=i: completed.append(i))
    assert len(work._pending) == 1 and len(work._threads) == 4
    gate.set()
    wait_for(lambda: completed)
    assert completed == [999], completed
    work.close()
    print('PASS: 1,000 pending switches coalesce; four workers maximum')


def ui():
    app = QApplication.instance() or QApplication([])
    for key, value in {'window.style':'island', 'window.blank_width':0,
                       'window.blank_clock':False, 'window.blank_when_idle':True,
                       'lyric.enabled':True, 'window.color_from_cover':True,
                       'window.animations_off':False, 'window.anim_scale':1.,
                       'window.width':317, 'window.height':40}.items():
        CONFIG.set(key, value, save=False)
    engine = SyncEngine()
    engine.poll = lambda: False
    engine._nstate = False
    engine.song = SongInfo(song_id=99, name='Long pause', duration_ms=900000)
    engine.lyrics = Lyrics(song_id=99, lines=[(0., 'same cue before and after resume'), (600., 'later')])
    engine._index = 0
    engine._lyric_has_lines = True
    engine._no_lyric_resolved = False
    engine.state = State.READY
    w = Overlay(engine)
    try:
        w._config_show = True
        w.show()
        w._config_show = False
        w._snap = engine.snapshot()
        w._blank_morph = 0.
        w._sync_lyric_window()
        assert w._lyric_win.isVisible()
        w._blank_morph = 1.
        w._sync_pause_visibility()
        w._sync_lyric_window()
        assert not w.isVisible() and not w._lyric_win.isVisible()
        # Five minutes of pause; no new cue or poll notification on resume.
        w._blank_morph_at = time.perf_counter() - 300
        w._blank_morph = .95
        t = time.perf_counter()
        w._sync_pause_visibility()
        assert w.isVisible() and w._lyric_win.isVisible()
        assert w._lyric_win._line1 == 'same cue before and after resume'
        assert time.perf_counter() - t < .15
        # No-cover song can hold the old palette briefly, but never indefinitely.
        w._cover_palette = (QColor('#119922'), QColor('#119922'))
        w._cover_palette_token = 'old'
        assert w._colors()[1].name() == '#119922'
        w._palette_hold_until = time.monotonic() - 1
        w._expire_palette_handover()
        assert w._colors()[1].name() == QColor(CONFIG.get('window.accent_color')).name()
        # Fractional widths must keep exactly the same center, including odd widths.
        w._collapse_host_target = None
        w.resize(317, 40)
        w._hold_window_width = 317
        centers = [w._capsule_x(width) + width / 2 for width in (119.,119.4,120.,120.6,121.)]
        assert max(centers) - min(centers) < 1e-9, centers
        CONFIG.set('window.expand_ms', 180, save=False)
        CONFIG.set('window.collapse_ms', 310, save=False)
        w._blank_morph = 1.
        w._expand_panel()
        assert w._expand_duration == w._panel_duration(1)
        w._expand_at -= 10
        w._expand_step()
        w._collapse_panel()
        assert w._expand_clock_on and w._expand_duration == w._panel_duration(-1)
        w._expand_at -= 10
        w._expand_step()
        assert not w._expand_anim
        print('PASS: long-pause resume restores same cue immediately; palette timeout; stable center; direction timing')
    finally:
        w.release_resources()
        if w._lyric_win:
            w._lyric_win.close()
        w.close()
        engine.close()
        app.processEvents()


if __name__ == '__main__':
    tracks()
    bounded_burst()
    ui()
