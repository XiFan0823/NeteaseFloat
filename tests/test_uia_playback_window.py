"""Keep the island aligned with playback when the shell is minimized."""

from pathlib import Path
import os
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from nf import netease_state, win32_api


class PlaybackWindowTest(unittest.TestCase):
    def setUp(self):
        settings = TemporaryDirectory()
        self.addCleanup(settings.cleanup)
        env = patch.dict(os.environ, {"NETEASEFLIGHT_HOME": settings.name})
        env.start()
        self.addCleanup(env.stop)

    def test_minimized_player_uses_exact_button_in_hidden_renderer(self):
        main, renderer = 101, 202
        button = SimpleNamespace(CurrentName="pause")
        host_tree = SimpleNamespace(FindFirst=Mock(return_value=None))
        renderer_tree = SimpleNamespace(FindFirst=Mock(return_value=button))
        trees = {main: host_tree, renderer: renderer_tree}
        reader = netease_state.UiaPlayState(lambda _: None)
        reader._UIA = SimpleNamespace(
            UIA_AutomationIdPropertyId=30011, TreeScope_Descendants=4,
        )
        reader._uia = SimpleNamespace(
            CreatePropertyCondition=Mock(return_value="exact playback button"),
            ElementFromHandle=Mock(side_effect=trees.__getitem__),
        )

        with patch.object(win32_api, "netease_playback_hwnds",
                          return_value=[main, renderer]) as candidates, \
                patch.object(win32_api.user32, "IsWindow", side_effect=lambda hwnd: hwnd == renderer):
            self.assertIs(reader._read(), True)
            self.assertEqual(reader._uia.ElementFromHandle.call_args_list,
                             [call(main), call(renderer)])
            renderer_tree.FindFirst.assert_called_once_with(4, "exact playback button")
            reader._uia.CreatePropertyCondition.assert_any_call(30011, netease_state.BTN_ID)

            button.CurrentName = "播放"
            self.assertIs(reader._read(), False)
            candidates.assert_called_once()

    def test_disconnected_bridge_does_not_confirm_stale_playback(self):
        reader = netease_state.NcmPlayState(lambda _: None)
        reader._commit_sample({"playing": True}, 1)
        self.assertIs(reader.playing, True)
        reader._at = time.monotonic() - 3.0
        self.assertIsNone(reader.playing)
        reader._commit_sample({"playing": False}, 2)
        self.assertIs(reader.playing, False)

    def test_poll_applies_state_deferred_during_playback_command(self):
        from nf.netease import SongInfo
        from nf.ui.sync_engine import SyncEngine
        engine = SyncEngine()
        self.addCleanup(engine.close)
        source = SimpleNamespace(playing=False, state=lambda **kwargs: None)
        engine._nstate = source
        engine._detected_playing = True
        engine._apply_playing(True)
        engine.song = SongInfo(song_id=1, name="Original", artists="Artist")
        engine._last_title = "Original\x00Artist"
        engine._intent_at = time.monotonic() - 2
        updates = Mock()
        engine.on_playing_changed = updates

        with patch.object(engine, "_netease_state_src", return_value=source), \
                patch.object(win32_api, "is_netease_running", return_value=True), \
                patch.object(win32_api, "get_current_track",
                             return_value=SimpleNamespace(name="Original", artist="Artist")):
            with engine._play_cmd_lock:
                engine._on_netease_playing_changed(source.playing)
                engine._poll_once(force=True)
                self.assertIs(engine.snapshot().is_playing, True)
                updates.assert_not_called()

            engine._poll_once(force=True)
            self.assertIs(engine.snapshot().is_playing, False)
            updates.assert_called_once_with()

        # A real reversal after confirmation must be visible immediately,
        # including when it lands within the old fixed suppression window.
        engine._intent_at = time.monotonic()
        source.playing = True
        engine._on_netease_playing_changed(True)
        self.assertIs(engine.snapshot().is_playing, True)
        self.assertEqual(engine._rate, 1.0)
        self.assertEqual(updates.call_count, 2)

    def test_confirmation_loss_keeps_last_confirmed_status(self):
        from nf.ui.sync_engine import SyncEngine
        engine = SyncEngine()
        self.addCleanup(engine.close)
        engine._nstate = SimpleNamespace(playing=False)
        engine._on_netease_playing_changed(False)
        engine._cmd_settle = 0.03

        def lose_source(**_):
            engine._nstate.playing = None
            return True

        with patch("nf.ui.sync_engine.CONFIG.get", return_value=False), \
                patch("nf.control.play_pause", side_effect=lose_source) as send:
            self.assertIsNone(engine._reconcile_playing(True))
            send.assert_called_once_with(use_debugger=False)
        self.assertIs(engine.snapshot().is_playing, False)
        self.assertEqual(engine._rate, 0.0)


if __name__ == "__main__":
    unittest.main()
