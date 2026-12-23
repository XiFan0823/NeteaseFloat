"""Track direction follows accepted identities, not late assets/latest keys."""
import os
import sys
import tempfile
import threading
import time
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
TEMP = tempfile.TemporaryDirectory()
os.environ['NETEASEFLIGHT_HOME'] = TEMP.name
from nf.netease import Lyrics
from nf.ui.sync_engine import SyncEngine, Snapshot, State


def wait_for(predicate):
    deadline = time.monotonic() + 3
    while not predicate():
        assert time.monotonic() < deadline, 'timed out'
        time.sleep(.002)


def assets(stack, lyric=None):
    stack.enter_context(patch('nf.netease.fetch_lyrics', side_effect=lyric or (
        lambda sid: Lyrics(song_id=sid, lines=[(0., f'line {sid}')]))))
    stack.enter_context(patch('nf.netease.fetch_cover', side_effect=lambda sid, url: f'cover {sid}'.encode()))
    stack.enter_context(patch('nf.netease.needs_translation_refresh', return_value=False))


def load(engine, sid, name='Same title'):
    engine._load_track(name, 'Artist', {'id': sid, 'durationMs': 180000})


def public_paths_and_expiry():
    engine = SyncEngine()
    engine._nstate = False
    try:
        assert Snapshot().transition_direction == 1
        with ExitStack() as stack:
            assets(stack)
            stack.enter_context(patch('nf.control.prev_track', return_value=True))
            stack.enter_context(patch('nf.control.next_track', return_value=True))
            send = stack.enter_context(patch('nf.control.Controller.send', return_value=True))
            load(engine, 900)
            wait_for(lambda: engine.state is State.READY)
            assert engine.snapshot().transition_direction == 1
            engine._prev_track_sync()
            assert engine.snapshot().transition_direction == 1  # A command alone changes nothing.
            load(engine, 100)
            assert engine.snapshot().transition_direction == -1
            engine._next_track_sync()
            assert engine.snapshot().transition_direction == -1
            load(engine, 20)
            assert engine.snapshot().transition_direction == 1  # Never compare ID magnitude.
            engine._verify_playing_async = lambda *a, **kw: None
            engine.sync_from_hotkey('prev')
            load(engine, 30)
            assert engine.snapshot().transition_direction == -1
            engine.sync_from_hotkey('next')
            load(engine, 40)
            assert engine.snapshot().transition_direction == 1
            engine.control_from_hotkey('prev')
            wait_for(lambda: send.call_count > 0)
            send.assert_called_once_with('prev', keep_foreground=True)
            load(engine, 50)
            assert engine.snapshot().transition_direction == -1
            engine._note_track_direction(-1)
            for intent in engine._track_direction_intents:
                intent.expires_at = 0
            load(engine, 60)
            assert engine.snapshot().transition_direction == 1
            wait_for(lambda: engine.state is State.READY)
    finally:
        engine.close()
    print('PASS: public controls/shared hotkeys, identity-bound values, ID order independence, expiring intent')


def failed_and_queued_commands():
    engine = SyncEngine()
    engine._nstate = False
    class Queue:
        def __init__(self): self.items = []
        def submit(self, callback): self.items.append(callback); return True
        def close(self): self.items.clear()
    try:
        with ExitStack() as stack:
            assets(stack)
            load(engine, 100)
            with patch('nf.control.prev_track', return_value=False):
                engine._prev_track_sync()
            assert not engine._track_direction_intents
            load(engine, 200)
            assert engine.transition_direction == 1
            with patch('nf.control.prev_track', side_effect=OSError('send failed')):
                try:
                    engine._prev_track_sync()
                except OSError:
                    pass
            assert not engine._track_direction_intents
            engine._commands.close()
            engine._commands = Queue()
            engine.prev_track()
            assert not engine._track_direction_intents  # Not sent while waiting in the queue.
            load(engine, 300)
            assert engine.transition_direction == 1
            with patch('nf.control.prev_track', return_value=True):
                engine._commands.items.pop()()
            load(engine, 400)
            assert engine.transition_direction == -1
            engine._reset(State.NO_CLIENT, 'closed')
            assert not engine._track_direction_intents and not engine._track_direction_history
            assert engine.transition_direction == 1
    finally:
        engine.close()
    print('PASS: failed/queued controls cannot leave stale direction; true reset clears history')


def source_ahead_of_ui():
    engine = SyncEngine()
    observed = {'id': 100, 'title': 'Same title', 'artist': 'Artist'}
    engine._nstate = SimpleNamespace(state=lambda **kw: observed, position=lambda: 0)
    try:
        with ExitStack() as stack:
            assets(stack)
            stack.enter_context(patch('nf.control.prev_track', return_value=True))
            stack.enter_context(patch('nf.control.next_track', return_value=True))
            load(engine, 100)
            engine._prev_track_sync()  # A -> B, source not published by UI yet.
            observed = {'id': 200, 'title': 'Same title', 'artist': 'Artist'}
            engine._next_track_sync()  # B -> A is newer, but must not reverse A -> B.
            load(engine, 200)
            assert engine.transition_direction == -1
            observed = {'id': 100, 'title': 'Same title', 'artist': 'Artist'}
            load(engine, 100)
            assert engine.transition_direction == 1
            wait_for(lambda: engine.state is State.READY)
    finally:
        engine.close()
    print('PASS: a newer opposite control from the next client identity does not reverse an earlier transition')


def slow_assets_keep_generation_direction():
    release = threading.Event()
    entered = threading.Event()
    def lyric(sid):
        if sid == 200:
            entered.set()
            assert release.wait(3)
        return Lyrics(song_id=sid, lines=[(0., f'line {sid}')])
    engine = SyncEngine()
    engine._nstate = False
    try:
        with ExitStack() as stack:
            assets(stack, lyric)
            stack.enter_context(patch('nf.control.prev_track', return_value=True))
            stack.enter_context(patch('nf.control.next_track', return_value=True))
            load(engine, 100)
            wait_for(lambda: engine.state is State.READY)
            engine._prev_track_sync()
            load(engine, 200)
            assert entered.wait(1)
            assert engine.snapshot().transition_direction == -1
            engine._schedule_state_resync(0)
            engine._real_playing = lambda: None
            engine._run_state_resync_due()
            assert engine.snapshot().transition_direction == -1
            engine._next_track_sync()
            load(engine, 100)
            wait_for(lambda: engine.state is State.READY and engine.cover == b'cover 100')
            current_generation = engine._track_generation
            release.set()
            time.sleep(.025)
            snap = engine.snapshot()
            assert snap.song_id == 100 and snap.transition_direction == 1
            assert engine._track_generation == current_generation
            assert snap.lines == [(0., 'line 100')]
            engine._prev_track_sync()
            load(engine, 200)
            wait_for(lambda: engine.state is State.READY)
            assert engine.snapshot().transition_direction == -1
    finally:
        release.set()
        engine.close()
    print('PASS: alternating same-title tracks and delayed resource results retain their accepted generation direction')


def client_history_and_automatic_play():
    engine = SyncEngine()
    observed = None
    engine._netease_state_src = lambda: SimpleNamespace(state=lambda **kw: observed)
    engine._schedule_state_resync = lambda: None
    engine._nstate = False
    def sample(sid, position):
        nonlocal observed
        observed = {'id': sid, 'title': f'Song {sid}', 'artist': 'Artist',
                    'durationMs': 100000, 'positionMs': position}
        engine._last_poll = 0
        engine.poll()
    try:
        with ExitStack() as stack:
            assets(stack)
            sample(300, 10000)
            sample(200, 10000)
            sample(100, 10000)
            assert engine.transition_direction == 1
            sample(200, 0)  # Direct client previous revisits the preceding observed song.
            assert engine.transition_direction == -1
            sample(200, 99000)
            sample(300, 0)  # At track end, repeat/shuffle remains forward.
            assert engine.transition_direction == 1
            for sid in range(1000, 1100):
                sample(sid, 0)
            assert len(engine._track_direction_history) <= 32
            for _ in range(100):
                engine._note_track_direction(-1)
            assert len(engine._track_direction_intents) <= 32
            wait_for(lambda: engine.song.song_id == 1099 and engine.state is State.READY)
    finally:
        engine.close()
    print('PASS: immediate history supports client previous; auto-play stays forward; all direction state is bounded')


def slow_successful_dispatch():
    engine = SyncEngine()
    engine._nstate = False
    clock = [time.monotonic()]
    try:
        with ExitStack() as stack:
            assets(stack)
            load(engine, 100)
            wait_for(lambda: engine.state is State.READY)
            with patch('nf.ui.sync_engine.time.monotonic', side_effect=lambda: clock[0]):
                def observed_while_sending():
                    clock[0] += 3.0
                    load(engine, 200)
                    return True
                with patch('nf.control.prev_track', side_effect=observed_while_sending):
                    engine._prev_track_sync()
                assert engine.transition_direction == -1
                def observed_after_send():
                    clock[0] += 3.0
                    return True
                with patch('nf.control.prev_track', side_effect=observed_after_send):
                    engine._prev_track_sync()
                pending = engine._track_direction_intents[-1]
                assert 0 < pending.expires_at - clock[0] <= 2.0
                load(engine, 300)
                assert engine.transition_direction == -1
                # An unresponsive command cannot hold a direction indefinitely.
                def too_late():
                    clock[0] += 8.1
                    return True
                with patch('nf.control.prev_track', side_effect=too_late):
                    engine._prev_track_sync()
                load(engine, 400)
                assert engine.transition_direction == 1
            wait_for(lambda: engine.state is State.READY)
    finally:
        engine.close()
    print('PASS: slow successful controls preserve previous direction during/after dispatch; absolute deadline stays bounded')


if __name__ == '__main__':
    public_paths_and_expiry()
    failed_and_queued_commands()
    source_ahead_of_ui()
    slow_assets_keep_generation_direction()
    client_history_and_automatic_play()
    slow_successful_dispatch()

