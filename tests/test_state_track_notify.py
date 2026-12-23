"""Metadata callbacks and command wakes avoid waiting for another UI poll."""
from __future__ import annotations

import sys
import threading
import time
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from nf import ncm_console, netease_state


def sample(track=1, title="song", artist="artist", position=1000, playing=True):
    return {"id": track, "title": title, "artist": artist,
            "positionMs": position, "durationMs": 100000, "playing": playing}


def metadata_changes():
    playing, tracks = [], []
    reader = netease_state.NcmPlayState(playing.append)

    def changed(st):
        # Reading the state here also proves the callback holds no state lock.
        assert reader.state()["id"] == st["id"]
        tracks.append((st["id"], st["title"], st["artist"]))
        st["title"] = "callback copy only"

    reader.on_track_change = changed
    console = Mock()
    with patch.object(ncm_console, "console", return_value=console):
        console.state.return_value = sample()
        assert reader._refresh()
        assert reader.state()["title"] == "song", "callback mutated the source cache"
        for position in range(100):
            console.state.return_value = sample(position=1000 + position)
            assert reader._refresh()
        console.state.return_value = sample(playing=False)
        assert reader._refresh()
        assert len(tracks) == 1 and playing == [False]
        console.state.return_value = sample(2, playing=False)
        assert reader._refresh()
        console.state.return_value = sample(2, title="renamed", playing=False)
        assert reader._refresh()
        console.state.return_value = sample(2, title="renamed", artist="new", playing=False)
        assert reader._refresh()
        assert tracks == [(1, "song", "artist"), (2, "song", "artist"),
                          (2, "renamed", "artist"), (2, "renamed", "new")], tracks
        assert playing == [False], "track notifications depended on playback toggling"
        reader.close()
        console.state.return_value = sample(3)
        assert not reader._refresh() and len(tracks) == 4


def worker_wakes():
    first, second, release_second, third = (threading.Event() for _ in range(4))
    calls, identities = [], []
    reader = netease_state.NcmPlayState(lambda _: None)
    assert reader.POLL == .15, "normal polling cadence was changed"
    reader.POLL = 2.0  # Make a missed wake distinguishable from normal polling.

    def state():
        calls.append(time.perf_counter())
        identities.append(threading.get_ident())
        count = len(calls)
        if count == 1:
            first.set()
        elif count == 2:
            second.set()
            assert release_second.wait(2)
        elif count == 3:
            third.set()
        return sample(count)

    console = Mock(available=lambda: True, state=state)
    with patch.object(ncm_console, "console", return_value=console):
        assert reader.start() and first.wait(1)
        requested = time.perf_counter()
        reader.request_refresh()
        assert second.wait(.5), "wake waited for the normal poll interval"
        assert calls[1] - requested < .5
        # These requests occur while one HTTP read is in progress. All of them
        # must produce one pending read on the same worker rather than threads.
        for _ in range(1000):
            reader.request_refresh()
        release_second.set()
        assert third.wait(.5), "wake during a read was discarded"
        time.sleep(.03)
        assert len(calls) == 3, calls
        assert len(set(identities)) == 1, identities
        started = time.perf_counter()
        reader.close()
        assert time.perf_counter() - started < .5, "close did not interrupt the wait"


def send_only_wakes():
    reader = netease_state.NcmPlayState(lambda _: None)
    with patch.object(ncm_console, "console", return_value=Mock(control=lambda _: True)), \
            patch.object(reader, "_refresh", side_effect=AssertionError("inline HTTP read")):
        assert reader.send("next")
        assert reader._wake.is_set()
    reader.close()
    reader._wake.clear()
    reader.request_refresh()
    assert not reader._wake.is_set(), "closed source accepted another wake"


metadata_changes()
worker_wakes()
send_only_wakes()
print("PASS metadata-only track notifications/copy/close; 1000 command wakes coalesce on one worker; no inline read; normal cadence unchanged")
