"""Keep the media clock independent of lyric timing and track changes."""
import math
import os
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
with tempfile.TemporaryDirectory() as home:
    os.environ["NETEASEFLIGHT_HOME"] = home
    from nf import netease_state
    from nf.config import CONFIG
    from nf.netease import Lyrics, SongInfo
    from nf.ui.sync_engine import SyncEngine


class PlaybackPositionTests(unittest.TestCase):
    def setUp(self):
        self.clock = 100.0
        clock_patch = patch.object(netease_state.time, "monotonic", lambda: self.clock)
        clock_patch.start()
        self.addCleanup(clock_patch.stop)
        self.source = netease_state.NcmPlayState(lambda _playing: None)
        self.engine = SyncEngine()
        self.engine._nstate = self.source
        self.engine.song = SongInfo(song_id=1, name="Original", artists="Artist", duration_ms=300000)
        self.addCleanup(self.engine.close)
        self.saved_offset = CONFIG.get("behavior.lyric_offset_ms", 0)
        CONFIG.set("behavior.lyric_offset_ms", 1200, save=False)
        self.addCleanup(CONFIG.set, "behavior.lyric_offset_ms", self.saved_offset, save=False)
        self.sample_id = 0

    def publish(self, position_ms, *, song_id=1, title="Original"):
        self.sample_id += 1
        self.assertTrue(self.source._commit_sample({
            "id": song_id, "title": title, "artist": "Artist", "positionMs": position_ms,
            "durationMs": 300000, "playing": False,
        }, self.sample_id))

    def test_small_seek_works_while_paused(self):
        for pos in (64000, 62800, 63250, 64750):
            self.publish(pos)
            self.clock += 0.15
            self.assertAlmostEqual(self.source.position(), pos / 1000)

    def test_lyric_adjustments_do_not_change_media_progress(self):
        self.publish(64000)
        self.engine._offset_correction = -.45
        snapshot = self.engine.snapshot()
        self.assertAlmostEqual(snapshot.position, 62.35)
        self.assertAlmostEqual(snapshot.raw_position, 64.0)
        self.assertAlmostEqual(self.engine.raw_position(expected_song_id=1), 64.0)

    def test_fallback_pause_stores_unadjusted_anchor(self):
        self.engine._nstate = False
        self.engine._reanchor(15.0)
        self.engine._offset_correction = -.45
        for _ in range(3):
            self.engine._apply_playing(False)
            self.assertAlmostEqual(self.engine.position(), 13.35)
            self.clock += 0.15
        self.engine._apply_playing(True)
        self.clock += 1.0
        self.assertAlmostEqual(self.engine.position(), 14.35)

    def test_source_advance_cannot_publish_new_position_under_old_title(self):
        self.publish(64000)
        self.engine._apply_playing(False)
        self.publish(66000)
        self.assertAlmostEqual(self.engine.position(), 64.8)
        self.publish(1000, song_id=2, title="Next")

        old = self.engine.snapshot()
        self.assertEqual((old.song_id, old.name), (1, "Original"))
        self.assertAlmostEqual(old.position, 64.8)
        self.assertIsNone(self.engine.raw_position(expected_song_id=2))

        self.engine.song = SongInfo(song_id=2, name="Next", artists="Artist", duration_ms=300000)
        new = self.engine.snapshot()
        self.assertEqual((new.song_id, new.name), (2, "Next"))
        self.assertTrue(math.isclose(new.raw_position, 1.0))
        self.assertIsNone(self.engine.raw_position(expected_song_id=1))

    def test_pending_seek_is_obsolete_as_soon_as_source_changes_song(self):
        self.publish(64000)
        token = self.engine.begin_panel_seek(1, "Original", "Artist")
        self.assertTrue(self.engine.panel_seek_current(token))
        before = self.engine.snapshot()
        # The seek worker received the original song's receipt just before a
        # new ID arrived. The regular poll hasn't published the new track yet.
        self.clock += .1
        self.publish(500, song_id=2)
        self.assertFalse(self.engine.apply_confirmed_seek(token, 18., self.clock - .05, playing=False))
        self.assertFalse(self.engine.panel_seek_current(token))
        self.assertEqual(self.engine.snapshot().raw_position, before.raw_position)
        self.assertEqual(self.engine.snapshot().position_revision, before.position_revision)

    def test_native_clock_syncs_mid_song_and_recovers_after_a_seek(self):
        source = netease_state.UiaPlayState(lambda _: None)
        self.engine._nstate = source
        progress = ["Original", "Artist", 0.20, self.clock, True]
        self.engine.lyrics = Lyrics(lines=[(0., "Start"), (25., "Middle"), (59., "Here")])
        self.engine._apply_playing(True)
        self.engine._reanchor(0.0)
        source._progress = netease_state.UiaProgressSample(*progress), self.clock
        self.engine.raw_position()
        self.clock += .4
        progress[3] = self.clock
        source._progress = netease_state.UiaProgressSample(*progress), self.clock
        snap = self.engine.snapshot()
        self.assertAlmostEqual(snap.raw_position, 60.0)
        self.assertEqual(snap.index, 1)  # 1.2 seconds of configured lyric delay
        self.clock += .6
        self.assertAlmostEqual(self.engine.raw_position(), 60.6)
        self.assertEqual(self.engine.snapshot().index, 2)

        # An ordinary, late UI tick can't rewind the displayed clock.
        self.clock += .5
        progress[2:4] = (61 / 300.0, self.clock)
        source._progress = netease_state.UiaProgressSample(*progress), self.clock
        self.assertGreaterEqual(self.engine.raw_position(), 61.1 - .001)

        # Real backward seek must change both the clock and cue immediately.
        progress[2:4] = (27 / 300.0, self.clock)
        source._progress = netease_state.UiaProgressSample(*progress), self.clock
        self.engine.raw_position()
        self.clock += .4
        progress[3] = self.clock
        source._progress = netease_state.UiaProgressSample(*progress), self.clock
        snap = self.engine.snapshot()
        self.assertAlmostEqual(snap.raw_position, 27.0)
        self.assertEqual(snap.index, 1)

        # The next song can appear in the client before this song is replaced.
        progress[0] = "Next"
        progress[2] = 0.01
        source._progress = netease_state.UiaProgressSample(*progress), self.clock
        self.assertAlmostEqual(self.engine.raw_position(), 27.0)

    def test_native_clock_applies_small_seek_when_paused(self):
        source = netease_state.UiaPlayState(lambda _: None)
        self.engine._nstate = source
        progress = ["Original", "Artist", 0.20, self.clock, False]
        source._progress = netease_state.UiaProgressSample(*progress), self.clock
        self.engine._apply_playing(False)
        self.clock += .4
        source._progress = netease_state.UiaProgressSample(*progress), self.clock
        self.assertAlmostEqual(self.engine.raw_position(), 60.0)
        progress[2:4] = (59 / 300.0, self.clock)
        source._progress = netease_state.UiaProgressSample(*progress), self.clock
        self.engine.raw_position()
        self.clock += .4
        source._progress = netease_state.UiaProgressSample(*progress), self.clock
        self.assertAlmostEqual(self.engine.raw_position(), 59.0)

    def test_sparse_native_seek_after_attach_does_not_leave_lyrics_on_old_line(self):
        source = netease_state.UiaPlayState(lambda _: None)
        self.engine._nstate = source
        self.engine._apply_playing(True)
        self.engine._reanchor(31.)
        self.engine.lyrics = Lyrics(lines=[(0., "Opening"), (60., "Later")])
        def read(position, elapsed):
            self.clock += elapsed
            source._progress = netease_state.UiaProgressSample(
                "Original", "Artist", position/300., self.clock, True), self.clock
            return self.engine.snapshot()
        read(31., 0.)
        attached = read(31.4, .4)
        # A single glitch is ignored, even at the slower read cadence.
        self.assertEqual(read(200., .8).index, 0)
        self.assertEqual(read(33., .8).index, 0)
        for pos in (90., 90.8, 91.6, 92.4):
            snap = read(pos, .8)
        self.assertEqual(snap.index, 1)
        self.assertEqual(snap.position_revision, attached.position_revision + 1)
        self.assertAlmostEqual(snap.raw_position, 92.4)

    def test_closed_engine_ignores_late_playback_callback(self):
        calls = []
        self.engine.on_playing_changed = lambda: calls.append(self.engine.is_playing_now())
        self.engine.close()
        self.engine._on_netease_playing_changed(True)
        self.assertEqual(calls, [])
        self.assertFalse(self.engine.is_playing_now())

    def test_same_song_loop_restarts_the_clock_and_lyrics_after_slow_reads(self):
        source = netease_state.UiaPlayState(lambda _: None)
        self.engine._nstate = source
        self.engine.lyrics = Lyrics(lines=[(0., "Opening"), (2., "Second line"),
                                           (297., "Final line")])
        self.engine._apply_playing(True)
        self.engine._reanchor(298.8)

        def observe(position, delay):
            self.clock += delay
            source._progress = netease_state.UiaProgressSample(
                "Original", "Artist", position / 300.0, self.clock, True), self.clock
            return self.engine.snapshot()

        observe(298.8, 0.)
        observe(299.2, .4)
        end = observe(300., .8)
        self.assertEqual((end.raw_position, end.index), (300., 2))

        # Discard a single bad beginning-of-track sample near the end.
        transient = observe(.1, .2)
        self.assertEqual(transient.raw_position, 300.)
        self.assertEqual(observe(300., .2).position_revision, end.position_revision)

        # Repeat-one retains the song ID and metadata. A busy renderer can
        # supply valid progress only every ~0.7 s around its restart.
        first = observe(.25, .2)
        self.assertEqual(first.position_revision, end.position_revision)
        observe(.95, .72)
        looped = observe(1.7, .75)
        self.assertEqual(looped.song_id, end.song_id)
        self.assertAlmostEqual(looped.raw_position, 1.7)
        self.assertEqual(looped.position_revision, end.position_revision + 1)
        self.assertEqual(looped.index, 0)
        self.assertEqual(looped.lines, end.lines)

        next_line = observe(3.3, 1.6)
        self.assertAlmostEqual(next_line.raw_position, 3.3)
        self.assertEqual(next_line.position_revision, looped.position_revision)
        self.assertEqual(next_line.index, 1)

    def background_loop_source(self):
        source = SimpleNamespace(playing=True, settling_audio_transition=False,
                                 _render_live=False, background_sound_at=-math.inf)
        self.engine._nstate = source
        self.engine._last_title = "Original\x00Artist"
        self.engine.lyrics = Lyrics(lines=[(0., "Opening"), (2., "Second line"),
                                           (297., "Final line")])
        self.engine._apply_playing(True)
        self.engine._reanchor(299.)
        return source

    def poll_background(self, title="Original"):
        with patch.object(self.engine, "_netease_state_src", return_value=self.engine._nstate), \
             patch("nf.win32_api.is_netease_running", return_value=True), \
             patch("nf.win32_api.get_current_track",
                   return_value=SimpleNamespace(name=title, artist="Artist")), \
             patch.object(self.engine, "_retry_due_assets"):
            return self.engine._poll_once(force=True)

    def test_background_repeat_wraps_once_after_same_song_audio_resumes(self):
        source = self.background_loop_source()
        self.clock += 1.
        end = self.engine.snapshot()
        self.assertEqual((end.raw_position, end.index), (300., 2))

        self.clock += 1.1
        source.background_sound_at = self.clock - .05
        self.assertTrue(self.poll_background())
        looped = self.engine.snapshot()
        self.assertEqual(looped.song_id, end.song_id)
        self.assertEqual(looped.position_revision, end.position_revision + 1)
        self.assertLess(looped.raw_position, 2.)
        self.assertEqual(looped.index, 0)
        self.assertEqual(looped.lines, end.lines)

        self.clock += 3.3
        resumed = self.engine.snapshot()
        self.assertEqual(resumed.position_revision, looped.position_revision)
        self.assertGreater(resumed.raw_position, 3.2)
        self.assertEqual(resumed.index, 1)

        self.clock += 300. - resumed.raw_position
        self.assertAlmostEqual(self.engine.snapshot().raw_position, 300.)
        self.clock += 1.1
        source.background_sound_at = self.clock - .05
        self.assertTrue(self.poll_background())
        second_loop = self.engine.snapshot()
        self.assertLess(second_loop.raw_position, 2.)
        self.assertEqual(second_loop.position_revision, looped.position_revision + 1)
        self.assertEqual(second_loop.index, 0)

    def test_background_repeat_holds_at_end_without_audio_or_while_paused(self):
        source = self.background_loop_source()
        self.clock += 1.
        end = self.engine.snapshot()
        self.assertEqual(end.raw_position, 300.)

        source.background_sound_at = self.clock - .1
        self.clock += 1.1
        self.poll_background()
        without_audio = self.engine.snapshot()
        self.assertEqual(without_audio.raw_position, 300.)
        self.assertEqual(without_audio.position_revision, end.position_revision)

        source.playing = False
        self.engine._apply_playing(False)
        self.clock += 1.1
        source.background_sound_at = self.clock - .05
        self.poll_background()
        paused = self.engine.snapshot()
        self.assertEqual(paused.raw_position, 300.)
        self.assertEqual(paused.position_revision, end.position_revision)

    def test_background_track_handoff_does_not_restart_previous_song(self):
        source = self.background_loop_source()
        self.clock += 1.
        end = self.engine.snapshot()
        self.assertEqual(end.raw_position, 300.)

        self.clock += 1.1
        source.background_sound_at = self.clock - .05
        # Simulate the freshly reported track still loading. The previous
        # song must stay at the end, so its opening lyric cannot flash.
        with patch.object(self.engine, "_load_track") as load:
            self.poll_background("Next")
            load.assert_called_once_with("Next", "Artist", observed=None)
        pending = self.engine.snapshot()
        self.assertEqual(pending.song_id, end.song_id)
        self.assertEqual(pending.raw_position, 300.)
        self.assertEqual(pending.position_revision, end.position_revision)
        self.assertEqual(pending.index, end.index)

    def test_rejects_transient_progress_jumps_after_device_handoff(self):
        source = netease_state.UiaPlayState(lambda _: None)
        self.engine._nstate = source
        self.engine.lyrics = Lyrics(lines=[(float(i), str(i)) for i in range(180)])
        self.engine._apply_playing(True)
        self.engine._reanchor(50.0)

        def read(position, delay):
            self.clock += delay
            sample = netease_state.UiaProgressSample('Original', 'Artist', position / 300.0,
                                                     self.clock, True)
            source._progress = sample, self.clock
            return self.engine.snapshot()

        read(50.0, 0.0)
        ready = read(50.4, .4)
        self.assertAlmostEqual(ready.raw_position, 50.4)
        for position in (30., 130., 50.6):
            snap = read(position, .2)
            self.assertLess(abs(snap.raw_position - 50.4), 1.)
            self.assertLessEqual(abs(snap.index - ready.index), 1)

        # A real seek survives several readings and jumps straight to its cue.
        self.assertLess(read(85., .2).raw_position, 52.)
        self.assertLess(read(85., .2).raw_position, 52.)
        moved = read(85.4, .2)
        self.assertAlmostEqual(moved.raw_position, 85.4)
        self.assertEqual(moved.position_revision, ready.position_revision + 1)

    def test_cold_attach_does_not_expose_guessed_lyrics(self):
        source = netease_state.UiaPlayState(lambda _: None)
        self.engine._nstate = source
        self.engine.song = None
        with patch.object(self.engine._assets, 'submit'):
            self.engine._load_track('Original', 'Artist')
        self.engine.song.duration_ms = 300000
        self.engine.lyrics = Lyrics(lines=[(0., 'intro'), (20., 'middle'), (100., 'current')])
        self.engine._apply_playing(True)
        self.clock += 2.0
        self.assertFalse(self.engine.snapshot().position_ready)
        self.assertEqual(self.engine.snapshot().index, -1)

        for step, ready in [(0.0, False), (.4, True)]:
            self.clock += step
            source._progress = (netease_state.UiaProgressSample('Original', 'Artist', .4,
                                                              self.clock - step, True), self.clock)
            snap = self.engine.snapshot()
            self.assertEqual(snap.position_ready, ready)
        self.assertEqual(snap.index, 2)

    def test_audio_handoff_holds_last_clock_without_rewinding(self):
        self.engine._nstate = SimpleNamespace(settling_audio_transition=False)
        self.engine._apply_playing(True)
        self.engine._reanchor(50.0)
        self.clock += 3.0
        self.assertEqual(self.engine.raw_position(), 53.0)
        self.engine._nstate.settling_audio_transition = True
        self.clock += .9
        self.assertEqual(self.engine.raw_position(), 53.0)
        self.clock += .4
        self.assertEqual(self.engine.raw_position(), 53.0)
        self.engine._nstate.settling_audio_transition = False
        self.clock += .2
        self.assertAlmostEqual(self.engine.raw_position(), 53.2)

    def test_ordinary_track_start_does_not_cancel_the_song_transition(self):
        source = netease_state.UiaPlayState(lambda _: None)
        self.engine._nstate = source
        self.engine._apply_playing(True)
        self.engine._reanchor(0.0)
        for step in (0.0, .4):
            self.clock += step
            source._progress = netease_state.UiaProgressSample('Original', 'Artist', 0.,
                                                               self.clock - step, True), self.clock
            snap = self.engine.snapshot()
        self.assertTrue(snap.position_ready)
        self.assertEqual(snap.position_revision, 0)


if __name__ == "__main__":
    unittest.main()
