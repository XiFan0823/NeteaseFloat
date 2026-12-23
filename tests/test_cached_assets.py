"""Cache-only reads are independent from old network I/O and preserve semantics."""
import json
import os
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
TEMP = tempfile.TemporaryDirectory()
os.environ['NETEASEFLIGHT_HOME'] = TEMP.name
from nf import netease as n

raw = ('[offset:125]\n[00:00.00]作词 : A\n[00:02.00]First sample line\n'
       '[00:05.00]Second sample line\n[03:00.00]Instrumental Recording Studio: B')
translated = '[00:02.00]第一句测试译文\n[00:05.00]第二句测试译文'
payload = {'lrc': raw, 'tlyric': translated, 'checked_at': time.time()}
artwork = (ROOT / 'nf' / 'assets' / 'netease_brand.png').read_bytes()


def seed(sid, data):
    n._lyric_cache_file(sid).write_text(json.dumps(data), encoding='utf-8')


def cache_semantics():
    seed(1, payload)
    seed(2, {'lrc': '', 'pureMusic': True})
    seed(3, {'lrc': '', 'nolyric': True})
    seed(4, {'lrc': '', 'uncollected': True})
    seed(5, {'lrc': '[00:00.00]纯音乐，请欣赏'})
    seed(6, {'lrc': '[00:00.00]音乐监制 : A'})
    seed(7, {'lrc': ''})
    seed(9, [])
    seed(10, {'lrc': {'lyric': 'invalid cached schema'}})
    n._lyric_cache_file(8).write_text('{', encoding='utf-8')
    n.cover_cache_file(1).write_bytes(artwork)
    n.cover_cache_file(2).write_bytes(b'x' * 512)
    files = list(n._lyric_cache_file(1).parent.glob('*')) + list(n.cover_cache_file(1).parent.glob('*'))
    original = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in files}
    with patch.object(n.requests, 'get', side_effect=AssertionError('cache-only read used network')) as network, \
            patch.object(n, '_write_cache', side_effect=AssertionError('cache-only read wrote a file')) as writer:
        lyric = n.fetch_cached_lyrics(1)
        assert lyric.song_id == 1 and lyric.lines[0] == (2., 'First sample line')
        assert lyric.trans_lines[0] == (2., '第一句测试译文')
        assert lyric.offset_ms == 125 and not lyric.is_instrumental
        assert n.fetch_cached_lyrics(2).is_instrumental
        assert not n.fetch_cached_lyrics(3).is_instrumental
        assert not n.fetch_cached_lyrics(4).is_instrumental
        assert n.fetch_cached_lyrics(5).is_instrumental
        assert n.fetch_cached_lyrics(6).is_instrumental
        for sid in (7, 8, 9, 10, 99999):
            assert n.fetch_cached_lyrics(sid) is None, sid
        assert n.fetch_cached_cover(1) == artwork
        assert n.fetch_cached_cover(2) is None
        assert n.fetch_cached_cover(99999) is None
        network.assert_not_called()
        writer.assert_not_called()
    assert all((p.read_bytes(), p.stat().st_mtime_ns) == saved for p, saved in original.items())
    with patch.object(n, '_lyric_cache_file', side_effect=AssertionError('warm lyric read hit disk')) as disk:
        assert n.fetch_cached_lyrics(1) is lyric
        disk.assert_not_called()
    with patch.object(n, 'cover_cache_file', side_effect=AssertionError('warm cover read hit disk')) as disk:
        assert n.fetch_cached_cover(1)
        disk.assert_not_called()
    print('PASS: cache-only reads preserve lyrics/translation/offset and instrumental/no-lyrics flags; misses/corruption return None; files stay unchanged')


def original_fetch_reuses_helpers():
    lyric = n.Lyrics(song_id=500, lines=[(0., 'cached')])
    with patch.object(n, 'fetch_cached_lyrics', return_value=lyric) as cached, \
            patch.object(n.requests, 'get', side_effect=AssertionError('cache hit used network')):
        assert n.fetch_lyrics(500) is lyric
        cached.assert_called_once_with(500)
    with patch.object(n, 'fetch_cached_cover', return_value=b'cached cover') as cached, \
            patch.object(n.requests, 'get', side_effect=AssertionError('cover cache hit used network')):
        assert n.fetch_cover(500, 'https://unused.invalid') == b'cached cover'
        cached.assert_called_once_with(500)
    with patch.object(n, 'fetch_cached_lyrics', side_effect=AssertionError('forced fetch consulted cache')) as cached, \
            patch.object(n.requests, 'get', return_value=SimpleNamespace(status_code=200, json=lambda: {
                'code': 200, 'lrc': {'lyric': '[00:01.00]Fresh result'}})) as network:
        assert n.fetch_lyrics(501, use_cache=False).lines == [(1., 'Fresh result')]
        cached.assert_not_called()
        assert network.call_count == 1
    print('PASS: normal fetches share cache-only helpers; explicit refresh still bypasses disk/memory')


def rejects_non_image_cover_responses():
    sid = 502
    disk = n.cover_cache_file(sid)
    invalid = b'<html>Temporary service failure</html>' * 30
    disk.write_bytes(invalid)
    assert n.fetch_cached_cover(sid) is None
    bad = SimpleNamespace(status_code=200, content=invalid)
    good = SimpleNamespace(status_code=200, content=artwork)
    with patch.object(n.requests, 'get', return_value=bad) as request:
        assert n.fetch_cover(sid, 'https://unused.invalid/art.png') is None
        assert request.call_count == 2  # One attempt at each existing URL.
    assert n.fetch_cached_cover(sid) is None
    assert disk.read_bytes() == invalid
    with patch.object(n.requests, 'get', side_effect=[bad, good]):
        assert n.fetch_cover(sid, 'https://unused.invalid/art.png') == artwork
    assert disk.read_bytes() == artwork
    assert n.fetch_cached_cover(sid) == artwork
    print('PASS: a bad response cannot poison cover cache, valid artwork repairs old entries')


def held_network_does_not_block_cache():
    entered = threading.Event()
    release = threading.Event()
    errors = []
    def request(*a, **kw):
        entered.set()
        assert release.wait(3)
        return SimpleNamespace(status_code=200, json=lambda: {'code': 200, 'lrc': {'lyric': raw}})
    def old_request():
        try:
            n.fetch_lyrics(1000, use_cache=False)
        except Exception as exc:
            errors.append(exc)
    with patch.object(n.requests, 'get', side_effect=request) as network:
        worker = threading.Thread(target=old_request, daemon=True)
        worker.start()
        assert entered.wait(1)
        try:
            n._lyric_mem.clear()
            n._cover_mem.clear()
            started = time.perf_counter()
            assert n.fetch_cached_lyrics(1).lines
            assert n.fetch_cached_cover(1)
            elapsed = time.perf_counter() - started
            assert elapsed < .1, elapsed
            assert network.call_count == 1
        finally:
            release.set()
            worker.join(3)
        assert not worker.is_alive() and not errors, errors
    print(f'PASS: cached disk assets read in {elapsed * 1000:.2f}ms while an older network request is blocked')


def concurrent_lru_bounds():
    for sid in range(2000, 2200):
        seed(sid, payload)
        n.cover_cache_file(sid).write_bytes(artwork)
    def read(sid):
        assert n.fetch_cached_lyrics(sid).lines
        assert n.fetch_cached_cover(sid)
    with patch.object(n.requests, 'get', side_effect=AssertionError('cache-only read used network')):
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(read, range(2000, 2200)))
    assert len(n._lyric_mem) <= 64
    assert len(n._cover_mem) <= 8
    assert len(n._translation_checks) <= 128
    print('PASS: concurrent disk hits retain 64 lyrics/8 covers/128 translation-check limits')


if __name__ == '__main__':
    cache_semantics()
    original_fetch_reuses_helpers()
    rejects_non_image_cover_responses()
    held_network_does_not_block_cache()
    concurrent_lru_bounds()
