"""A confirmed playback boundary sets the phase of the display clock."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
with tempfile.TemporaryDirectory() as home:
    os.environ["NETEASEFLIGHT_HOME"] = home
    from nf.netease import SongInfo
    from nf.netease_state import UiaPlayState, UiaProgressSample
    from nf.ui.sync_engine import SyncEngine


class PlaybackBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.now = 100.
        clock = patch("nf.ui.sync_engine.time.monotonic", side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.engine = SyncEngine()
        self.addCleanup(self.engine.close)
        self.engine.song = SongInfo(song_id=123, name="Song", artists="Artist", duration_ms=300000)
        self.source = UiaPlayState(lambda _: None)
        self.engine._nstate = self.source

    def observe(self, pos, playing):
        sample = UiaProgressSample("Song", "Artist", pos / 300., self.now, playing)
        self.source._progress = sample, self.now
        return self.engine.raw_position()

    def attach(self):
        self.engine._apply_playing(True)
        self.observe(30., True)
        self.now += .4
        self.assertAlmostEqual(self.observe(30.4, True), 30.4)

    def test_visible_position_is_recaptured_on_each_pause(self):
        self.attach()
        actual = 30.4
        for _ in range(12):
            actual += .78
            self.now += 1.01  # pause acknowledged .23 s after playback stopped
            self.observe(actual, False)
            self.engine._apply_playing(False)
            self.now += .57
            self.assertAlmostEqual(self.engine.raw_position(), actual, places=5)
            self.observe(actual, True)
            self.engine._apply_playing(True)

    def test_small_playing_seek_converges_without_backwards_paint_frames(self):
        self.attach()
        previous = self.engine.raw_position()
        for frame in range(1, 111):
            self.now += .05
            actual = 30.4 + frame * .05 - .7
            shown = (self.observe(actual, True) if frame % 10 == 0
                     else self.engine.raw_position())
            self.assertGreaterEqual(shown, previous)
            previous = shown
        self.assertAlmostEqual(shown, actual, delta=.04)

    def use_background(self):
        self.background = SimpleNamespace(background_transition=None, settling_audio_transition=False)
        self.engine._nstate = self.background
        self.engine._reanchor(30.)
        self.engine._apply_playing(True)

    def test_background_confirmation_delay_does_not_accumulate(self):
        self.use_background()
        actual = 30.
        for _ in range(12):
            actual += .84
            self.now += .84
            self.background.background_transition = False, self.now
            self.now += .34
            self.engine.raw_position()   # UI may have painted since the real pause
            self.engine._apply_playing(False)
            self.assertAlmostEqual(self.engine.raw_position(), actual)
            self.now += .75
            self.background.background_transition = True, self.now
            self.now += .08
            self.engine._apply_playing(True)
            actual += .08
            self.assertAlmostEqual(self.engine.raw_position(), actual)

    def test_audio_handoff_already_held_during_confirmation(self):
        self.use_background()
        self.now += .8
        self.assertAlmostEqual(self.engine.raw_position(), 30.8)
        self.background.settling_audio_transition = True
        edge = self.now
        for dt in (.1, .2, .15):
            self.now += dt
            self.assertAlmostEqual(self.engine.raw_position(), 30.8)
        self.now += .05
        self.background.settling_audio_transition = False
        self.background.background_transition = False, edge
        self.engine._apply_playing(False)
        self.assertAlmostEqual(self.engine.raw_position(), 30.8)

    def test_handoff_starts_at_audio_sample_between_paints(self):
        self.use_background()
        self.now += .8
        edge = self.now
        self.background.background_hold_since = edge
        self.background.settling_audio_transition = True
        for dt in (.28, .17, .21):
            self.now += dt
            self.assertAlmostEqual(self.engine.raw_position(), 30.8)
        self.background.settling_audio_transition = False
        self.background.background_transition = False, edge
        self.now += .05
        self.engine._apply_playing(False)
        self.assertAlmostEqual(self.engine.raw_position(), 30.8)

    def test_audio_command_uses_send_start_when_transport_returns_late(self):
        self.source._render_live = True
        self.source._playing = True
        self.source._last_observed = self.now
        def send(**kwargs):
            self.now += .14
            self.source._playing = False
            self.source._last_observed = self.now
            return True

        sent_at = self.now
        with patch("nf.control.play_pause", side_effect=send), \
             patch.object(self.source, "note_playback_command") as note:
            self.assertFalse(self.engine._reconcile_playing(False))
        note.assert_called_once_with(False, sent_at=sent_at)

    def test_no_paint_required_between_confirmed_pause_and_resume(self):
        self.use_background()
        self.now += 1.
        self.background.background_transition = False, self.now - .27
        self.engine._apply_playing(False)
        self.now += .7
        self.background.background_transition = True, self.now - .04
        self.engine._apply_playing(True)
        self.now += .15
        self.assertAlmostEqual(self.engine.raw_position(), 30.92)

    def test_delayed_evidence_for_local_pause_is_applied_only_once(self):
        self.use_background()
        self.now += .8
        self.engine._apply_playing(False)
        self.now += .4
        self.background.background_transition = False, self.now - .28
        for _ in range(5):
            self.assertAlmostEqual(self.engine.raw_position(), 30.92)
            self.now += .12

    def test_old_edge_cannot_overwrite_new_track_anchor(self):
        self.use_background()
        self.now += .8
        self.engine._apply_playing(False)
        self.now += .2
        self.engine._reanchor(90.)
        self.background.background_transition = False, self.now - .3
        self.assertEqual(self.engine.raw_position(), 90.)

    def test_first_audio_read_long_after_minimizing_is_not_a_new_resume(self):
        self.use_background()
        self.now += 90.
        self.background.background_transition = True, self.now
        self.assertAlmostEqual(self.engine.raw_position(), 120.)


if __name__ == "__main__":
    unittest.main()
