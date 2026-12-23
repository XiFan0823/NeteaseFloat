"""Source metadata changes bypass periodic poll gates and wake via existing worker."""
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
temp = tempfile.TemporaryDirectory()
os.environ['NETEASEFLIGHT_HOME'] = temp.name
from nf import netease
from nf.netease_state import NcmPlayState
from nf.ui.sync_engine import State, SyncEngine

e = SyncEngine()
source = NcmPlayState(e._on_netease_playing_changed)
gui_tid = threading.get_ident()

def cached(sid):
    assert threading.get_ident() != gui_tid, 'cache read ran in calling/GUI thread'
    return netease.Lyrics(song_id=sid, lines=[(0., f'cached {sid}')])

def sample(sid, serial):
    return source._commit_sample(
        {'id': sid, 'title': str(sid), 'artist': 'artist', 'playing': True,
         'durationMs': 180000, 'positionMs': 0}, serial)

def wait_for(predicate):
    deadline = time.monotonic() + 1
    while not predicate():
        assert time.monotonic() < deadline
        time.sleep(.001)

try:
    with patch('nf.netease_state.start', return_value=source), \
         patch.object(netease, 'fetch_cached_lyrics', side_effect=cached), \
         patch.object(netease, 'fetch_cached_cover', side_effect=lambda sid: f'cover {sid}'.encode()), \
         patch.object(netease, 'needs_translation_refresh', return_value=False):
        # Keep deferred discovery inside the fixture, including later refreshes.
        # The actual adoption path must wire the source's track callback.
        assert e._netease_state_src() is source
        e._last_poll = time.monotonic() + 100
        sample(1, 1)
        wait_for(lambda: e.state is State.READY and e.song.song_id == 1 and e.cover)
        e._note_track_direction(-1)
        e._last_poll = time.monotonic() + 100
        started = time.perf_counter()
        sample(2, 2)
        wait_for(lambda: e.state is State.READY and e.song.song_id == 2 and e.cover == b'cover 2')
        elapsed = (time.perf_counter() - started) * 1000
        assert elapsed < 100 and e.transition_direction == -1
        wake = threading.Event()
        with patch.object(source, 'request_refresh', side_effect=wake.set), \
             patch('nf.control.next_track', return_value=True):
            e._next_track_sync()
            assert wake.is_set()
        for sid in range(3, 1003):
            sample(sid, sid)
        wait_for(lambda: e.state is State.READY and e.song.song_id == 1002 and e.cover == b'cover 1002')
        assert len(e._cache_work._threads) == 1 and len(e._cache_work._pending) <= 2
        assert e.lyrics.lines[0][1] == 'cached 1002'
        print(f'PASS event-to-cached-assets {elapsed:.3f}ms despite future poll gate; successful controls wake source; 1000 updates coalesce and preserve latest data')

        # A periodic poll already copied the old title. The last source update
        # arrives before that poll returns. No timer or new event rescues it.
        entered, resume, drained = (threading.Event() for _ in range(3))
        original_state = source.state
        def slow_state(**kw):
            result = original_state(**kw)
            if not entered.is_set():
                entered.set()
                assert resume.wait(2)
            return result
        with patch.object(source, 'state', side_effect=slow_state):
            worker = threading.Thread(target=lambda: e.poll(force=True))
            worker.start()
            try:
                assert entered.wait(1)
                for sid in range(1003, 1103):
                    sample(sid, sid)
                e._cache_work.submit('drain', drained.set)
                assert drained.wait(1), 'a busy poll stalled the cache worker'
            finally:
                resume.set()
                worker.join(2)
            assert not worker.is_alive()
            wait_for(lambda: e.state is State.READY and e.song.song_id == 1102 and e.cover == b'cover 1102')
            assert e.lyrics.lines[0][1] == 'cached 1102'
        print('PASS latest source event survives overlapping periodic poll without another timer')
finally:
    source.close()
    e.close()
