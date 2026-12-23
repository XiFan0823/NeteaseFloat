"""The accessible NetEase minibar exposes progress through its fill rectangle."""
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from nf import netease_state, win32_api


def rectangle(left, top, right, bottom):
    return SimpleNamespace(left=left, top=top, right=right, bottom=bottom)


def node(*, ident="", name="", rect=None, children=()):
    element = SimpleNamespace(CurrentName=name, CurrentAutomationId=ident,
                              CurrentControlType=50026, CurrentBoundingRectangle=rect,
                              parent=None, next=None, child=None)
    if children:
        element.child = children[0]
    for index, child in enumerate(children):
        child.parent = element
        child.next = children[index + 1] if index + 1 < len(children) else None
    return element


class ProgressReaderTest(unittest.TestCase):
    def setUp(self):
        self.fill = node(rect=rectangle(-1280, 669, -960, 672))
        marker = node(rect=rectangle(-998, 669, -994, 672))
        self.background = node(rect=rectangle(-1280, 669, 0, 672))
        self.hitbox = node(rect=rectangle(-1280, 659, 0, 682))
        self.slider = node(name="播放进度调节", rect=rectangle(-1280, 669, 0, 672), children=(
            self.hitbox,
            self.background, self.fill, marker,
        ))
        self.button = node(ident=netease_state.BTN_ID, name="pause")
        self.bar = node(ident="page_pc_mini_bar", children=(
            node(children=(self.button,)), self.slider,
        ))
        self.reader = netease_state.UiaPlayState(lambda _: None)
        self.reader._UIA = SimpleNamespace(UIA_GroupControlTypeId=50026)
        self.reader._uia = SimpleNamespace(RawViewWalker=SimpleNamespace(
            GetParentElement=lambda element: element.parent,
            GetFirstChildElement=lambda element: element.child,
            GetNextSiblingElement=lambda element: element.next,
        ))
        self.reader._el = self.button
        self.track = SimpleNamespace(name="A", artist="B")
        self.clock = 100.0
        time_patch = patch.object(time, "monotonic", side_effect=lambda: self.clock)
        time_patch.start()
        self.addCleanup(time_patch.stop)
        track_patch = patch.object(win32_api, "get_current_track", side_effect=lambda: self.track)
        self.get_track = track_patch.start()
        self.addCleanup(track_patch.stop)

    def sample(self, playing=True):
        self.reader._sample_progress(playing)
        self.clock += 0.25
        return self.reader.progress_sample()

    def test_uses_fill_not_marker_and_timestamps_changes(self):
        self.assertEqual(self.sample(), ("A", "B", .25, 100.0, True))
        self.assertEqual(self.sample(), ("A", "B", .25, 100.0, True))
        self.fill.CurrentBoundingRectangle.right = -640
        self.assertEqual(self.sample(), ("A", "B", .50, 100.5, True))
        self.assertEqual(self.sample(False), ("A", "B", .50, 100.75, False))

    def test_accepts_anchored_zero_and_rejects_offset_marker(self):
        self.fill.CurrentBoundingRectangle.right = -1280
        self.assertEqual(self.sample(), ("A", "B", .0, 100.0, True))
        self.fill.CurrentBoundingRectangle = rectangle(-998, 669, -994, 672)
        self.assertIsNone(self.sample())

    def test_reads_fill_when_netease_omits_background_child(self):
        self.hitbox.next = self.fill
        self.assertEqual(self.sample(), ("A", "B", .25, 100.0, True))
        self.fill.CurrentBoundingRectangle.right = -1280
        self.assertEqual(self.sample(), ("A", "B", .0, 100.25, True))

    def test_hidden_slider_only_publishes_recent_motion_on_same_track(self):
        def background():
            self.reader._sample_progress(True, require_motion=True)
            self.clock += .25
            return self.reader.progress_sample()
        self.assertIsNone(background())
        self.assertIsNone(background())
        self.fill.CurrentBoundingRectangle.right += 6
        moved = background()
        self.assertEqual(moved, ("A", "B", 326 / 1280, 100.5, True))
        self.assertEqual(background(), moved)
        self.clock += 1.1
        self.assertIsNone(background())
        self.track = SimpleNamespace(name="Next", artist="B")
        self.fill.CurrentBoundingRectangle.right += 6
        self.assertIsNone(background())
        self.fill.CurrentBoundingRectangle.right = -1279
        self.assertIsNone(background())
        self.fill.CurrentBoundingRectangle.right += 4
        self.assertEqual(background()[:3], ("Next", "B", 5 / 1280))

    def test_hidden_slider_drops_anchor_through_audio_pause(self):
        self.reader._sample_progress(True, require_motion=True)
        self.clock += .25
        self.fill.CurrentBoundingRectangle.right += 6
        self.reader._sample_progress(True, require_motion=True)
        self.assertIsNotNone(self.reader.progress_sample())
        self.reader._el.CurrentIsEnabled = True
        self.reader._el.CurrentIsOffscreen = False
        from nf.netease_audio_state import SessionSample
        with patch.object(self.reader._audio, "sample", return_value=SessionSample(False, None, False)):
            self.reader._playback_state(True, self.clock)
        self.clock += .25
        self.reader._sample_progress(True, require_motion=True)
        self.assertIsNone(self.reader.progress_sample())

    def test_treats_lone_full_width_strip_as_ambiguous(self):
        self.fill.CurrentBoundingRectangle.right = 0
        self.assertEqual(self.sample(), ("A", "B", 1.0, 100.0, True))
        self.reader._progress_parts = None
        self.clock += 1.0
        self.hitbox.next = self.fill
        self.assertIsNone(self.sample())

    def test_expires_and_rejects_track_changed_during_read(self):
        self.assertIsNotNone(self.sample())
        self.clock += 1.2
        self.assertIsNone(self.reader.progress_sample())
        self.fill.CurrentBoundingRectangle.right = -640
        self.get_track.side_effect = [self.track, SimpleNamespace(name="Next", artist="B")]
        self.assertIsNone(self.sample())


class CdpProgressFreshnessTest(unittest.TestCase):
    def test_reads_only_fresh_positions_when_bridge_stops_responding(self):
        reader = netease_state.NcmPlayState(lambda _: None)
        sample = {"id": 17, "title": "A", "artist": "B",
                  "positionMs": 24000, "durationMs": 100000, "playing": True}
        with patch.object(time, "monotonic", return_value=10.0) as clock:
            self.assertTrue(reader._commit_sample(sample, 1))
            self.assertEqual(reader.position(), 24.0)
            self.assertEqual(reader.position_for_track(17, "A", "B"), 24.0)
            clock.return_value += netease_state.NCM_STATE_MAX_AGE + .05
            self.assertIsNone(reader.position())
            self.assertIsNone(reader.position_for_track(17, "A", "B"))
            self.assertTrue(reader._commit_sample({**sample, "positionMs": 62000}, 2))
            self.assertEqual(reader.position_for_track(17, "A", "B"), 62.0)


if __name__ == "__main__":
    unittest.main()
