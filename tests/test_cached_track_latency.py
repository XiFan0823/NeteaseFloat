"""A cached track must become ready even if every network worker is occupied."""
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from unittest.mock import patch

from PySide6.QtGui import QImage

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
temp = tempfile.TemporaryDirectory()
os.environ['NETEASEFLIGHT_HOME'] = temp.name
from nf import netease
from nf.ui.sync_engine import State, SyncEngine

sid = 88001
netease._lyric_cache_file(sid).write_text(json.dumps({'lrc': '[00:00.00]Cached sample\n[00:20.00]Second sample'}), encoding='utf-8')
cover = (ROOT / 'nf' / 'assets' / 'netease_brand.png').read_bytes()
assert not QImage.fromData(cover).isNull()
netease.cover_cache_file(sid).write_bytes(cover)
gate = threading.Event()
all_entered = threading.Event()
mutex = threading.Lock()
entered = []
e = SyncEngine()
e._nstate = False

def blocked(index):
    with mutex:
        entered.append(index)
        if len(entered) == 4:
            all_entered.set()
    gate.wait(3)

try:
    with patch.object(netease, 'needs_translation_refresh', return_value=False), \
         patch.object(netease.requests, 'get', side_effect=AssertionError('cache hit must not request network')):
        for i in range(4):
            e._assets.submit(str(i), lambda i=i: blocked(i))
        assert all_entered.wait(1)
        start = time.perf_counter()
        e._load_track('cached track', '', {'id': sid})
        deadline = time.monotonic() + .25
        while not (e.state is State.READY and e.cover) and time.monotonic() < deadline:
            time.sleep(.001)
        elapsed = (time.perf_counter() - start) * 1000
        ready = e.state is State.READY and e.cover == cover
        print(json.dumps({'cached_track_ready': ready, 'elapsed_ms': round(elapsed, 3), 'blocked_network_workers': len(entered)}))
        if '--measure-before' not in sys.argv:
            assert ready and elapsed < 100, 'cache was delayed by unrelated downloads'
            assert e.snapshot().lines[0][1] == 'Cached sample'
            assert len(e._cache_work._threads) == 1
            # A new track replaces pending old cache probes, and late results
            # cannot switch the song's data back after the UI accepted it.
            assert len(e._cache_work._pending) <= 1
            print('PASS cached lyrics/artwork bypass four stalled downloads without GUI I/O')
finally:
    gate.set()
    e.close()
