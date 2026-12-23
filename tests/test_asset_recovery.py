"""Resource failures recover without new track resets or stale result commits."""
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
TEMP = tempfile.TemporaryDirectory()
os.environ['NETEASEFLIGHT_HOME'] = TEMP.name
from nf.config import CONFIG
from nf.netease import Lyrics, SongInfo
from nf.ui.sync_engine import SyncEngine, State


def wait_for(predicate, timeout=3):
    until = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < until, 'timed out'
        time.sleep(.002)


def retry_now(engine):
    with engine._lock:
        engine._asset_retries = {
            kind: (gen, 0, callback)
            for kind, (gen, deadline, callback) in engine._asset_retries.items()
        }
    engine._retry_due_assets()


def failed_resources_recover():
    engine = SyncEngine()
    engine._nstate = False
    calls = {'lyrics': 0, 'cover': 0}
    retry_entered = threading.Event()
    retry_release = threading.Event()

    def lyrics(song_id):
        calls['lyrics'] += 1
        if calls['lyrics'] == 1:
            failed = Lyrics(song_id=song_id)
            failed.transient_error = True
            return failed
        retry_entered.set()
        assert retry_release.wait(3)
        return Lyrics(song_id=song_id, lines=[(0., 'recovered')])

    def cover(song_id, url):
        calls['cover'] += 1
        return None if calls['cover'] == 1 else b'recovered cover'

    try:
        CONFIG.set('source.enabled', True, save=False)
        with patch('nf.netease.fetch_lyrics', side_effect=lyrics), \
                patch('nf.netease.fetch_cover', side_effect=cover), \
                patch('nf.netease.needs_translation_refresh', return_value=False):
            engine._load_track('A', 'Artist', {'id': 100})
            wait_for(lambda: len(engine._asset_retries) == 2)
            assert engine.state is State.RESOLVING
            assert engine._no_lyric_resolved is None
            generation = engine._track_generation
            retry_now(engine)
            assert retry_entered.wait(1)
            for _ in range(100):
                engine._retry_due_assets()
            assert calls['lyrics'] == 2, calls
            retry_release.set()
            wait_for(lambda: engine.state is State.READY and engine.cover == b'recovered cover')
            assert engine._track_generation == generation
            assert engine.snapshot().lines == [(0., 'recovered')]
            assert not engine._asset_retries and not engine._asset_retry_attempts
            assert calls == {'lyrics': 2, 'cover': 2}, calls
    finally:
        retry_release.set()
        engine.close()
    print('PASS: failed lyrics/artwork retry once at a time and recover without track resets')


def late_failure_does_not_retry_old_song():
    engine = SyncEngine()
    engine._nstate = False
    entered = threading.Event()
    release = threading.Event()

    def lyrics(song_id):
        if song_id == 100:
            entered.set()
            assert release.wait(3)
            raise RuntimeError('old request failed late')
        return Lyrics(song_id=song_id, lines=[(0., 'B')])

    try:
        with patch('nf.netease.fetch_lyrics', side_effect=lyrics), \
                patch('nf.netease.fetch_cover', return_value=b'cover'), \
                patch('nf.netease.needs_translation_refresh', return_value=False):
            engine._load_track('A', '', {'id': 100})
            assert entered.wait(1)
            engine._load_track('B', '', {'id': 200})
            wait_for(lambda: engine.state is State.READY and engine.cover)
            release.set()
            time.sleep(.03)
            assert engine.song.song_id == 200
            assert engine.snapshot().lines == [(0., 'B')]
            assert not engine._asset_retries
            engine._schedule_asset_retry(engine._track_generation, 'cover', lambda: None)
            engine._reset(State.NO_CLIENT, 'offline')
            assert not engine._asset_retries
    finally:
        release.set()
        engine.close()
    print('PASS: late failures never retry/write the old song; reset clears deadlines')


def confirmed_no_lyrics():
    engine = SyncEngine()
    try:
        with patch('nf.netease.fetch_lyrics', return_value=Lyrics(song_id=300, is_instrumental=True)), \
                patch('nf.netease.fetch_cover', return_value=b'cover'), \
                patch('nf.netease.needs_translation_refresh', return_value=False):
            engine._load_track('Instrumental', '', {'id': 300})
            wait_for(lambda: engine.state is State.NO_LYRIC and engine.cover)
            assert engine.message == '纯音乐，请欣赏'
            assert not engine._asset_retries
    finally:
        engine.close()
    print('PASS: confirmed instrumental songs do not retry lyrics')


def translation_retry_preserves_original():
    engine = SyncEngine()
    engine._nstate = False
    refresh_calls = 0
    def fetch(song_id, use_cache=True):
        nonlocal refresh_calls
        if use_cache:
            return Lyrics(song_id=song_id, lines=[(0., 'original')])
        refresh_calls += 1
        if refresh_calls == 1:
            failed = Lyrics(song_id=song_id)
            failed.transient_error = True
            return failed
        return Lyrics(song_id=song_id, lines=[(0., 'original')],
                      trans_lines=[(0., 'translation')])
    try:
        with patch('nf.netease.fetch_lyrics', side_effect=fetch), \
                patch('nf.netease.fetch_cover', return_value=b'cover'), \
                patch('nf.netease.needs_translation_refresh', return_value=True):
            engine._load_track('Foreign song', '', {'id': 400})
            wait_for(lambda: 'translation' in engine._asset_retries)
            assert engine.state is State.READY
            assert engine.snapshot().lines == [(0., 'original')]
            retry_now(engine)
            wait_for(lambda: bool(engine.lyrics.trans_lines))
            assert engine.snapshot().trans == [(0., 'translation')]
            assert not engine._asset_retries
            assert refresh_calls == 2
    finally:
        engine.close()
    print('PASS: translation retry retains the loaded original and later upgrades it')


def resync_and_identity():
    engine = SyncEngine()
    engine._nstate = False
    try:
        engine._apply_playing(True)
        # Scheduling is bounded even for an extreme burst; no sleeping threads.
        with patch('threading.Thread.start', side_effect=AssertionError('spawned resync thread')):
            for _ in range(10000):
                engine._schedule_state_resync(0)
        engine._real_playing = lambda: False
        assert engine._run_state_resync_due()
        assert not engine.is_playing_now()
        engine._is_playing = True
        engine._schedule_state_resync(0)
        def newer_intent_during_read():
            engine._intent_gen += 1
            return False
        engine._real_playing = newer_intent_during_read
        assert not engine._run_state_resync_due()
        assert engine._is_playing

        observed = {'id': 123, 'title': 'Same', 'artist': 'Artist'}
        engine._netease_state_src = lambda: SimpleNamespace(state=lambda **kw: observed)
        loaded = []
        def load(name, artist, observed=None):
            loaded.append(observed['id'])
            engine.song = SongInfo(song_id=observed['id'], name=name, artists=artist)
            engine.state = State.READY
        engine._load_track = load
        engine._schedule_state_resync = lambda: None
        with patch('nf.win32_api.is_netease_running', return_value=True), \
                patch('nf.win32_api.get_current_track', return_value=SimpleNamespace(name='Same', artist='Artist')):
            engine._last_poll = 0
            engine.poll()
            observed = None
            engine._last_poll = 0
            engine.poll()
            observed = {'id': 124, 'title': 'Same', 'artist': 'Artist'}
            engine._last_poll = 0
            engine.poll()
        assert loaded == [123, 124], loaded
    finally:
        engine.close()
    print('PASS: resync bursts coalesce, stale reads preserve user intent, temporary ID loss retains loaded assets')


def fresh_source_outlives_window_scan_failure():
    engine = SyncEngine()
    observed = {'id': 500, 'title': 'Fresh client', 'artist': 'Artist'}
    def cached_state(max_age):
        assert max_age == 2.0
        return observed
    engine._netease_state_src = lambda: SimpleNamespace(state=cached_state)
    engine._schedule_state_resync = lambda: None
    loaded = []
    def load(name, artist, observed=None):
        loaded.append(observed['id'])
        engine.song = SongInfo(song_id=observed['id'], name=name, artists=artist)
        engine.lyrics = Lyrics(song_id=observed['id'], lines=[(0., 'kept')])
        engine.state = State.READY
    engine._load_track = load
    try:
        with patch('nf.win32_api.is_netease_running', return_value=False) as scan:
            engine._last_poll = 0
            engine.poll()
            assert engine.song.song_id == 500
            assert engine.state is State.READY
            scan.assert_not_called()
            # Once the fresh source expires and no client is running, reset.
            observed = None
            engine._last_poll = 0
            engine.poll()
            assert engine.state is State.NO_CLIENT and engine.song is None
            assert not engine.snapshot().lines
            scan.assert_called_once()
            # A real client return is immediate, not blocked by the old retry gap.
            observed = {'id': 500, 'title': 'Fresh client', 'artist': 'Artist'}
            engine._last_poll = 0
            engine.poll()
            assert loaded == [500, 500], loaded
            assert engine.state is State.READY
    finally:
        engine.close()
    print('PASS: fresh CDP survives a failed window scan; actual client loss resets and return reloads immediately')


if __name__ == '__main__':
    failed_resources_recover()
    late_failure_does_not_retry_old_song()
    confirmed_no_lyrics()
    translation_retry_preserves_original()
    resync_and_identity()
    fresh_source_outlives_window_scan_failure()
