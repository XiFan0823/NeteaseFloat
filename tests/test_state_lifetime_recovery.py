"""Delayed state replies must not undo newer songs or hide a resumed island."""
from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from nf import ncm_boot, ncm_console, netease_state


def sample(track=1, playing=True):
    return {"id": track, "title": str(track), "playing": playing,
            "positionMs": 5000, "durationMs": 100000}


def thread_job(callback, name):
    result = []
    thread = threading.Thread(target=lambda: result.append(callback()), name=name)
    thread.start()
    return thread, result


def delayed_reply():
    entered, release = threading.Event(), threading.Event()
    changes, tracks = [], []
    reader = netease_state.NcmPlayState(changes.append)
    reader.on_track_change = lambda st: tracks.append(st["id"])

    def state():
        if threading.current_thread().name == "old-poll":
            entered.set()
            assert release.wait(2)
            return sample(1, False)
        return sample(2, True)

    console = Mock(state=state)
    with patch.object(ncm_console, "console", return_value=console):
        assert reader._refresh()
        old, result = thread_job(reader._refresh, "old-poll")
        assert entered.wait(1)
        assert reader._refresh(force=True)
        release.set()
        old.join(2)
        assert not old.is_alive() and result == [False]
        assert reader.state()["id"] == 2 and reader.playing is True
        assert changes == [], changes
        assert tracks == [2], tracks


def ordered_callbacks():
    callback_started, release, new_read = (threading.Event() for _ in range(3))
    changes = []

    def changed(playing):
        if not playing:
            callback_started.set()
            assert release.wait(2)
        changes.append(playing)

    reader = netease_state.NcmPlayState(changed)

    def state():
        name = threading.current_thread().name
        if name == "paused-poll":
            return sample(1, False)
        if name == "resumed-read":
            new_read.set()
        return sample(2, True)

    with patch.object(ncm_console, "console", return_value=Mock(state=state)):
        reader._refresh()
        paused, _ = thread_job(reader._refresh, "paused-poll")
        assert callback_started.wait(1)
        resumed, result = thread_job(reader._refresh, "resumed-read")
        assert new_read.wait(1)
        started = time.perf_counter()
        assert reader.position() is not None
        assert time.perf_counter() - started < .1, "callback locked GUI reads"
        assert not result, "new state committed before previous callback finished"
        release.set()
        paused.join(2)
        resumed.join(2)
        assert changes == [False, True], changes
        assert reader.state()["id"] == 2 and reader.playing


def start_and_close():
    entered, release = threading.Event(), threading.Event()
    calls = []

    def state():
        calls.append(1)
        entered.set()
        assert release.wait(2)
        return sample(1, False)

    reader = netease_state.NcmPlayState(lambda _: (_ for _ in ()).throw(AssertionError("closed callback")))
    with patch.object(ncm_console, "console", return_value=Mock(available=lambda: True, state=state)):
        assert reader.start() and entered.wait(1)
        assert reader.start() and len(calls) == 1
        reader._stop.set()
        release.set()
        reader.close()
        assert reader.state() is None
        assert not reader.start(), "closed source restarted with a set stop flag"


def uia_releases_com_in_its_own_thread():
    initialized, uninitialized, live_interfaces = [], [], []
    acquired = threading.Event()
    reader = netease_state.UiaPlayState(lambda _: None)

    def uninitialize():
        uninitialized.append(threading.get_ident())
        live_interfaces.extend((reader._uia, reader._el, reader._progress_button,
                                reader._progress_parts, *reader._audio._sessions))

    comtypes = SimpleNamespace(CoInitialize=lambda: initialized.append(threading.get_ident()),
                               CoUninitialize=uninitialize)

    def read():
        if reader._ensure_uia():
            reader._el = reader._progress_button = object()
            reader._progress_parts = (object(),)
            reader._audio._sessions = [(object(), object(), object())]
            acquired.set()
        return None

    with patch.dict(sys.modules, {"comtypes": comtypes}), \
            patch.object(netease_state, "_uia_client", side_effect=[OSError("not ready"), (object(), object())]), \
            patch.object(reader, "_read", side_effect=read), \
            patch.object(reader, "_playback_state", return_value=None):
        assert reader.start() and acquired.wait(2)
        reader.close()
        reader._thread.join(2)
        assert not reader._thread.is_alive()
        assert initialized == uninitialized == [reader._thread.ident], (initialized, uninitialized)
        assert live_interfaces == [None, None, None, None], live_interfaces


def service_recovery():
    clock, recovered = [0.0], []

    class Stop:
        done = False

        def is_set(self):
            return self.done

        def wait(self, delay):
            clock[0] += 1
            self.done = clock[0] >= 17

    reader = netease_state.NcmPlayState(lambda _: None)
    reader._stop = Stop()
    reader._wake = SimpleNamespace(clear=lambda: None, wait=reader._stop.wait)
    console = Mock(state=lambda: None, stats=lambda: {"err": "disconnected"},
                   recover_service=lambda: recovered.append(clock[0]))
    with patch.object(ncm_console, "console", return_value=console), \
            patch.object(netease_state.time, "monotonic", lambda: clock[0]):
        reader._run()
    assert recovered == [5, 10, 15], recovered

    console = ncm_console.NcmConsole()
    with patch.object(console, "_http", return_value=Mock(get=lambda *a, **k: Mock(status_code=503))), \
            patch.object(ncm_console, "_spawn_server") as spawn:
        assert console.recover_service()
        spawn.assert_not_called()
    with patch.object(console, "_http", return_value=Mock(get=Mock(side_effect=OSError("gone")))), \
            patch.object(ncm_console, "_proc", None), \
            patch.object(ncm_console, "_pkg_dir", return_value=Path("bridge")), \
            patch.object(ncm_console, "_node_exe", return_value="node.exe"), \
            patch.object(ncm_console.subprocess, "Popen") as spawn:
        assert console.recover_service()
        # Recover the bridge alone: verify the actual launch argv without running it.
        spawn.assert_called_once()
        assert spawn.call_args.args == (["node.exe", "server.js"],)


def transient_lyrics():
    console = ncm_console.NcmConsole()
    results = [{"id": 999, "lyrics": []},
               {"id": 42, "lyrics": [{"ms": 1, "text": "line", "translation": "译文"}]}]
    with patch.object(console, "_get", side_effect=results) as get:
        assert console.lyrics(42) == []
        assert console.lyrics(42)[0]["translation"] == "译文"
        assert console.lyrics(42)[0]["text"] == "line"
        assert get.call_count == 2


def rejected_source_cleanup():
    """A partially started CDP candidate cannot report state after UIA wins."""
    original = netease_state.NcmPlayState
    for raise_from_start in (False, True):
        entered, release = threading.Event(), threading.Event()
        changes, candidates = [], []

        def state():
            entered.set()
            assert release.wait(2)
            return sample(7, False)

        class Candidate(original):
            closes = 0

            def __init__(self, callback):
                super().__init__(callback)
                candidates.append(self)

            def start(self):
                self._playing = True
                assert super().start() and entered.wait(1)
                if raise_from_start:
                    raise RuntimeError("partial startup failure")
                return False

            def close(self):
                self.closes += 1
                self._stop.set()
                release.set()  # Deliver the old paused reply during shutdown.
                super().close()

        class Uia:
            def __init__(self, callback):
                self.callback = callback

            def start(self):
                assert candidates[0]._stop.is_set(), "fallback started before rejected CDP closed"
                return True

        cfg = Mock(get=lambda key, default=None: True)
        with patch.object(netease_state, "_singleton", None), \
                patch.object(netease_state, "NcmPlayState", Candidate), \
                patch.object(netease_state, "UiaPlayState", Uia), \
                patch.dict(sys.modules, {"nf.config": SimpleNamespace(CONFIG=cfg)}), \
                patch.object(ncm_console, "console", return_value=Mock(available=lambda: True, state=state)), \
                patch.object(ncm_boot, "port_open", return_value=True):
            chosen = netease_state.start(changes.append)
            assert isinstance(chosen, Uia)
            assert candidates[0].closes == 1 and candidates[0]._thread is None
            assert changes == [], changes
            assert not candidates[0]._refresh(), "rejected source still accepted a refresh"
            chosen.callback(True)
            assert changes == [True], (raise_from_start, changes)


def promote_running_uia_when_the_bridge_appears():
    fallback = Mock()
    cfg = Mock(get=lambda key, default=None: True)

    class ReadyCdp(netease_state.NcmPlayState):
        def start(self):
            return True

    with patch.object(netease_state, "_singleton", fallback), \
            patch.object(netease_state, "NcmPlayState", ReadyCdp), \
            patch.dict(sys.modules, {"nf.config": SimpleNamespace(CONFIG=cfg)}), \
            patch.object(ncm_boot, "port_open", side_effect=[False, True]) as port:
        assert netease_state.start(lambda _: None) is fallback
        fallback.close.assert_not_called()

        selected = netease_state.start(lambda _: None)
        assert isinstance(selected, ReadyCdp)
        assert netease_state.start(lambda _: None) is selected
        fallback.close.assert_called_once_with()
        assert port.call_count == 2


def shutdown_rejects_a_late_source():
    entered, release = threading.Event(), threading.Event()
    fallback = Mock()
    cfg = Mock(get=lambda key, default=None: True)

    def start_candidate():
        entered.set()
        assert release.wait(2)
        return True

    class LateCdp(netease_state.NcmPlayState):
        start = staticmethod(start_candidate)
        close = Mock()

    with patch.object(netease_state, "_singleton", fallback), \
            patch.object(netease_state, "_source_stopped", False), \
            patch.object(netease_state, "NcmPlayState", LateCdp), \
            patch.dict(sys.modules, {"nf.config": SimpleNamespace(CONFIG=cfg)}), \
            patch.object(ncm_boot, "port_open", return_value=True):
        pending, result = thread_job(lambda: netease_state.start(lambda _: None), "late-source")
        assert entered.wait(1)
        netease_state.stop()
        assert netease_state.source() is None and pending.is_alive()
        release.set()
        pending.join(2)
        assert not pending.is_alive() and result == [None]
        assert netease_state.start(lambda _: None) is None
        LateCdp.close.assert_called_once_with()
        fallback.close.assert_called_once_with()


def application_owns_the_reader_until_quit():
    with tempfile.TemporaryDirectory() as profile, patch.dict(os.environ, {
            "NETEASEFLIGHT_HOME": profile, "QT_QPA_PLATFORM": "offscreen"}):
        from nf.config import CONFIG
        from nf.app import Application
        from nf.ui.overlay import Overlay
        from nf.ui.sync_engine import SyncEngine
        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import QApplication

        app = QApplication.instance() or QApplication([])
        engine = SyncEngine()
        reader = Mock()
        with patch.object(netease_state, "_singleton", reader), \
                patch.object(netease_state, "_source_stopped", False), \
                patch.object(Overlay, "_ensure_spectrum"), patch.object(CONFIG, "save"):
            second = Overlay(engine)
            second.release_resources()
            assert netease_state.source() is reader
            reader.close.assert_not_called()

            owner = SimpleNamespace(app=Mock(), engine=engine, hotkey=Mock(), tray=Mock(),
                                    overlay=Mock(), _second=second, _shutting_down=False)
            def shutdown():
                Application._shutdown(owner)

            app.aboutToQuit.connect(shutdown)
            QTimer.singleShot(0, app.quit)
            try:
                assert app.exec() == 0 and owner._shutting_down
                shutdown()
                reader.close.assert_called_once_with()
                assert netease_state.source() is None
                owner.overlay.release_resources.assert_called_once_with()
            finally:
                app.aboutToQuit.disconnect(shutdown)
                second.close()


delayed_reply()
ordered_callbacks()
start_and_close()
uia_releases_com_in_its_own_thread()
service_recovery()
transient_lyrics()
rejected_source_cleanup()
promote_running_uia_when_the_bridge_appears()
shutdown_rejects_a_late_source()
application_owns_the_reader_until_quit()
print("PASS ordered state; COM teardown; bridge recovery; UIA promotion; secondary overlay and application shutdown")
