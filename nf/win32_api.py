"""Windows 平台集成层。

职责：
  * 读取网易云播放器窗口标题（当前歌曲/歌手）
  * 发送系统媒体控制指令（上一首/播放暂停/下一首）
  * 读取网易云「桌面歌词」窗口的当前歌词行（用于同步校正）
  * 注册/注销开机自启（注册表 Run 键）
  * 判断是否有全屏程序在前台（用于自动隐藏）

全部通过 ctypes 直接调用 Win32，不引入额外二进制依赖。
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import logging
import os
from pathlib import Path
import re
import sys
from dataclasses import dataclass
from enum import Enum
from typing import Iterable

log = logging.getLogger(__name__)

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)

# ---------------------------------------------------------------- 常量
WM_APPCOMMAND = 0x0319
APPCOMMAND_MEDIA_NEXTTRACK = 11
APPCOMMAND_MEDIA_PREVIOUSTRACK = 12
APPCOMMAND_MEDIA_PLAY_PAUSE = 14
APPCOMMAND_MEDIA_STOP = 13

SMTO_ABORTIFHUNG = 0x0002

NETEASE_PROCESS = "cloudmusic.exe"
NETEASE_WINDOW_CLASS = "OrpheusBrowserHost"
DESKTOP_LYRIC_CLASS = "DesktopLyrics"
MINI_PLAYER_CLASS = "MiniPlayer"

# 这些窗口标题是固定占位文字，不是真实歌曲名
_PLACEHOLDER_TITLES = {
    "", "桌面歌词", "迷你播放器", "网易云音乐", "CloudMusic",
    "GDI+ Window (cloudmusic.exe)", "MSCTFIME UI", "Default IME",
}

# ---------------------------------------------------------------- 基本类型
EnumWindowsProc = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

user32.EnumWindows.argtypes = [EnumWindowsProc, wt.LPARAM]
user32.EnumWindows.restype = wt.BOOL
user32.EnumChildWindows.argtypes = [wt.HWND, EnumWindowsProc, wt.LPARAM]
user32.EnumChildWindows.restype = wt.BOOL
user32.FindWindowExW.argtypes = [wt.HWND, wt.HWND, wt.LPCWSTR, wt.LPCWSTR]
user32.FindWindowExW.restype = wt.HWND
user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
user32.GetWindowThreadProcessId.restype = wt.DWORD
user32.GetWindowTextLengthW.argtypes = [wt.HWND]
user32.GetWindowTextLengthW.restype = ctypes.c_int
user32.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
user32.GetWindowTextW.restype = ctypes.c_int
user32.GetClassNameW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
user32.GetClassNameW.restype = ctypes.c_int
user32.GetAncestor.argtypes = [wt.HWND, wt.UINT]
user32.GetAncestor.restype = wt.HWND
user32.IsWindowVisible.argtypes = [wt.HWND]
user32.IsWindowVisible.restype = wt.BOOL
user32.IsWindow.argtypes = [wt.HWND]
user32.IsWindow.restype = wt.BOOL
user32.SendMessageTimeoutW.argtypes = [
    wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM, wt.UINT, wt.UINT, ctypes.POINTER(ctypes.c_size_t)
]
user32.SendMessageTimeoutW.restype = wt.LPARAM
user32.SendMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
user32.SendMessageW.restype = wt.LPARAM
user32.GetForegroundWindow.restype = wt.HWND
user32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
user32.GetWindowRect.restype = wt.BOOL
user32.GetShellWindow.restype = wt.HWND
user32.IsIconic.argtypes = [wt.HWND]
user32.IsIconic.restype = wt.BOOL
user32.ShowWindowAsync.argtypes = [wt.HWND, ctypes.c_int]
user32.ShowWindowAsync.restype = wt.BOOL
user32.SetForegroundWindow.argtypes = [wt.HWND]
user32.SetForegroundWindow.restype = wt.BOOL
user32.GetWindowLongW.argtypes = [wt.HWND, ctypes.c_int]
user32.GetWindowLongW.restype = ctypes.c_long
user32.SetWindowDisplayAffinity.argtypes = [wt.HWND, wt.DWORD]
user32.SetWindowDisplayAffinity.restype = wt.BOOL


def _window_text(hwnd: int) -> str:
    n = user32.GetWindowTextLengthW(hwnd)
    if n <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(n + 2)
    user32.GetWindowTextW(hwnd, buf, n + 2)
    return buf.value


def _class_name(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(512)
    user32.GetClassNameW(hwnd, buf, 512)
    return buf.value


def _is_alive(hwnd: int) -> bool:
    return bool(hwnd) and bool(user32.IsWindow(hwnd))


# ---------------------------------------------------------------- 进程
class _ProcessEntry(ctypes.Structure):
    _fields_ = [
        ("dwSize", wt.DWORD),
        ("cntUsage", wt.DWORD),
        ("th32ProcessID", wt.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wt.DWORD),
        ("cntThreads", wt.DWORD),
        ("th32ParentProcessID", wt.DWORD),
        ("pcPriClassBase", wt.LONG),
        ("dwFlags", wt.DWORD),
        ("szExeFile", wt.WCHAR * 260),
    ]


_TH32CS_SNAPPROCESS = 0x00000002
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
kernel32.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
kernel32.CreateToolhelp32Snapshot.restype = wt.HANDLE
kernel32.Process32FirstW.argtypes = [wt.HANDLE, ctypes.POINTER(_ProcessEntry)]
kernel32.Process32FirstW.restype = wt.BOOL
kernel32.Process32NextW.argtypes = [wt.HANDLE, ctypes.POINTER(_ProcessEntry)]
kernel32.Process32NextW.restype = wt.BOOL
kernel32.CloseHandle.argtypes = [wt.HANDLE]
kernel32.CloseHandle.restype = wt.BOOL
kernel32.ProcessIdToSessionId.argtypes = [wt.DWORD, ctypes.POINTER(wt.DWORD)]
kernel32.ProcessIdToSessionId.restype = wt.BOOL
kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
kernel32.OpenProcess.restype = wt.HANDLE
kernel32.QueryFullProcessImageNameW.argtypes = [
    wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD)
]
kernel32.QueryFullProcessImageNameW.restype = wt.BOOL
kernel32.GetProcessTimes.argtypes = [wt.HANDLE] + [ctypes.POINTER(wt.FILETIME)] * 4
kernel32.GetProcessTimes.restype = wt.BOOL
kernel32.GetSystemTimeAsFileTime.argtypes = [ctypes.POINTER(wt.FILETIME)]
kernel32.GetSystemTimeAsFileTime.restype = None
kernel32.TerminateProcess.argtypes = [wt.HANDLE, wt.UINT]
kernel32.TerminateProcess.restype = wt.BOOL
kernel32.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
kernel32.WaitForSingleObject.restype = wt.DWORD


def _iter_processes() -> Iterable[tuple[int, int, str]]:
    """使用系统进程快照枚举 PID、父 PID 和可执行文件名。"""
    snapshot = kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    if not snapshot or snapshot == _INVALID_HANDLE_VALUE:
        log.debug("进程快照失败: %s", ctypes.get_last_error())
        return

    try:
        entry = _ProcessEntry()
        entry.dwSize = ctypes.sizeof(entry)
        found = kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
        while found:
            yield entry.th32ProcessID, entry.th32ParentProcessID, entry.szExeFile
            found = kernel32.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snapshot)


def netease_pids() -> set[int]:
    """返回网易云客户端所有进程 PID。"""
    return {pid for pid, _, name in _iter_processes() if name.lower() == NETEASE_PROCESS}


def is_netease_running() -> bool:
    """判断网易云是否在运行。

    以「能否找到它的窗口」为准，不依赖进程列表 —— 更快，且不受
    进程枚举受限的环境影响。
    """
    if _enum_windows(classes=(NETEASE_WINDOW_CLASS, MINI_PLAYER_CLASS)):
        return True
    # 窗口找不到时再退回进程检查（例如它刚启动还没建窗口）
    return bool(netease_pids())


def netease_window_pids() -> set[int]:
    """从网易云窗口反查它的进程 PID。

    比 tasklist 可靠得多：不依赖进程枚举权限，也不受本地化输出格式影响。
    音频会话检测需要 PID，走这条路能避免"看得到窗口却看不到进程"的尴尬。
    """
    wins = _enum_windows(classes=(NETEASE_WINDOW_CLASS, MINI_PLAYER_CLASS,
                                  DESKTOP_LYRIC_CLASS))
    return {w.pid for w in wins if w.pid}


@dataclass
class ClientWindow:
    hwnd: int
    pid: int
    cls: str
    title: str
    visible: bool


def _enum_windows(include_children: bool = False,
                  classes: tuple[str, ...] | None = None) -> list[ClientWindow]:
    """枚举顶层窗口。

    直接用窗口类名筛选，不依赖进程列表 —— 这样：
      * 少一次 tasklist 调用，开销更低
      * 在某些受限环境下（进程列表不可见）依然可用
    """
    found: list[ClientWindow] = []
    want = set(classes) if classes else None

    def visit(hwnd, _lparam):
        cls = _class_name(hwnd)
        if want is None or cls in want:
            pid = wt.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            found.append(ClientWindow(
                hwnd=hwnd, pid=pid.value, cls=cls,
                title=_window_text(hwnd), visible=bool(user32.IsWindowVisible(hwnd)),
            ))
        if include_children:
            def visit_child(chwnd, _lp):
                ccls = _class_name(chwnd)
                if want is None or ccls in want:
                    cpid = wt.DWORD()
                    user32.GetWindowThreadProcessId(chwnd, ctypes.byref(cpid))
                    found.append(ClientWindow(
                        hwnd=chwnd, pid=cpid.value, cls=ccls,
                        title=_window_text(chwnd), visible=bool(user32.IsWindowVisible(chwnd)),
                    ))
                return True
            user32.EnumChildWindows(hwnd, EnumWindowsProc(visit_child), 0)
        return True

    user32.EnumWindows(EnumWindowsProc(visit), 0)
    return found


# ---------------------------------------------------------------- 当前曲目
@dataclass
class TrackTitle:
    raw: str
    name: str
    artist: str


def parse_title(raw: str) -> TrackTitle:
    """把「歌名 - 歌手」解析成字段。

    歌名本身可能含 '-'，所以从最后一个 ' - ' 处切分；
    若歌手串里含 '/' 说明是多歌手，保持原样。
    """
    raw = (raw or "").strip()
    if not raw:
        return TrackTitle("", "", "")
    for sep in (" - ", " – ", " — ", "-"):
        idx = raw.rfind(sep)
        if idx > 0:
            name = raw[:idx].strip()
            artist = raw[idx + len(sep):].strip()
            if name and artist:
                return TrackTitle(raw, name, artist)
    return TrackTitle(raw, raw, "")


def get_current_track() -> TrackTitle | None:
    """读网易云当前播放曲目。

    取标题的窗口优先级：主窗口 OrpheusBrowserHost > 迷你播放器 MiniPlayer > 其它。
    全程只枚举窗口并读标题，不查进程列表。
    """
    wins = _enum_windows(classes=(NETEASE_WINDOW_CLASS, MINI_PLAYER_CLASS))
    if not wins:
        return None

    main = [w for w in wins if w.cls == NETEASE_WINDOW_CLASS and w.visible and w.title.strip()]
    if not main:
        main = [w for w in wins if w.cls == NETEASE_WINDOW_CLASS and w.title.strip()]
    if not main:
        main = [w for w in wins if w.title.strip()]

    for w in main:
        raw = w.title.strip()
        if not raw or raw in _PLACEHOLDER_TITLES:
            continue
        return parse_title(raw)
    return None


# ---------------------------------------------------------------- 桌面歌词
def get_desktop_lyric_line() -> str | None:
    """读取网易云「桌面歌词」当前显示的那一行。

    实现顺序：
      1. 窗口标题（部分版本会把当前行写进标题）
      2. 子窗口文本（歌词通常是子控件）
    返回 None 表示读不到（未开启桌面歌词 / 版本不支持）。
    """
    hwnd = None
    while hwnd := user32.FindWindowExW(None, hwnd, DESKTOP_LYRIC_CLASS, None):
        if not user32.IsWindowVisible(hwnd):
            continue
        t = _window_text(hwnd).strip()
        if t and t not in _PLACEHOLDER_TITLES:
            return t
        # Inspect only this player's lyric window. Enumerating the children
        # of every desktop application is needlessly expensive on startup.
        lines = []
        def visit(hwnd, _lp):
            if user32.IsWindowVisible(hwnd):
                text = _window_text(hwnd).strip()
                if text and text not in _PLACEHOLDER_TITLES:
                    lines.append(text)
                    return False
            return True
        user32.EnumChildWindows(hwnd, EnumWindowsProc(visit), 0)
        if lines:
            return lines[0]
    return None


def desktop_lyric_available() -> bool:
    wins = _enum_windows(classes=(DESKTOP_LYRIC_CLASS,))
    return any(w.visible for w in wins)


# ---------------------------------------------------------------- 播放控制
# 后备用全局媒体键（SendInput）。
# 注意：INPUT 结构在 64 位下必须是 40 字节（union 取 MOUSEINPUT 的 32 字节，
# 且整体按 8 字节对齐）。这里给全三种成员，让 ctypes 自己算出正确的布局，
# 比手工 padding 可靠。
VK_MEDIA_NEXT_TRACK = 0xB0
VK_MEDIA_PREV_TRACK = 0xB1
VK_MEDIA_PLAY_PAUSE = 0xB3
KEYEVENTF_KEYUP = 0x0002
INPUT_KEYBOARD = 1


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wt.LONG), ("dy", wt.LONG), ("mouseData", wt.DWORD),
                ("dwFlags", wt.DWORD), ("time", wt.DWORD),
                ("dwExtraInfo", ctypes.POINTER(wt.ULONG))]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wt.WORD), ("wScan", wt.WORD), ("dwFlags", wt.DWORD),
                ("time", wt.DWORD), ("dwExtraInfo", ctypes.POINTER(wt.ULONG))]


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", wt.DWORD), ("wParamL", wt.WORD), ("wParamH", wt.WORD)]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT), ("hi", _HARDWAREINPUT)]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", wt.DWORD), ("u", _INPUTUNION)]


user32.SendInput.argtypes = [wt.UINT, ctypes.c_void_p, ctypes.c_int]
user32.SendInput.restype = wt.UINT
user32.keybd_event.argtypes = [ctypes.c_ubyte, ctypes.c_ubyte, wt.DWORD, ctypes.c_void_p]
user32.keybd_event.restype = None


def _netease_target_windows() -> list[int]:
    """媒体指令的投递目标：优先主窗口，其次迷你播放器与桌面歌词窗口。"""
    wins = _enum_windows(classes=(NETEASE_WINDOW_CLASS, MINI_PLAYER_CLASS, DESKTOP_LYRIC_CLASS))
    main = [w.hwnd for w in wins if w.cls == NETEASE_WINDOW_CLASS]
    others = [w.hwnd for w in wins if w.cls != NETEASE_WINDOW_CLASS]
    return main + others


def _send_appcommand(cmd: int, verify: bool = False) -> bool:
    """方式一：向网易云窗口投递 WM_APPCOMMAND。

    **注意返回值语义**：SendMessageTimeoutW 返回非零只表示"消息被窗口过程
    接收了"，**不代表网易云照做了**。早先把它当成"成功"，导致永远不会
    退回去发媒体键，用户看到的现象就是"点了没反应"。

    所以这里默认（verify=False）只在**确实投递出去**时返回 True，
    但调用方必须自己判断音乐有没有动 —— 见 _media_command 的顺序调整。
    """
    hwnds = _netease_target_windows()
    if not hwnds:
        return False
    lparam = cmd << 16
    for hwnd in hwnds:
        res = ctypes.c_size_t()
        ret = user32.SendMessageTimeoutW(
            hwnd, WM_APPCOMMAND, hwnd, lparam, SMTO_ABORTIFHUNG, 800,
            ctypes.byref(res)
        )
        if ret:
            return True
    return False


def _send_media_key(vk: int) -> bool:
    """方式二：注入全局媒体键。任何监听媒体键的播放器都会响应。"""
    try:
        inputs = (_INPUT * 2)()
        for i, flags in enumerate((0, KEYEVENTF_KEYUP)):
            inputs[i].type = INPUT_KEYBOARD
            inputs[i].u.ki.wVk = vk
            inputs[i].u.ki.wScan = 0
            inputs[i].u.ki.dwFlags = flags
            inputs[i].u.ki.time = 0
            inputs[i].u.ki.dwExtraInfo = None
        sent = user32.SendInput(2, ctypes.byref(inputs), ctypes.sizeof(_INPUT))
        if sent == 2:
            return True
        log.debug("SendInput 返回 %s, LastError=%s", sent, ctypes.get_last_error())
        # 退回旧接口，它在部分受限环境下仍可用
        user32.keybd_event(vk, 0, 0, None)
        user32.keybd_event(vk, 0, KEYEVENTF_KEYUP, None)
        return True
    except Exception as exc:
        log.debug("发送媒体键失败: %r", exc)
        return False


def _media_command(appcommand: int, vk: int) -> bool:
    """发送一条媒体控制指令。

    顺序**先全局媒体键、后窗口消息**，理由是：
      * 全局媒体键走的是系统输入链，等价于你真的按了键盘上的媒体键 ——
        用户实测物理媒体键对网易云有效，所以这条最可能可用。
      * 窗口消息（WM_APPCOMMAND）只能"送达"，无法确认对方是否处理；
        早先把它放第一位并当作成功，导致功能完全失效还查不出原因。

    返回 True 表示"至少一条通路被发出去了"（不代表对方一定响应）。
    """
    sent_key = _send_media_key(vk)
    if sent_key:
        return True
    return _send_appcommand(appcommand)


def _media_command_appcommand_first(appcommand: int, vk: int) -> bool:
    """备选顺序：先窗口消息（适合媒体键被系统拦截的环境）。"""
    if _send_appcommand(appcommand):
        return True
    return _send_media_key(vk)


def media_play_pause() -> bool:
    return _media_command(APPCOMMAND_MEDIA_PLAY_PAUSE, VK_MEDIA_PLAY_PAUSE)


def media_next() -> bool:
    return _media_command(APPCOMMAND_MEDIA_NEXTTRACK, VK_MEDIA_NEXT_TRACK)


def media_prev() -> bool:
    return _media_command(APPCOMMAND_MEDIA_PREVIOUSTRACK, VK_MEDIA_PREV_TRACK)


def find_child_pids(parent_pids: list[int]) -> set[int]:
    """找出这些进程的子进程。

    为什么需要：网易云是 CEF 应用，音频与媒体键处理可能在渲染子进程里，
    顶层窗口只属于主进程。做窗口/进程诊断时要把子进程一起纳入。

    实现用 CreateToolhelp32Snapshot 遍历进程树。
    注意：不能依赖 tasklist/wmic —— 受限环境下它们对 Python 不可见。
    """
    parent_map = {pid: parent_pid for pid, parent_pid, _ in _iter_processes()}

    # 一层层往下收集
    wanted = set(parent_pids)
    children: set[int] = set()
    changed = True
    while changed:
        changed = False
        for pid, ppid in parent_map.items():
            if ppid in wanted and pid not in children:
                children.add(pid)
                wanted.add(pid)
                changed = True
    return children


def media_stop() -> bool:
    return _send_appcommand(APPCOMMAND_MEDIA_STOP)


def has_interactive_shell() -> bool:
    return bool(user32.GetShellWindow())


def can_activate_netease_from_foreground() -> bool:
    """A playback hotkey may open the player from its own UI or the desktop."""
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return False
    if hwnd == user32.GetShellWindow():
        return True
    pid = wt.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value == os.getpid() or pid.value in netease_pids()


def _process_session(pid: int) -> int | None:
    session = wt.DWORD()
    if kernel32.ProcessIdToSessionId(pid, ctypes.byref(session)):
        return session.value
    return None


def interactive_netease_pids() -> set[int]:
    session = _process_session(os.getpid())
    if session is None:
        return set()
    return {pid for pid in netease_pids() if _process_session(pid) == session}


def netease_player_windows(pids: set[int]) -> list[ClientWindow]:
    """Find real player windows, including those minimized to the tray."""
    if not pids:
        return []
    classes = ("Chrome_WidgetWin_1", NETEASE_WINDOW_CLASS, MINI_PLAYER_CLASS)
    found = []
    for window in _enum_windows(classes=classes):
        if window.pid not in pids:
            continue
        minimized = bool(user32.IsIconic(window.hwnd))
        rect = wt.RECT()
        if not user32.GetWindowRect(window.hwnd, ctypes.byref(rect)):
            continue
        min_height = 24 if window.cls == MINI_PLAYER_CLASS else 64
        if not minimized and (rect.right - rect.left < 100 or
                              rect.bottom - rect.top < min_height):
            continue
        window.visible = window.visible and not minimized
        found.append(window)
    return sorted(found, key=lambda w: (not w.visible, w.cls == MINI_PLAYER_CLASS))


def netease_playback_hwnds() -> list[int]:
    """Get real player windows and their CEF accessibility providers."""
    pids = interactive_netease_pids()
    if not pids:
        return []
    players = netease_player_windows(pids)
    visible = [w.hwnd for w in players if w.visible]
    hidden = [w.hwnd for w in players if not w.visible]
    renderers = []

    def visit(hwnd, _lparam):
        if _class_name(hwnd) != "Chrome_RenderWidgetHostHWND":
            return True
        pid = wt.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        rect = wt.RECT()
        if (pid.value in pids and user32.GetWindowRect(hwnd, ctypes.byref(rect))
                and rect.right > rect.left and rect.bottom > rect.top):
            renderers.append(hwnd)
        return True

    # When minimized, CEF can move its renderer under a hidden Chromium host
    # outside the normal player window. Include those hosts for this lookup.
    hosts = _enum_windows(classes=("Chrome_WidgetWin_0", "Chrome_WidgetWin_1",
                                   NETEASE_WINDOW_CLASS, MINI_PLAYER_CLASS))
    callback = EnumWindowsProc(visit)
    for host in hosts:
        if host.pid in pids:
            user32.EnumChildWindows(host.hwnd, callback, 0)
    return list(dict.fromkeys(visible + renderers + hidden))


def show_netease_window(window: ClientWindow) -> None:
    if not window.visible:
        user32.ShowWindowAsync(window.hwnd, 9)  # SW_RESTORE
    user32.SetForegroundWindow(window.hwnd)


def _process_image(handle: int) -> str | None:
    size = wt.DWORD(32768)
    buf = ctypes.create_unicode_buffer(size.value)
    if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
        return buf.value or None
    return None


def _filetime_ticks(value: wt.FILETIME) -> int:
    return (value.dwHighDateTime << 32) | value.dwLowDateTime


def close_stalled_netease(exe: str, pids: set[int]) -> bool:
    """Close only the verified, windowless instance from this desktop."""
    if not pids or not has_interactive_shell():
        return False
    handles = {}
    expected = os.path.normcase(os.path.realpath(exe))
    try:
        now = wt.FILETIME()
        kernel32.GetSystemTimeAsFileTime(ctypes.byref(now))
        for pid in pids:
            # QUERY_LIMITED_INFORMATION | SYNCHRONIZE | TERMINATE
            handle = kernel32.OpenProcess(0x00101001, False, pid)
            if not handle:
                log.warning("无法检查或关闭网易云进程 %d（Windows %d）", pid, ctypes.get_last_error())
                return False
            handles[pid] = handle
            path = _process_image(handle)
            if not path or os.path.normcase(os.path.realpath(path)) != expected:
                return False
            created, exited, kernel, user = wt.FILETIME(), wt.FILETIME(), wt.FILETIME(), wt.FILETIME()
            if not kernel32.GetProcessTimes(handle, ctypes.byref(created),
                                           ctypes.byref(exited), ctypes.byref(kernel),
                                           ctypes.byref(user)):
                return False
            if _filetime_ticks(now) - _filetime_ticks(created) < 100_000_000:
                return False
        if (not has_interactive_shell() or interactive_netease_pids() != pids
                or netease_player_windows(pids)):
            return False
        for pid, handle in handles.items():
            if not kernel32.TerminateProcess(handle, 1) and kernel32.WaitForSingleObject(handle, 0) != 0:
                log.warning("关闭无窗口的网易云进程 %d 失败", pid)
                return False
        return all(kernel32.WaitForSingleObject(handle, 2000) == 0 for handle in handles.values())
    finally:
        for handle in handles.values():
            kernel32.CloseHandle(handle)


def _exe_path_of_process(pid: int) -> str | None:
    """用进程内 API 取某个进程的可执行文件路径。

    **不要用 subprocess 调 PowerShell 来取**：光启动 PowerShell 就要
    1.5 秒（实测），而设置面板打开时会调这个函数两次，
    于是"打开设置要 3 秒多、期间界面像卡住"。这里用
    QueryFullProcessImageNameW，耗时在微秒级。
    """
    h = kernel32.OpenProcess(0x1000, False, pid)
    if not h:
        return None
    try:
        return _process_image(h)
    finally:
        kernel32.CloseHandle(h)


def find_process_paths(name: str) -> list[str]:
    """列出所有名为 name 的进程的可执行文件路径（不区分大小写）。

    用 Toolhelp32 快照枚举 + QueryFullProcessImageNameW，
    全程在进程内完成，没有子进程开销。
    """
    out: list[str] = []
    target = name.lower()
    for pid, _, process_name in _iter_processes():
        if process_name.lower() == target:
            path = _exe_path_of_process(pid)
            if path:
                out.append(path)
    return out


def _client_candidate(value, *, icon: bool = False) -> str | None:
    """Accept a local install folder or executable, never a shell command."""
    if not isinstance(value, (str, os.PathLike)):
        return None
    raw = str(value).strip()
    if icon:
        # DisplayIcon may end with a resource index. A comma inside the path is valid.
        raw = re.sub(r",\s*[+-]?\d+$", "", raw).strip()
    raw = os.path.expandvars(raw.strip('"'))
    if not raw or '\x00' in raw or '"' in raw:
        return None
    path = Path(raw)
    if not path.is_absolute() or path.drive.startswith("\\\\"):
        return None
    if icon:
        path = path.parent
    if path.name.casefold() == NETEASE_PROCESS:
        candidates = (path,)
    else:
        candidates = (path / NETEASE_PROCESS, path / "CloudMusic" / NETEASE_PROCESS)
    for candidate in candidates:
        try:
            if candidate.is_file():
                return str(candidate)
        except (OSError, ValueError):
            continue
    return None


def find_netease_exe(*hints: str) -> str | None:
    """定位 cloudmusic.exe：先用手动配置，再查进程，最后查注册表。"""
    for hint in hints:
        if exe := _client_candidate(hint):
            return exe

    # Called only on launch/recovery. Do not keep a stale or empty process list
    # when a user installs, moves or starts the player after opening the overlay.
    try:
        for path in find_process_paths(NETEASE_PROCESS):
            if exe := _client_candidate(path):
                return exe
    except OSError:
        pass

    # 注册表卸载信息
    try:
        import winreg
        for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            app_key = r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\cloudmusic.exe"
            for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
                try:
                    with winreg.OpenKey(root, app_key, access=winreg.KEY_READ | view) as k:
                        registered = winreg.QueryValueEx(k, "")[0]
                        if exe := _client_candidate(registered):
                            return exe
                except OSError:
                    continue
            for sub in (r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall",
                        r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"):
                try:
                    with winreg.OpenKey(root, sub) as k:
                        for i in range(winreg.QueryInfoKey(k)[0]):
                            try:
                                name = winreg.EnumKey(k, i)
                                with winreg.OpenKey(k, name) as sk:
                                    disp = winreg.QueryValueEx(sk, "DisplayName")[0]
                                    label = "".join(str(disp).casefold().split())
                                    if "网易云" in label or "cloudmusic" in label:
                                        for field in ("InstallLocation", "DisplayIcon"):
                                            try:
                                                value = winreg.QueryValueEx(sk, field)[0]
                                            except OSError:
                                                continue
                                            if exe := _client_candidate(value, icon=field == "DisplayIcon"):
                                                return exe
                            except OSError:
                                continue
                except OSError:
                    continue
    except (ImportError, OSError):
        pass

    # Common per-user and machine-wide installs. Probe only known paths.
    bases = [Path(os.environ[key]) for key in
             ("LOCALAPPDATA", "ProgramFiles", "ProgramFiles(x86)", "ProgramW6432")
             if os.environ.get(key)]
    if local := os.getenv("LOCALAPPDATA"):
        bases.append(Path(local) / "Programs")
    for base in dict.fromkeys(bases):
        for folder in (base / "NetEase" / "CloudMusic", base / "CloudMusic"):
            if exe := _client_candidate(folder):
                return exe
    # Only search fixed local volumes, never wake removable or network drives.
    try:
        drives = getattr(os, "listdrives", lambda: [])()
    except OSError:
        return None
    for drive in drives:
        if kernel32.GetDriveTypeW(ctypes.c_wchar_p(drive)) != 3:
            continue
        root = Path(drive)
        for folder in ("网易云音乐", "CloudMusic", "NetEase/CloudMusic",
                       "Program Files/NetEase/CloudMusic", "Program Files (x86)/NetEase/CloudMusic"):
            if exe := _client_candidate(root / folder):
                return exe
    return None


# ---------------------------------------------------------------- 全屏检测
def is_fullscreen_foreground() -> bool:
    """前台窗口是否全屏（用于在其上自动隐藏悬浮窗）。"""
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return False
    rect = wt.RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return False
    sw = user32.GetSystemMetrics(0)
    sh = user32.GetSystemMetrics(1)
    return rect.left <= 0 and rect.top <= 0 and rect.right >= sw and rect.bottom >= sh


# ---------------------------------------------------------------- 音频会话
# 用 Windows Core Audio 的会话峰值表判断「指定进程此刻是否在出声」。
#
# 为什么需要它：读不到网易云的播放进度（它没注册系统媒体会话 SMTC），
# 歌词位置只能靠虚拟时钟推算。有了这个信号，就能在它真的暂停时把时钟冻住，
# 而不是继续空转 —— 这是目前能拿到的最高性价比的精度提升手段。
#
# 注意 IMMDeviceEnumerator 的 IID 在部分系统上 CoCreateInstance 会失败，
# 所以先试 CoCreateInstance，失败再用 MMDevApi.dll 的 DllGetClassObject。
_IID_IAudioSessionManager2 = "{77AA20B6-0CE4-4BD2-8A4F-2A5E4E5CE0A3}"
_IID_IAudioMeterInformation = "{C02216F6-A5B6-4B5C-8A1B-8E5C6B1A1A1A}"
_CLSID_MMDeviceEnumerator = "{BCDE0395-E52F-467C-8E3D-C4579291692E}"
_IID_IMMDeviceEnumerator = "{A9564AA7-A2ED-4BDC-A28C-1D9E9A1B7C9A}"
_IID_IClassFactory = "{00000001-0000-0000-C000-000000000046}"

_audio_state = {"ok": None, "warned": False}


class _GUID(ctypes.Structure):
    _fields_ = [("d1", wt.DWORD), ("d2", ctypes.c_ushort), ("d3", ctypes.c_ushort),
                ("d4", ctypes.c_ubyte * 8)]


def _guid(s: str) -> "_GUID":
    g = _GUID()
    ole32 = ctypes.WinDLL("ole32")
    ole32.CLSIDFromString.argtypes = [wt.LPCWSTR, ctypes.POINTER(_GUID)]
    ole32.CLSIDFromString.restype = ctypes.c_long
    if ole32.CLSIDFromString(s, ctypes.byref(g)) < 0:
        raise OSError("bad guid " + s)
    return g


def _vt(ptr, idx, restype, *argtypes):
    """取 COM 接口 vtable 里第 idx 个函数。"""
    vtbl = ctypes.cast(ptr, ctypes.POINTER(ctypes.c_void_p))[0]
    fn = ctypes.cast(vtbl, ctypes.POINTER(ctypes.c_void_p))[idx]
    return ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(fn)


def _open_session_manager():
    """拿到 IAudioSessionManager2 指针；失败返回 None。"""
    ole32 = ctypes.WinDLL("ole32")
    ole32.CoCreateInstance.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wt.DWORD,
                                       ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    ole32.CoCreateInstance.restype = ctypes.c_long

    clsid = _guid(_CLSID_MMDeviceEnumerator)
    iid_enum = _guid(_IID_IMMDeviceEnumerator)
    iid_mgr = _guid(_IID_IAudioSessionManager2)

    enum = ctypes.c_void_p()
    hr = ole32.CoCreateInstance(ctypes.byref(clsid), None, 0x17,
                                ctypes.byref(iid_enum), ctypes.byref(enum))
    if hr < 0 or not enum:
        # 退回 DllGetClassObject
        try:
            mmdev = ctypes.WinDLL("MMDevApi.dll")
            get_cls = mmdev.DllGetClassObject
            get_cls.argtypes = [ctypes.c_void_p, ctypes.c_void_p,
                                ctypes.POINTER(ctypes.c_void_p)]
            get_cls.restype = ctypes.c_long
            factory = ctypes.c_void_p()
            if get_cls(ctypes.byref(clsid), ctypes.byref(_guid(_IID_IClassFactory)),
                       ctypes.byref(factory)) < 0 or not factory:
                return None
            hr = _vt(factory, 3, ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p,
                     ctypes.POINTER(ctypes.c_void_p))(
                factory, None, ctypes.byref(iid_enum), ctypes.byref(enum))
            if hr < 0 or not enum:
                return None
        except Exception:
            return None

    dev = ctypes.c_void_p()
    # IMMDeviceEnumerator::GetDefaultAudioEndpoint(eRender=0, eConsole=0) 槽位 4
    if _vt(enum, 4, ctypes.c_long, ctypes.c_int, ctypes.c_int,
           ctypes.POINTER(ctypes.c_void_p))(enum, 0, 0, ctypes.byref(dev)) < 0 or not dev:
        return None

    mgr = ctypes.c_void_p()
    # IMMDevice::Activate 槽位 3
    if _vt(dev, 3, ctypes.c_long, ctypes.c_void_p, wt.DWORD, ctypes.c_void_p,
           ctypes.POINTER(ctypes.c_void_p))(
            dev, ctypes.byref(iid_mgr), 1, None, ctypes.byref(mgr)) < 0 or not mgr:
        return None
    return mgr


def audio_peak_for_pids(pids: set[int]) -> float | None:
    """返回给定进程集合中最大的音频峰值（0.0~1.0）。

    None 表示这套接口在本机不可用（调用方应当退回到"不做播放状态判断"）。
    """
    if _audio_state["ok"] is False:
        return None
    try:
        ole32 = ctypes.WinDLL("ole32")
        ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wt.DWORD]
        ole32.CoInitializeEx.restype = ctypes.c_long
        ole32.CoInitializeEx(None, 2)

        mgr = _open_session_manager()
        if not mgr:
            _audio_state["ok"] = False
            if not _audio_state["warned"]:
                log.info("音频会话接口不可用，播放状态判断将跳过（不影响其它功能）")
                _audio_state["warned"] = True
            return None

        iid_meter = ctypes.byref(_guid(_IID_IAudioMeterInformation))

        sess_enum = ctypes.c_void_p()
        # IAudioSessionManager2::GetSessionEnumerator 槽位 3
        if _vt(mgr, 3, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))(
                mgr, ctypes.byref(sess_enum)) < 0 or not sess_enum:
            _audio_state["ok"] = False
            return None

        count = ctypes.c_int()
        _vt(sess_enum, 3, ctypes.c_long, ctypes.POINTER(ctypes.c_int))(
            sess_enum, ctypes.byref(count))

        best = 0.0
        for i in range(max(0, min(count.value, 128))):
            sess = ctypes.c_void_p()
            # IAudioSessionEnumerator::GetSession 槽位 4
            if _vt(sess_enum, 4, ctypes.c_long, ctypes.c_int,
                   ctypes.POINTER(ctypes.c_void_p))(sess_enum, i, ctypes.byref(sess)) < 0:
                continue
            try:
                pid = wt.DWORD()
                # IAudioSessionControl2::GetProcessId 槽位 13
                if _vt(sess, 13, ctypes.c_long, ctypes.POINTER(wt.DWORD))(
                        sess, ctypes.byref(pid)) < 0:
                    continue
                if pid.value not in pids:
                    continue
                meter = ctypes.c_void_p()
                # IUnknown::QueryInterface 槽位 0
                if _vt(sess, 0, ctypes.c_long, ctypes.c_void_p,
                       ctypes.POINTER(ctypes.c_void_p))(
                        sess, iid_meter, ctypes.byref(meter)) < 0 or not meter:
                    continue
                pk = ctypes.c_float()
                # IAudioMeterInformation::GetPeakValue 槽位 3
                if _vt(meter, 3, ctypes.c_long, ctypes.POINTER(ctypes.c_float))(
                        meter, ctypes.byref(pk)) >= 0:
                    if pk.value > best:
                        best = float(pk.value)
                _vt(meter, 2, ctypes.c_ulong)(meter)   # Release
            finally:
                _vt(sess, 2, ctypes.c_ulong)(sess)     # Release

        _audio_state["ok"] = True
        return best
    except Exception as exc:
        _audio_state["ok"] = False
        if not _audio_state["warned"]:
            log.info("读取音频会话失败(%r)，播放状态判断将跳过", exc)
            _audio_state["warned"] = True
        return None


# ---------------------------------------------------------------- 开机自启
_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
_RUN_VALUE = "NeteaseFloat"


def _startup_command() -> str:
    """开机自启要执行的命令行。打包后是 exe 自身，开发态是 pythonw + 入口。"""
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}" --minimized'
    entry = _dev_entry_point()
    return f'"{sys.executable}" -I -B -X utf8 "{entry}" --minimized'


def _dev_entry_point() -> str:
    return str(Path(__file__).resolve().parent.parent / "main.py")


def autostart_enabled() -> bool:
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY) as k:
            val, _ = winreg.QueryValueEx(k, _RUN_VALUE)
            return bool(val)
    except OSError:
        return False
    except Exception:
        return False


def set_autostart(enabled: bool) -> bool:
    try:
        import winreg
        if enabled:
            # A fresh user profile may have no Run key yet.
            with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, _RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
                winreg.SetValueEx(k, _RUN_VALUE, 0, winreg.REG_SZ, _startup_command())
        else:
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
                    winreg.DeleteValue(k, _RUN_VALUE)
            except FileNotFoundError:
                pass
        return True
    except Exception as exc:
        log.warning("设置开机自启失败: %r", exc)
        return False
