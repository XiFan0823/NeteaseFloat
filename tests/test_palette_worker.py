"""Slow palette/gradient decoding cannot block painting or replay skipped covers."""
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
from nf.netease import SongInfo
from nf.ui import colors
from nf.ui.overlay import Overlay
from nf.ui.sync_engine import SyncEngine


def wait_for(predicate, timeout=3):
    until = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < until, 'condition timed out'
        time.sleep(.002)


def main():
    app = QApplication.instance() or QApplication([])
    CONFIG.set('window.style', 'island', save=False)
    CONFIG.set('window.color_from_cover', True, save=False)
    engine = SyncEngine()
    engine.poll = lambda: False
    engine._nstate = False
    with patch.object(Overlay, '_ensure_spectrum'):
        w = Overlay(engine)
    for timer in (w._poll_timer, w._ui_timer, w._island_timer):
        timer.stop()
    gate = threading.Event()
    entered = threading.Event()
    calls = []
    gui_tid = threading.get_ident()

    def palette(data):
        assert threading.get_ident() != gui_tid, 'palette ran on GUI thread'
        calls.append(('palette', data))
        if data == b'A':
            entered.set()
            assert gate.wait(3)
        color = QColor('#3366cc' if data == b'A' else '#cc33aa')
        return color, color

    def gradient(data):
        assert threading.get_ident() != gui_tid, 'gradient ran on GUI thread'
        calls.append(('gradient', data))
        color = QColor('#3366cc' if data == b'A' else '#cc33aa')
        return color, QColor('#ffeeff')

    def select(sid, cover):
        engine.song = SongInfo(song_id=sid, name=str(sid))
        engine.cover = cover
        w._snap = engine.snapshot()
        w._colors()

    try:
        with patch.object(colors, 'cover_colors', side_effect=palette), \
                patch.object(colors, 'gradient_pair_from_cover', side_effect=gradient):
            select(1, b'A')
            assert entered.wait(1)
            started = time.perf_counter()
            for _ in range(100):
                w.gradient_pair(QColor('#3366cc'))
            assert time.perf_counter() - started < .10, 'painting waited for decoder'
            for sid in range(2, 502):
                select(sid, str(sid).encode())
            assert len(w._palette_work._threads) == 1
            assert len(w._palette_work._pending) == 1
            select(502, b'Z')
            gate.set()
            wait_for(lambda: ('gradient', b'Z') in calls)
            w._apply_palette_result()
            assert w._colors()[1].name() == '#cc33aa'
            assert w._grad_pair_cache[0] == hash(b'Z')
            assert w._grad_pair_cache[1][0].name() == '#cc33aa'
            assert [data for kind, data in calls if kind == 'palette'] == [b'A', b'Z'], calls
            count = len(calls)
            for _ in range(100):
                w.gradient_pair(QColor('#cc33aa'))
            assert len(calls) == count
            print('PASS: slow decoding stays off GUI; 500 skipped covers coalesce; palette and gradient commit together')

        # A valid negative result must stay cached as well.
        with patch.object(colors, 'cover_colors', return_value=None), \
                patch.object(colors, 'gradient_pair_from_cover', return_value=None) as extract:
            select(503, b'empty')
            wait_for(lambda: not w._palette_results.empty())
            w._apply_palette_result()
            for _ in range(100):
                w.gradient_pair(QColor('#cc33aa'))
            assert extract.call_count == 1, extract.call_count
            print('PASS: unavailable cover gradients are cached without repeated decoding')
    finally:
        gate.set()
        w.release_resources()
        assert w._palette_work._closed
        w.close()
        engine.close()
        app.processEvents()


if __name__ == '__main__':
    main()
