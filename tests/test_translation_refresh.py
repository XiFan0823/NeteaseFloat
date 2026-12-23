import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
tmp=tempfile.TemporaryDirectory()
os.environ['NETEASEFLIGHT_HOME']=tmp.name
from nf import netease, lang
from nf.ui.sync_engine import SyncEngine, State, Snapshot
from nf.ui.overlay import Overlay

def wait_for(test):
    until=time.monotonic()+2
    while not test():
        assert time.monotonic()<until,'timed out'
        time.sleep(.002)

old={'lrc':'[00:00.00]First sample line\n[00:12.00]Second sample line','tlyric':'','romalrc':''}
fresh={'lrc':{'lyric':old['lrc']},'tlyric':{'lyric':'[00:00.00]第一句测试译文\n[00:12.00]第二句测试译文'}}
netease._lyric_cache_file(991).write_text(json.dumps(old),encoding='utf-8')
release=threading.Event()
entered=threading.Event()
def request(*args,**kwargs):
    entered.set()
    assert release.wait(2)
    return SimpleNamespace(json=lambda:fresh)
engine=SyncEngine()
engine._nstate=False
try:
    with patch('nf.netease.requests.get',side_effect=request) as http, patch('nf.netease.fetch_cover',return_value=None):
        engine._load_track('sample','',{'id':991})
        assert entered.wait(1)
        assert engine.state is State.READY and engine.lyrics.lines and not engine.lyrics.trans_lines
        release.set()
        wait_for(lambda:bool(engine.lyrics.trans_lines))
        assert engine.lyrics.trans_lines[0][1]=='第一句测试译文'
        assert http.call_count==1
        assert not netease.needs_translation_refresh(engine.lyrics)
        assert json.loads(netease._lyric_cache_file(991).read_text(encoding='utf-8'))['tlyric']
    # A forced refresh must bypass both memory and disk; failure preserves the
    # existing usable lyrics, without clearing the visible pair.
    with patch('nf.netease.requests.get',side_effect=OSError('offline')) as http:
        failed=netease.fetch_lyrics(991,use_cache=False)
        assert http.call_count==1
        assert netease.fetch_lyrics(991).trans_lines
    holder=SimpleNamespace(_snap=Snapshot(song_id=1,lines=[(1,'A')],trans=[(1,'甲')]),
                           _trans_map_key=None,_trans_map_val=None)
    assert Overlay._trans_map(holder)[1000]=='甲'
    holder._snap=Snapshot(song_id=2,lines=[(1,'B')],trans=[(1,'乙')])
    assert Overlay._trans_map(holder)[1000]=='乙'
    holder._snap.trans=[(1,'更新译文')]
    assert Overlay._trans_map(holder)[1000]=='更新译文'
    print('PASS cached originals appear before slow translation refresh; forced refresh, persisted translation, failure safety, same-count song/content cache invalidation')
finally:
    release.set()
    engine.close()
