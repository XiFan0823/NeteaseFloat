"""Cold start and playback commands while a native observation is unavailable."""
import os
import sys
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
home = TemporaryDirectory()
os.environ["NETEASEFLIGHT_HOME"] = home.name

from nf import control, netease
from nf.config import CONFIG
from nf.ui.sync_engine import State, SyncEngine


class PlaybackClockTest(unittest.TestCase):
    def setUp(self):
        self.engine = SyncEngine()
        self.addCleanup(self.engine.close)
        self.engine._cmd_settle = .04
        CONFIG.set("behavior.ncm_enabled", False, save=False)

    def test_unknown_at_start_holds_visible_line_until_first_confirmed_play(self):
        engine = self.engine
        engine.song = netease.SongInfo(song_id=2, name="fixture", duration_ms=60000)
        engine.lyrics = netease.Lyrics(lines=[(1., "one"), (2., "two")])
        engine._reanchor(1.1)
        engine._anchor_at -= 5
        self.assertFalse(engine.snapshot().is_playing)
        self.assertAlmostEqual(engine.raw_position(), 1.1, places=3)
        engine._on_netease_playing_changed(True)
        engine._anchor_at -= 2
        self.assertTrue(engine.snapshot().is_playing)
        self.assertGreater(engine.raw_position(), 3)

    def test_closing_client_drops_previous_playback_confirmation(self):
        engine = self.engine
        engine._on_netease_playing_changed(True)
        engine._reset(State.NO_CLIENT, "")
        self.assertFalse(engine.snapshot().is_playing)
        self.assertIsNone(engine._detected_playing)

    def test_one_accepted_toggle_while_reader_is_unavailable_freezes_clock(self):
        engine = self.engine
        engine._on_netease_playing_changed(True)
        with patch.object(control, "play_pause", return_value=True) as send:
            engine._reconcile_playing(False)
        send.assert_called_once()
        self.assertFalse(engine.snapshot().is_playing)
        engine._on_netease_playing_changed(True)
        self.assertTrue(engine.snapshot().is_playing)

    def test_failed_command_does_not_change_playback(self):
        engine = self.engine
        engine._on_netease_playing_changed(True)
        with patch.object(control, "play_pause", return_value=False):
            engine._reconcile_playing(False)
        self.assertTrue(engine.snapshot().is_playing)

    def check_transport_during_track_handoff(self, resumes):
        engine = self.engine
        engine._on_netease_playing_changed(True)

        class TrackHandoff:
            ready_at = time.monotonic() + .10
            playing_after_gap = resumes

            @property
            def settling_audio_transition(self):
                return time.monotonic() < self.ready_at

            @property
            def playing(self):
                return None if self.settling_audio_transition else self.playing_after_gap

        source = TrackHandoff()
        engine._nstate = source
        calls = []

        def send(**kwargs):
            calls.append(source.settling_audio_transition)
            if not source.settling_audio_transition:
                source.playing_after_gap = not source.playing_after_gap
            return True

        with patch.object(control, "play_pause", side_effect=send):
            engine._reconcile_playing(False)
        self.assertEqual(calls, [False] if resumes else [])
        self.assertFalse(engine.snapshot().is_playing)

    def test_pause_requested_between_tracks_waits_and_sends_once(self):
        self.check_transport_during_track_handoff(True)

    def test_genuine_external_pause_during_handoff_needs_no_toggle(self):
        self.check_transport_during_track_handoff(False)


if __name__ == "__main__":
    unittest.main()
