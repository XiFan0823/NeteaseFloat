"""One launch path for the tray, expanded controls, and login startup."""
from __future__ import annotations

import logging
import os
import socket
import threading
import time
from enum import Enum, auto

from . import win32_api

log = logging.getLogger(__name__)
CDP_PORT = 9223
_open_lock = threading.Lock()


class OpenResult(Enum):
    OPENED = auto()
    BACKGROUND_READY = auto()
    NOT_FOUND = auto()
    NOT_READY = auto()
    UNAVAILABLE = auto()
    STALLED = auto()
    BUSY = auto()


def port_open() -> bool:
    try:
        with socket.create_connection(("127.0.0.1", CDP_PORT), timeout=0.2):
            return True
    except OSError:
        return False


def _find_exe() -> str | None:
    from .config import CONFIG

    # The directory edited in Settings takes precedence over old profile overrides.
    return win32_api.find_netease_exe(
        CONFIG.get("source.client_dir", ""), CONFIG.get("behavior.ncm_exe", "")
    )


def _launch(exe: str, *, recovery: bool = False) -> bool:
    from .config import CONFIG
    from .shell_launch import launch_in_desktop

    arguments = ""
    if (not recovery and CONFIG.get("behavior.ncm_enabled", True)
            and CONFIG.get("behavior.ncm_control_on_launch", False)):
        arguments = f"--remote-debugging-address=127.0.0.1 --remote-debugging-port={CDP_PORT}"
    log.info("请求启动网易云：模式=%s，故障恢复=%s", "本机控制" if arguments else "普通", recovery)
    return launch_in_desktop(exe, arguments, os.path.dirname(exe))


def _pause(deadline: float) -> bool:
    left = deadline - time.monotonic()
    if left <= 0:
        return False
    time.sleep(min(0.25, left))
    return True


def _responsive_session() -> bool:
    """A live player reply can establish health even at 0:00 while paused."""
    if not port_open():
        return False
    from .ncm_console import console

    state = console().state(timeout=1.0) or {}
    song_id, title = state.get("id"), state.get("title")
    timeline = state.get("durationMs") or state.get("positionKnown")
    return bool(state.get("playing") or (song_id and title) or ((song_id or title) and timeline))


def _wait_window(
    timeout: float, activate: bool, original_pids: set[int] | None,
) -> tuple[OpenResult, set[int]]:
    """Return recovery candidates only if an instance remained windowless."""
    start = time.monotonic()
    deadline = start + timeout
    stable_pids = original_pids
    requested = set()
    responsive_pids = set()
    next_probe = start
    while True:
        if not win32_api.has_interactive_shell():
            return OpenResult.UNAVAILABLE, set()
        pids = win32_api.interactive_netease_pids()
        windows = win32_api.netease_player_windows(pids)
        if windows:
            stable_pids = set()
        elif stable_pids is None and pids:
            stable_pids = pids.copy()
            deadline = time.monotonic() + timeout
        elif stable_pids is not None and pids != stable_pids:
            if original_pids is None and stable_pids and time.monotonic() - start < 2.0:
                # The fresh main process may still be starting its renderer.
                stable_pids = pids.copy()
                deadline = time.monotonic() + timeout
            else:
                stable_pids = set()
        if windows:
            window = windows[0]
            if activate and window.hwnd not in requested:
                win32_api.show_netease_window(window)
                requested.add(window.hwnd)
            if not activate or window.visible:
                return OpenResult.OPENED, set()
        elif stable_pids and pids != responsive_pids and time.monotonic() >= next_probe:
            if _responsive_session():
                if not activate:
                    return OpenResult.BACKGROUND_READY, set()
                # A manual request still needs a window. Preserve this exact
                # live instance if its window remains absent at the deadline.
                responsive_pids = pids.copy()
            next_probe = time.monotonic() + 2.0
        if not _pause(deadline):
            if responsive_pids and responsive_pids == pids:
                return OpenResult.NOT_READY, set()
            return OpenResult.NOT_READY, stable_pids or set()


def open_client(*, activate: bool = False, timeout: float = 30.0) -> OpenResult:
    """Reuse real windows and make at most one verified recovery attempt."""
    if not _open_lock.acquire(blocking=False):
        return OpenResult.BUSY
    try:
        if not win32_api.has_interactive_shell():
            return OpenResult.UNAVAILABLE

        pids = win32_api.interactive_netease_pids()
        if not pids:
            exe = _find_exe()
            if not exe:
                return OpenResult.NOT_FOUND
            # Another startup entry may have started the client while we
            # resolved its installation path.
            pids = win32_api.interactive_netease_pids()
            if not pids and not _launch(exe):
                return OpenResult.UNAVAILABLE

        result, stalled_pids = _wait_window(timeout, activate or not pids, pids or None)
        if not stalled_pids:
            return result

        exe = _find_exe()
        if not exe:
            return OpenResult.NOT_FOUND
        # The client may have become responsive since the last window probe.
        if _responsive_session():
            log.info("网易云控制通道仍有当前音乐会话，保留实例")
            return result
        log.warning("网易云进程持续存在但未创建播放器窗口: %s", sorted(stalled_pids))
        if not win32_api.close_stalled_netease(exe, stalled_pids):
            # A real window might have opened just as the grace period ended.
            result, _ = _wait_window(0, activate, set())
            if result is OpenResult.NOT_READY:
                return OpenResult.STALLED
            return result

        # A failed renderer can be specific to the optional control mode.
        # Keep the existing single recovery attempt on the normal launch path.
        if not win32_api.interactive_netease_pids() and not _launch(exe, recovery=True):
            return OpenResult.UNAVAILABLE
        result, _ = _wait_window(timeout, True, set())
        return result
    finally:
        _open_lock.release()
