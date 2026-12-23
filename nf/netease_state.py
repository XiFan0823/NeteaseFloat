"""Read NetEase playback from CDP or the player's accessibility controls."""
from __future__ import annotations

import logging
import math
import threading
import time
from collections import deque
from enum import Enum, auto
from typing import Callable, NamedTuple

from .netease_audio_state import BackgroundPlayback, RenderSessions

log = logging.getLogger(__name__)

# 迷你播放条的播放按钮（网易云界面里唯一稳定带 AutomationId 的控件）
BTN_ID = "btn_pc_minibar_play"

# 读**缓存元素**的间隔。读一次只要 0~1ms，所以可以很快 ——
# 我们用高频读换取"一变化就发现"，开销可以忽略。
POLL_CACHED = 0.025

# Discover the exact button again after a renderer or accessibility tree change.
REFIND_COOLDOWN = 0.35
MISS_LIMIT = 3
MISS_POLL = 0.12
UIA_STATE_MAX_AGE = 1.0
NCM_STATE_MAX_AGE = 2.0
UIA_PROGRESS_POLL = 0.2
UIA_PROGRESS_MAX_AGE = 1.0


class UiaProgressSample(NamedTuple):
    name: str
    artist: str
    fraction: float
    step_at: float
    playing: bool


def _uia_client():
    import comtypes.client
    api = comtypes.client.GetModule("UIAutomationCore.dll")
    return comtypes.client.CreateObject(
        "{ff48dba4-60ef-4201-aa87-54103eef594e}", interface=api.IUIAutomation), api


def _minibar_buttons(uia, api):
    from . import win32_api
    condition = uia.CreatePropertyCondition(api.UIA_AutomationIdPropertyId, BTN_ID)
    for hwnd in win32_api.netease_playback_hwnds():
        try:
            root = uia.ElementFromHandle(hwnd)
            if not root:
                continue
            # Desktop 3.x places its minibar last. Limit the common lookup to
            # its immediate children so a long playlist never delays a key.
            try:
                footer = uia.ControlViewWalker.GetLastChildElement(root)
                button = footer.FindFirst(api.TreeScope_Children, condition) if footer else None
            except Exception:
                button = None
            if not button:
                button = root.FindFirst(api.TreeScope_Descendants, condition)
            if button:
                yield hwnd, button
        except Exception as exc:
            log.debug("网易云播放栏暂不可用: %r", exc)


class MinibarResult(Enum):
    UNAVAILABLE = auto()
    INVOKED = auto()
    UNCONFIRMED = auto()
    FOREGROUND_BLOCKED = auto()


def _invoke_minibar(uia, api, action, *, keep_foreground: bool = False) -> MinibarResult:
    from .win32_api import can_activate_netease_from_foreground

    for _, anchor in _minibar_buttons(uia, api):
        try:
            button = anchor
            if action == "prev":
                button = uia.ControlViewWalker.GetPreviousSiblingElement(anchor)
                names = ("pre", "previous", "上一首")
            elif action == "next":
                button = uia.ControlViewWalker.GetNextSiblingElement(anchor)
                names = ("next", "下一首")
            else:
                names = ("play", "pause", "播放", "暂停")
            if (not button or button.CurrentControlType != api.UIA_ButtonControlTypeId
                    or not button.CurrentIsEnabled or (button.CurrentName or "").strip().casefold() not in names):
                continue
            pattern = button.GetCurrentPattern(api.UIA_InvokePatternId)
            if not pattern:
                continue
            invoke = pattern.QueryInterface(api.IUIAutomationInvokePattern)
            if not invoke:
                continue
        except Exception:
            continue
        # The provider can time out after accepting an invocation. Preserve
        # one-shot dispatch even if another HWND exposes the same button.
        if keep_foreground and not can_activate_netease_from_foreground():
            return MinibarResult.FOREGROUND_BLOCKED
        try:
            invoke.Invoke()
            return MinibarResult.INVOKED
        except Exception as exc:
            log.info("网易云播放栏操作未获确认 (%s): %r", action, exc)
            return MinibarResult.UNCONFIRMED
    return MinibarResult.UNAVAILABLE


def invoke_minibar(action: str, *, keep_foreground: bool = False) -> MinibarResult:
    """Use this worker's COM apartment; only UNAVAILABLE permits another transport."""
    if action not in ("play", "prev", "next"):
        return MinibarResult.UNAVAILABLE
    try:
        import comtypes
        comtypes.CoInitialize()
        try:
            return _invoke_minibar(*_uia_client(), action, keep_foreground=keep_foreground)
        finally:
            try:
                comtypes.CoUninitialize()
            except Exception as exc:
                log.debug("释放播放控制的 COM 环境失败: %r", exc)
    except Exception as exc:
        log.debug("网易云播放栏操作不可用: %r", exc)
        return MinibarResult.UNAVAILABLE


class UiaPlayState:
    """后台读网易云播放状态；变化时回调。"""

    def __init__(self, on_change: Callable[[bool], None]) -> None:
        self._on_change = on_change
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._playing: bool | None = None
        self._ok = False
        self._miss = 0
        self._uia = None
        self._UIA = None
        self._hwnd = 0
        self._last_observed = float('-inf')
        self._el = None                   # 缓存的按钮元素（活引用）
        self._last_refind = 0.0
        self._last_error = ""
        self._progress_button = None
        self._progress_parts = None
        self._progress: tuple[UiaProgressSample, float] | None = None
        self._next_progress_find = 0.0
        self._audio = RenderSessions()
        self._background = BackgroundPlayback()
        self._render_live = False
        self._render_readable = False
        self._hidden_progress: tuple[UiaProgressSample, float] | None = None
        self._clock_only = None

    # ------------------------------------------------------------ 生命周期
    def start(self) -> bool:
        try:
            import comtypes  # noqa: F401
        except Exception as exc:
            self._last_error = f"UI Automation 不可用: {exc!r}"
            log.info("网易云状态读取不可用：%s", self._last_error)
            return False
        if self._stop.is_set():
            return False
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._run, daemon=True,
                                            name="nf-netease-state")
            self._thread.start()
        return True

    def close(self, *, timeout: float = 0.0) -> None:
        self._stop.set()
        thread = self._thread
        if timeout and thread is not None and thread is not threading.current_thread() and thread.is_alive():
            thread.join(timeout)

    @property
    def playing(self) -> bool | None:
        if (self._stop.is_set() or self.settling_audio_transition
                or time.monotonic() - self._last_observed > UIA_STATE_MAX_AGE):
            return None
        return self._playing

    @property
    def settling_audio_transition(self) -> bool:
        return not self._render_live and self._background.settling_audio_transition

    @property
    def background_sound_at(self) -> float:
        """Last audible NetEase sample while its progress display was unavailable."""
        return self._background.last_audible_at if not self._render_live else float("-inf")

    @property
    def background_transition(self) -> tuple[bool, float] | None:
        """First audio evidence of the confirmed edge, in monotonic seconds."""
        return self._background.transition if not self._render_live else None

    @property
    def background_hold_since(self) -> float | None:
        return self._background.hold_since if not self._render_live else None

    def progress_sample(self) -> UiaProgressSample | None:
        """Return the last validated minibar fill and its change time from memory."""
        reading = self.progress_observation()
        return reading[0] if reading is not None else None

    def progress_observation(self) -> tuple[UiaProgressSample, float] | None:
        """Include the last actual UIA read time, even when the fill stayed still."""
        cached = self._progress
        if (cached is None or self._stop.is_set()
                or time.monotonic() - cached[1] > UIA_PROGRESS_MAX_AGE):
            return None
        return cached

    # ------------------------------------------------------------ 实现
    def _ensure_uia(self) -> bool:
        if self._uia is not None:
            return True
        try:
            self._uia, self._UIA = _uia_client()
            return True
        except Exception as exc:
            self._last_error = repr(exc)
            return False

    @staticmethod
    def _valid(el) -> bool:
        """元素是否**真正可用**。

        ⚠️ 这里踩过一个让状态识别"有时候失效"的坑：
        comtypes 的 `FindFirst` 在**没找到**时不一定返回 None ——
        它可能返回一个 **ptr=0x0 的空指针对象**，而 Python 里
        `el is not None` 是 **True**。
        于是代码以为找到了元素、把它缓存下来，读属性时才抛
        `ValueError('NULL COM pointer access')`，被上层当成"读不到"。
        表现就是：一阵子正常，某次界面变化后**长期失效**。
        所以必须显式检查指针是否为空。
        """
        if el is None:
            return False
        try:
            # comtypes 的 POINTER 实例转 bool 就是判空
            return bool(el)
        except Exception:
            return False

    def _refind(self) -> bool:
        now = time.monotonic()
        if now - self._last_refind < REFIND_COOLDOWN or not self._ensure_uia():
            return False
        self._last_refind = now
        self._hwnd = 0
        try:
            for hwnd, button in _minibar_buttons(self._uia, self._UIA):
                if self._button_playing(button) is None:
                    continue
                self._el = button
                self._hwnd = hwnd
                self._last_error = ""
                return True
        except Exception as exc:
            self._last_error = repr(exc)
        return False

    def _button_playing(self, button) -> bool | None:
        if not self._valid(button):
            return None
        try:
            action = (button.CurrentName or "").strip().casefold()
        except Exception as exc:
            self._last_error = repr(exc)
            return None
        if action in ("pause", "暂停"):
            return True
        if action in ("play", "播放"):
            return False
        return None

    def _read(self) -> bool | None:
        from . import win32_api

        if self._el is not None and win32_api.user32.IsWindow(self._hwnd):
            playing = self._button_playing(self._el)
            if playing is not None:
                return playing
        self._el = None
        if self._refind():
            return self._button_playing(self._el)
        return None

    def note_playback_command(self, playing: bool, *, sent_at: float | None = None) -> None:
        when = time.monotonic() if sent_at is None else sent_at
        self._audio.note_input(when)
        self._background.command(playing, when)

    def observe_media_key(self, when: float) -> None:
        self._audio.note_input(when)
        self._background.media_key(when)

    def _playback_state(self, button: bool | None, now: float) -> bool | None:
        from .win32_api import user32
        was_live = self._render_live
        try:
            self._render_readable = (button is not None and bool(self._el.CurrentIsEnabled)
                                     and not self._el.CurrentIsOffscreen)
            # A CEF child can claim to be onscreen when its host is in the tray.
            root = user32.GetAncestor(self._hwnd, 2) if self._render_readable else None  # GA_ROOT
            self._render_live = bool(root and user32.IsWindowVisible(root) and not user32.IsIconic(root))
        except Exception:
            self._render_live = self._render_readable = False
        if self._render_live:
            self._hidden_progress = None
            self._background.visible(button)
            return button
        # A minimized CEF renderer can report both the same button name and
        # the same position through a real pause/resume and even a song change.
        if self._clock_only is not None:
            playing = self._clock_only.playing
        else:
            sample = self._audio.sample(now)
            playing = self._background.observe(sample, now, self._audio.sample_window,
                                               sources=self._audio.sample_sources)
        if was_live or not self._render_readable or playing is not True:
            self._progress = self._hidden_progress = None
        return playing

    def _find_progress_parts(self):
        # The timeline group supplies the track bounds. The raw tree can omit
        # the background child, so identify the fill by its bounds.
        walker = self._uia.RawViewWalker
        minibar = self._el
        for _ in range(8):
            if not self._valid(minibar):
                return None
            if minibar.CurrentAutomationId == "page_pc_mini_bar":
                break
            minibar = walker.GetParentElement(minibar)
        else:
            return None

        slider = walker.GetFirstChildElement(minibar)
        for _ in range(8):
            if not self._valid(slider):
                return None
            if slider.CurrentName == "播放进度调节":
                break
            slider = walker.GetNextSiblingElement(slider)
        else:
            return None

        hitbox = walker.GetFirstChildElement(slider)
        if (not self._valid(hitbox)
                or hitbox.CurrentControlType != self._UIA.UIA_GroupControlTypeId):
            return None
        parts = [slider, hitbox]
        part = walker.GetNextSiblingElement(hitbox)
        for _ in range(6):
            if not self._valid(part):
                break
            if part.CurrentControlType == self._UIA.UIA_GroupControlTypeId:
                parts.append(part)
            part = walker.GetNextSiblingElement(part)
        return tuple(parts) if len(parts) > 2 else None

    def _progress_fraction(self) -> float | None:
        slider, hitbox, *strips = self._progress_parts
        track = slider.CurrentBoundingRectangle
        hit = hitbox.CurrentBoundingRectangle
        width = track.right - track.left
        if (width <= 0 or track.bottom <= track.top
                or hit.left != track.left or hit.right != track.right
                or hit.top > track.top or hit.bottom < track.bottom):
            return None

        full_width_strips = 0
        for strip in strips:
            bounds = strip.CurrentBoundingRectangle
            if (bounds.left != track.left or bounds.top != track.top
                    or bounds.bottom != track.bottom
                    or not track.left <= bounds.right <= track.right):
                continue
            if bounds.right < track.right:
                return (bounds.right - track.left) / width
            full_width_strips += 1
        # A single full-width strip may only be the background.
        return 1.0 if full_width_strips >= 2 else None

    def _sample_progress(self, playing: bool, *, require_motion: bool = False) -> None:
        from . import win32_api

        now = time.monotonic()
        if self._el is not self._progress_button:
            self._progress_button = self._el
            self._progress_parts = None
            self._progress = self._hidden_progress = None
            self._next_progress_find = 0.0
        try:
            if self._progress_parts is None and now >= self._next_progress_find:
                self._next_progress_find = now + 1.0
                self._progress_parts = self._find_progress_parts()
            if self._progress_parts is None:
                return
            track = win32_api.get_current_track()
            fraction = self._progress_fraction()
            observed_at = time.monotonic()
            if fraction is None:
                self._progress_parts = None
                self._progress = self._hidden_progress = None
                return
            if track is None or not track.name:
                self._progress = self._hidden_progress = None
                return
            identity = (track.name, track.artist)
            hidden = self._hidden_progress if require_motion else None
            last = hidden[0] if hidden else self.progress_sample()
            if (last is not None and last[:2] == identity
                    and last.fraction == fraction and last.playing == playing):
                sample = last
            else:
                confirmed = win32_api.get_current_track()
                if confirmed is None or identity != (confirmed.name, confirmed.artist):
                    self._progress = self._hidden_progress = None
                    return
                sample = UiaProgressSample(*identity, fraction, observed_at, playing)
            if require_motion:
                self._hidden_progress = (sample, observed_at)
                # Some tray-hidden renderers still tick. Require movement on
                # the same song before exposing an absolute position.
                same_track = hidden and hidden[0][:2] == identity
                consecutive = same_track and observed_at - hidden[1] <= UIA_PROGRESS_MAX_AGE
                advanced = consecutive and 0 < fraction - hidden[0].fraction <= .1
                still_fresh = (self._progress is not None and sample == self._progress[0]
                               and observed_at - sample.step_at <= UIA_PROGRESS_MAX_AGE)
                if not (advanced or still_fresh):
                    self._progress = None
                    return
            self._progress = (sample, observed_at)
        except Exception:
            # The renderer can rebuild the accessibility tree while sampling.
            self._progress_parts = None
            self._progress = self._hidden_progress = None

    def _run(self) -> None:
        if self._stop.is_set():
            return
        import comtypes

        try:
            comtypes.CoInitialize()
        except Exception as exc:
            self._last_error = repr(exc)
            log.info("无法初始化播放状态线程的 COM 环境: %r", exc)
            return

        try:
            self._poll_playback()
        finally:
            # The poll thread owns these UIA/WASAPI interfaces. Releasing them
            # after COM uninitializes or from the GUI thread is unsafe.
            self._progress_parts = self._progress_button = self._el = None
            self._uia = self._UIA = None
            self._audio.close()
            comtypes.CoUninitialize()

    def _poll_playback(self) -> None:
        next_progress_at = 0.0
        while not self._stop.is_set():
            t0 = time.monotonic()
            button = self._read()
            observed = time.monotonic()
            state = self._playback_state(button, observed)
            cost = (observed - t0) * 1000.0
            if self._stop.is_set():
                return

            if state is None:
                self._progress = None
                self._playing = None
                self._miss += 1
                if self._miss == MISS_LIMIT:
                    self._playing = None
                    log.info("网易云状态读取：暂时读不到播放按钮（%s）", self._last_error)
            else:
                if self._miss >= MISS_LIMIT:
                    log.info("网易云状态读取：恢复正常")
                self._miss = 0
                self._last_observed = observed
                if not self._ok:
                    self._ok = True
                    log.info("网易云状态读取已就绪（%s，当前%s）",
                             BTN_ID if self._render_live else "网易云音频会话",
                             "播放中" if state else "已暂停")
                if state != self._playing:
                    self._progress = None
                    self._playing = state
                    next_progress_at = 0.0
                    # Cached parts are quick to read, so callbacks can capture
                    # the same position as this verified pause or resume.
                    if (self._render_live and self._progress_parts is not None
                            and self._progress_button is self._el):
                        self._sample_progress(state)
                        next_progress_at = observed + UIA_PROGRESS_POLL
                    log.info("[计时 pause] %s 读到状态翻转 -> %s"
                             "（读取耗时 %.1f ms）",
                             "UIA" if self._render_live else "网易云音频会话",
                             "播放中" if state else "已暂停", cost)
                    try:
                        self._on_change(bool(state))
                    except Exception as exc:
                        log.info("状态回调异常: %r", exc)
                if self._render_readable and (self._render_live or state) and observed >= next_progress_at:
                    next_progress_at = observed + UIA_PROGRESS_POLL
                    self._sample_progress(state, require_motion=not self._render_live)

            # 读得快就密一点；读不到时也要**尽快重试**，
            # 否则状态变化会被漏掉（原来是 0.5s 退避，叠加查找冷却
            # 形成近 1 秒盲区）。
            if self._clock_only is not None:
                delay = UIA_PROGRESS_POLL
            elif state is None:
                delay = MISS_POLL
            else:
                delay = POLL_CACHED
            self._stop.wait(max(0.005, delay - (time.monotonic() - t0)))

    def stats(self) -> dict:
        return {
            "ok": self._ok,
            "playing": self.playing,
            "miss": self._miss,
            "error": self._last_error,
        }


# ------------------------------------------------------------------ 调试通道
class NcmPlayState:
    """用网易云**调试通道（CDP）**读状态、发控制。接口与 `UiaPlayState` 对齐。

    为什么换掉 UIA
    --------------
    UIA 只能读到"在播 / 暂停"一个布尔值，而且 CEF 的 UIA 树会休眠，
    要反复唤醒，识别会间歇失效；控制侧走媒体键/热键，热键在这台机器
    实测不生效、媒体键会被别的播放器抢。

    调试通道能一次拿到：歌曲 ID / 歌名 / 歌手 / 封面 / 时长 /
    **真实进度**（客户端滑杆值）/ 播放状态，控制也能精确派发。

    线程模型（重要）
    ----------------
    CDP 一次调用是本机 HTTP + WebSocket 往返，约 10~30 ms。
    **绝不能在 UI 线程里调** —— 否则每帧绘制会被阻塞、动画抖。
    所以这里用后台线程按 `POLL` 轮询，把结果缓存起来；
    界面只读缓存（`state()` / `position()` 都是纯内存操作）。
    """

    # 轮询间隔。CDP 很快，150ms 足够跟手，又不会明显占用 CPU。
    POLL = 0.15
    # 连续失败多少次后重新探测端口（网易云被关掉/重开的情况）
    MISS_LIMIT = 5

    def __init__(self, on_change: Callable[[bool], None]) -> None:
        self._on_change = on_change
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._start_lock = threading.Lock()
        self._wake = threading.Event()
        self._native_clock = None
        self._native_retry_at = 0.
        # Optional metadata notification, independent of play/pause changes.
        # Consumers must enqueue work here rather than perform network I/O.
        self.on_track_change: Callable[[dict], None] | None = None
        # Order commits and their callbacks together. The state lock stays free
        # while callbacks run, so GUI position reads cannot wait on the engine.
        self._commit_lock = threading.RLock()
        self._issued_sample = 0
        self._committed_sample = 0
        self._last_recovery = 0.0
        self._loss_started = None
        self._state: dict | None = None
        self._at = 0.0                 # 客户端状态采样时刻（monotonic）
        self._pos_anchor = 0.0
        self._pos_at = 0.0
        self._pos_error = 0.0
        self._correction_rate = 0.0
        self._clock_playing = False
        self._last_slider: float | None = None
        self._last_slider_at: float | None = None
        self._seek_hint: tuple[float, float, int] | None = None
        self._receipt_at: float | None = None
        # A seek receipt can reach the UI after polls from the same track.
        self._recent_positions: deque[tuple[float, float | None, bool]] = deque(maxlen=32)
        self._playing: bool | None = None
        self._miss = 0
        self._last_error = ""

    # ---------------------------------------------------------- 生命周期
    def start(self) -> bool:
        from . import ncm_console
        with self._start_lock:
            if self._stop.is_set():
                return False
            if self._thread is not None and self._thread.is_alive():
                return True
            if not ncm_console.console().available():
                self._last_error = "调试端口不可用"
                return False
            self._thread = threading.Thread(
                target=self._run, name="ncm-state", daemon=True)
            self._thread.start()
            return True

    def close(self) -> None:
        with self._start_lock:
            self._stop.set()
            self._wake.set()
            t = self._thread
            self._thread = None
            native, self._native_clock = self._native_clock, None
        if native is not None:
            native.close(timeout=.6)
        if t is not None and t is not threading.current_thread() and t.is_alive():
            t.join(timeout=1.5)

    # ---------------------------------------------------------- 读缓存
    def state(self, max_age: float | None = None) -> dict | None:
        """最近一次读到的状态（副本）。没有则返回 None。"""
        with self._lock:
            if max_age is not None and time.monotonic() - self._at > max_age:
                return None
            return dict(self._state) if self._state else None

    def use_native_clock(self, needed: bool) -> None:
        """The bridge may know the song but have no timeline. Start a passive
        position reader only in that case; it never publishes transport events.
        Called on a polling worker, never inside a Qt frame.
        """
        with self._start_lock:
            if self._stop.is_set():
                return
            native = self._native_clock
            if needed and native is None and time.monotonic() >= self._native_retry_at:
                if self.position() is not None:
                    return  # One missing slider sample does not require a second reader.
                native = UiaPlayState(lambda playing: None)
                native._clock_only = self
                if native.start():
                    self._native_clock = native
                else:
                    native.close()
                    self._native_retry_at = time.monotonic() + 10.
            elif not needed and native is not None:
                self._native_clock = None
                native.close()

    def progress_observation(self):
        native = self._native_clock
        return native.progress_observation() if native is not None else None

    @property
    def playing(self) -> bool | None:
        with self._lock:
            return self._playing if self._has_fresh_sample() else None

    def _has_fresh_sample(self) -> bool:
        return bool(self._state and not self._stop.is_set()
                    and time.monotonic() - self._at <= NCM_STATE_MAX_AGE)

    def position(self) -> float | None:
        """当前播放位置（秒）。暂停时冻结，播放时在滑杆采样之间平滑推进。"""
        with self._lock:
            return self._position_locked() if self._has_fresh_sample() else None

    def position_for_track(self, song_id: int, title: str, artist: str, *,
                           observed_after: float | None = None) -> float | None:
        """Read a position only when it belongs to the published track."""
        with self._lock:
            if not self._has_fresh_sample():
                return None
            if observed_after is not None and (self._last_slider_at is None
                    or (self._last_slider_at <= observed_after and self._receipt_at != observed_after)
                    or self._seek_hint is not None):
                return None
            state = self._state
            source_id = int(state.get("id") or 0)
            if source_id and song_id:
                matches = source_id == song_id
            else:
                matches = (bool(title) and title.strip() == (state.get("title") or "").strip()
                           and artist.strip() == (state.get("artist") or "").strip())
            return self._position_locked() if matches else None

    def _position_locked(self) -> float | None:
        now = time.monotonic()
        if self._last_slider_at is None or now - self._last_slider_at > NCM_STATE_MAX_AGE:
            return None
        base = self._clock_at(now)
        duration = float(self._state.get("durationMs") or 0) / 1000.0
        if duration > 0:
            base = min(base, duration)
        return max(0.0, base)

    def _clock_at(self, now: float) -> float:
        if not self._clock_playing:
            return self._pos_anchor
        elapsed = max(0., now - self._pos_at)
        # Catch up smoothly without extrapolating the correction itself once
        # it has reached the last measured timeline (e.g. a frozen slider).
        error = self._pos_error
        adjustment = min(abs(error), elapsed * self._correction_rate)
        return self._pos_anchor + elapsed + math.copysign(adjustment, error)

    def send(self, action: str) -> bool:
        """控制指令（play / pause / next / prev / seek）。"""
        from . import ncm_console
        a = "previous" if action == "prev" else action
        ok = ncm_console.console().control(a)
        if ok:
            self.request_refresh()
        return ok

    def request_refresh(self) -> None:
        """Wake the existing worker; repeated requests share one pending read."""
        if not self._stop.is_set():
            self._wake.set()

    def lost_session(self) -> bool:
        """No usable metadata over successive reads, not a single slow poll."""
        with self._lock:
            return (self._loss_started is not None and self._miss >= self.MISS_LIMIT
                    and time.monotonic() - self._loss_started >= NCM_STATE_MAX_AGE)

    def note_seek_request(self, position_s: float, song_id: int, *,
                          observed_at: float | None = None, playing: bool | None = None) -> None:
        """Use a timed client receipt directly, or wait for a legacy request's first matching read."""
        with self._lock:
            if (not song_id or not self._state or self._stop.is_set()
                    or int(self._state.get("id") or 0) != song_id):
                return
            if observed_at is None:
                serial = max(self._committed_sample, self._issued_sample)
                self._seek_hint = (position_s, time.monotonic(), serial)
            else:
                if ((self._receipt_at is not None and observed_at <= self._receipt_at)
                        or (len(self._recent_positions) == self._recent_positions.maxlen
                            and observed_at < self._recent_positions[0][0])):
                    return
                self._seek_hint = None
                self._receipt_at = observed_at
                self._pos_anchor = self._last_slider = position_s
                self._pos_at = self._last_slider_at = observed_at
                self._pos_error = 0.0
                self._clock_playing = self._playing if playing is None else playing
                # Bring the receipt forward only through later observations.
                # A coarse slider repeating the landing is not a second seek.
                for at, sample, running in self._recent_positions:
                    if at <= observed_at:
                        continue
                    if self._clock_playing:
                        self._pos_anchor += at - self._pos_at
                    if sample is not None:
                        if sample != self._last_slider:
                            self._pos_anchor = sample
                        self._last_slider, self._last_slider_at = sample, at
                    self._clock_playing, self._pos_at = running, at
        self.request_refresh()

    # ---------------------------------------------------------- 内部
    def _refresh(self, force: bool = False) -> bool:
        from . import ncm_console
        with self._lock:
            if self._stop.is_set():
                return False
            self._issued_sample += 1
            sample_id = self._issued_sample
        requested_at = time.monotonic()
        st = ncm_console.console().state()
        if not st or not (st.get('title') or st.get('id')):
            with self._lock:
                if not self._stop.is_set() and sample_id >= self._committed_sample:
                    if self._loss_started is None:
                        self._loss_started = time.monotonic()
                    self._miss += 1
                    self._last_error = str(ncm_console.console().stats().get("err") or "")
            return False
        received_at = time.monotonic()
        observed_at = ncm_console.observed_monotonic(st.get("observedAt"), requested_at, received_at)
        with self._commit_lock:
            return self._commit_sample(st, sample_id, observed_at)

    def _commit_sample(self, st: dict, sample_id: int, observed_at: float | None = None) -> bool:
        with self._lock:
            # A command-triggered read can finish before an earlier poll. The
            # earlier reply must never undo the new song or playback state.
            now = time.monotonic() if observed_at is None else observed_at
            if (self._stop.is_set() or sample_id < self._committed_sample
                    or (self._state and now < self._at)
                    or (self._receipt_at is not None and now < self._receipt_at)):
                return False
            self._committed_sample = sample_id
            self._miss = 0
            self._loss_started = None
            self._last_error = ""
            raw = st.get("positionMs")
            sample = None
            if st.get("positionKnown", True) is True and raw is not None and not isinstance(raw, bool):
                try:
                    seconds = float(raw) / 1000.0
                    if math.isfinite(seconds) and seconds >= 0:
                        sample = seconds
                except (TypeError, ValueError, OverflowError):
                    pass
            if sample is None:
                # Metadata consumers also need to distinguish an unavailable
                # slider from the genuine beginning of a track.
                st = {**st, "positionKnown": False, "positionMs": None}
            previous = self._state
            track_changed = (previous is None or any(
                previous.get(key) != st.get(key) for key in ("id", "title", "artist")))
            old_playing = self._clock_playing
            if track_changed:
                self._last_slider = self._last_slider_at = None
                self._receipt_at = None
                self._recent_positions.clear()
            old_sample = self._last_slider
            playing = bool(st.get("playing"))
            predicted = self._clock_at(now)
            changed = sample is not None and sample != old_sample
            confirmed_seek = False
            if self._seek_hint is not None:
                target, sent_at, prior_serial = self._seek_hint
                elapsed = now - sent_at
                if track_changed or elapsed > NCM_STATE_MAX_AGE:
                    self._seek_hint = None
                elif sample is not None and sample_id > prior_serial and elapsed >= 0:
                    # Click coordinates and the client's slider can round by a
                    # pixel. A repeated pre-seek value isn't an acknowledgement.
                    travel = elapsed if playing else 0.
                    confirmed_seek = (changed or abs(sample - target) <= .015) and (
                        target - .3 <= sample <= target + travel + .3)
                    if confirmed_seek:
                        self._seek_hint = None
            stale_slider = (self._last_slider_at is None
                            or now - self._last_slider_at > NCM_STATE_MAX_AGE)
            discontinuity = changed and old_sample is not None and (
                not (playing and old_playing) or sample < old_sample or abs(sample - predicted) > 1.5)
            if sample is not None and (confirmed_seek or stale_slider or discontinuity):
                # A fresh stopped position, or a seek crossing the play/pause
                # edge between two polls, supersedes the extrapolated clock.
                self._pos_anchor = sample
                self._pos_at = now
                self._pos_error = 0.0
            elif playing != old_playing:
                # An unchanged slider can be the previous coarse update.
                # Preserve fractional progress across this state transition.
                self._pos_anchor = predicted
                self._pos_at = now
                self._pos_error = 0.0
            elif changed and playing:
                # The minibar may refresh about once a second even when its
                # value has milliseconds. Two frequent reads surrounding a
                # full step bound that update; never add half a nominal second.
                self._pos_anchor = predicted
                self._pos_at = now
                gap = now - self._last_slider_at
                if .85 <= sample - old_sample <= 1.15 and 0 < gap <= .36:
                    self._pos_error = sample + gap / 2 - predicted
                    self._correction_rate = min(.45, abs(self._pos_error) * 1.2)
                else:
                    self._pos_error = sample - predicted
                    self._correction_rate = min(.15, abs(self._pos_error) * .30)
            if sample is not None:
                self._last_slider = sample
                self._last_slider_at = now
            self._state = st
            self._at = now
            self._recent_positions.append((now, sample, playing))
            self._clock_playing = playing
            previous_playing = self._playing
            self._playing = playing
        if (not self._stop.is_set() and sample_id == self._committed_sample
                and previous_playing is not None and playing != previous_playing):
            try:
                self._on_change(playing)
            except Exception as exc:
                log.info("状态回调异常: %r", exc)
        if (track_changed and not self._stop.is_set()
                and sample_id == self._committed_sample):
            callback = self.on_track_change
            if callable(callback):
                try:
                    callback(dict(st))
                except Exception as exc:
                    log.info("曲目变化回调异常: %r", exc)
        return True

    def _run(self) -> None:
        while not self._stop.is_set():
            # Clear before the read so a command arriving during the HTTP call
            # remains pending and starts another read as soon as this finishes.
            self._wake.clear()
            t0 = time.monotonic()
            try:
                self._refresh()
                now = time.monotonic()
                if (not self._stop.is_set() and self._miss >= self.MISS_LIMIT
                        and now - self._last_recovery >= 5.0):
                    self._last_recovery = now
                    from . import ncm_console
                    ncm_console.console().recover_service()
            except Exception as exc:
                self._last_error = repr(exc)
            self._wake.wait(max(0.01, self.POLL - (time.monotonic() - t0)))

    def stats(self) -> dict:
        return {
            "backend": "ncm",
            "playing": self._playing,
            "miss": self._miss,
            "error": self._last_error,
        }


_singleton: "NcmPlayState | UiaPlayState | None" = None
_source_lock = threading.Lock()
_source_start_lock = threading.Lock()
_source_stopped = False
_require_bridge_sample = False


def source():
    return _singleton


def stop() -> None:
    """Shut down the shared state reader once, when the application exits."""
    global _singleton, _source_stopped
    with _source_lock:
        _source_stopped = True
        reader, _singleton = _singleton, None
    if isinstance(reader, UiaPlayState):
        reader.close(timeout=0.6)
    elif reader is not None:
        reader.close()


def _publish_source(reader) -> bool:
    global _singleton
    with _source_lock:
        if _source_stopped:
            return False
        _singleton = reader
        return True


def start(on_change: Callable[[bool], None]):
    """Start the state reader, upgrading UIA when the bridge becomes ready."""
    # The health check can block. Serialize start attempts independently of
    # shutdown, which must be able to reject a source still being started.
    with _source_start_lock:
        return _start(on_change)


def _start(on_change: Callable[[bool], None]):
    global _require_bridge_sample
    if _source_stopped:
        return None
    existing = source()
    if isinstance(existing, NcmPlayState):
        if not existing.lost_session():
            return existing
        # A live HTTP service may have lost its connection to the player.
        # Restore the native reader. Leave the failing bridge alive if the
        # native source cannot start so its existing recovery loop survives.
        fallback = UiaPlayState(on_change)
        if fallback.start() and _publish_source(fallback):
            _require_bridge_sample = True
            existing.close()
            log.info("本机通道持续没有曲目信息，改从客户端读取播放状态")
            return fallback
        fallback.close()
        return None if _source_stopped else existing

    cdp_inst = None
    cdp_selected = False
    try:
        from .config import CONFIG
        if bool(CONFIG.get("behavior.ncm_enabled", True)):
            from . import ncm_boot
            if ncm_boot.port_open():
                if _require_bridge_sample:
                    from . import ncm_console
                    # Avoid tearing down a working native source simply
                    # because the HTTP listener answers /api/health.
                    console = ncm_console.console()
                    data = console.state(timeout=1.0)
                    if not (data and data.get('id') and data.get('title')):
                        if not data:
                            console.recover_service()
                        return existing
                cdp_inst = NcmPlayState(on_change)
                cdp_selected = cdp_inst.start() and _publish_source(cdp_inst)
                if cdp_selected:
                    _require_bridge_sample = False
                    if existing is not None:
                        existing.close()
                    log.info("网易云状态读取：使用调试通道（CDP）")
                    return cdp_inst
    except Exception as exc:
        log.info("调试通道初始化失败: %r", exc)
    finally:
        # A rejected/partially started candidate must not recover later and
        # race the selected UIA source with its own playback callbacks.
        if cdp_inst is not None and not cdp_selected:
            try:
                cdp_inst.close()
            except Exception as exc:
                log.info("关闭未采用的调试通道失败: %r", exc)

    if _source_stopped:
        return None
    if existing is not None:
        return existing
    inst = UiaPlayState(on_change)
    if not inst.start() or not _publish_source(inst):
        inst.close()
        return None
    return inst

