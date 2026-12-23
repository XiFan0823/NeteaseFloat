"""Keep the visible overlay components together without focus/geometry changes."""
import ctypes
import ctypes.wintypes as wt
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QApplication

_api = None


def raise_group(overlay):
    if not overlay.isVisible():
        return
    windows = [overlay]
    lyric = getattr(overlay, '_lyric_win', None)
    if lyric is not None and lyric.isVisible():
        windows.append(lyric)
    # Settings retain priority over both components, as a single group.
    windows += [w for w in QApplication.topLevelWidgets()
                if w.isVisible() and w.property('nf_above_components')]
    if QGuiApplication.platformName() != 'windows':
        return
    global _api
    if _api is None:
        api = ctypes.WinDLL('user32', use_last_error=True)
        api.BeginDeferWindowPos.argtypes = [ctypes.c_int]
        api.BeginDeferWindowPos.restype = wt.HANDLE
        api.DeferWindowPos.argtypes = [wt.HANDLE, wt.HWND, wt.HWND,
                                      ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                      ctypes.c_int, wt.UINT]
        api.DeferWindowPos.restype = wt.HANDLE
        api.EndDeferWindowPos.argtypes = [wt.HANDLE]
        api.EndDeferWindowPos.restype = wt.BOOL
        api.GetWindowLongW.argtypes = [wt.HWND, ctypes.c_int]
        api.GetWindowLongW.restype = wt.LONG
        api.GetTopWindow.argtypes = [wt.HWND]
        api.GetTopWindow.restype = wt.HWND
        api.GetWindow.argtypes = [wt.HWND, wt.UINT]
        api.GetWindow.restype = wt.HWND
        api.IsWindowVisible.argtypes = [wt.HWND]
        api.IsWindowVisible.restype = wt.BOOL
        _api = api
    handles = [int(w.winId()) for w in windows]
    if all(_api.GetWindowLongW(handle, -20) & 8 for handle in handles):
        # Correct native order is common. Reapplying it every 400ms can
        # synchronously wait for desktop composition even without any change.
        wanted = list(reversed(handles))
        index = 0
        handle = _api.GetTopWindow(None)
        for _ in range(512):
            if not handle:
                break
            if _api.IsWindowVisible(handle):
                if handle != wanted[index]:
                    break
                index += 1
                if index == len(wanted):
                    return False
            handle = _api.GetWindow(handle, 2)  # GW_HWNDNEXT
    # NOACTIVATE | NOMOVE | NOSIZE | NOOWNERZORDER. A Qt flag rewrite
    # would hide/recreate the surface; a deferred native reorder does neither.
    flags = 0x0010 | 0x0002 | 0x0001 | 0x0200
    batch = _api.BeginDeferWindowPos(len(windows))
    if not batch:
        return
    for window in windows:
        batch = _api.DeferWindowPos(batch, int(window.winId()), wt.HWND(-1),
                                   0, 0, 0, 0, flags)
        if not batch:
            return
    return bool(_api.EndDeferWindowPos(batch))
