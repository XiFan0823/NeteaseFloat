"""A requested position must be independently observed on the same song."""
import unittest
from unittest.mock import Mock, patch

from nf import netease_seek


class SeekReceiptTests(unittest.TestCase):
    def setUp(self):
        service = patch.object(netease_seek.ncm_console, "console")
        self.service = service.start().return_value
        self.addCleanup(service.stop)
        port = patch.object(netease_seek.ncm_boot, "port_open", return_value=True)
        port.start()
        self.addCleanup(port.stop)
        self.source = Mock()
        self.before = {"id": 7, "positionMs": 75000, "durationMs": 160000}

    def seek(self, where):
        return netease_seek.seek(self.source, "song", "artist", 7, where, 160.)

    def test_return_observed_seconds_including_a_paused_zero(self):
        self.service.state.side_effect = [self.before, {**self.before, "positionMs": 0,
                                                        "positionKnown": True, "playing": False}]
        result = self.seek(0.)
        self.assertIsInstance(result, float)
        self.assertEqual(result, 0.)

    def test_confirm_the_observed_landing_not_just_the_requested_value(self):
        self.service.state.side_effect = [self.before, {**self.before, "positionMs": 20530}]
        self.assertEqual(self.seek(20.55), 20.53)

    def test_fractional_slider_step_in_paused_client(self):
        self.service.state.side_effect = [self.before, {**self.before, "positionMs": 20160, "playing": False}]
        self.assertEqual(self.seek(20.31), 20.16)

    def test_readback_time_survives_slow_transport(self):
        self.service.state.side_effect = [self.before, {**self.before, "positionMs": 20160,
                                                        "playing": True, "observedAt": 20300}]
        with patch.object(netease_seek.time, "monotonic", side_effect=[10., 10.25, 10.65]), \
                patch.object(netease_seek.time, "time", return_value=20.65):
            actual = netease_seek.seek_with_receipt("song", "artist", 7, 20.16, 160.)
            self.assertAlmostEqual(actual.observed_at, 10.3)
            self.assertEqual(actual.position, 20.16)
            self.assertTrue(actual.playing)

    def test_track_switch_invalidates_receipt_and_skips_clock_update(self):
        self.service.state.side_effect = [self.before, {**self.before, "id": 8, "positionMs": 20000}]
        self.assertIsNone(self.seek(20.))
        self.source.note_seek_request.assert_not_called()

    def test_missing_slider_is_not_confirmation_of_jump_to_start(self):
        self.service.state.side_effect = [self.before, {**self.before, "positionMs": 0,
                                                        "positionKnown": False}]
        with patch.object(netease_seek.time, "monotonic", side_effect=[10., 13., 14., 15.]):
            self.assertIsNone(self.seek(0.))
        self.source.note_seek_request.assert_not_called()
