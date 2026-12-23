"""Real pureMusic API shape must settle immediately and survive disk caching."""
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
TEMP = tempfile.TemporaryDirectory()
os.environ['NETEASEFLIGHT_HOME'] = TEMP.name
from nf import netease as n
from nf.ui.sync_engine import SyncEngine, State

# Synthetic track IDs with the empty pureMusic response shape.
TEST_SONGS = tuple(range(5101, 5107))
PURE_RESPONSE = {'sgc': False, 'sfy': False, 'qfy': False, 'needDesc': True,
                 'pureMusic': True, 'lrc': {'version': 1, 'lyric': ''},
                 'code': 200, 'briefDesc': None}


def response(payload):
    return SimpleNamespace(status_code=200, json=lambda: payload)


def wait_for(predicate):
    until = time.monotonic() + 2
    while not predicate():
        assert time.monotonic() < until, 'timed out'
        time.sleep(.002)


def cache_flags():
    for sid in TEST_SONGS:
        with patch.object(n.requests, 'get', return_value=response(PURE_RESPONSE)) as http:
            lyric = n.fetch_lyrics(sid)
            assert lyric.is_instrumental and not lyric.transient_error and not lyric.lines
            assert http.call_count == 1
            cached = json.loads(n._lyric_cache_file(sid).read_text(encoding='utf-8'))
            assert cached['pureMusic'] is True and cached['lrc'] == ''
            n._lyric_mem.clear()
            http.reset_mock()
            restored = n.fetch_lyrics(sid)
            assert restored.is_instrumental and not restored.transient_error
            http.assert_not_called()
    for sid, flag in ((901, 'nolyric'), (902, 'uncollected')):
        with patch.object(n.requests, 'get', return_value=response({'code': 200, flag: True})) as http:
            lyric = n.fetch_lyrics(sid)
            assert not lyric.is_instrumental and not lyric.transient_error and not lyric.lines
            assert json.loads(n._lyric_cache_file(sid).read_text(encoding='utf-8'))[flag] is True
            n._lyric_mem.clear()
            http.reset_mock()
            restored = n.fetch_lyrics(sid)
            assert not restored.transient_error and not restored.is_instrumental
            http.assert_not_called()
    print('PASS: real pureMusic responses settle and persist; explicit uncollected/no-lyric states remain distinct')


def unknown_empty_is_retryable():
    for sid, payload in enumerate(({}, {'code': 200}, {'code': 200, 'pureMusic': False},
                                   {'code': 200, 'pureMusic': 'true'}), 1001):
        with patch.object(n.requests, 'get', return_value=response(payload)):
            lyric = n.fetch_lyrics(sid)
            assert lyric.transient_error and not lyric.is_instrumental
            assert not n._lyric_cache_file(sid).exists()
    assert not n._build_lyrics(10, '').is_instrumental
    assert n._build_lyrics(11, '[00:00.00]音乐监制 : A').is_instrumental
    assert n._build_lyrics(12, '[00:05.00]纯音乐，请欣赏').is_instrumental
    contradiction = n._build_lyrics(13, '[00:01.00]A valid lyric', pure_music=True)
    assert contradiction.lines and not contradiction.is_instrumental
    print('PASS: unknown/failed empty results retry; credits/placeholders preserved; real lyrics win conflicting flags')


def engine_switches():
    engine = SyncEngine()
    engine._nstate = False
    try:
        with patch.object(n.requests, 'get', return_value=response(PURE_RESPONSE)), \
                patch.object(n, 'fetch_cover', return_value=b'cover'), \
                patch.object(n, 'needs_translation_refresh', return_value=False):
            engine._load_track('Instrumental API song', '', {'id': TEST_SONGS[0]})
            wait_for(lambda: engine.state is State.NO_LYRIC)
            assert engine.message == '纯音乐，请欣赏'
            assert engine._no_lyric_resolved is True
            assert 'lyrics' not in engine._asset_retries
            engine._load_track('Uncollected song', '', {'id': 902})
            wait_for(lambda: engine.state is State.NO_LYRIC)
            assert engine.message == '暂无歌词'
            assert 'lyrics' not in engine._asset_retries
    finally:
        engine.close()
    print('PASS: engine reaches final pure-music/no-lyrics states without a retry loop')


def live():
    for sid in TEST_SONGS:
        lyric = n.fetch_lyrics(sid, use_cache=False)
        print('Live', sid, 'instrumental', lyric.is_instrumental,
              'transient_error', lyric.transient_error, 'lines', len(lyric.lines))
        assert lyric.is_instrumental and not lyric.transient_error and not lyric.lines


if __name__ == '__main__':
    if '--live' in sys.argv:
        live()
    else:
        cache_flags()
        unknown_empty_is_retryable()
        engine_switches()
