"""向网易云发送播放控制指令。

两条通路（用户在设置里选，或让程序自动挑一条可用的）
====================================================
A. 网易云自身的全局快捷键
   在网易云「设置 → 快捷键」里可以设。默认是
     播放/暂停 = Ctrl + /
     上一首   = （空）
     下一首   = Alt + /
   走 RegisterHotKey，**只影响网易云**，不会误控其他播放器。

B. 系统媒体快捷键
   等价于键盘上的媒体键。需要在网易云里打开
   「使用系统媒体快捷键」，否则它不会响应。
   缺点是系统内所有播放器都可能收到。

实测结论（2026-10，本机）
------------------------
两条通路**都可用**，前提是：
  * 网易云已开启「使用系统媒体快捷键」（通路 B）
  * 本程序与网易云权限对等（同为管理员，或同为普通用户）
    —— 权限不等时输入注入会被 UIPI 拦下

早先得出"注入无效"的结论，是因为当时网易云那两个选项都没开，
相当于在测一个未启用的功能。教训：先确认被测功能确实处于启用状态。
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import logging
import queue
import threading
import time

log = logging.getLogger(__name__)

user32 = ctypes.WinDLL("user32", use_last_error=True)

# ---- SendInput 结构（x64 下 INPUT 必须是 40 字节，早先写成 32 字节导致
#      ERROR_INVALID_PARAMETER，这里保持完整联合体定义）----
INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_EXTENDEDKEY = 0x0001

VK_CONTROL = 0x11
VK_SHIFT = 0x10
VK_MENU = 0x12          # Alt
VK_LWIN = 0x5B

# 左右分开的具体键位。
# **低级键盘钩子送来的是这些，而不是上面的通用码** ——
# 实测钩子收到的是 0xA3(VK_RCONTROL) / 0xA2(VK_LCONTROL) /
# 0xA4(VK_LMENU) / 0xA5(VK_RMENU)，若只匹配 0x11/0x12 会永远匹配不上，
# 表现为"钩子看不到 Ctrl+/"（其实看到了，是判据写错）。这里踩过。
VK_LCONTROL = 0xA2
VK_RCONTROL = 0xA3
VK_LMENU = 0xA4
VK_RMENU = 0xA5
VK_LSHIFT = 0xA0
VK_RSHIFT = 0xA1

# 判断"按下了某个修饰键"时的等价集合
CTRL_VKS = {VK_CONTROL, VK_LCONTROL, VK_RCONTROL}
ALT_VKS = {VK_MENU, VK_LMENU, VK_RMENU}
SHIFT_VKS = {VK_SHIFT, VK_LSHIFT, VK_RSHIFT}
WIN_VKS = {VK_LWIN, 0x5C}

# 所有修饰键的并集：用于"清理已经松开的键"时快速筛选
_ALL_MODIFIER_VKS = CTRL_VKS | ALT_VKS | SHIFT_VKS | WIN_VKS

user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
user32.GetAsyncKeyState.restype = ctypes.c_short

VK_MEDIA_NEXT_TRACK = 0xB0
VK_MEDIA_PREV_TRACK = 0xB1
VK_MEDIA_STOP = 0xB2
VK_MEDIA_PLAY_PAUSE = 0xB3
_MEDIA_KEY_HINT = object()
_STOP_LISTENER = object()
_OWN_INPUT_TAG = 0x4E464B59


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wt.WORD), ("wScan", wt.WORD), ("dwFlags", wt.DWORD),
                ("time", wt.DWORD),
                ("dwExtraInfo", ctypes.c_size_t)]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", ctypes.c_long), ("dy", ctypes.c_long),
                ("mouseData", wt.DWORD), ("dwFlags", wt.DWORD),
                ("time", wt.DWORD),
                ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong))]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", wt.DWORD), ("wParamL", wt.WORD), ("wParamH", wt.WORD)]


class _INPUTunion(ctypes.Union):
    _fields_ = [("ki", KEYBDINPUT), ("mi", MOUSEINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", wt.DWORD), ("u", _INPUTunion)]


user32.SendInput.argtypes = [wt.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
user32.SendInput.restype = wt.UINT
user32.RegisterHotKey.argtypes = [wt.HWND, ctypes.c_int, wt.UINT, wt.UINT]
user32.RegisterHotKey.restype = wt.BOOL
user32.UnregisterHotKey.argtypes = [wt.HWND, ctypes.c_int]
user32.UnregisterHotKey.restype = wt.BOOL

# 键盘钩子相关（HotkeyListener 用）
user32.SetWindowsHookExW.argtypes = [ctypes.c_int, ctypes.c_void_p,
                                     wt.HINSTANCE, wt.DWORD]
user32.SetWindowsHookExW.restype = wt.HHOOK
user32.CallNextHookEx.argtypes = [wt.HHOOK, ctypes.c_int, wt.WPARAM, wt.LPARAM]
user32.CallNextHookEx.restype = ctypes.c_ssize_t
user32.UnhookWindowsHookEx.argtypes = [wt.HHOOK]
user32.UnhookWindowsHookEx.restype = wt.BOOL
user32.GetMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT]
user32.GetMessageW.restype = ctypes.c_int
user32.PeekMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT, wt.UINT]
user32.PeekMessageW.restype = wt.BOOL
user32.TranslateMessage.argtypes = [ctypes.POINTER(wt.MSG)]
user32.DispatchMessageW.argtypes = [ctypes.POINTER(wt.MSG)]

# RegisterHotKey 的修饰键标志
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000

# 不修改注册表的注册标志
MOD_NOREPEAT_SAFE = MOD_NOREPEAT


def _send_events(events: list[tuple[int, int]]) -> tuple[int, int]:
    """发送一组按键事件。events = [(虚拟键, 标志), ...]。

    返回 (实际发送数, LastError)。数量不等于 len(events) 说明被拦。
    """
    n = len(events)
    if n == 0:
        return 0, 0
    arr = (INPUT * n)()
    for i, (vk, flags) in enumerate(events):
        arr[i].type = INPUT_KEYBOARD
        arr[i].u.ki.wVk = vk
        arr[i].u.ki.wScan = 0
        arr[i].u.ki.dwFlags = flags
        arr[i].u.ki.time = 0
        arr[i].u.ki.dwExtraInfo = _OWN_INPUT_TAG
    ctypes.set_last_error(0)
    sent = user32.SendInput(n, arr, ctypes.sizeof(INPUT))
    return int(sent), ctypes.get_last_error()


def _send_media_events(vk: int) -> int:
    sent, err = _send_events([(vk, 0), (vk, KEYEVENTF_KEYUP)])
    if sent != 2:
        log.info("媒体键注入失败：只发送 %d/2 个事件，LastError=%s", sent, err)
    return sent


def send_media_key(vk: int) -> bool:
    """发送一个系统媒体键。"""
    return _send_media_events(vk) == 2


def send_combo(mods: int, key: int) -> bool:
    return _try_send_combo(mods, key) is True


def _try_send_combo(mods: int, key: int) -> bool | None:
    """通路 A：发送「修饰键 + 某键」的组合（用于网易云全局快捷键）。

    注意要把**所有**修饰键都真的按住 —— 早先只取了其中一个
    （Ctrl+Alt+L 会变成只按 Ctrl），组合就不对了。
    发送顺序：按下全部修饰键 -> 敲主键 -> 逆序松开。
    """
    mod_vks: list[int] = []
    if mods & MOD_CONTROL:
        mod_vks.append(VK_CONTROL)
    if mods & MOD_ALT:
        mod_vks.append(VK_MENU)
    if mods & MOD_SHIFT:
        mod_vks.append(VK_SHIFT)
    if mods & MOD_WIN:
        mod_vks.append(VK_LWIN)

    events: list[tuple[int, int]] = [(vk, 0) for vk in mod_vks]
    events.append((key, 0))
    events.append((key, KEYEVENTF_KEYUP))
    events.extend((vk, KEYEVENTF_KEYUP) for vk in reversed(mod_vks))

    sent, err = _send_events(events)
    if sent != len(events):
        log.info("组合键注入失败：只发送 %d/%d 个事件，LastError=%s",
                 sent, len(events), err)
        return None if sent else False
    return True


# ---------------------------------------------------------------- 键名解析
MOD_NAMES = {
    "ctrl": MOD_CONTROL, "control": MOD_CONTROL,
    "alt": MOD_ALT, "shift": MOD_SHIFT, "win": MOD_WIN,
}

_VK_BY_NAME = {
    "/": 0xBF, "?": 0xBF, "slash": 0xBF,
    ";": 0xBA, "'": 0xDE, ",": 0xBC, ".": 0xBE, "-": 0xBD, "=": 0xBB,
    "`": 0xC0, "[": 0xDB, "]": 0xDD, "\\": 0xDC,
    "space": 0x20, "tab": 0x09, "enter": 0x0D, "esc": 0x1B,
    "insert": 0x2D, "delete": 0x2E, "home": 0x24, "end": 0x23,
    "pageup": 0x21, "pagedown": 0x22,
    # 别名：网易云界面里显示的就是 PgUp / PgDn。
    # 不加这两个别名的话，用户照着界面填 "PgUp" 会解析失败而**静默失效**
    # （设置看起来是填好的，但按键毫无反应，极难排查）。
    "pgup": 0x21, "pgdn": 0x22, "prior": 0x21, "next": 0x22,
    "page_up": 0x21, "page_down": 0x22,
    "ins": 0x2D, "del": 0x2E,
    "return": 0x0D, "escape": 0x1B, "spacebar": 0x20,
    "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28,
    "f1": 0x70, "f2": 0x71, "f3": 0x72, "f4": 0x73, "f5": 0x74,
    "f6": 0x75, "f7": 0x76, "f8": 0x77, "f9": 0x78, "f10": 0x79,
    "f11": 0x7A, "f12": 0x7B,
}
for _c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
    _VK_BY_NAME[_c.lower()] = ord(_c)
for _d in "0123456789":
    _VK_BY_NAME[_d] = ord(_d)

# 常见简写/界面用词 -> 规范键名。用户在设置里往往照着别的软件界面打字，
# 例如网易云写的是 PgUp/PgDn，这里做一次归一化，避免"看起来填对了却没反应"。
_ALIASES = {
    "pageup": "pageup", "pgup": "pageup", "pg_up": "pageup",
    "pgu": "pageup", "prior": "pageup",
    "pagedown": "pagedown", "pgdn": "pagedown", "pg_dn": "pagedown",
    "pgdown": "pagedown", "next": "pagedown",
    "ins": "insert", "del": "delete", "esc": "esc", "escape": "esc",
    "return": "enter", "spacebar": "space", "spc": "space",
    "向上": "up", "向下": "down", "向左": "left", "向右": "right",
    "空格": "space",
}


def parse_combo(text: str, warn: bool = True) -> tuple[int, int] | None:
    """把 "Ctrl+/" 这样的字符串解析成 (修饰键标志, 虚拟键)。

    解析失败返回 None，并**记一条日志**（调用方通常应回退到其他通路）。
    特意让它出声而不是静默失败：设置里填了一个拼错的键名时，
    界面上看不出任何异样，但按键完全没反应 —— 这类问题极难排查。
    """
    if not text:
        return None
    raw = str(text)
    parts = [p.strip().lower() for p in raw.replace("＋", "+").split("+")]
    parts = [p for p in parts if p]
    if not parts:
        return None

    mods = 0
    key_name = None
    for p in parts:
        if p in MOD_NAMES:
            mods |= MOD_NAMES[p]
        else:
            key_name = p
    if key_name is None:
        if warn:
            log.info("快捷键 %r 只写了修饰键、没有主键，无法使用", raw)
        return None

    key_name = _ALIASES.get(key_name, key_name)
    vk = _VK_BY_NAME.get(key_name)
    if vk is None:
        # 单字符回退到 ASCII 大写
        if len(key_name) == 1:
            vk = ord(key_name.upper())
        else:
            if warn:
                log.info("快捷键 %r 里的键名 %r 无法识别（已忽略该键位）。"
                         "可用写法例如：End、PgUp、PgDn、Space、F9、/"
                         "、Ctrl+Alt+P", raw, key_name)
            return None
    return mods, vk


# ---------------------------------------------------------------- 统一入口
class Controller:
    """按设置把播放控制指令发给网易云。

    method 取值：
      "hotkey" —— 只发网易云全局快捷键（最干净，只影响网易云）
      "media"  —— 优先发送系统媒体键，输入未投递时尝试播放栏
      "both"   —— 优先 hotkey，未发送时退回 media
      "auto"   —— 优先 hotkey，配置缺失时退回 media
    """

    def __init__(self) -> None:
        self.last_result = ""

    def _hotkey(self, action: str) -> bool | None:
        from .config import CONFIG

        key = {
            "play": "behavior.hotkey_play",
            "next": "behavior.hotkey_next",
            "prev": "behavior.hotkey_prev",
        }.get(action)
        if not key:
            return False
        combo = parse_combo(CONFIG.get(key, ""))
        if combo is None:
            return False
        mods, vk = combo
        return _try_send_combo(mods, vk)

    def send(self, action: str, *, use_debugger: bool = True,
             keep_foreground: bool = False) -> bool:
        """发送一条控制指令。

        通路优先级（用户要求"把控制和识别方式换成调试通道"）：

          ① **网易云调试通道（CDP）** —— 首选。
             直接派发客户端自己的播放动作：不广播、不会被别的播放器
             抢走、也不依赖键盘焦点。`play` 仍是**切换**语义
             （先读当前状态再决定播放还是暂停），因为调用方都按
             "切换"使用它（见 `play_pause()`）。
          ② 旧通路（全局快捷键 / 系统媒体键）—— 仅在调试通道不可用时
             兜底（例如用户自己手动启动的网易云没开调试端口）。

        注意 "both" 模式下**不能两条都发** ——
        那样按一次会切换两次（暂停又播放），等于没反应。
        所以 both 的语义是"优先用 hotkey，失败时才退回 media"。
        """
        from .config import CONFIG

        # ---- ① 调试通道 ----
        if use_debugger and bool(CONFIG.get("behavior.ncm_enabled", True)):
            try:
                from . import ncm_boot, ncm_console, netease_state
                act = None
                # The state reader already retries CDP in the background.
                # Repeating its failed port probe here delays every track key.
                c = None
                if not isinstance(netease_state.source(), netease_state.UiaPlayState) and ncm_boot.port_open():
                    c = ncm_console.console()
                if c is not None and c.available():
                    act = {"pause": "pause", "next": "next", "prev": "previous"}.get(action)
                    if action == "play":
                        st = c.state()
                        if st and isinstance(st.get("playing"), bool):
                            act = "pause" if st["playing"] else "play"
            except Exception as exc:
                act = None
                log.debug("调试通道控制失败，回退旧通路: %r", exc)
            if act:
                try:
                    confirmed = c.control(act)
                except Exception as exc:
                    log.debug("调试通道指令结果未知: %r", exc)
                    confirmed = False
                self.last_result = f"{action} -> 调试通道" if confirmed else f"{action} -> 调试通道未确认"
                log.info("控制指令 %s (%s)", self.last_result, act)
                return bool(confirmed)

        method = str(CONFIG.get("behavior.control_method", "hotkey") or "hotkey")
        vk_media = {
            "play": VK_MEDIA_PLAY_PAUSE,
            "next": VK_MEDIA_NEXT_TRACK,
            "prev": VK_MEDIA_PREV_TRACK,
            "stop": VK_MEDIA_STOP,
        }.get(action, 0)

        ok = False
        if method in ("hotkey", "auto", "both"):
            ok = self._hotkey(action)
            if ok is None:
                self.last_result = f"{action} -> 全局快捷键仅部分发送"
                return False
            if ok:
                self.last_result = f"{action} -> 全局快捷键"
                log.info("控制指令 %s 已通过「网易云全局快捷键」发出", action)

        if not ok and vk_media and method in ("media", "auto", "both"):
            sent = _send_media_events(vk_media)
            if sent == 2:
                self.last_result = f"{action} -> 系统媒体键"
                log.info("控制指令 %s 已通过「系统媒体键」发出", action)
                return True
            if sent:
                self.last_result = f"{action} -> 系统媒体键仅部分发送"
                return False

            from .win32_api import can_activate_netease_from_foreground

            if keep_foreground and not can_activate_netease_from_foreground():
                self.last_result = f"{action} -> 媒体键未投递，当前窗口焦点受保护"
                log.info("控制指令 %s", self.last_result)
                return False
            if action in ("play", "next", "prev"):
                from .netease_state import MinibarResult, invoke_minibar
                options = {"keep_foreground": True} if keep_foreground else {}
                result = invoke_minibar(action, **options)
                if result is MinibarResult.INVOKED:
                    self.last_result = f"{action} -> 网易云播放栏"
                    log.info("控制指令 %s 已通过「网易云播放栏」发出", action)
                    return True
                if result is MinibarResult.UNCONFIRMED:
                    self.last_result = f"{action} -> 网易云播放栏未确认"
                    return False
                if result is MinibarResult.FOREGROUND_BLOCKED:
                    self.last_result = f"{action} -> 当前窗口焦点受保护"
                    return False

        if not ok:
            self.last_result = f"{action} -> 发送失败"
            log.info("控制指令 %s 两条通路都没发出去", action)
        return ok


def _mod_to_vk(mods: int) -> int:
    """取一个代表性的修饰键虚拟码（仅用于日志/诊断显示）。

    **不要用它来发送组合键** —— 它只返回其中一个修饰键，
    Ctrl+Alt+L 会变成只按 Ctrl。发送请用 send_combo(mods, vk)。
    """
    if mods & MOD_CONTROL:
        return VK_CONTROL
    if mods & MOD_ALT:
        return VK_MENU
    if mods & MOD_SHIFT:
        return VK_SHIFT
    if mods & MOD_WIN:
        return VK_LWIN
    return 0


# ---------------------------------------------------------------- 音频探测
# 用默认输出设备的音频电平判断"此刻有没有声音"。
#
# 为什么这里可以用、而引擎里不能用：
#   引擎当初想用它做**实时**播放/暂停判据，那确实不可靠（其他应用出声、
#   歌曲间隙静音都会干扰）。但这里只用在两个**低频、可容忍误差**的场合：
#     · 程序刚启动时，判断"网易云此刻到底在不在放"
#     · 用户按下播放/暂停快捷键之后，核实本次切换的方向对不对
#   这两处只需要一个粗略的"有声/无声"，误差影响远小于"状态完全相反"。
#
# 实测本机：安静时电平约 4e-10，出声时 0.1~0.6，区分度极高。
_AUDIO_LOUD = 0.0008


def audio_is_playing(pid: int | None = None,
                     window_s: float = 0.9) -> bool | None:
    """在 window_s 秒内采样默认输出设备电平，判断是否有声音在放。

    返回 True=有声 / False=无声 / None=拿不到电平信息。
    """
    from . import win32_api

    deadline = time.monotonic() + max(0.2, window_s)
    peak_max = 0.0
    got_any = False
    while time.monotonic() < deadline:
        # 重建后 win32_api 里没有 device_peak 了：拿不到电平就当未知，
        # 让调用方退回按内部状态判断，绝不要让这里抛异常。
        _peak = getattr(win32_api, "device_peak", None)
        if _peak is None:
            return None
        v = _peak()
        if v is not None:
            got_any = True
            peak_max = max(peak_max, v)
            if peak_max > _AUDIO_LOUD:
                return True
        time.sleep(0.06)
    if not got_any:
        return None
    return peak_max > _AUDIO_LOUD


_controller: Controller | None = None


def controller() -> Controller:
    global _controller
    if _controller is None:
        _controller = Controller()
    return _controller


# ---------------------------------------------------------------- 便捷函数
def play_pause(*, use_debugger: bool = True, keep_foreground: bool = False) -> bool:
    return controller().send("play", use_debugger=use_debugger, keep_foreground=keep_foreground)


def next_track() -> bool:
    return controller().send("next")


def prev_track() -> bool:
    return controller().send("prev")


# ---------------------------------------------------------------- 热键监听
class HotkeyListener:
    """优先用系统全局热键监听播放键，注册冲突时使用低级键盘钩子。

    注册与后备监听
    ------------------------
    网易云自己注册了 Ctrl+Alt+P / Ctrl+Alt+Left / Alt+/ 等系统热键，
    而 `RegisterHotKey` 是**独占注册**：同一个组合再注册会返回
    ERROR_HOTKEY_ALREADY_REGISTERED(1409)。实测三组快捷键、两种写法
    （带/不带 MOD_NOREPEAT）全部失败 —— 用户按这些键，程序一点反应都没有。

    可用组合和全局裸方向键优先 RegisterHotKey + MOD_NOREPEAT。
    被占用的组合退回 WH_KEYBOARD_LL；不保证能覆盖别的程序的拦截。

    实现要点
    --------
      · 钩子必须在**自己的线程里跑消息循环**（GetMessage），否则收不到回调
      · 回调里**只做匹配 + 塞队列**，绝不直接调业务代码 ——
        回调阻塞超过约 300ms 会被系统摘掉钩子
      · 工作线程执行播放指令；按键释放后才允许下一次触发
    """

    WH_KEYBOARD_LL = 13
    WM_KEYDOWN = 0x0100
    WM_SYSKEYDOWN = 0x0104
    VK_CONTROL = 0x11
    VK_MENU = 0x12
    VK_SHIFT = 0x10
    VK_LWIN = 0x5B

    # 兼容旧代码/旧测试引用的 id 常量
    HOTKEY_ID_PLAY = 0xB001
    HOTKEY_ID_NEXT = 0xB002
    HOTKEY_ID_PREV = 0xB003

    def __init__(self, hwnd: int = 0, on_action=None, is_active=None, *, on_media_key=None) -> None:
        # 兼容两种调用写法：HotkeyListener(hwnd, on_action) / HotkeyListener(on_action)
        if on_action is None and callable(hwnd):
            hwnd, on_action = 0, hwnd
        self.hwnd = int(hwnd or 0)
        self.on_action = on_action
        self._on_media_key = on_media_key
        self._media_key_down = False
        # 判断"现在是否应该响应裸方向键"（鼠标悬停 / 窗口激活）。
        # 传 None 表示不支持裸键（只认带修饰键的组合）。
        self.is_active = is_active
        self.registered: list[tuple[int, str]] = []   # 兼容旧字段（现在不用）
        self._combos: list[tuple[int, int, str, bool]] = []
        self._queue: queue.SimpleQueue = queue.SimpleQueue()
        self._stop = threading.Event()
        self._registered = threading.Event()
        self._thread: threading.Thread | None = None
        self._worker: threading.Thread | None = None
        self._thread_id = 0
        self._hook = None
        self._proc = None
        self._ok = False
        self._held_actions: set[int] = set()
        self._registered_keys = set()
        self._system_actions = {}
        self._mod_keys = None

    # ---------------------------------------------------------- 生命周期
    def start(self, *, wait: bool = True) -> int:
        """Start the message pump. The UI can return after scheduling registration."""
        if self.on_action is None:
            return 0
        if self._thread is not None and self._thread.is_alive():
            return 0 if self._stop.is_set() else len(self._combos)
        if self._worker is not None and self._worker.is_alive():
            return 0
        self._combos = self._load_combos()
        if not self._combos:
            log.info("没有配置本程序快捷键，跳过键盘钩子")
            return 0

        self._stop.clear()
        self._registered.clear()
        self._queue = queue.SimpleQueue()
        self._media_key_down = False
        self._held_actions.clear()
        self._worker = threading.Thread(target=self._worker_loop,
                                        name="nf-hotkey-work", daemon=True)
        self._thread = threading.Thread(target=self._registration_loop,
                                        name="nf-hotkey-hook", daemon=True)
        try:
            self._worker.start()
            self._thread.start()
        except RuntimeError:
            self.stop()
            log.exception("无法启动播放快捷键线程")
            return 0
        if not wait:
            return len(self._combos)
        self._registered.wait()
        return (len(self._combos) if self._hook else len(self._system_actions)) if self._ok else 0

    def _registration_loop(self) -> None:
        # On login the input desktop/registration can be temporarily
        # unavailable. A slow first attempt must not disable the listener.
        backoff = .5
        try:
            while not self._stop.is_set():
                try:
                    self._hook_loop()
                except Exception:
                    log.exception("播放快捷键监听中断")
                self._registered.set()
                if self._stop.wait(backoff):
                    return
                backoff = min(8., 2 * backoff)
        finally:
            self._registered.set()

    def stop(self) -> None:
        self._stop.set()
        self._queue.put((_STOP_LISTENER, 0))
        tid = self._thread_id
        if tid:
            try:
                ctypes.windll.user32.PostThreadMessageW(tid, 0x0012, 0, 0)  # WM_QUIT
            except Exception:
                pass
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=1.2)
        w = self._worker
        if w is not None and w.is_alive():
            w.join(timeout=1.2)
        if not t or not t.is_alive():
            self._thread = None
        if not w or not w.is_alive():
            self._worker = None

    # 旧名字，保持向后兼容
    def register(self) -> int:
        return self.start()

    def unregister(self) -> None:
        self.stop()

    # ---------------------------------------------------------- 内部
    def _load_combos(self) -> list[tuple[int, int, str, bool]]:
        """返回 (修饰键, 虚拟码, 动作, 是否只在悬停/激活时生效)。"""
        from .config import CONFIG
        if not CONFIG.get("behavior.own_hotkeys_enabled", True):
            return []
        bare_global = CONFIG.get("behavior.bare_arrows_global", True)
        out = []
        seen = set()
        for action, default in (("play", "Up"), ("prev", "Left"), ("next", "Right")):
            spec = CONFIG.get("behavior.own_hotkey_" + action, default)
            combo = parse_combo(spec) if spec else None
            if combo is None:
                continue
            if combo in seen:
                log.warning("重复的播放快捷键 %s，跳过绑定 %s", spec, action)
                continue
            seen.add(combo)
            mods, vk = combo
            hover = not bare_global and mods == 0 and vk in (0x25, 0x26, 0x27, 0x28)
            out.append((mods, vk, action, hover))
        return out

    @staticmethod
    def _output_combos() -> set[tuple[int, int]]:
        """Let the client receive forwarded combos even when they match our input."""
        from .config import CONFIG
        if CONFIG.get("behavior.control_method", "hotkey") not in ("hotkey", "auto", "both"):
            return set()
        return {combo for action in ("play", "next", "prev")
                if (combo := parse_combo(CONFIG.get("behavior.hotkey_" + action, ""),
                                         warn=False)) is not None}

    def _current_mods(self) -> int:
        if self._mod_keys is not None:
            keys = self._mod_keys
            return ((MOD_CONTROL if keys & {0x11,0xA2,0xA3} else 0)
                    | (MOD_ALT if keys & {0x12,0xA4,0xA5} else 0)
                    | (MOD_SHIFT if keys & {0x10,0xA0,0xA1} else 0)
                    | (MOD_WIN if keys & {0x5B,0x5C} else 0))
        u = ctypes.windll.user32
        mods = 0
        if u.GetAsyncKeyState(self.VK_CONTROL) & 0x8000:
            mods |= MOD_CONTROL
        if u.GetAsyncKeyState(self.VK_MENU) & 0x8000:
            mods |= MOD_ALT
        if u.GetAsyncKeyState(self.VK_SHIFT) & 0x8000:
            mods |= MOD_SHIFT
        if (u.GetAsyncKeyState(self.VK_LWIN) & 0x8000 or u.GetAsyncKeyState(0x5C) & 0x8000):
            mods |= MOD_WIN
        return mods

    def _hook_loop(self) -> None:
        class KBDLLHOOKSTRUCT(ctypes.Structure):
            _fields_ = [("vkCode", ctypes.c_ulong),
                        ("scanCode", ctypes.c_ulong),
                        ("flags", ctypes.c_ulong),
                        ("time", ctypes.c_ulong),
                        ("dwExtraInfo", ctypes.c_void_p)]

        LRESULT = ctypes.c_ssize_t
        HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int,
                                      ctypes.c_size_t, ctypes.c_ssize_t)

        def proc(n_code, w_param, l_param):
            handled = False
            try:
                if n_code == 0 and w_param in (self.WM_KEYDOWN, self.WM_SYSKEYDOWN, 0x101, 0x105):
                    kb = ctypes.cast(l_param, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                    vk = int(kb.vkCode)
                    down = w_param in (self.WM_KEYDOWN, self.WM_SYSKEYDOWN)
                    handled = self._handle_key_event(vk, down, int(kb.flags), kb.dwExtraInfo)
            except Exception:
                handled = False
            if handled:
                # **吞掉这个按键**：避免网易云那边也执行一次，
                # 导致"切换两次 = 看起来没反应"。
                return 1
            return user32.CallNextHookEx(None, n_code, w_param, l_param)

        try:
            msg = wt.MSG()
            # PostThreadMessage (including WM_QUIT) is valid only after the
            # owner has created its Windows message queue.
            user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)
            self._thread_id = ctypes.windll.kernel32.GetCurrentThreadId()
            if self._stop.is_set():
                return
            self._mod_keys = {vk for vk in (0xA0,0xA1,0xA2,0xA3,0xA4,0xA5,0x5B,0x5C)
                              if user32.GetAsyncKeyState(vk) & 0x8000}
            self._registered_keys.clear()
            self._system_actions.clear()
            forwarded = self._output_combos()
            for i,(mods,vk,action,hover) in enumerate(self._combos):
                # Only the fallback hook can let our tagged outbound input through.
                if hover or (mods, vk) in forwarded:
                    continue
                hotkey_id = 0x6000+i
                if user32.RegisterHotKey(None,hotkey_id,mods|0x4000,vk):
                    self._registered_keys.add((mods,vk))
                    self._system_actions[hotkey_id]=action
                else:
                    log.warning('全局快捷键被占用或系统拒绝，使用钩子兜底：mods=%s vk=%s',mods,vk)
            log.info('系统全局快捷键注册成功 %d 组',len(self._system_actions))
            self._proc = HOOKPROC(proc)
            self._hook = user32.SetWindowsHookExW(
                self.WH_KEYBOARD_LL, self._proc, None, 0)
            if not self._hook:
                log.info("SetWindowsHookExW 失败: %s", ctypes.get_last_error())
                if not self._system_actions:
                    return
            self._ok = True
            self._registered.set()
            log.info("播放快捷键就绪：系统注册 %d 个，后备监听 %d 个",
                     len(self._system_actions),
                     len(self._combos) - len(self._system_actions) if self._hook else 0)

            while not self._stop.is_set():
                r = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if r == 0 or r == -1:
                    break
                if msg.message == 0x0312 and int(msg.wParam) in self._system_actions:
                    self._queue.put((self._system_actions[int(msg.wParam)],time.monotonic()))
                    continue
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        except Exception as exc:
            log.info("键盘钩子线程异常: %r", exc)
        finally:
            self._ok = False
            for hotkey_id in self._system_actions:
                user32.UnregisterHotKey(None,hotkey_id)
            self._system_actions.clear()
            self._registered_keys.clear()
            self._mod_keys = None
            try:
                if self._hook:
                    user32.UnhookWindowsHookEx(self._hook)
            except Exception:
                pass
            self._hook = None
            self._proc = None
            self._thread_id = 0

    def _handle_key_event(self, vk: int, down: bool, flags: int, extra_info=0) -> bool:
        if flags & 0x10 and extra_info == _OWN_INPUT_TAG:
            return False
        if vk == VK_MEDIA_PLAY_PAUSE:
            # LLKHF_INJECTED / LLKHF_LOWER_IL_INJECTED. Our own fallback input
            # must never be mistaken for a second physical play/pause press.
            if self._on_media_key is not None and not flags & (0x10 | 0x02):
                if down and not self._media_key_down:
                    self._queue.put((_MEDIA_KEY_HINT, time.monotonic()))
                self._media_key_down = down
            return False  # Windows still chooses which player receives the key.
        if vk in _ALL_MODIFIER_VKS:
            if down:
                self._mod_keys.add(vk)
            else:
                self._mod_keys.discard(vk)
        if vk in self._held_actions:
            if not down:
                self._held_actions.discard(vk)
            return True
        if down and (self._current_mods(), vk) not in self._registered_keys:
            return self._on_key(vk)
        return False

    def _on_key(self, vk: int) -> bool:
        """回调里只做匹配与入队，绝不做耗时操作。命中返回 True。"""
        if not self._combos:
            return False
        mods = self._current_mods()
        for want_mods, want_vk, action, hover_only in self._combos:
            if vk != want_vk or mods != want_mods:
                continue
            if hover_only:
                # 裸方向键只在本程序"激活"（悬停/前台）时响应，
                # 否则会把整台电脑的方向键吞掉。
                try:
                    if not (self.is_active and self.is_active()):
                        continue
                except Exception:
                    continue
            # Only a physical release rearms the fallback. Long holds and
            # very fast deliberate taps have the same semantics as MOD_NOREPEAT.
            if vk not in self._held_actions:
                self._held_actions.add(vk)
                self._queue.put((action, time.monotonic()))
            return True
        return False

    def _worker_loop(self) -> None:
        while not self._stop.is_set():
            try:
                action, when = self._queue.get()
            except Exception:
                continue
            try:
                if action is _STOP_LISTENER or self._stop.is_set():
                    return
                if action is _MEDIA_KEY_HINT:
                    self._on_media_key(when)
                else:
                    self.on_action(action)
            except Exception as exc:
                log.info("快捷键回调失败(%s): %r", action, exc)

    def handle_message(self, msg_id: int) -> bool:
        """兼容旧接口：现在不用 WM_HOTKEY，返回 False。"""
        return False
