"""A slow NCM audio endpoint must not stall Qt animation frames."""
import os
import sys
import tempfile
import time
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ["NETEASEFLIGHT_HOME"] = tempfile.mkdtemp(prefix="nf_audio_open_")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication
from nf import ncm_audio
from nf.config import CONFIG
from nf.ui.overlay import Overlay
from nf.ui.sync_engine import Snapshot, State, SyncEngine


class SlowSource:
    calls = 0

    def __init__(self, bands):
        self.bands = bands
        self.last_error = "test timeout"

    def open(self):
        type(self).calls += 1
        time.sleep(0.2)
        return False

    def close(self):
        pass


def check_resume_latency(app):
    """Exercise backend notifications and UI polling without touching the player."""
    CONFIG.set("window.style", "island", save=False)
    CONFIG.set("window.blank_when_idle", True, save=False)
    CONFIG.set("window.blank_after_idle_ms", 3000, save=False)
    CONFIG.set("window.blank_clock", False, save=False)
    CONFIG.set("window.blank_width", 0, save=False)
    CONFIG.set("window.bars_enabled", True, save=False)
    CONFIG.set("window.bar_sample_ms", 200, save=False)
    CONFIG.set("lyric.enabled", False, save=False)
    engine = SyncEngine()
    state = Snapshot(state=State.READY, name="fixture", song_id=7)
    state.is_playing = False
    engine.snapshot = lambda: replace(state)
    engine.poll = lambda: False
    samples = []
    opens = []

    class Source:
        def __init__(self, bands):
            self.bands = bands

        def open(self):
            opens.append(time.perf_counter())
            return True

        def read(self):
            samples.append(time.perf_counter())
            return [.65] * self.bands

        def close(self):
            pass

        def device_changed(self):
            return False

    def wait_until(predicate, limit=.95):
        until = time.perf_counter() + limit
        while not predicate() and time.perf_counter() < until:
            app.processEvents()
            time.sleep(.001)
        assert predicate(), "spectrum state did not converge"

    with patch.object(ncm_audio, "NcmAudioSource", Source):
        win = Overlay(engine)
        try:
            win.show()
            win._poll_timer.stop()
            # A new overlay learns the current playing track after being shown.
            state.is_playing = True
            start = time.perf_counter()
            win.refresh_from_engine()
            assert win._spectrum_open_busy
            wait_until(lambda: samples and win._band_env is not None
                       and max(win._band_env.values) > .0)
            print("cold initial track open/read/envelope ms",
                  tuple(round((t - start) * 1000, 1)
                        for t in (opens[0], samples[0], time.perf_counter())))
            reports = {}
            for source in ("notification", "ui_poll"):
                win._user_hidden = False
                # Reproduce the settled end of a real long pause, including
                # zero-width hiding and the genuine low-frequency timer.
                state.is_playing = False
                win.refresh_from_engine()
                win._retire_spectrum()
                win._band_env = None
                win._idle_since = time.monotonic() - 60
                win._blank_morph = win._blank_morph_want = 1.
                win._blank_morph_anim = False
                win._sync_pause_visibility()
                assert win._pause_auto_hidden and not win.isVisible()
                win._sync_island_timer(False, False, blank=True)
                win._ui_timer.start(60)
                opens.clear()
                samples.clear()

                start = time.perf_counter()
                state.is_playing = True
                (win.refresh_from_engine if source == "notification" else win._tick)()
                visible_on_edge = win.isVisible()
                opening_on_edge = win._spectrum_open_busy
                wait_until(lambda: win.isVisible())
                show = time.perf_counter() - start
                wait_until(lambda: opens and samples and win._band_env is not None
                           and max(win._band_env.values) > .0)
                reports[source] = (visible_on_edge, opening_on_edge, round(show * 1000, 1),
                                   round((opens[0] - start) * 1000, 1),
                                   round((samples[0] - start) * 1000, 1),
                                   round((time.perf_counter() - start) * 1000, 1))

            state.is_playing = False
            win.refresh_from_engine()
            win._ensure_spectrum()
            # Quick resume during the previous 200ms sample interval.
            time.sleep(.012)
            state.is_playing = True
            baseline = len(samples)
            start = time.perf_counter()
            win.refresh_from_engine()
            win._ensure_spectrum()
            wait_until(lambda: len(samples) > baseline)
            warm_ms = (samples[baseline] - start) * 1000
            print("resume (visible/open submitted on edge, show/open/read/envelope ms)", reports,
                  "warm read ms", round(warm_ms, 1), flush=True)
            assert all(row[0] and row[1] for row in reports.values()), reports
            assert all(row[-1] < 160 for row in reports.values()), reports
            assert warm_ms < 95, warm_ms
            assert len(opens) == 1, opens

            for flag in ("_user_hidden", "_hidden_by_fullscreen"):
                state.is_playing = False
                win.refresh_from_engine()
                win._retire_spectrum()
                win.hide()
                win._pause_auto_hidden = True
                setattr(win, flag, True)
                state.is_playing = True
                win.refresh_from_engine()
                assert not win.isVisible() and not win._spec_wanted
                assert not win._spectrum_open_busy
                setattr(win, flag, False)
        finally:
            win.close()
            engine.close()


def main():
    CONFIG.set("window.style", "card", save=False)
    app = QApplication([])
    engine = SyncEngine()
    engine.poll = lambda: False
    engine.snapshot = lambda: Snapshot(state=State.READY, is_playing=True)
    win = Overlay(engine)
    win.show()
    app.processEvents()
    CONFIG.set("window.style", "island", save=False)
    original = ncm_audio.NcmAudioSource
    ncm_audio.NcmAudioSource = SlowSource
    ticks = []
    timer = QTimer()
    timer.setInterval(10)
    timer.timeout.connect(lambda: ticks.append(time.perf_counter()))
    timer.start()
    try:
        win._spectrum = None
        win._snap = engine.snapshot()
        # Before the first capture there is no envelope to resize. The GUI
        # calls shape sync repeatedly during startup and visibility changes.
        win._snap.is_playing = False
        with patch.object(win, "_retire_spectrum", wraps=win._retire_spectrum) as retire, \
                patch("nf.ui.overlay.log.info") as logged:
            for _ in range(100):
                win._sync_bar_shape()
                win._ensure_spectrum()
            win.hide()
            win._snap.is_playing = True
            for _ in range(100):
                win._sync_bar_shape()
                win._ensure_spectrum()
            retire.assert_not_called()
            assert not any("音频条数量" in str(call) for call in logged.call_args_list)
            assert SlowSource.calls == 0
        win.show()
        win._snap = engine.snapshot()
        start = time.perf_counter()
        win._ensure_spectrum()
        call_ms = (time.perf_counter() - start) * 1000
        end = time.perf_counter() + 0.27
        while time.perf_counter() < end:
            app.processEvents()
            time.sleep(0.001)
        gaps = [(b - a) * 1000 for a, b in zip(ticks, ticks[1:])]
        assert call_ms < 40, call_ms
        assert len(ticks) >= 12, len(ticks)
        assert max(gaps) < 55, max(gaps)
        assert win._spectrum is False
        for _ in range(5):
            win._sync_bar_shape()
        assert SlowSource.calls == 1, SlowSource.calls
        print("audio open nonblocking OK", round(call_ms, 1), "ms",
              "max timer gap", round(max(gaps), 1), "ms")

        obsolete_reader = Mock(bands=win._bar_count() + 1)
        retry_before = win._spectrum_retry_delay
        with patch.object(win, "_ensure_spectrum") as retry:
            win._on_spectrum_opened(obsolete_reader, True)
            obsolete_reader.close.assert_called_once()
            retry.assert_called_once()
            assert win._spectrum is None and win._spectrum_retry_delay == retry_before

        class Reader:
            bands = win._bar_count()
            calls = 0

            def read(self):
                self.calls += 1
                return [.08] * self.bands

            def close(self):
                pass

            def device_changed(self):
                return False

        reader = Reader()
        # Drive actual GUI visibility/settings and the real sampling worker.
        # Stop the paint timer so only the transitions below signal demand.
        win._island_timer.stop()
        win._spectrum = reader
        win._on_spectrum_opened(reader, True)

        def assert_reading(expected):
            before = reader.calls
            time.sleep(.16)
            assert (reader.calls > before) == expected, (before, reader.calls, expected)

        assert_reading(True)
        for _ in range(2):
            win._snap.is_playing = False
            win._ensure_spectrum()
            assert_reading(False)
            win._snap.is_playing = True
            win._ensure_spectrum()
            assert_reading(True)
            win.hide()
            assert_reading(False)
            win.show()
            win._snap = engine.snapshot()
            win._ensure_spectrum()
            assert_reading(True)
        CONFIG.set("window.bars_enabled", False, save=False)
        win._ensure_spectrum()
        assert_reading(False)
        win._expanded = True
        CONFIG.set("window.panel_bars", True, save=False)
        win._ensure_spectrum()
        assert_reading(True)
        CONFIG.set("window.panel_bars", False, save=False)
        win._ensure_spectrum()
        assert_reading(False)
        win._expanded = False
        # Regardless of the Windows backend, a missing per-app source must
        # never issue a system-wide audio query on the GUI thread.
        with patch("nf.ui.overlay.win32_api.device_peak", create=True) as peak:
            parked = win._spec_thread
            win._retire_spectrum()
            parked.join(.4)
            assert not parked.is_alive()
            win._island_tick()
            peak.assert_not_called()
        print("PASS pause/resume, hide/show, independent compact/panel switches, parked reader exits")
    finally:
        timer.stop()
        ncm_audio.NcmAudioSource = original
        win.close()
    check_resume_latency(app)
    app.quit()


if __name__ == "__main__":
    main()
