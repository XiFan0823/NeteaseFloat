"""Open desktop applications using the signed-in Windows user's shell."""
from __future__ import annotations

import ctypes
from ctypes import wintypes as wt
import logging

from .privilege import is_admin

log = logging.getLogger(__name__)
_SW_SHOWNORMAL = 1
_SWC_DESKTOP = 8
_SWFO_NEEDDISPATCH = 1

_shell_execute = ctypes.WinDLL("shell32", use_last_error=True).ShellExecuteW
_shell_execute.argtypes = [wt.HWND, wt.LPCWSTR, wt.LPCWSTR, wt.LPCWSTR, wt.LPCWSTR, ctypes.c_int]
_shell_execute.restype = wt.HINSTANCE


def _launch_from_explorer(exe: str, arguments: str, cwd: str) -> bool:
    from comtypes import CoInitialize, CoUninitialize
    from comtypes.client import CreateObject

    # Use the desktop view's Application object so Explorer executes the request.
    # https://devblogs.microsoft.com/oldnewthing/20131118-00/?p=2643/
    CoInitialize()
    windows = desktop = None
    try:
        windows = CreateObject("Shell.Application", dynamic=True).Windows()
        desktop = windows.FindWindowSW(
            0, None, _SWC_DESKTOP, ctypes.pointer(wt.LONG()), _SWFO_NEEDDISPATCH
        )
        if not desktop:
            log.warning("Windows 桌面尚未就绪，无法打开客户端")
            return False
        desktop.Document.Application.ShellExecute(exe, arguments, cwd, "open", _SW_SHOWNORMAL)
        return True
    finally:
        desktop = windows = None
        CoUninitialize()


def launch_in_desktop(exe: str, arguments: str, cwd: str) -> bool:
    """Return whether Windows accepted the request to open the application."""
    try:
        if _launch_from_explorer(exe, arguments, cwd):
            return True
    except Exception:
        log.debug("Windows 桌面启动代理不可用", exc_info=True)
    if is_admin():
        log.warning("无法从 Windows 桌面打开客户端")
        return False
    try:
        result = _shell_execute(None, "open", exe, arguments, cwd, _SW_SHOWNORMAL)
        if (result or 0) > 32:
            return True
        log.warning("Windows 无法打开客户端，错误码 %s", result)
    except Exception:
        log.exception("从 Windows 桌面打开客户端失败")
    return False
