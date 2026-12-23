"""Reported playhead changes win over the CDP clock's local prediction."""
from pathlib import Path
import math
import random
import statistics
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from nf import netease_state, ncm_console


def coarse_start_measurements(fractional=False):
    """Cold attach at 96 phases, polling integer or fractional steps with jitter."""
    rng = random.Random(81273)
    cue_delays = []
    errors_at_cue = []
    largest_step = 0.
    smallest_step = 1.
    # The real minibar can tick at 66.965, 67.991 ... while the value is
    # repeated unchanged between updates. A fractional value alone does
    # not imply that playback time can be sampled continuously.
    updates = (0., .965, 1.991, 2.948, 3.974, 4.992, 5.963, 6.991)
    origin = 66. if fractional else 0.
    for case in range(96):
        phase = (case + rng.random()) / 96
        reader = netease_state.NcmPlayState(lambda _: None)
        due = 0.
        first_crossing = error = None
        previous = None
        for frame in range(501):
            now = frame * .01
            actual = phase + now
            if now >= due:
                observed = max(t for t in updates if t <= actual) if fractional else math.floor(actual)
                value = round((origin + observed) * 1000)
                reader._commit_sample({"id": 1, "title": "Test", "artist": "Fixture",
                                       "durationMs": 90000, "playing": True, "positionMs": value},
                                      frame + 1, observed_at=now)
                due = now + rng.uniform(.12, .18)
            displayed = reader._clock_at(now) - origin
            if previous is not None:
                step = displayed - previous
                largest_step = max(step, largest_step)
                smallest_step = min(step, smallest_step)
            previous = displayed
            if actual >= 3.5 and error is None:
                error = displayed - actual
            if displayed >= 3.5 and first_crossing is None:
                first_crossing = actual - 3.5
        errors_at_cue.append(abs(error))
        cue_delays.append(first_crossing)
    absolute_delays = sorted(abs(x) for x in cue_delays)
    return {"cases": len(cue_delays), "median_cue_delay_ms": round(statistics.median(cue_delays)*1000, 2),
            "p95_abs_cue_delay_ms": round(absolute_delays[math.ceil(.95*len(cue_delays))-1]*1000, 2),
            "worst_abs_cue_delay_ms": round(absolute_delays[-1]*1000, 2),
            "over_300ms": sum(x > .3 for x in absolute_delays),
            "max_abs_error_at_3_5s_ms": round(max(errors_at_cue)*1000, 2),
            "min_10ms_step": smallest_step, "max_10ms_step": largest_step}


class CdpClockEdges(unittest.TestCase):
    def setUp(self):
        self.now = 100.0
        self.reader = netease_state.NcmPlayState(lambda _: None)
        self.serial = 0
        clock = patch.object(netease_state.time, "monotonic", lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)

    def message(self, position, playing):
        return {"id": 1, "title": "Song", "artist": "Artist", "durationMs": 180000,
                "positionMs": round(position * 1000), "playing": playing}

    def push(self, position, playing):
        self.serial += 1
        self.reader._commit_sample(self.message(position, playing), self.serial)
        return self.reader.position()

    def test_fresh_pause_positions_reset_repeated_polling_error(self):
        position = 35.0
        self.push(position, True)
        for _ in range(15):
            # Music played for .28 seconds, then the pause was polled .12s later.
            self.now += .40
            position += .28
            self.assertAlmostEqual(self.push(position, False), position)
            self.now += .50
            self.assertAlmostEqual(self.push(position, True), position)

    def test_unchanged_coarse_slider_freezes_interpolated_position(self):
        self.push(35.0, True)
        self.now += .62
        self.assertAlmostEqual(self.push(35.0, False), 35.62)
        self.now += .5
        self.assertAlmostEqual(self.push(35.0, True), 35.62)

    def push_missing(self, playing, **metadata):
        self.serial += 1
        st = {**self.message(0, playing), "positionKnown": False, **metadata}
        self.reader._commit_sample(st, self.serial)

    def test_missing_slider_publishes_metadata_and_playback_until_first_position(self):
        changes, tracks = [], []
        self.reader._on_change = changes.append
        self.reader.on_track_change = tracks.append
        self.push_missing(True)
        self.assertIsNone(self.reader.position())
        self.assertIsNone(tracks[0]["positionMs"])
        self.now += .4
        self.push_missing(False)
        self.assertEqual(changes, [False])
        self.assertFalse(self.reader.playing)
        self.assertIsNone(self.reader.position_for_track(1, "Song", "Artist"))
        self.assertEqual(self.push(0, False), 0)
        self.push_missing(True, id=2, title="Other")
        self.assertIsNone(self.reader.position())
        self.assertEqual(tracks[-1]["id"], 2)

    def test_missing_after_seek_preserves_clock_and_does_not_confirm_seek_to_zero(self):
        self.push(60, True)
        self.reader.note_seek_request(0, 1)
        self.now += .1
        self.push_missing(True)
        self.assertIsNotNone(self.reader._seek_hint)
        self.assertIsNone(self.reader.position_for_track(1, "Song", "Artist", observed_after=100.0))
        self.assertAlmostEqual(self.reader.position(), 60.1)
        self.assertEqual(self.push(0, True), 0)
        self.assertIsNone(self.reader._seek_hint)
        self.now += .3
        self.push_missing(False)
        self.now += .3
        self.assertAlmostEqual(self.reader.position(), .3)
        self.assertIsNone(self.reader.position_for_track(1, "Song", "Artist", observed_after=100.2))
        self.now += 3.
        self.push_missing(True)
        self.assertTrue(self.reader.playing)
        self.assertIsNone(self.reader.position())
        self.assertEqual(self.push(47.25, True), 47.25)

    def test_resume_accepts_polled_backward_seek(self):
        self.push(30.250, False)
        self.now += .25
        self.assertAlmostEqual(self.push(29.625, True), 29.625)

    def test_small_backward_seek_during_playback_takes_effect(self):
        self.push(32.2, True)
        self.now += .16
        self.assertAlmostEqual(self.push(31.85, True), 31.85)
        self.now += .10
        self.assertAlmostEqual(self.reader.position(), 31.95)

    def test_acknowledged_small_forward_seek_waits_for_new_client_value(self):
        self.push(32.2, True)
        self.now += .1
        self.reader.note_seek_request(32.85, 1)
        self.assertTrue(self.reader._wake.is_set())
        self.now += .05
        self.assertAlmostEqual(self.push(32.2, True), 32.35)
        self.now += .05
        self.assertAlmostEqual(self.push(32.91, True), 32.91)

    def test_superseded_seek_reply_cannot_snap_to_the_previous_target(self):
        self.push(32.2, True)
        self.reader.note_seek_request(33.1, 1)
        self.reader.note_seek_request(32.8, 2)  # a different track
        self.now += .1
        self.assertAlmostEqual(self.push(33.1, True), 33.1)
        self.reader.note_seek_request(33.9, 1)
        self.reader.note_seek_request(34.7, 1)
        self.now += .1
        self.assertLess(self.push(33.9, True), 33.4)
        self.now += .1
        self.assertAlmostEqual(self.push(34.7, True), 34.7)

    def test_slow_response_uses_time_of_client_read(self):
        def state():
            self.now += .30
            return {**self.message(48.1, True), "observedAt": 100_070}
        with patch.object(ncm_console, "console") as console, \
                patch.object(netease_state.time, "time", lambda: self.now):
            console.return_value.state.side_effect = state
            self.assertTrue(self.reader._refresh())
        self.assertAlmostEqual(self.reader.position(), 48.33)

    def test_repeated_slider_value_keeps_elapsed_time_since_verified_landing(self):
        self.push(5., True)
        self.now += .2
        stamp = self.now
        self.reader.note_seek_request(60.24, 1, observed_at=stamp, playing=True)
        self.now += .75
        self.assertAlmostEqual(self.push(60.24, True), 60.99)
        self.assertAlmostEqual(self.reader.position_for_track(1, 'Song', 'Artist', observed_after=stamp), 60.99)
        self.now += .25
        self.assertAlmostEqual(self.push(61.24, True), 61.24)

    def test_receipt_delivered_after_multiple_play_pause_edges(self):
        self.push(8., True)
        stamp = self.now + .1
        self.now += .3
        self.push(68.5, False)
        self.now += .35
        self.push(68.5, True)
        self.now += .4
        self.push(68.5, False)
        self.reader.note_seek_request(68.5, 1, observed_at=stamp, playing=True)
        self.assertAlmostEqual(self.reader.position(), 69.1)
        self.now += .3
        self.assertAlmostEqual(self.push(68.5, False), 69.1)

    def test_newer_measured_landing_wins_and_pre_seek_poll_cannot_undo_it(self):
        self.push(10., False)
        self.now += .25
        self.push(90.6, True)
        self.reader.note_seek_request(90.0, 1, observed_at=self.now - .1, playing=True)
        self.assertAlmostEqual(self.reader.position(), 90.6)
        self.serial += 1
        self.assertFalse(self.reader._commit_sample(self.message(10., False), self.serial,
                                                   observed_at=self.now - .2))
        self.assertTrue(self.reader.playing)
        self.assertAlmostEqual(self.reader.position(), 90.6)

    def test_frozen_slider_cannot_prolong_a_temporary_clock_correction(self):
        # Both ahead and behind: the last measured 1x timeline bounds what
        # smoothing can add, even if the minimized slider repeats for 30 s.
        for initial, interval, observed in ((5., .2, 5.8), (60., 1., 60.4)):
            with self.subTest(observed=observed):
                self.push(initial, False)
                self.push(initial, True)
                self.now += interval
                self.push(observed, True)
                for tick in range(30):
                    self.now += 1.
                    self.push(observed, True)
                self.assertAlmostEqual(self.reader.position(), observed + 30.)

    def test_cold_coarse_slider_locks_phase_before_first_cue_without_a_jump(self):
        for fractional in (False, True):
            with self.subTest(fractional=fractional):
                result = coarse_start_measurements(fractional)
                self.assertLess(result["p95_abs_cue_delay_ms"], 90, result)
                self.assertLess(result["worst_abs_cue_delay_ms"], 140, result)
                self.assertGreaterEqual(result["min_10ms_step"], 0., result)
                self.assertLess(result["max_10ms_step"], .016, result)


if __name__ == "__main__":
    unittest.main()
