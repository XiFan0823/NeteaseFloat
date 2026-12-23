"""Exercise the client startup policy without opening or stopping a real player."""

from __future__ import annotations

import ctypes
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

from nf import ncm_boot, ncm_console, win32_api


EXE = r"C:\Test\CloudMusic\cloudmusic.exe"
EXISTING_PIDS = {501, 502, 503}
NEW_PIDS = {601, 602, 603}


def player_window(*, visible: bool, pid: int = 501) -> win32_api.ClientWindow:
    return win32_api.ClientWindow(
        hwnd=100, pid=pid, cls="Chrome_WidgetWin_1",
        title="NetEase Cloud Music", visible=visible,
    )


class TestDesktopLaunchArguments(unittest.TestCase):
    def test_only_opted_in_cold_launch_gets_loopback_control(self) -> None:
        from nf import config, shell_launch

        for enabled, on_launch, expected in (
            (True, True, "--remote-debugging-address=127.0.0.1 --remote-debugging-port=9223"),
            (True, False, ""),
            (False, True, ""),
        ):
            settings = {"behavior.ncm_enabled": enabled, "behavior.ncm_control_on_launch": on_launch}
            with (
                self.subTest(enabled=enabled, on_launch=on_launch),
                patch.object(config.CONFIG, "get", side_effect=settings.get),
                patch.object(shell_launch, "launch_in_desktop", return_value=True) as launch,
            ):
                self.assertTrue(ncm_boot._launch(EXE))
                launch.assert_called_once_with(EXE, expected, os.path.dirname(EXE))

    def test_recovery_uses_plain_launch_even_when_control_enabled(self) -> None:
        from nf import config, shell_launch

        with patch.object(config.CONFIG, "get", return_value=True), \
                patch.object(shell_launch, "launch_in_desktop", return_value=True) as launch:
            self.assertTrue(ncm_boot._launch(EXE, recovery=True))
            launch.assert_called_once_with(EXE, "", os.path.dirname(EXE))


class TestOpenClient(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = 100.0
        self.pids = set(EXISTING_PIDS)
        self.windows = [player_window(visible=True)]
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)

        self._replace(ncm_boot, "time", SimpleNamespace(monotonic=lambda: self.clock))
        self._replace(ncm_boot, "_pause", self._advance_time)
        self.find_exe = self._mock(ncm_boot, "_find_exe", return_value=EXE)
        self.launch = self._mock(ncm_boot, "_launch", return_value=True)
        self.port_open = self._mock(ncm_boot, "port_open", return_value=False)
        self.interactive = self._mock(win32_api, "has_interactive_shell", return_value=True)
        self._mock(win32_api, "interactive_netease_pids", side_effect=lambda: set(self.pids))
        self._mock(win32_api, "netease_player_windows", side_effect=lambda _pids: self.windows[:])
        self.show = self._mock(win32_api, "show_netease_window")
        self.close = self._mock(win32_api, "close_stalled_netease", return_value=False)

    def _replace(self, owner, name: str, value) -> None:
        self.stack.enter_context(patch.object(owner, name, value, create=True))

    def _mock(self, owner, name: str, **kwargs) -> Mock:
        mock = Mock(**kwargs)
        self._replace(owner, name, mock)
        return mock

    def _advance_time(self, deadline: float) -> bool:
        if self.clock >= deadline:
            return False
        self.clock = min(self.clock + 0.5, deadline)
        return True

    def test_healthy_running_instance_is_left_alone(self) -> None:
        result = ncm_boot.open_client()

        self.assertEqual(result, ncm_boot.OpenResult.OPENED)
        self.show.assert_not_called()
        self.launch.assert_not_called()
        self.close.assert_not_called()

    def test_manual_open_restores_a_real_hidden_window(self) -> None:
        hidden = player_window(visible=False)
        self.windows = [hidden]

        def reveal(_window: win32_api.ClientWindow) -> None:
            self.windows = [player_window(visible=True)]

        self.show.side_effect = reveal

        result = ncm_boot.open_client(activate=True)

        self.assertEqual(result, ncm_boot.OpenResult.OPENED)
        self.show.assert_called_once_with(hidden)
        self.launch.assert_not_called()
        self.close.assert_not_called()

    def test_manual_open_cannot_claim_a_still_hidden_window_was_shown(self) -> None:
        self.windows = [player_window(visible=False)]

        result = ncm_boot.open_client(activate=True, timeout=1.0)

        self.assertEqual(result, ncm_boot.OpenResult.NOT_READY)
        self.show.assert_called()
        self.close.assert_not_called()

    def test_launch_waits_for_the_real_window_and_deduplicates_next_request(self) -> None:
        self.pids.clear()
        self.windows.clear()

        def observe_startup(deadline: float) -> bool:
            stepping = self._advance_time(deadline)
            if self.launch.called:
                self.pids = set(NEW_PIDS)
                if self.clock >= 101:
                    self.windows = [player_window(visible=True, pid=601)]
            return stepping

        self._replace(ncm_boot, "_pause", observe_startup)

        self.assertEqual(ncm_boot.open_client(timeout=3.0), ncm_boot.OpenResult.OPENED)
        self.assertEqual(ncm_boot.open_client(activate=True), ncm_boot.OpenResult.OPENED)
        self.launch.assert_called_once_with(EXE)
        self.close.assert_not_called()

    def test_manual_open_during_login_start_does_not_launch_again(self) -> None:
        self.pids.clear()
        self.windows.clear()
        started = Event()
        complete = Event()

        def launch(_exe: str) -> bool:
            started.set()
            self.assertTrue(complete.wait(2.0))
            self.pids = set(NEW_PIDS)
            self.windows = [player_window(visible=True, pid=601)]
            return True

        self.launch.side_effect = launch
        with ThreadPoolExecutor(max_workers=1) as worker:
            first = worker.submit(ncm_boot.open_client)
            try:
                self.assertTrue(started.wait(2.0))
                self.assertEqual(ncm_boot.open_client(activate=True), ncm_boot.OpenResult.BUSY)
            finally:
                complete.set()
            self.assertEqual(first.result(2.0), ncm_boot.OpenResult.OPENED)
        self.launch.assert_called_once_with(EXE)

    def test_process_change_during_startup_is_not_treated_as_a_stall(self) -> None:
        self.windows.clear()

        def observe_startup(deadline: float) -> bool:
            stepping = self._advance_time(deadline)
            self.pids = set(NEW_PIDS)
            return stepping

        self._replace(ncm_boot, "_pause", observe_startup)

        result = ncm_boot.open_client(timeout=1.0)

        self.assertEqual(result, ncm_boot.OpenResult.NOT_READY)
        self.launch.assert_not_called()
        self.close.assert_not_called()

    def test_existing_windowless_client_gets_a_full_grace_period_then_restarts_once(self) -> None:
        self.windows.clear()

        def close_stalled(exe: str, pids: set[int]) -> bool:
            self.assertEqual(exe, EXE)
            self.assertEqual(pids, EXISTING_PIDS)
            self.assertGreaterEqual(self.clock, 103.0)
            self.pids.clear()
            return True

        def relaunch(_exe: str, *, recovery: bool) -> bool:
            self.assertTrue(recovery)
            self.pids = set(NEW_PIDS)
            self.windows = [player_window(visible=True, pid=601)]
            return True

        self.close.side_effect = close_stalled
        self.launch.side_effect = relaunch

        self.assertEqual(ncm_boot.open_client(timeout=3.0), ncm_boot.OpenResult.OPENED)
        self.close.assert_called_once()
        self.launch.assert_called_once_with(EXE, recovery=True)

    def test_denied_recovery_does_not_launch_another_instance(self) -> None:
        self.windows.clear()

        result = ncm_boot.open_client(timeout=1.0)

        self.assertEqual(result, ncm_boot.OpenResult.STALLED)
        self.close.assert_called_once_with(EXE, EXISTING_PIDS)
        self.launch.assert_not_called()

    def test_windowless_playing_client_is_preserved(self) -> None:
        self.windows.clear()
        self.port_open.return_value = True
        console = Mock()
        console.state.return_value = {"playing": True}
        self._mock(ncm_console, "console", return_value=console)

        result = ncm_boot.open_client(timeout=1.0)

        self.assertEqual(result.name, "BACKGROUND_READY")
        self.assertEqual(self.clock, 100.0)
        console.state.assert_called_once()
        self.close.assert_not_called()
        self.launch.assert_not_called()

    def test_background_start_recognizes_paused_session_that_appears_during_grace(self) -> None:
        self.windows.clear()
        self.port_open.side_effect = lambda: self.clock >= 103.0
        bridge = self._mock(ncm_console, "console").return_value
        bridge.state.return_value = {"id": 42, "title": "Track", "playing": False,
                                     "positionMs": 0, "positionKnown": True}
        result = ncm_boot.open_client(timeout=30.0)
        self.assertEqual(result.name, "BACKGROUND_READY")
        self.assertLess(self.clock, 109)
        self.show.assert_not_called()
        self.close.assert_not_called()
        self.launch.assert_not_called()

    def test_no_window_manual_open_preserves_paused_responsive_player(self) -> None:
        self.windows.clear()
        self.port_open.return_value = True
        bridge = self._mock(ncm_console, "console").return_value
        bridge.state.return_value = {"id": None, "title": "Local track", "durationMs": 12000,
                                     "playing": False, "positionKnown": False}
        result = ncm_boot.open_client(activate=True, timeout=2.0)
        self.assertEqual(result, ncm_boot.OpenResult.NOT_READY)
        self.assertGreaterEqual(self.clock, 102)
        self.close.assert_not_called()
        self.launch.assert_not_called()

    def test_open_port_and_uninitialized_track_are_insufficient_to_suppress_recovery(self) -> None:
        self.windows.clear()
        self.port_open.return_value = True
        bridge = self._mock(ncm_console, "console").return_value
        bridge.state.return_value = {"id": None, "title": "", "durationMs": 0,
                                     "playing": False, "positionKnown": False}
        self.assertEqual(ncm_boot.open_client(timeout=1.0), ncm_boot.OpenResult.STALLED)
        self.close.assert_called_once()

    def test_cold_launch_also_recovers_if_its_window_never_appears(self) -> None:
        self.pids.clear()
        self.windows.clear()

        def launch(_exe: str, *, recovery: bool = False) -> bool:
            if self.launch.call_count == 1:
                self.assertFalse(recovery)
                self.pids = set(EXISTING_PIDS)
            else:
                self.assertTrue(recovery)
                self.pids = set(NEW_PIDS)
                self.windows = [player_window(visible=True, pid=601)]
            return True

        def close_stalled(_exe: str, _pids: set[int]) -> bool:
            self.assertGreaterEqual(self.clock, 102.0)
            self.pids.clear()
            return True

        self.close.side_effect = close_stalled
        self.launch.side_effect = launch

        self.assertEqual(ncm_boot.open_client(timeout=2.0), ncm_boot.OpenResult.OPENED)
        self.close.assert_called_once_with(EXE, EXISTING_PIDS)
        self.assertEqual(self.launch.call_count, 2)

    def test_second_windowless_launch_is_reported_without_a_restart_loop(self) -> None:
        self.windows.clear()

        def close_stalled(_exe: str, _pids: set[int]) -> bool:
            self.pids.clear()
            return True

        def relaunch(_exe: str, *, recovery: bool) -> bool:
            self.assertTrue(recovery)
            self.pids = set(NEW_PIDS)
            return True

        self.close.side_effect = close_stalled
        self.launch.side_effect = relaunch

        self.assertIn(
            ncm_boot.open_client(timeout=1.0),
            (ncm_boot.OpenResult.NOT_READY, ncm_boot.OpenResult.STALLED),
        )
        self.close.assert_called_once_with(EXE, EXISTING_PIDS)
        self.launch.assert_called_once_with(EXE, recovery=True)

    def test_missing_installation_never_starts_a_process(self) -> None:
        self.pids.clear()
        self.windows.clear()
        self.find_exe.return_value = None

        result = ncm_boot.open_client()

        self.assertEqual(result, ncm_boot.OpenResult.NOT_FOUND)
        self.launch.assert_not_called()
        self.close.assert_not_called()

    def test_noninteractive_desktop_must_not_treat_missing_windows_as_a_stall(self) -> None:
        self.interactive.return_value = False
        self.windows.clear()

        result = ncm_boot.open_client()

        self.assertEqual(result, ncm_boot.OpenResult.UNAVAILABLE)
        self.launch.assert_not_called()
        self.close.assert_not_called()


class TestPlayerWindowIdentification(unittest.TestCase):
    def test_small_helper_and_other_apps_do_not_count_as_player_windows(self) -> None:
        helper = win32_api.ClientWindow(201, 501, "OrpheusBrowserHost", "", False)
        browser = win32_api.ClientWindow(202, 999, "Chrome_WidgetWin_1", "Browser", True)
        player = player_window(visible=False)

        def get_rect(hwnd: int, target) -> bool:
            size = 32 if hwnd == helper.hwnd else 720
            rect = ctypes.cast(target, ctypes.POINTER(win32_api.wt.RECT)).contents
            rect.right = size
            rect.bottom = size
            return True

        with (
            patch.object(win32_api, "_enum_windows", return_value=[helper, browser, player]),
            patch.object(win32_api.user32, "GetWindowRect", side_effect=get_rect),
            patch.object(win32_api.user32, "IsIconic", return_value=False),
        ):
            self.assertEqual(win32_api.netease_player_windows(EXISTING_PIDS), [player])


if __name__ == "__main__":
    unittest.main()
