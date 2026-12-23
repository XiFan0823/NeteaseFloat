"""A hidden NetEase renderer can keep returning yesterday's button and progress."""
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from nf.netease_audio_state import BackgroundPlayback, RenderSessions, SessionSample
from nf.netease_state import UiaPlayState


class HiddenPlaybackTests(unittest.TestCase):
    def setUp(self):
        self.probe = BackgroundPlayback()
        self.audible = SessionSample(True, .06, False)
        self.quiet = SessionSample(True, 0., False)
        self.muted = SessionSample(True, 0., True)
        self.stopped = SessionSample(False, None, False)

    def test_paused_start_and_external_muted_resume(self):
        self.assertIsNone(self.probe.observe(self.quiet, 1.))
        self.assertIsNone(self.probe.observe(self.stopped, 2.))
        self.assertFalse(self.probe.settling_audio_transition)
        self.assertIs(self.probe.observe(self.stopped, 2.7), False)
        self.assertIs(self.probe.observe(self.muted, 3.), True)
        self.assertIs(self.probe.observe(self.muted, 33.), True)

    def test_long_silent_music_is_not_pause(self):
        self.assertTrue(self.probe.observe(self.audible, 1.))
        self.assertTrue(self.probe.observe(self.quiet, 4.))
        self.assertTrue(self.probe.observe(self.quiet, 40.))
        self.assertIsNone(self.probe.observe(None, 41.))
        self.assertIsNone(self.probe.observe(self.quiet, 42.))
        self.assertIsNone(self.probe.observe(self.stopped, 43.))
        self.assertFalse(self.probe.observe(self.stopped, 43.7))

    def test_pause_intent_waits_for_post_command_quiet(self):
        self.assertTrue(self.probe.observe(self.audible, 1.))
        self.probe.command(False, 1.02)
        self.assertIsNone(self.probe.observe(self.audible, 1.04))
        self.assertIsNone(self.probe.observe(self.quiet, 1.12))
        self.assertIs(self.probe.observe(self.quiet, 1.39), False)
        self.assertIs(self.probe.observe(self.quiet, 10.), False)
        self.assertIs(self.probe.observe(self.audible, 12.), True)

    def test_confirmed_edge_uses_first_evidence_not_end_of_confirmation(self):
        reader = UiaPlayState(lambda _: None)
        reader._background = self.probe
        self.probe.observe(self.audible, 1.)
        self.probe.command(False, 1.02)
        self.probe.observe(self.quiet, 1.12)
        self.assertFalse(self.probe.observe(self.quiet, 1.38))
        self.assertEqual(getattr(reader, 'background_transition', None), (False, 1.12))
        self.probe.observe(self.quiet, 4.)
        self.assertEqual(reader.background_transition, (False, 1.12))
        self.assertTrue(self.probe.observe(self.audible, 4.1))
        self.assertEqual(reader.background_transition, (True, 4.1))
        self.probe.media_key(4.12)
        self.probe.observe(self.quiet, 4.18)
        self.assertFalse(self.probe.observe(self.quiet, 4.72))
        self.assertEqual(reader.background_transition, (False, 4.18))
        self.probe.observe(None, 5.)
        self.assertIsNone(reader.background_transition)

    def test_inactive_edge_cannot_cross_output_loss_or_foreground_handoff(self):
        reader = UiaPlayState(lambda _: None)
        reader._background = self.probe
        self.probe.observe(self.audible, 10.)
        self.probe.observe(self.stopped, 10.2)
        self.assertFalse(self.probe.observe(self.stopped, 10.9))
        self.assertEqual(getattr(reader, 'background_transition', None), (False, 10.2))
        self.probe.visible(True)
        self.assertIsNone(reader.background_transition)

    def test_meter_boundary_uses_hardware_reads_and_never_predates_command(self):
        self.probe.observe(self.audible, 10., (9.90, 10.))
        self.probe.observe(self.audible, 10.06, (9.90, 10.))
        self.assertEqual(self.probe.last_audible_at, 10.)
        self.probe.command(False, 10.07)
        self.probe.observe(self.quiet, 10.08, (10., 10.08))
        self.assertFalse(self.probe.observe(self.quiet, 10.35, (10.30, 10.35)))
        self.assertEqual(self.probe.transition, (False, 10.07))
        self.probe.observe(self.audible, 11.04, (11., 11.04))
        self.assertAlmostEqual(self.probe.transition[1], 11.02)

    def test_missing_or_muted_is_not_a_pause_confirmation(self):
        self.probe.observe(self.audible, 1.)
        self.probe.command(False, 2.)
        self.assertIsNone(self.probe.observe(self.muted, 2.1))
        self.assertIsNone(self.probe.observe(self.muted, 2.8))
        self.assertIsNone(self.probe.observe(self.muted, 4.))
        self.assertIsNone(self.probe.observe(self.quiet, 5.))
        self.assertIsNone(self.probe.observe(None, 5.5))
        self.assertIsNone(self.probe.observe(self.stopped, 6.))
        self.assertFalse(self.probe.observe(self.stopped, 6.7))

    def test_next_track_gap_does_not_confirm_pause_or_cancel_queued_pause(self):
        self.assertTrue(self.probe.observe(self.audible, 1.))
        self.assertIsNone(self.probe.observe(self.stopped, 1.03))
        self.assertTrue(self.probe.settling_audio_transition)
        self.assertIsNone(self.probe.observe(self.stopped, 1.30))
        self.assertTrue(self.probe.observe(self.audible, 1.47))
        self.assertFalse(self.probe.settling_audio_transition)
        self.probe.command(False, 1.49)
        self.assertIsNone(self.probe.observe(self.stopped, 1.52))
        self.assertIsNone(self.probe.observe(self.stopped, 1.80))
        self.assertIsNone(self.probe.observe(self.stopped, 2.00))
        self.assertIs(self.probe.observe(self.stopped, 2.19), False)
        self.assertFalse(self.probe.settling_audio_transition)

    def test_reversed_request_discards_previous_quiet_time(self):
        self.probe.observe(self.audible, 1.)
        self.probe.command(False, 1.1)
        self.probe.observe(self.quiet, 1.2)
        self.probe.command(True, 1.24)
        self.assertIsNone(self.probe.observe(self.quiet, 1.6))
        self.assertIs(self.probe.observe(self.audible, 1.7), True)

    def test_physical_media_key_needs_both_pre_and_post_netease_audio(self):
        self.probe.observe(self.audible, 1.)
        self.probe.media_key(1.03)
        self.assertTrue(self.probe.observe(self.quiet, 1.10))
        self.assertFalse(self.probe.observe(self.quiet, 1.66))
        self.assertTrue(self.probe.observe(self.audible, 2.))
        self.probe.media_key(2.04)
        self.assertTrue(self.probe.observe(self.muted, 2.8))
        self.assertTrue(self.probe.observe(self.muted, 3.9))
        self.probe.media_key(5.)
        self.assertTrue(self.probe.observe(self.quiet, 5.15))
        self.assertTrue(self.probe.observe(self.quiet, 5.8))
        self.probe.observe(self.audible, 8.)
        self.probe.media_key(8.03)
        self.assertTrue(self.probe.observe(self.audible, 9.1))
        self.assertTrue(self.probe.observe(self.audible, 10.1))

    def test_background_drops_render_progress_and_foreground_recovers(self):
        reader = UiaPlayState(lambda _:None)
        reader._audio = Mock()
        reader._el = Mock(CurrentIsOffscreen=True, CurrentIsEnabled=False)
        reader._audio.sample.return_value = self.stopped
        reader._progress = (object(), 0.)
        self.assertIsNone(reader._playback_state(True, 10.))
        self.assertFalse(reader.settling_audio_transition)
        self.assertIs(reader._playback_state(True, 10.7), False)
        self.assertIsNone(reader._progress)
        reader._audio.sample.return_value = self.audible
        self.assertIs(reader._playback_state(False, 11.), True)
        reader._el.CurrentIsOffscreen = False
        reader._el.CurrentIsEnabled = True
        with patch('nf.win32_api.user32.GetAncestor', return_value=101), \
                patch('nf.win32_api.user32.IsWindowVisible', return_value=True), \
                patch('nf.win32_api.user32.IsIconic', return_value=False):
            reader._hwnd = 202
            self.assertIs(reader._playback_state(False, 12.), False)
        self.assertEqual(reader._audio.sample.call_count, 3)
        reader._el = None
        reader._audio.sample.return_value = None
        self.assertIsNone(reader._playback_state(None, 13.))

    def test_hidden_or_iconic_parent_does_not_confirm_stale_child_button(self):
        for visible, iconic in [(False, False), (True, True), (True, False)]:
            with self.subTest(visible=visible, iconic=iconic):
                reader = UiaPlayState(lambda _: None)
                reader._hwnd = 202
                reader._el = Mock(CurrentIsEnabled=True, CurrentIsOffscreen=False)
                reader._audio = Mock()
                reader._audio.sample.return_value = self.audible
                with patch('nf.win32_api.user32.GetAncestor', return_value=101) as root, \
                        patch('nf.win32_api.user32.IsWindowVisible',
                              side_effect=lambda hwnd: hwnd != 101 or visible), \
                        patch('nf.win32_api.user32.IsIconic',
                              side_effect=lambda hwnd: hwnd == 101 and iconic):
                    self.assertIs(reader._playback_state(False, 10.), not (visible and not iconic))
                    root.assert_called_with(202, 2)


class DeviceChangeTests(unittest.TestCase):
    def test_command_triggers_fresh_audio_reads_then_returns_to_idle_cadence(self):
        reader = UiaPlayState(lambda _: None)
        audio = reader._audio
        stream, meter, volume = self.stream(1, .25)
        audio._discover = Mock(return_value=[(stream, meter, volume)])
        self.assertEqual(audio.sample(10.).peak, .25)
        meter.GetPeakValue.return_value = 0.
        self.assertEqual(audio.sample(10.02).peak, .25)
        with patch('nf.netease_state.time.monotonic', return_value=10.03):
            reader.note_playback_command(False)
        self.assertEqual(audio.sample(10.031).peak, 0.)
        meter.GetPeakValue.return_value = .18
        self.assertEqual(audio.sample(10.061).peak, .18)
        self.assertEqual(audio.sample(13.).peak, .18)
        meter.GetPeakValue.return_value = .32
        self.assertEqual(audio.sample(13.03).peak, .18)
        reader.observe_media_key(13.04)
        self.assertEqual(audio.sample(13.041).peak, .32)

    @staticmethod
    def stream(state, level, *, muted=False):
        ctl, meter, volume = Mock(), Mock(), Mock()
        ctl.GetState.return_value = state
        meter.GetPeakValue.return_value = level
        volume.GetMute.return_value = muted
        volume.GetMasterVolume.return_value = 1.
        return ctl, meter, volume

    def test_disconnected_device_and_reopened_player_are_rediscovered(self):
        old = self.stream(1, .03)
        replacement = self.stream(1, .25)
        probe = RenderSessions()
        probe._discover = Mock(side_effect=[[old], [], [replacement]])
        self.assertEqual(probe.sample(1.), SessionSample(True, .03, False))
        old[0].GetState.side_effect = OSError('device removed')
        self.assertIsNone(probe.sample(1.2))
        self.assertIsNone(probe.sample(1.8))
        self.assertEqual(probe.sample(2.4), SessionSample(True, .25, False))

    def test_replacement_stream_is_found_before_last_track_can_look_paused(self):
        old = self.stream(1, .03)
        replacement = self.stream(1, .25)
        probe = RenderSessions()
        probe._discover = Mock(side_effect=[[old], [old, replacement]])
        evidence = BackgroundPlayback()
        self.assertTrue(evidence.observe(probe.sample(1.), 1.))
        old[0].GetState.return_value = 0
        self.assertIsNone(evidence.observe(probe.sample(1.12), 1.12))
        self.assertTrue(evidence.settling_audio_transition)
        self.assertTrue(evidence.observe(probe.sample(1.34), 1.34))
        self.assertFalse(evidence.settling_audio_transition)
        self.assertEqual(probe._discover.call_count, 2)

    def test_expired_sessions_do_not_prove_pause_and_active_output_wins(self):
        expired = self.stream(2, 0.)
        stopped = self.stream(0, 0.)
        muted = self.stream(1, 0., muted=True)
        audible = self.stream(1, .07)
        probe = RenderSessions()
        probe._discover = Mock(side_effect=[[expired], [stopped, muted],
                                            [stopped, muted, audible]])
        self.assertIsNone(probe.sample(0.))
        self.assertEqual(probe.sample(2.), SessionSample(True, 0., True))
        self.assertEqual(probe.sample(4.), SessionSample(True, .07, False))

    def test_unavailable_output_does_not_hide_reachable_netease_stream(self):
        from pycaw.pycaw import AudioUtilities
        from nf import win32_api
        devices, broken, working = Mock(), Mock(), Mock()
        devices.GetCount.return_value = 2
        devices.Item.side_effect = [broken, working]
        broken.Activate.side_effect = OSError('HDMI disconnected')
        sessions = working.Activate.return_value.QueryInterface.return_value.GetSessionEnumerator.return_value
        sessions.GetCount.return_value = 2
        foreign, ours = Mock(), Mock()
        foreign.QueryInterface.return_value.GetProcessId.return_value = 101
        ours.QueryInterface.return_value.GetProcessId.return_value = 202
        sessions.GetSession.side_effect = [foreign, ours]
        with patch.object(win32_api, 'interactive_netease_pids', return_value={202}), \
                patch.object(AudioUtilities, 'GetDeviceEnumerator') as enumerator:
            enumerator.return_value.EnumAudioEndpoints.return_value = devices
            result = RenderSessions()._discover()
        self.assertEqual(len(result), 1)
        self.assertIs(result[0][0], ours.QueryInterface.return_value)


if __name__ == '__main__':
    unittest.main()
