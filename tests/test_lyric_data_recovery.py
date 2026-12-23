"""Real instrumental placeholders, failed requests, and bounded disk-cache hits."""
import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
temporary = tempfile.TemporaryDirectory()
os.environ['NETEASEFLIGHT_HOME'] = temporary.name
from nf import netease as n


def response(payload, status=200):
    return SimpleNamespace(status_code=status, json=lambda: payload)


raw = ('[00:00.00]作词 : A\n[00:02.00]编曲 Arranger : C\n'
       '[00:03.00]制作人 Producer : D\n[00:14.93]Sample lyric\n'
       '[01:00.00]Instrumental Recording Studio: B')
translated = '[00:14.93]示例歌词'
for text in (raw, '[00:01.00]The word instrumental belongs in this lyric',
             '[00:01.00]纯音乐也是歌词里的一个词'):
    lyric = n._build_lyrics(1, text, translated)
    assert lyric.lines and not lyric.is_instrumental
for text in ('[00:00.00]纯音乐，请欣赏', '[00:00.00]Instrumental',
             '[00:00.00]作词 : A\n[00:01.00]纯音乐，请欣赏'):
    lyric = n._build_lyrics(2, text)
    assert lyric.is_instrumental and not lyric.lines

# Broad OP/SP prefix matching used to drop short sung English phrases.
lyric = n._build_lyrics(3, '[00:01.00]Speak to me\n[00:03.00]Open up')
assert len(lyric.lines) == 2

with patch.object(n.requests, 'get') as http:
    n._lyric_cache_file(1).write_text(json.dumps({'lrc': raw, 'tlyric': translated}), encoding='utf-8')
    fixed = n.fetch_lyrics(1)
    assert fixed.lines[0] == (14.93, 'Sample lyric') and fixed.trans_lines
    http.assert_not_called()
    n._lyric_cache_file(2).write_text(json.dumps({'lrc': '[00:00.00]纯音乐，请欣赏'}), encoding='utf-8')
    assert n.fetch_lyrics(2).is_instrumental
    http.assert_not_called()

for payload, status in (({}, 200), ({'code': 500}, 200), ({}, 503), ([], 200)):
    with patch.object(n.requests, 'get', return_value=response(payload, status)):
        lyric = n.fetch_lyrics(100, use_cache=False)
        assert lyric.transient_error and 100 not in n._lyric_mem
with patch.object(n.requests, 'get', side_effect=OSError('temporary outage')):
    assert n.fetch_lyrics(101, use_cache=False).transient_error
with patch.object(n.requests, 'get', return_value=response({'code': 200, 'nolyric': True})):
    assert not n.fetch_lyrics(102).transient_error

with patch.object(n.requests, 'get', return_value=response({'lrc': {'lyric': raw}})) as http:
    assert n.fetch_lyrics(100).lines
    http.assert_called_once()
    assert http.call_args.kwargs['timeout'] == (3.0, 4.0)
    assert n._lyric_cache_file(100).exists()
    assert not list(n._lyric_cache_file(100).parent.glob('*.tmp'))

# The old endpoint can have a translation with no original LRC. The newer
# endpoints provide the original word timing and an aligned translation.
legacy = {'code': 200, 'lrc': {'lyric': ''},
          'tlyric': {'lyric': '[00:02.000]不同时间的译文'}}
modern = {'code': 200, 'lrc': {'lyric': ''},
          'yrc': {'lyric': '{"t":0,"c":[{"tx":"作词: A"}]}\n'
                           '[1150,860](1150,350,0)First (1500,510,0)line (aside)\n'
                           '[75250,725](75250,725,0)Second line'},
          'ytlrc': {'lyric': '[00:01.150]第一句\n[01:15.250]第二句'}}
with patch.object(n.requests, 'get', side_effect=[response(legacy), response(modern)]) as http:
    restored = n.fetch_lyrics(103)
    assert restored.lines == [(1.15, 'First line (aside)'), (75.25, 'Second line')]
    assert restored.trans_lines == [(1.15, '第一句'), (75.25, '第二句')]
    assert http.call_count == 2
    assert http.call_args.args[0].endswith('/api/song/lyric/v1')
    assert http.call_args.kwargs['params']['ytv'] == 1
    n._lyric_mem.pop(103)
    assert n.fetch_lyrics(103) == restored
    assert http.call_count == 2

for fallback in (response({'code': 200, 'yrc': {'lyric': 'untimed'}}), OSError('offline')):
    with patch.object(n.requests, 'get', side_effect=[response(legacy), fallback]):
        assert n.fetch_lyrics(104).transient_error
        assert not n._lyric_cache_file(104).exists()

# Some successful HTTP responses and older cache files contain timestamp
# markers with no words. Keep looking for this track instead of caching NO_LYRIC.
markers = '[00:00.00]\n[00:10.50][00:30.00]  '
empty_timed = {'code': 200, 'lrc': {'lyric': markers}}
cache = n._lyric_cache_file(105)
cache.write_text(json.dumps(empty_timed | {'lrc': markers}), encoding='utf-8')
with patch.object(n.requests, 'get', side_effect=[response(empty_timed), response({
        'code': 200, 'lrc': {'lyric': '[00:01.00]Recovered'}, 'tlyric': {'lyric': markers}})]) as http:
    result = n.fetch_lyrics(105)
    assert result.lines == [(1., 'Recovered')] and not result.trans_lines
    assert http.call_count == 2
    assert json.loads(cache.read_text(encoding='utf-8'))['lrc'] == '[00:01.00]Recovered'
n._lyric_mem.pop(105)
with patch.object(n.requests, 'get', side_effect=AssertionError('unexpected network')):
    assert n.fetch_lyrics(105).lines == [(1., 'Recovered')]

with patch.object(n.requests, 'get', side_effect=[response(empty_timed), response(empty_timed),
                                                   response({'lrc': {'lyric': '[00:01]Now ready'}})]) as http:
    assert n.fetch_lyrics(106).transient_error
    assert 106 not in n._lyric_mem and not n._lyric_cache_file(106).exists()
    assert n.fetch_lyrics(106).lines == [(1., 'Now ready')]
    assert http.call_count == 3

with patch.object(n.requests, 'get', side_effect=[
        response(empty_timed | {'tlyric': {'lyric': '[00:00.50]有效翻译'}}),
        response(empty_timed | {'yrc': {'lyric': '[500,300](500,300,0)Original'},
                                'tlyric': {'lyric': markers}, 'ytlrc': {'lyric': markers}})]) as http:
    result = n.fetch_lyrics(107)
    assert result.lines == [(.5, 'Original')] and result.trans_lines == [(.5, '有效翻译')]
    assert http.call_count == 2

for sid, flag in ((108, 'pureMusic'), (109, 'nolyric'), (110, 'uncollected')):
    with patch.object(n.requests, 'get', return_value=response(empty_timed | {flag: True})) as http:
        result = n.fetch_lyrics(sid)
        assert result.empty and not result.transient_error and result.is_instrumental == (flag == 'pureMusic')
        n._lyric_mem.pop(sid)
        assert not n.fetch_lyrics(sid).transient_error and http.call_count == 1

# Playing hundreds of cached covers previously skipped the 8-cover bound.
artwork = (Path(__file__).resolve().parents[1] / 'nf' / 'assets' / 'netease_brand.png').read_bytes()
for sid in range(300, 400):
    n.cover_cache_file(sid).write_bytes(artwork)
    n._lyric_cache_file(sid).write_text(json.dumps({'lrc': raw}), encoding='utf-8')
    assert n.fetch_cover(sid)
    assert n.fetch_lyrics(sid).lines
assert len(n._cover_mem) <= 8 and len(n._lyric_mem) <= 64
assert len(n._translation_checks) <= 128
print('PASS instrumental credits preserve lyrics, cached rebuild, failure recovery, bounded caches')
