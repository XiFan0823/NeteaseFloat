"""同步歌曲和客户端播放状态，维护歌词与进度所用的位置锚点。"""
from __future__ import annotations

import logging
import math
import threading
import time
from bisect import bisect_right
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from enum import Enum

from ..config import CONFIG


class _LazyModule:
    """惰性模块代理：第一次用某个属性时才真正 import。

    启动时 `control` / `netease` / `win32_api` 要解析几百 KB，
    而它们只在真正轮询/控制时才用到 —— 放到第一次访问即可，
    界面能更快出来。
    """

    __slots__ = ("_name", "_mod")

    def __init__(self, name: str) -> None:
        object.__setattr__(self, "_name", name)
        object.__setattr__(self, "_mod", None)

    def _load(self):
        mod = object.__getattribute__(self, "_mod")
        if mod is None:
            import importlib
            mod = importlib.import_module(object.__getattribute__(self, "_name"))
            object.__setattr__(self, "_mod", mod)
        return mod

    def __getattr__(self, item):
        return getattr(self._load(), item)


ctrl = _LazyModule("nf.control")
netease = _LazyModule("nf.netease")
win32_api = _LazyModule("nf.win32_api")

log = logging.getLogger(__name__)


class State(Enum):
    NO_CLIENT = "no_client"      # 网易云没运行
    NO_TRACK = "no_track"        # 客户端在跑但读不到曲目
    RESOLVING = "resolving"      # 正在解析歌曲/拉歌词
    READY = "ready"              # 正常，有歌词
    NO_LYRIC = "no_lyric"        # 有歌但没歌词
    ERROR = "error"


@dataclass
class Snapshot:
    """给界面用的一次性状态快照。"""
    state: State = State.NO_TRACK
    song_id: int = 0
    name: str = ""
    artist: str = ""
    album: str = ""
    duration: float = 0.0
    position: float = 0.0
    cover_rev: int = 0                       # 封面版本号，变了才重新取图
    index: int = -1                          # 当前歌词行下标
    lines: Sequence[tuple[float, str]] = field(default_factory=list)
    trans: Sequence[tuple[float, str]] = field(default_factory=list)
    message: str = ""
    is_playing: bool = False
    transition_direction: int = 1            # 当前歌曲进入方向：下一首 +1 / 上一首 -1
    raw_position: float = 0.0
    position_ready: bool = True
    position_revision: int = 0
    # A desktop lyric can identify the actual cue even if the player has
    # suspended its timeline. It does not certify the displayed media seconds.
    client_cue: bool = False
    # Describes the latest position revision, not a one-frame event. Both
    # the island and the independent lyric window can consume it later.
    repeat_restart: bool = False
    # The user can retime lyrics without seeking or changing the media clock.
    lyric_offset_ms: int = 0
    next_lyric_in: float | None = None

    @property
    def cue_ready(self) -> bool:
        return self.position_ready or self.client_cue

    @property
    def lyric_preview(self) -> str:
        """Static first line only while an already-playing track has no clock."""
        if (self.state is State.READY and self.is_playing and not self.cue_ready
                and self.index < 0 and self.lines):
            return self.lines[0][1]
        return ""


@dataclass
class _TrackDirectionIntent:
    token: int
    direction: int
    origin: tuple
    expires_at: float


def _nearest_trans(trans: Sequence[tuple[float, str]], t: float,
                   tol: float = 0.35) -> str:
    """找与给定时间最接近的翻译行。"""
    if not trans:
        return ""
    lo, hi = 0, len(trans) - 1
    best = ""
    best_d = tol
    while lo <= hi:
        mid = (lo + hi) // 2
        d = abs(trans[mid][0] - t)
        if d <= best_d:
            best_d = d
            best = trans[mid][1]
        if trans[mid][0] < t:
            lo = mid + 1
        else:
            hi = mid - 1
    return best


def _desktop_cue_index(lyrics, text: str, previous: int) -> int:
    """Match the client's displayed text without inventing a media position."""
    parts = [line.strip() for line in text.splitlines() if line.strip()]
    if not parts:
        return -1
    rows = lyrics.lines
    candidates = [i for i, (_, line) in enumerate(rows) if line.strip() == parts[0]]
    if not candidates:
        # A translation-only desktop lyric must still align by timestamp:
        # translations can omit whole lines.
        candidates = []
        for ts, translation in lyrics.trans_lines:
            if translation.strip() != parts[0]:
                continue
            right = bisect_right(rows, ts, key=lambda row: row[0])
            nearby = range(max(0, right - 1), min(len(rows), right + 1))
            closest = min(nearby, key=lambda i: abs(rows[i][0] - ts), default=None)
            if closest is not None and abs(rows[closest][0] - ts) <= .12:
                candidates.append(closest)
    if len(candidates) == 1:
        return candidates[0]
    if not candidates:
        return -1
    def secondary(i):
        return (_nearest_trans(lyrics.trans_lines, rows[i][0], .12)
                or (rows[i + 1][1] if i + 1 < len(rows) else "")).strip()
    if len(parts) > 1:
        qualified = [i for i in candidates if secondary(i) == parts[1]]
        if qualified:
            candidates = qualified
    # A repeated chorus can supply the exact visible pair even when its
    # occurrence number is unknown. Keep ambiguous *different* pairs hidden.
    if len({(rows[i][1], secondary(i)) for i in candidates}) != 1:
        return -1
    return previous if previous in candidates else candidates[0]


class SyncEngine:
    """优先使用客户端曲目和进度，采样间隔内按已确认的播放状态推进。"""

    def __init__(self, *, readonly_snapshot_rows: bool = False) -> None:
        self._snapshot_row_type = tuple if readonly_snapshot_rows else list
        self.state = State.NO_TRACK
        self.song: netease.SongInfo | None = None
        self.lyrics = netease.Lyrics()
        self.cover: bytes | None = None
        self.cover_rev = 0
        self.message = ""
        # Direction belongs to the accepted track, never to the latest keypress.
        # Asset jobs may complete much later and must keep this same direction.
        self.transition_direction = 1

        # ---- 虚拟时钟 ----
        self._anchor_pos = 0.0        # 锚点位置（秒）
        self._anchor_at = time.monotonic()
        self._clock_state_since = self._anchor_at
        self._unconfirmed_clock_edge: tuple[float, float] | None = None
        self._audio_clock_holds: deque[tuple[float, float]] = deque(maxlen=16)
        self._native_phase_error = 0.0
        self._rate = 0.0              # 还没有播放证据时，歌词保持静止
        self._offset_correction = 0.0  # 来自 LRC 的 [offset:] 标签
        self._is_playing = False
        # None 表示当前客户端还没有已确认的播放状态。
        self._detected_playing: bool | None = None
        self._detected_at = 0.0
        # 换歌时"上一句歌词"的交接文本（见 _load_track）。
        # 界面用它把旧歌最后一句与新歌第一句连成一次连续的滚动。
        self._lyric_handover = ""
        # **这首歌解析完之后确认"没有歌词"吗？**（纯音乐 / 暂无歌词）
        #
        # 用三态而不是布尔 —— 因为"还不知道"和"确实没有"必须分开：
        #   · `None`  = **正在解析**（还不知道）-> 换歌空档要**继续顶替**
        #   · `False` = 解析完，**有歌词**       -> 正常显示歌词
        #   · `True`  = 解析完，**确实没歌词**   -> 停止顶替，显示提示语
        #
        # 默认 `True`：还没解析过任何一首歌时谈不上"有歌词可交接"，
        # 所以默认不支持顶替。取 `False` 会误伤**假歌**（`song_id=1`，
        # 引擎把它当占位忽略、状态永远不推进）—— 实测那种情况下界面
        # 只显示歌名、歌词动画整条不跑。
        self._no_lyric_resolved: bool | None = True
        self._pending_play: bool | None = None  # 尚未处理完的请求，只用于连续点击
        # Before the first authoritative sample, a press means "toggle", not
        # "play". Keep its parity separate from an absolute play/pause intent.
        self._pending_relative: bool | None = None
        self._relative_in_flight = False
        self._intent_at = 0.0
        # 上一次"发出播放/暂停指令"的时刻（用于识别"指令还没被采纳"）。
        self._cmd_at = 0.0
        # 指令生效的等待窗口（秒）。UIA 的状态刷新实测在 100ms 级别，
        # 取 0.9s 留足余量：太短会把"还没刷新"误判成"指令失败"。
        self._cmd_settle = 0.9
        # 「用户意图代次」：每次用户显式改变播放状态就 +1。
        # 异步核实靠它判断"我等待期间用户是不是又操作过" ——
        # 操作过就作废本次核实，避免把用户刚按的暂停又翻回去。
        self._intent_gen = 0
        self._play_cmd_lock = threading.Lock()  # 连点指令按顺序发送

        # ---- 轮询 ----
        self._last_poll = 0.0
        self._last_title = ""
        self._last_title_seen = float("-inf")
        self._index = -1
        self._cover_rev_counter = 0
        self._lock = threading.RLock()
        self._loading = False

        # ---- 当前数据源：netease / apple ----
        #
        # 两个播放器可能同时开着（用户装了 Apple Music）。
        # 规则（用户选择"自动跟随正在播放的那个"）：
        #   * Apple Music 在播放  -> 用它
        #   * 否则               -> 用网易云（保持原有行为完全不变）
        # Apple Music 的数据走 SMTC，是**真实进度**，不用虚拟时钟；
        # 网易云仍走原来的"窗口标题 + 虚拟时钟"。
        self.source_kind = "netease"
        self._apple = None            # 惰性拿到 nf.apple_music 单例
        self._apple_key = ""          # Apple 侧当前曲目标识
        self._apple_pos = 0.0
        self._apple_dur = 0.0

        # ---- 网易云的**真实播放状态**（UI Automation）----
        #
        # 网易云不提供任何常规状态接口（无 SMTC、无状态文件、
        # 音频会话状态恒定），所以以前只能靠"用户按了热键"来推断 ——
        # 用户一旦在网易云界面里点暂停，程序就不知道，
        # 于是音频条继续跟系统声音跳动（用户反馈"暂停后还在识别别的音频"）。
        #
        # 现在通过 UIA 读迷你播放条按钮（btn_pc_minibar_play）的名字
        # 得到权威状态；读取在后台线程按 0.6 秒轮询，不在绘制线程上做。
        self._nstate = None           # 惰性拿到 nf.netease_state 单例
        self._nstate_tried = False
        self._client_track: tuple[str, str] | None = None
        self._native_progress_sample: tuple[str, str, float, float, bool] | None = None
        self._native_reanchor_candidate: tuple[float, float, float] | None = None
        self._playback_end_at: float | None = None
        self._waiting_for_position = False
        self._client_cue_index = -1
        self._client_cue_at: float | None = None
        self._client_cue_checked_at = float("-inf")
        self._position_revision = 0
        self._repeat_restart = False
        self._panel_seek = None
        self._confirmed_seek_at = None
        # 状态变化时的界面回调（由 app.py 接上 overlay.refresh_from_engine）。
        # 必要的原因：UIA 的状态变化发生在**后台线程**，不会让 poll()
        # 返回 True，所以界面层不会自己刷新快照 —— 引擎已经知道暂停了、
        # 条子却还在动，就是这个错位造成的。
        self.on_playing_changed = None
        from ..command_queue import CommandQueue
        self._commands = CommandQueue()
        self._poll_lock = threading.Lock()
        self._poll_busy = False
        self._source_refresh_pending = False
        from ..latest_work import LatestWork
        self._assets = LatestWork()
        # Local cache and state notifications must never queue behind downloads.
        self._cache_work = LatestWork(1, name='nf-fast-track')
        self._track_generation = 0
        # A failed request is not proof that the song has no lyrics/artwork.
        # Retry from the existing polling clock, with one pending job per kind;
        # never spawn a timer/thread for each network failure.
        self._asset_retries = {}
        self._asset_retry_attempts = {}
        self._state_resync = None
        self._track_direction_serial = 0
        self._track_direction_intents = []
        self._track_direction_history = []
        self._track_direction_cursor = -1
        self._last_track_position = None
        self._closed = False

    # ------------------------------------------------------------ 网易云状态
    def _netease_state_src(self):
        """Start state reading on demand and adopt CDP once it is ready."""
        now = time.monotonic()
        if self._nstate_tried and now < self._nstate_retry_at:
            return self._nstate or None
        self._nstate_tried = True
        self._nstate_retry_at = now + 2.0
        try:
            from nf import netease_state
            src = netease_state.start(self._on_netease_playing_changed)
        except Exception as exc:
            log.info("网易云状态读取启动失败: %r", exc)
            return self._nstate or None
        if src is None:
            self._nstate = False
            return None
        if self._nstate is src:
            return src
        self._nstate = src
        if hasattr(src, 'on_track_change'):
            src.on_track_change = self._on_track_source_changed
        # 已有的观测可直接采用，后台首次读取尚未完成时维持静止。
        try:
            now_playing = src.playing
            if now_playing is not None:
                self._on_netease_playing_changed(bool(now_playing))
        except Exception:
            pass
        return src

    def _on_track_source_changed(self, snapshot) -> None:
        if self._closed or not snapshot.get('id') or not snapshot.get('title'):
            return
        with self._poll_lock:
            if self._poll_busy:
                self._source_refresh_pending = True
                return
        self._cache_work.submit('state', self._poll_source_change)

    def _poll_source_change(self) -> None:
        if self.poll(force=True):
            self._notify_assets()

    def _request_source_refresh(self) -> None:
        # Wakes the existing source thread; callers never do HTTP here.
        source = self._nstate
        wake = getattr(source, 'request_refresh', None)
        if callable(wake):
            wake()

    def _real_playing(self) -> bool | None:
        """网易云的**真实**播放状态（UIA 缓存读，约 0~1ms）。

        读不到时返回 None。启动时的默认界面状态不能作为音源观测。
        这是唯一能防止"内部状态与播放器失同步导致反向操作"的依据。
        """
        src = self._nstate if self._nstate not in (None, False) else None
        if src is None:
            return None
        try:
            val = src.playing
        except Exception:
            return None
        return None if val is None else bool(val)

    def resync_playing_now(self) -> bool | None:
        """**主动**重读一次真实播放状态并同步（约 0~1ms）。

        用途：悬浮窗被重新显示时（用户按热键/点托盘）。
        之前显示时只调了 `_refresh_snapshot()`，没有重读状态 ——
        如果窗口隐藏期间网易云的播放状态变过（或者隐藏前的旧值还在），
        界面就会以**错误的默认值**（播放中）出现，用户反馈：
            "每次打开悬浮窗的时候，不会识别是否是暂停中，而是默认播放中"

        返回同步后的状态；读不到返回 None（保持原状）。
        """
        real = self._real_playing()
        if real is None:
            return None
        # 复用同一条状态变化通路：它会更新锚点、发界面回调，
        # 所以界面拿到的是和平时完全一致的语义。
        self._on_netease_playing_changed(bool(real))
        return bool(real)

    def _on_netease_playing_changed(self, playing: bool) -> None:
        """UIA 报告网易云的播放状态变了（**外部操作也会走到这里**）。

        这是"在网易云界面里点暂停"唯一能被告知的途径。
        收到后立刻同步本地状态与锚点，界面下一帧就会把条子定格。
        """
        with self._lock:
            # 指令核实期间，由命令线程提交结果。释放锁后恢复读取外部变化。
            if self._closed or self.source_kind != "netease" or self._play_cmd_lock.locked():
                return
            current = self._real_playing()
            if current is not None:
                playing = current
            self._detected_playing = playing
            self._detected_at = time.monotonic()
            if playing == self._is_playing:
                return
            self._apply_playing(playing)
        log.info("网易云状态变化（界面读取）：%s",
                 "播放中" if playing else "已暂停")
        # 通知界面层立即刷新（**不在本线程里碰 Qt 控件**，
        # 由 app.py 转成主线程调用）。
        self._notify_assets()

    def _apple_src(self):
        """惰性获取 Apple Music 数据源（不可用时返回 None）。"""
        if self._apple is None:
            try:
                from .. import apple_music
                src = apple_music.source()
                if src.start():
                    self._apple = src
                    log.info("Apple Music 数据源已就绪（SMTC）")
                else:
                    self._apple = False      # 标记不可用，不再重试
                    log.info("Apple Music 数据源不可用：%s", src.last_error)
            except Exception as exc:
                self._apple = False
                log.info("Apple Music 数据源初始化失败: %r", exc)
        return self._apple or None

    def _apple_playing(self):
        """按**用户选择的**数据源决定是否使用 Apple Music。

        用户要求"网易云和 Apple Music 我可以在设置内自由选择"，
        所以这里不做自动判断：选了 apple 就用 Apple Music
        （只要它可用），选了 netease 就完全走网易云。
        """
        if str(CONFIG.get("behavior.music_source", "netease")) != "apple":
            return None
        src = self._apple_src()
        if src is None:
            return None
        try:
            tr = src.read()
        except Exception:
            return None
        if not tr.available:
            return None
        return tr

    def _adopt_apple(self, tr) -> bool:
        """切换到 Apple Music 作为数据源。返回是否有变化。"""
        changed = self.source_kind != "apple"
        self.source_kind = "apple"
        self._apple_pos = tr.position
        self._apple_dur = tr.duration
        # 播放状态以 **SMTC 的真实状态**为准（它是权威来源）
        self._detected_playing = bool(tr.playing)
        self._detected_at = time.monotonic()
        self._is_playing = bool(tr.playing)
        self._rate = 1.0 if tr.playing else 0.0
        self._anchor_at = time.monotonic()
        # 封面直接来自 SMTC
        if tr.cover and tr.cover != self.cover:
            self.cover = tr.cover
            self._cover_rev_counter += 1
            self.cover_rev = self._cover_rev_counter
            changed = True
        key = tr.key
        if key and key != self._apple_key:
            self._apple_key = key
            self._last_title = key
            self._load_apple_track(tr)
            changed = True
        return changed

    def _load_apple_track(self, tr) -> None:
        """装载 Apple Music 曲目。

        **不取歌词**：Apple Music 没有歌词接口，而用户明确说
        "既然没有歌词那就不加歌词"。所以这里只填歌名/歌手/封面/时长，
        lyrics 留空 —— 界面会把歌词位置显示成歌名。

        早先版本会用"歌名+歌手"去网易云搜歌词，但同名异曲太容易搜错，
        给用户看到不相干的歌词比没有歌词更糟，因此整条路去掉。
        """
        self.state = State.READY
        self.message = ""
        self.lyrics = netease.Lyrics()
        self._index = -1
        self._offset_correction = 0.0
        self.song = netease.SongInfo(
            song_id=0,
            name=tr.title,
            artists=tr.artist,
            album=tr.album,
            cover_url="",
            duration_ms=int(tr.duration * 1000) if tr.duration > 1 else 0,
            source="apple",
        )
        self._reanchor(0.0)
        log.info("Apple Music 曲目：%r - %r（%.0f 秒，无歌词）",
                 tr.title, tr.artist, tr.duration)

    def _resolve_apple_track(self, tr) -> None:
        """用标题+歌手去网易云搜歌词与歌曲信息。

        搜索策略是**递进放宽**的（实测出来的）：
        Apple Music 的歌手字段有时很长，例如
            "Aqu3ra, Cosmic Princess Kaguya! & Yachiyo Runami(cv.Saori Hayami)"
        拿这一整串去搜**一条都搜不到**；而只用标题又会搜到同名但
        完全不同的歌（例如搜到 "Starry Sea / midi sing"）。
        所以按"严格 -> 宽松"逐个试，并且**要求歌手有交集**才接受，
        避免匹配到风马牛不相及的同名曲。

        Apple Music 本身不提供歌词，所以歌词只能靠这条路。
        搜不到也不算失败：歌名/歌手/封面/进度都还是准的，只是没有歌词。
        """
        self.state = State.RESOLVING
        self.message = "正在匹配歌词…"
        self.lyrics = netease.Lyrics()
        self._index = -1
        self._offset_correction = 0.0

        # 主歌手：Apple 常用 ", " 或 " & " 分隔多个表演者
        first_artist = tr.artist
        for sep in (", ", " & ", "、", " feat.", " Feat.", " with "):
            if sep in first_artist:
                first_artist = first_artist.split(sep)[0]
                break
        first_artist = first_artist.strip()

        attempts = [
            (tr.title, tr.artist),        # 最严格：完整歌手
            (tr.title, first_artist),     # 只用第一个歌手
            (tr.title, ""),               # 只标题（最后手段）
        ]
        info = None
        for name, artist in attempts:
            if not name:
                continue
            try:
                cand = netease.search_song(name, artist)
            except Exception as exc:
                log.debug("搜索失败 %r/%r: %r", name, artist, exc)
                continue
            if not cand:
                continue
            # **标题必须对得上**。
            # 实测教训：搜 "Starry Sea" 时，带歌手那一档返回的是同歌手的
            # 另一首歌（透明なパレット）—— 只校验歌手是不够的，
            # 会显示完全不相干的歌词。
            if not self._titles_match(tr.title, cand.name or ""):
                log.info("Apple 曲目「%s」搜到的是「%s」（标题不符），跳过",
                         tr.title, cand.name)
                continue
            # 只标题那一档还要校验歌手，否则容易匹配到同名异曲
            if not artist:
                a_want = self._norm_artist(tr.artist)
                a_got = self._norm_artist(cand.artists or "")
                if a_want and a_got and not (a_want & a_got):
                    log.info("Apple 曲目「%s」只按标题搜到的是 %r，"
                             "歌手对不上，放弃", tr.title, cand.artists)
                    continue
            info = cand
            break

        self.song = info
        if info:
            try:
                self.lyrics = netease.fetch_lyrics(info.song_id)
                try:
                    self.lyrics.lines = netease.strip_leading_credits(self.lyrics.lines)
                except Exception as exc:  # noqa: BLE001
                    log.debug("过滤开头制作名单失败: %r", exc)
            except Exception as exc:
                log.info("Apple Music 歌词获取失败: %r", exc)
            # 时长以 **Apple Music 给的为准**（SMTC 的 end_time 是准的），
            # 网易云那边搜到的时长可能因为版本不同而有偏差。
            if tr.duration > 1:
                info.duration_ms = int(tr.duration * 1000)
            log.info("Apple 曲目「%s - %s」-> 网易云 %s「%s」，歌词 %d 句",
                     tr.title, tr.artist, info.song_id, info.name,
                     len(self.lyrics.lines))
        else:
            # 匹配不到歌词也要能显示歌名/歌手/封面，不能整块空掉
            self.song = netease.SongInfo(
                song_id=0, name=tr.title, artists=tr.artist,
                album=tr.album, cover_url="",
                duration_ms=int(tr.duration * 1000) if tr.duration > 1 else 0)
            log.info("Apple 曲目「%s - %s」在网易云找不到，只显示歌名",
                     tr.title, tr.artist)
        self.state = State.READY
        self.message = ""
        self._reanchor(0.0)

    @staticmethod
    def _norm_artist(s: str) -> set[str]:
        """把歌手串拆成可比较的小写词集合，用于判断"是不是同一个人"。"""
        import re as _re
        s = (s or "").lower()
        s = _re.sub(r"\(.*?\)|（.*?）", " ", s)      # 去掉括号里的 cv.xxx
        parts = _re.split(r"[,/&、]|\bfeat\.?\b|\bwith\b", s)
        out = set()
        for p in parts:
            p = p.strip()
            if len(p) >= 2:
                out.add(p)
        return out

    @staticmethod
    def _titles_match(want: str, got: str) -> bool:
        """判断两个标题是不是同一首歌。

        规则（宽松但能挡住"同歌手的另一首歌"）：
          * 一方包含另一方（去掉括号、空白、大小写后）就算同一首；
            这能兼容 "Starry Sea" 与 "Starry Sea (PianoBox Music)"。
          * 否则看词集合的重合度，>60% 也算。
        """
        import re as _re

        def clean(s: str) -> str:
            s = (s or "").lower()
            s = _re.sub(r"\(.*?\)|（.*?）|\[.*?\]", " ", s)
            s = _re.sub(r"[\s\-_·・,，.。!！?？'\"”’“]+", "", s)
            return s

        a, b = clean(want), clean(got)
        if not a or not b:
            return False
        if a in b or b in a:
            return True
        # 词集合重合度
        ta = set(_re.findall(r"[a-z0-9]+|[\u3040-\u30ff\u4e00-\u9fff]+",
                             (want or "").lower()))
        tb = set(_re.findall(r"[a-z0-9]+|[\u3040-\u30ff\u4e00-\u9fff]+",
                             (got or "").lower()))
        if not ta or not tb:
            return False
        inter = len(ta & tb)
        return inter / max(1, min(len(ta), len(tb))) >= 0.6

    # ------------------------------------------------------------ 对外接口
    def scale_hint(self) -> None:
        """占位：保持接口稳定。"""

    # ------------------------------------------------------------ 位置
    def position(self) -> float:
        """歌词同步位置（秒），含 LRC 和用户的对时偏移。"""
        with self._lock:
            return self._lyric_position(self.raw_position())

    def _lyric_position(self, raw: float, offset_ms: int | None = None) -> float:
        if offset_ms is None:
            offset_ms = int(CONFIG.get("behavior.lyric_offset_ms", 0))
        pos = raw + self._offset_correction - offset_ms / 1000.
        duration = self.song.duration_s if self.song else 0.0
        if self.source_kind == "apple":
            duration = self._apple_dur or duration
        return max(0.0, min(pos, duration) if duration > 0 else pos)

    def raw_position(self, expected_song_id: int | None = None) -> float | None:
        """Media progress in seconds, or None for a superseded UI snapshot."""
        with self._lock:
            song = self.song
            if expected_song_id is not None and expected_song_id != (song.song_id if song else 0):
                return None
            duration = song.duration_s if song else 0.0
            if self.source_kind == "apple":
                pos = self._apple_pos
                duration = self._apple_dur or duration
            else:
                now = time.monotonic()
                predicted = self._anchor_pos + (now - self._anchor_at) * self._rate
                pos = self._ncm_position()
                if pos is None:
                    if getattr(self._nstate, "settling_audio_transition", False):
                        # An output handoff can briefly stop the audio stream
                        # while the client still reports playing.
                        edge = getattr(self._nstate, "background_hold_since", None)
                        start = (self._anchor_at if edge is None else
                                 max(self._anchor_at, min(now, edge)))
                        predicted = self._anchor_pos + (start - self._anchor_at) * self._rate
                        if self._rate and now > start:
                            holds = self._audio_clock_holds
                            if holds and holds[-1][1] == start:
                                start = holds.pop()[0]
                            holds.append((start, now))
                    predicted = self._correct_background_edge(predicted, now)
                    pos = predicted
                    if song and duration > 0:
                        pos = self._align_native_progress(song, duration, now, pos)
                else:
                    # The client can report the next song before it is published
                    # here. Keep a matching anchor for that short handoff.
                    jump = abs(pos - predicted) > 1.35
                    self._accept_client_position(
                        jump, repeat=jump and self._near_repeat(duration, predicted, pos))
                    self._native_progress_sample = None
                    self._native_reanchor_candidate = None
                    self._native_phase_error = 0.0
                    self._unconfirmed_clock_edge = None
                if (pos is not None and song is not None and duration > 0
                        and pos >= duration and self._rate > 0 and not self._waiting_for_position):
                    if self._playback_end_at is None:
                        self._playback_end_at = now - (pos - duration) / self._rate
                else:
                    self._playback_end_at = None
                self._anchor_pos = max(0., min(pos, duration) if duration > 0 else pos)
                self._anchor_at = now
            return max(0.0, min(pos, duration) if duration > 0 else pos)

    def _correct_background_edge(self, pos: float, now: float) -> float:
        pending = self._unconfirmed_clock_edge
        if pending is None:
            return pos
        edge = getattr(self._nstate, "background_transition", None)
        if edge is None or edge[0] != self._is_playing:
            return pos
        earliest, assumed = pending
        actual = edge[1]
        if not earliest <= actual <= now:
            return pos
        # The background reader gives commands 1.5 s to take effect. A first
        # observation later than that (e.g. after minimizing the client) only
        # confirms that playback is still in the same state.
        if actual - assumed > 1.5:
            self._unconfirmed_clock_edge = None
            return pos
        # Replace the assumed pause/resume instant once, even if the command
        # was reflected locally before audio confirmation. A handoff already
        # froze parts of this interval, so do not subtract those parts twice.
        start, end = sorted((actual, assumed))
        elapsed = end - start
        for held_from, held_until in self._audio_clock_holds:
            elapsed -= max(0., min(end, held_until) - max(start, held_from))
        self._unconfirmed_clock_edge = None
        self._clock_state_since = actual
        add_time = (actual < assumed) == self._is_playing
        return pos + elapsed if add_time else pos - elapsed

    def _align_native_progress(self, song, duration: float, now: float, predicted: float) -> float:
        read_progress = getattr(self._nstate, "progress_observation", None)
        if read_progress is None:
            return predicted
        observation = read_progress()
        if observation is None:
            self._native_reanchor_candidate = None
            self._native_phase_error = 0.0
            return predicted
        sample, observed_at = observation
        name, artist, fraction, step_at, playing = sample
        if self._confirmed_seek_at is not None and step_at <= self._confirmed_seek_at:
            # Re-reading the same old slider advances observed_at, not step_at.
            return predicted
        # Metadata resolution can replace the display title. Match the actual
        # client title that selected this song before using its playhead.
        want_name, want_artist = self._client_track or (song.name.strip(), song.artists.strip())
        if not self._same_client_track((want_name, want_artist), name, artist):
            self._native_reanchor_candidate = None
            self._native_phase_error = 0.0
            return predicted
        self._unconfirmed_clock_edge = None
        # Correct small presentation errors over elapsed playback time.
        # Never step a running lyric clock backwards just because one fill
        # update was observed a little late.
        if playing and self._rate and self._native_phase_error:
            limit = max(0., now - self._anchor_at) * .25
            correction = max(-limit, min(limit, self._native_phase_error))
            predicted += correction
            self._native_phase_error -= correction
        previous = self._native_progress_sample
        if sample == previous:
            self._native_reanchor_candidate = None
            return predicted
        position = fraction * duration
        # The accessibility fill changes roughly once per second.
        measured = min(duration, position + (min(1.0, max(0.0, now - step_at)) if playing else 0.0))
        first = previous is None
        paused_seek = previous is not None and not previous[4] and not playing and previous[2] != fraction
        discontinuity = abs(measured - predicted) > 1.35 or paused_seek
        if not (self._waiting_for_position or first or discontinuity):
            self._native_progress_sample = sample
            self._native_reanchor_candidate = None
            if previous[4] != playing:
                self._native_phase_error = 0.0
                return measured
            self._native_phase_error = measured - predicted if playing else 0.0
            return predicted

        self._native_phase_error = 0.0
        # During a renderer rebuild the same title can briefly expose an old
        # fill or an intermediate layout. Confirm over separate UIA reads.
        candidate = self._native_reanchor_candidate
        if candidate is not None:
            value, started_at, last_seen = candidate
            elapsed = observed_at - started_at
            change = position - value
            plausible = -0.15 <= change <= elapsed + 1.15 if playing else abs(change) <= 0.15
            near_restart = playing and self._near_repeat(duration, predicted, value)
            # Cold attach has no previous verified position. Two independent
            # same-track observations with plausible movement also suffice
            # when a background renderer samples more slowly than 650 ms.
            max_gap = 2.0 if self._waiting_for_position else (1.05 if near_restart else .65)
            if not self._waiting_for_position and not near_restart and (change > 0 or not playing):
                # A slow but still fresh native reader can report every
                # 0.7–1 s. Accept corroborating motion (or a settled paused
                # fill) up to its actual freshness limit, not a faster poll rate.
                from ..netease_state import UIA_PROGRESS_MAX_AGE
                max_gap = UIA_PROGRESS_MAX_AGE
            if plausible and observed_at - last_seen <= max_gap:
                if elapsed >= .32:
                    self._native_progress_sample = sample
                    self._native_reanchor_candidate = None
                    self._accept_client_position(discontinuity, repeat=near_restart)
                    return measured
                self._native_reanchor_candidate = (value, started_at, observed_at)
                return predicted
        self._native_reanchor_candidate = position, observed_at, observed_at
        return predicted

    def _near_repeat(self, duration: float, predicted: float, position: float) -> bool:
        # Only consider a same-track running clock crossing the end. A seek
        # receipt can lag behind the first observed change of the slider.
        if (duration <= 0 or self._pending_play is False or self._waiting_for_position
                or self._seek_pending()):
            return False
        # _apply_playing reads the clock before updating the local play flag.
        # The transport may already have resumed after a stop at the very end.
        playing = self._real_playing()
        if playing is False or (playing is None and not self._is_playing):
            return False
        if predicted >= duration - 2. and predicted - position > 2.:
            # After a background stall the first slider update can arrive
            # well into the intro. Cross-check it against elapsed time at EOF.
            elapsed = (time.monotonic() - self._playback_end_at
                       if self._playback_end_at is not None else predicted - duration)
            if 0. <= position <= 4. or abs(position - elapsed) <= 1.35:
                return True
        # An absolute clock can return after the meter has already wrapped.
        # Keep previewing only while both clocks are in that same opening.
        return bool(self._repeat_restart and self.lyrics.lines and
                    self._lyric_position(max(position, predicted)) < self.lyrics.lines[0][0])

    def _sync_background_repeat(self) -> bool:
        """Continue the clock when a fresh, unchanged track outlives its end."""
        with self._lock:
            song = self.song
            ended_at = self._playback_end_at
            if (song is None or song.duration_s <= 0 or ended_at is None
                    or not self._is_playing or self._pending_play is False or self._seek_pending()
                    or getattr(self._nstate, "settling_audio_transition", False)):
                return False
            now = time.monotonic()
            sound_at = getattr(self._nstate, "background_sound_at", float("-inf"))
            if sound_at < ended_at + .9 or not 0 <= now - sound_at <= .5:
                return False
            if self._real_playing() is not True or self._ncm_position() is not None:
                return False
            self._reanchor((now - ended_at) % song.duration_s)
            self._native_progress_sample = None
            self._native_reanchor_candidate = None
            self._accept_client_position(True, repeat=True)
            log.info("同一首歌在末尾后仍在播放，已恢复循环进度（%d）", song.song_id)
            return True

    def _accept_client_position(self, discontinuity: bool, *, repeat: bool = False) -> None:
        if self._waiting_for_position or discontinuity:
            self._position_revision += 1
            self._repeat_restart = repeat
        self._waiting_for_position = False
        self._client_cue_index = -1
        self._client_cue_at = None

    def _ncm_position(self) -> float | None:
        """调试通道给出的真实进度（秒）；不可用时返回 None。

        **只在纯内存里读缓存**：真正的 CDP 调用发生在
        `netease_state.NcmPlayState` 的后台线程里（每 150ms 一次），
        这里只做"上次真实值 + 流逝时间"的外推。
        这样 `position()` 即使被 120fps 的绘制每帧调用，也不会阻塞界面。
        """
        try:
            src = getattr(self, "_nstate", None)
            if src is None:
                return None
            matching_position = getattr(src, "position_for_track", None)
            if callable(matching_position):
                song = self.song
                if song is None:
                    return None
                if self._confirmed_seek_at is not None:
                    return matching_position(song.song_id, song.name, song.artists,
                                             observed_after=self._confirmed_seek_at)
                return matching_position(song.song_id, song.name, song.artists)
            f = getattr(src, "position", None)
            if not callable(f):
                return None
            return f()
        except Exception:
            return None

    def _reanchor(self, pos: float) -> None:
        with self._lock:
            self._confirmed_seek_at = None
            self._anchor_pos = max(0.0, pos)
            self._anchor_at = time.monotonic()
            self._clock_state_since = self._anchor_at
            self._unconfirmed_clock_edge = None
            self._audio_clock_holds.clear()
            self._native_phase_error = 0.0
            self._playback_end_at = None

    def begin_panel_seek(self, song_id, title, artist):
        """Bind this release to the song shown in the panel and supersede any earlier release."""
        with self._lock:
            track = self._track_identity(song_id, title, artist)
            if (self._closed or self.source_kind != "netease"
                    or not self._same_track_identity(track, self._published_track_identity())):
                return None
            self._panel_seek = (self._track_generation, track, time.monotonic())
            return self._panel_seek

    def _seek_pending(self) -> bool:
        # A queued command can expire without ever invoking its callback.
        return (self._panel_seek is not None and
                time.monotonic() - self._panel_seek[2] <= self._commands.max_age)

    def panel_seek_current(self, token) -> bool:
        with self._lock:
            if (token is None or self._panel_seek is not token
                    or token[0] != self._track_generation or self._closed
                    or self.source_kind != "netease"
                    or not self._same_track_identity(token[1], self._published_track_identity())):
                return False
            # The reader can move to the next track while the engine poll is
            # still publishing the old one. Check its in-memory ID both before
            # dispatch and at receipt, even if both songs share a title.
            read_state = getattr(self._nstate, "state", None)
            if token[1][0] and callable(read_state):
                source = read_state(max_age=2.0)
                if (isinstance(source, dict) and source.get('id')
                        and str(source['id']) != str(token[1][0])):
                    self._panel_seek = None
                    return False
            return True

    def cancel_panel_seek(self, token) -> None:
        """An unsuccessful drag must not suppress subsequent natural repeats."""
        with self._lock:
            if self._panel_seek is token:
                self._panel_seek = None

    def apply_confirmed_seek(self, token, position: float, observed_at: float,
                             *, playing: bool | None = None) -> bool:
        """Align progress and lyrics to the same verified client sample."""
        with self._lock:
            if (not self.panel_seek_current(token) or isinstance(position, bool)
                    or not math.isfinite(position) or position < 0):
                return False
            self._panel_seek = None
            now = time.monotonic()
            elapsed = max(0., now - observed_at)
            if playing is None or playing == self._is_playing:
                advance = elapsed * self._rate
            else:
                # A play/pause edge may arrive between the client sample and
                # its delivery. Credit only the playing side of that interval.
                edge = min(now, max(observed_at, self._clock_state_since))
                advance = (edge - observed_at) if playing else (now - edge) * self._rate
            actual = position + advance
            duration = self.song.duration_s
            notify = getattr(self._nstate, 'note_seek_request', None)
            if playing is not None and callable(notify):
                notify(position, self.song.song_id, observed_at=observed_at, playing=playing)
            self._reanchor(min(duration, actual) if duration > 0 else actual)
            self._confirmed_seek_at = observed_at
            self._native_progress_sample = self._native_reanchor_candidate = None
            self._accept_client_position(True)
        self._notify_assets()
        return True

    # ------------------------------------------------------------ 状态核实
    def probe_actual_playing(self) -> bool | None:
        """粗略探测网易云此刻是否真的在出声。

        用默认输出设备的音频电平。**它不能用来决定播放状态**：
        音乐淡出、别的程序出声、歌曲间隙静音都会干扰，
        用它去改状态就会出现"暂停了但字幕还在走"（真实踩过）。

        它只有一个用途：发现"我们发的指令网易云没收到"，并**仅记录**，
        绝不覆盖用户的显式操作。
        """
        return ctrl.audio_is_playing()

    def _verify_playing_async(self, expect: bool, delay: float = 0.45,
                              silent_is_evidence: bool = True,
                              informational: bool = False) -> None:
        """延迟核实播放状态。

        **默认只用于发现"网易云没收到指令"，不用于推翻用户的操作。**

        这条约束是从真实故障里学到的：用户按暂停后，本函数探测到
        "还有声音"（音乐正在淡出，或别的程序在出声），于是把状态改回
        「播放」—— 用户看到的正是"暂停了但字幕还在走"。
        音频探测在这种瞬间是不可靠的，**不能用它否定用户的显式操作**。

        informational=True（用户主动操作时用）：只记录实际情况，
        绝不修改状态。用户的意图就是最终状态。

        另外带一个**意图代次**保护：只要在等待期间用户又操作过播放状态，
        本次核实就直接作废 —— 否则例如"换歌核实"会把用户刚按的暂停
        在 0.9 秒后翻回播放。
        """
        gen = self._intent_gen

        def worker():
            time.sleep(delay)
            if self._intent_gen != gen:
                return      # 等待期间用户又操作过，本次核实作废
            actual = self.probe_actual_playing()
            if actual is None:
                return
            if informational:
                if actual != expect:
                    log.info("（仅记录）实际为%s，与预期「%s」不同 —— "
                             "不影响歌词，若音乐确实没动可再按一次",
                             "播放" if actual else "暂停",
                             "播放" if expect else "暂停")
                return
            if self._intent_gen != gen:
                return      # 探测本身耗时，期间可能又被操作
            if actual is False and not silent_is_evidence:
                return          # 无声不算证据（换歌间隙）
            if actual == self._is_playing:
                return
            # 这是**探测到的真实状态**（靠音频有无判断），记下来并统一应用
            self._detected_playing = bool(actual)
            self._detected_at = time.monotonic()
            self._apply_playing(bool(actual))
            log.info("状态核实：实际为%s，与预期「%s」不符，已纠正",
                     "播放" if actual else "暂停",
                     "播放" if expect else "暂停")

        try:
            threading.Thread(target=worker, daemon=True,
                             name="nf-verify-play").start()
        except Exception as exc:
            log.debug("启动核实线程失败: %r", exc)

    def current_index(self) -> int:
        """当前应显示的歌词行下标。"""
        with self._lock:
            return self._lyric_sample(self.lyrics.lines, self.raw_position())[1]

    def _lyric_sample(self, lines, raw: float) -> tuple[float, int, int, float | None]:
        """One offset read for the cue, its next boundary and the published position."""
        offset_ms = int(CONFIG.get("behavior.lyric_offset_ms", 0))
        position = self._lyric_position(raw, offset_ms)
        if self._waiting_for_position:
            # The first observed text may be halfway through a line. Only a
            # confirmed adjacent transition gives us a relative timing anchor.
            # Never publish this as a media position or reapply the LRC tag.
            client = self._client_cue_index
            if not 0 <= client < len(lines):
                return position, -1, offset_ms, None
            if self._client_cue_at is None or not offset_ms:
                return position, client, offset_ms, None
            now = time.monotonic() if self._is_playing else self._clock_state_since
            elapsed = max(0., now - self._client_cue_at)
            at = lines[client][0] + elapsed - offset_ms / 1000.
            # Do not run through a whole song on stale desktop text.
            limit = min(len(lines) - 1, client + int(offset_ms < 0))
            index = min(limit, max(0, self._line_index(lines, at)))
        else:
            at = raw + self._offset_correction - offset_ms / 1000.
            index = self._line_index(lines, position)
            limit = len(lines) - 1
        remaining = lines[index + 1][0] - at if self._is_playing and index < limit else None
        return position, index, offset_ms, remaining

    def _bootstrap_client_cue(self, now: float) -> None:
        """Read an *actual* client cue while a minimized timeline is unavailable.

        Only the polling worker enumerates the optional desktop lyric window.
        Matching text is enough for display, even halfway through a long cue.
        """
        with self._lock:
            if (not self._waiting_for_position or not self.lyrics.lines
                    or now - self._client_cue_checked_at < .24
                    or not CONFIG.get('source.use_desktop_lyric', True)):
                return
            self._client_cue_checked_at = now
            generation, lyrics, previous = self._track_generation, self.lyrics, self._client_cue_index
        try:
            text = (win32_api.get_desktop_lyric_line() or '').strip()
        except Exception:
            text = ''
        index = _desktop_cue_index(lyrics, text, previous)
        with self._lock:
            if (generation == self._track_generation and self._waiting_for_position
                    and self.lyrics is lyrics and self._client_cue_checked_at == now):
                if index != previous:
                    self._client_cue_at = (now if self._is_playing and previous >= 0
                                           and index == previous + 1 else None)
                self._client_cue_index = index

    @staticmethod
    def _line_index(lines, position: float) -> int:
        return bisect_right(lines, position, key=lambda line: line[0]) - 1

    def next_line_text(self, index: int) -> str:
        """取下标之后那一句（用于界面显示"下一句"）。没有则返回空串。"""
        lines = self.lyrics.lines
        nxt = index + 1
        if 0 <= nxt < len(lines):
            return lines[nxt][1]
        return ""

    def is_intro(self) -> bool:
        """是否还在前奏（还没到第一句歌词）。

        界面用它来决定是显示歌名还是显示歌词。
        """
        lines = self.lyrics.lines
        if not lines:
            return True
        return self.position() < lines[0][0]

    # ------------------------------------------------------------ 控制
    def _trace(self, tag: str, msg: str, t0: float | None = None) -> None:
        """带高精度时间戳的诊断日志（专治"操作后延迟很久"这类问题）。

        静态分析只能证明"代码里看不出延迟"，真机上到底慢在哪一段
        必须按时间戳量。tag 用于把同一次操作的多条打点串起来。
        """
        if t0 is None:
            log.info("[计时 %s] %s", tag, msg)
        else:
            log.info("[计时 %s] %s（+%.1f ms）", tag, msg,
                     (time.perf_counter() - t0) * 1000.0)

    def is_playing_now(self) -> bool:
        """当前界面和进度共同使用的播放状态。"""
        return self._is_playing

    def _reconcile_playing(self, want: bool | None, *,
                           allow_send: bool = True,
                           tag: str = "核对",
                           generation: int | None = None,
                           source_at_request: str | None = None,
                           keep_foreground: bool = False) -> bool | None:
        """Send a playback intent once, then reconcile with the player."""
        def current() -> bool:
            return (not self._closed
                    and (generation is None or self._intent_gen == generation)
                    and (source_at_request is None
                         or self.source_kind == source_at_request))

        def commit(playing: bool) -> None:
            with self._lock:
                if current():
                    self._detected_playing = playing
                    self._detected_at = time.monotonic()
                    if self._is_playing != playing:
                        self._apply_playing(playing)

        if not current():
            return None
        real = (self._detected_playing if self.source_kind == "apple"
                else self._real_playing())
        if real is not None:
            commit(real)

        if want is None:
            return real

        # ② 一致就不动作（这一步防的是"重复切换"）
        if real == want and getattr(self._nstate, "settling_audio_transition", False) is not True:
            if not current():
                return None
            self._trace(tag, "实际已是%s，无需发指令"
                        % ("播放" if want else "暂停"))
            return real

        if not allow_send:
            return real

        if self.source_kind == "apple":
            if not current():
                return None
            src = self._apple_src()
            ok = bool(src and src.send("play_only" if want else "pause_only"))
            log.info("%s -> %s（Apple Music SMTC %s）", tag,
                     "播放" if want else "暂停", "已投递" if ok else "失败")
            with self._lock:
                if current():
                    self._apply_playing(want)
            return want

        control_options = {"keep_foreground": True} if keep_foreground else {}
        settle = float(self._cmd_settle)
        if settle <= 0:
            # The synchronous test mode uses the same one-shot fallback.
            if not current():
                return None
            self._cmd_at = time.monotonic()
            sent = ctrl.play_pause(use_debugger=False, **control_options)
            with self._lock:
                if current() and sent:
                    self._apply_playing(want)
            return want if sent else None

        # Choose one transport before sending. A timeout after sending has
        # ambiguous delivery, so it must not trigger a second, inverse toggle.
        console = None
        from ..netease_state import UiaPlayState
        # The background reader already checks for CDP upgrades. While UIA is
        # active, a refused connection would delay every key press on Windows.
        if CONFIG.get("behavior.ncm_enabled", True) and not isinstance(self._nstate, UiaPlayState):
            from .. import ncm_boot, ncm_console
            if ncm_boot.port_open():
                candidate = ncm_console.console()
                if candidate.available():
                    console = candidate

        if not current():
            return None
        # A track handoff can briefly close the old audio stream before the
        # next one starts. A toggle in that gap can resume an already paused
        # client; skipping it can lose a real pause request. Wait on the
        # command worker for the background reader to distinguish the two.
        if console is None:
            handoff_deadline = time.monotonic() + 1.3
            while getattr(self._nstate, "settling_audio_transition", False) is True:
                if not current():
                    return None
                if time.monotonic() >= handoff_deadline:
                    break
                time.sleep(.02)
        if not current():
            return None
        real = self._real_playing()
        if real == want:
            commit(want)
            return real
        self._cmd_at = time.monotonic()
        if console is not None:
            sent = console.control("play" if want else "pause")
            self._request_source_refresh()
        else:
            sent = ctrl.play_pause(use_debugger=False, **control_options)
        if sent and console is None:
            note_command = getattr(self._nstate, "note_playback_command", None)
            if callable(note_command):
                if isinstance(self._nstate, UiaPlayState):
                    note_command(want, sent_at=self._cmd_at)
                else:
                    note_command(want)
        if sent and real is None:
            with self._lock:
                if current():
                    self._apply_playing(want)
            self._notify_assets()
        self._trace(tag, "%s一次%s指令" %
                    ("已发送" if sent else "未确认发送", "播放" if want else "暂停"))

        # Even when a newer intent is queued, allow the in-flight command to
        # settle before another media toggle is issued. Ignore superseded UI updates.
        deadline = time.monotonic() + settle
        while not self._closed and time.monotonic() < deadline:
            now_real = self._real_playing()
            if now_real == want:
                commit(now_real)
                self._trace(tag, "播放器已确认%s" % ("播放" if want else "暂停"))
                return now_real
            time.sleep(0.01)

        if not current():
            return None
        final = self._real_playing()
        if not current():
            return None
        if final is not None:
            commit(final)
            log.info("%s 指令确认超时，界面按实际状态校正为%s",
                     tag, "播放" if final else "暂停")
            return final
        # Delivery does not mean that the client accepted the action. Keep
        # the last confirmed state if the renderer disappears mid-command.
        log.info("%s 无法核实指令结果", tag)
        return None

    def _apply_playing(self, playing: bool) -> None:
        """把本地状态（锚点/速率/意图）设成指定值。

        **所有改播放状态的地方都必须走这里** —— 早先散在好几处手写
        `self._is_playing = ...` 加锚点赋值，漏一处就会出现
        "界面说在播、进度却不动"这类不一致。
        """
        with self._lock:
            self._anchor_pos = self.raw_position()
            now = time.monotonic()
            self._anchor_at = now
            if playing != self._is_playing:
                if playing and self._client_cue_at is not None:
                    self._client_cue_at += max(0., now - self._clock_state_since)
                self._unconfirmed_clock_edge = self._clock_state_since, now
                self._clock_state_since = now
                self._native_phase_error = 0.0
            self._rate = 1.0 if playing else 0.0
            self._is_playing = bool(playing)
            if self.source_kind == "netease":
                self._anchor_pos = max(0., self._correct_background_edge(self._anchor_pos, now))
            if not playing:
                self._playback_end_at = None

    def toggle_play(self, *, origin: str = "engine") -> None:
        """切换播放/暂停（点悬浮窗按钮 / 右键菜单）。

        **不再"盲目翻转内部状态"** —— 那是"状态搞反"的根因
        （详见 `_reconcile_playing` 的说明）。
        现在走统一的多步核实：先读真实状态，再决定发什么、发完核实。
        """
        t0 = time.perf_counter()
        with self._lock:
            if self._closed:
                return
            source_at_request = self.source_kind
            real = (self._detected_playing if source_at_request == "apple"
                    else self._real_playing())
            now = time.monotonic()
            pending = self._pending_play
            if now - self._intent_at > self._commands.max_age and not self._play_cmd_lock.locked():
                pending = None
                self._pending_relative = None
            relative = (source_at_request == "netease" and pending is None and
                        (self._pending_relative is not None or self._relative_in_flight
                         or (real is None and self._detected_playing is None)))
            if relative:
                self._pending_relative = not self._pending_relative
                want = None
            elif pending is not None:
                want = not pending
            else:
                want = not (self._is_playing if real is None else real)
            self._intent_at = now
            self._pending_play = want
            self._intent_gen += 1
            generation = self._intent_gen
        self._trace("pause", "切换请求（%s）：真实状态=%s -> 目标=%s"
                    % (origin, "?" if real is None else ("播放中" if real else "已暂停"),
                       "按实际状态切换" if relative else ("播放" if want else "暂停")), t0)
        def verify() -> None:
            try:
                with self._play_cmd_lock:
                    if relative:
                        with self._lock:
                            if self._closed or self._intent_gen != generation:
                                return
                            odd, self._pending_relative = self._pending_relative, None
                            if not odd or self.source_kind != source_at_request:
                                return
                            self._relative_in_flight = True
                        try:
                            before = self._real_playing()
                            if before is not None:
                                self._reconcile_playing(not before, tag="首次切换",
                                                        source_at_request=source_at_request,
                                                        keep_foreground=origin == "hotkey")
                            elif win32_api.is_netease_running() and not self._closed:
                                # The normal controller reads the client directly if
                                # available, otherwise delivers one relative toggle.
                                # Never teach the audio reader an invented target.
                                ctrl.play_pause(keep_foreground=origin == "hotkey")
                                self._request_source_refresh()
                        finally:
                            with self._lock:
                                self._relative_in_flight = False
                    else:
                        self._reconcile_playing(want, tag="切换",
                                                generation=generation,
                                                source_at_request=source_at_request,
                                                keep_foreground=origin == "hotkey")
            except Exception as exc:
                log.info("播放状态后台核实失败: %r", exc)
            finally:
                with self._lock:
                    latest = self._intent_gen == generation
                    if latest:
                        self._pending_play = None
                        self._pending_relative = None
                if latest:
                    if relative and not self._closed:
                        self.resync_playing_now()
                    self._notify_assets()

        if self._cmd_settle <= 0:
            verify()             # 测试/无核实模式仍保持同步语义
        else:
            with self._lock:
                # A late caller must not replace a newer worker submitted by
                # the hotkey/UI thread. Each callback includes previous taps'
                # parity, so consecutive pending toggles need only one slot.
                if self._intent_gen == generation and not self._commands.submit(
                        verify, replace_key="play_toggle"):
                    self._pending_play = None
                    self._pending_relative = None

    def control_from_hotkey(self, action: str) -> None:
        """本程序快捷键按下的处理：**直接控制网易云**，再同步状态。

        和 `sync_from_hotkey` 的区别：
          · `sync_from_hotkey` 假设"网易云自己也收到了同一个热键、已经执行"，
            所以它只同步、绝不再发指令。
          · 本方法用于**钩子已吞掉按键**的场景（网易云收不到），
            因此必须由我们发指令，否则按下去什么都不会发生。
        """
        try:
            if action == "play":
                self.toggle_play(origin="hotkey")
            elif action in ("next", "prev"):
                direction = 1 if action == "next" else -1
                self._commands.submit(lambda: self._send_track_command(
                    direction, keep_foreground=True))
        except Exception as exc:
            log.info("快捷键控制失败(%s): %r", action, exc)

    def sync_from_hotkey(self, action: str) -> None:
        """用户按了网易云的全局快捷键时，同步本地状态。

        注意这里**不是拦截后转发**：系统会把同一个热键同时通知网易云和
        本程序，网易云自己已经执行了动作，我们只负责把歌词状态对齐，
        所以绝不能再去发一次指令（那样会切换两次，等于没反应）。

        三个必须守住的约束（都是从真实故障里总结的）：
          1. **只有切歌才把进度归零**。早先写成"非 play 一律归零"，
             于是 Ctrl+/ 一旦被误认成 next，进度就跳到 0 ——
             用户看到的现象正是"按暂停结果进度归零"。
          2. 暂停时**先固化当前位置再冻结**，恢复时接着走，不重置。
          3. 切换后**延迟核实方向**（_verify_playing_async）：
             我们只是"猜"网易云切到了哪一边，如果起始状态就猜错，
             之后每次都会反。用实际音量兜底纠正。
        """
        if action in ('next', 'prev'):
            # The client may already have handled this shared hotkey; bind its
            # direction to our last published song, not a newer source sample.
            self._note_track_direction(-1 if action == 'prev' else 1, use_source=False)
        with self._lock:
            self._intent_gen += 1     # 用户显式操作：作废进行中的异步核实
            if action == "play":
                want = not self._is_playing
                self._apply_playing(want)
                log.info("检测到用户按播放/暂停快捷键 -> 本地同步为 %s",
                         "播放" if want else "暂停")
                expect = want
            else:
                # **只有切歌动作**才把进度归零，等标题轮询发现新曲后重新载入
                self._reanchor(0.0)
                self._offset_correction = 0.0
                self._is_playing = True
                self._rate = 1.0
                log.info("检测到用户按下 %s 快捷键 -> 进度归零，等待新曲",
                         action)
                expect = True

        # 切换方向核实：放在锁外，避免探测阻塞其他调用
        if action == "play":
            self._verify_playing_async(expect)
        else:
            self._request_source_refresh()

    def next_track(self) -> None:
        self._commands.submit(self._next_track_sync)

    def _next_track_sync(self) -> None:
        self._send_track_command(1)

    def prev_track(self) -> None:
        self._commands.submit(self._prev_track_sync)

    def _prev_track_sync(self) -> None:
        self._send_track_command(-1)

    @staticmethod
    def _track_identity(song_id, name, artist):
        if not song_id and not name:
            return None
        return (int(song_id or 0), str(name or '').strip(), str(artist or '').strip())

    @staticmethod
    def _same_track_identity(left, right):
        if left is None or right is None:
            return False
        if left[0] and right[0]:
            return left[0] == right[0]
        return bool(left[1]) and left[1:] == right[1:]

    def _published_track_identity(self):
        song = self.song
        return self._track_identity(song.song_id, song.name, song.artists) if song else None

    @staticmethod
    def _same_client_track(previous, name, artist):
        if not previous or previous[0] != name.strip():
            return False
        return (previous[1] == artist
                or [a.strip() for a in previous[1].split('/')] == [a.strip() for a in artist.split('/')])

    def _note_track_direction(self, direction, *, use_source=True, pending_send=False):
        origin = None
        # Pure cache read: commands must not add a network round-trip. The cache
        # can be ahead of the UI poll during rapid alternating controls.
        source = self._nstate
        if use_source and source not in (None, False):
            try:
                sample = source.state(max_age=2.0)
                if sample:
                    origin = self._track_identity(sample.get('id'), sample.get('title'), sample.get('artist'))
            except Exception:
                pass
        with self._lock:
            now = time.monotonic()
            self._track_direction_intents = [item for item in self._track_direction_intents
                                             if item.expires_at > now]
            origin = origin or self._published_track_identity()
            self._track_direction_serial += 1
            token = self._track_direction_serial
            direction = -1 if direction < 0 else 1
            self._track_direction_intents.append(
                _TrackDirectionIntent(token, direction, origin, now + (8.0 if pending_send else 2.0)))
            self._track_direction_intents = self._track_direction_intents[-32:]
            return token

    def _forget_track_direction(self, token):
        with self._lock:
            self._track_direction_intents = [item for item in self._track_direction_intents
                                             if item.token != token]

    def _send_track_command(self, direction, *, keep_foreground: bool = False):
        # Record only when a queued command is actually sent. Rejected/expired
        # queue entries cannot leak a previous-song direction into later tracks.
        token = self._note_track_direction(direction, pending_send=True)
        sent = False
        try:
            if self.source_kind == 'apple':
                src = self._apple_src()
                sent = bool(src and src.send('prev' if direction < 0 else 'next'))
            if not sent:
                if keep_foreground:
                    action = "prev" if direction < 0 else "next"
                    sent = ctrl.controller().send(action, keep_foreground=True)
                else:
                    sent = bool(ctrl.prev_track() if direction < 0 else ctrl.next_track())
        finally:
            if not sent:
                self._forget_track_direction(token)
            else:
                with self._lock:
                    for intent in self._track_direction_intents:
                        if intent.token == token:
                            # Slow CDP dispatch may still be in flight after 2s.
                            # Successful completion gets a short observation
                            # grace, capped by the original 8s absolute limit.
                            intent.expires_at = min(intent.expires_at, time.monotonic() + 2.0)
                self._request_source_refresh()

    def _bind_track_direction(self, new_identity):
        """Called under _lock exactly when a new track generation is accepted."""
        previous = self._published_track_identity()
        if self._same_track_identity(previous, new_identity):
            return
        now = time.monotonic()
        intents = [item for item in self._track_direction_intents if item.expires_at > now]
        matches = [item for item in intents if self._same_track_identity(item.origin, previous)]
        direction = matches[-1].direction if matches else 1
        cursor, history = self._track_direction_cursor, self._track_direction_history
        # A direct client "previous" can revisit the immediately preceding track.
        # At the end of a song, preserve forward motion for looping/shuffle play.
        if not matches and self.song and self._last_track_position is not None:
            duration = self.song.duration_s
            if (duration > 3 and self._last_track_position < duration - 3
                    and cursor > 0 and self._same_track_identity(history[cursor - 1], new_identity)):
                direction = -1
        self.transition_direction = direction
        # Only consume intents for the origin just left. Commands dispatched
        # from a newer client sample remain available for the next transition.
        self._track_direction_intents = [item for item in intents
                                         if not self._same_track_identity(item.origin, previous)]
        if not history:
            history, cursor = [new_identity], 0
        elif (0 <= cursor + direction < len(history)
              and self._same_track_identity(history[cursor + direction], new_identity)):
            cursor += direction
        elif direction < 0:
            history.insert(cursor, new_identity)
        else:
            history = history[:cursor + 1] + [new_identity]
            cursor += 1
        if len(history) > 32:
            trim = min(cursor, len(history) - 32)
            history, cursor = history[trim:trim + 32], cursor - trim
        self._track_direction_history, self._track_direction_cursor = history, cursor
        self._last_track_position = None

    # ------------------------------------------------------------ 轮询
    def poll(self, force: bool = False) -> bool:
        # Never block the state/cache worker behind a slow native read. Keep
        # one pending event, even if it lands after the poll copied the old
        # title. Re-read the current source rather than replaying old payloads.
        with self._poll_lock:
            if self._closed:
                return False
            if self._poll_busy:
                self._source_refresh_pending |= force
                return False
            self._poll_busy = True
        try:
            return self._poll_once(force=True) if force else self._poll_once()
        finally:
            with self._poll_lock:
                self._poll_busy = False
                refresh, self._source_refresh_pending = self._source_refresh_pending, False
            if refresh and not self._closed:
                self._cache_work.submit('state', self._poll_source_change)

    def _poll_once(self, force: bool = False) -> bool:
        """轮询一次。返回 True 表示状态有变化（界面需要重绘）。

        轮询间隔**按是否显示歌词自适应**（用户要求）：

        * **显示歌词时**：歌词要逐句对齐，位置由虚拟时钟推算，
          这里只需要按正常节奏核对"换歌了没有"，用设置里的间隔
          （behavior.reflow_interval_ms，默认 400ms）。

        * **不显示歌词时**：没有任何"倒计时"需要维护 ——
          曲目信息、封面、进度都是音乐软件**直接给的数据**，
          我们只要尽快发现"换歌了"即可。所以这里改用很短的间隔，
          换歌几乎是立刻反映到界面上。

        换句话说：歌词关掉之后就不再靠时钟去推算任何东西了。
        """
        if self._closed:
            return False
        changed = self._run_state_resync_due()
        show_text = True
        try:
            show_text = bool(CONFIG.get("window.show_text", True))
        except Exception:
            pass

        if show_text:
            # 歌词模式：正常节奏，够用且省资源
            interval = max(120, int(
                CONFIG.get("behavior.reflow_interval_ms", 400))) / 1000.0
        else:
            # 无歌词模式：只比对音乐软件给的曲目数据，越快越跟手
            interval = max(0.08, int(
                CONFIG.get("behavior.no_lyric_poll_ms", 150)) / 1000.0)

        now = time.monotonic()
        if not force and now - self._last_poll < interval:
            return changed
        self._last_poll = now

        # 0.5) 数据源：**固定网易云音乐**。
        #
        # 删减说明：完整版这里读 `behavior.music_source` 让用户在
        # "网易云 / Apple Music"之间选。用户要求"Apple Music 那部分也不用了，
        # 数据源直接固定为网易云音乐，不用留更改选项"，所以：
        #
        #   `behavior.music_source` 这个配置键已从 DEFAULTS 删除，
        #   设置界面上的选择器也删了。这里**硬编码走网易云**。
        #
        # 为什么不去把 `_apple_*` 那批方法和分支逐行删掉：
        # 试过两轮（启发式删会误伤 `__init__`/`poll` 这类核心方法；
        # 按行号删又因为行号偏移反复失败）。而它们现在**永远不会被执行**
        # （`self.source_kind` 只在下面这一处被赋值，且恒为 "netease"），
        # 留着是死代码，比"改坏核心路径"安全得多。
        # 真正生效的删减是**用户看得见的部分**：配置键、设置界面、日志文案。
        self.source_kind = "netease"

        # A fresh client snapshot is stronger evidence than a window scan:
        # transient enumeration failures must not clear a healthy CDP session.
        # state() only reads memory and must retain its two-second freshness limit.
        observed = None
        src = self._netease_state_src()
        if self._closed:
            return False
        if src is not None:
            # An opposite-state callback received during command verification
            # is deferred. Recheck the same cached observation after that window
            # so a missed event cannot leave the island inverted indefinitely.
            real = self._real_playing()
            if real is not None and (real != self._detected_playing or real != self._is_playing):
                self._on_netease_playing_changed(real)
            read_snapshot = getattr(src, "state", None)
            if callable(read_snapshot):
                try:
                    observed = read_snapshot(max_age=2.0)
                except Exception:
                    log.debug("读取曲目状态缓存失败", exc_info=True)
        has_client_snapshot = bool(observed and observed.get('title') and observed.get('id'))
        if observed and not observed.get('title'):
            # A renderer in early initialization can publish an ID/slider
            # before the corresponding title. Never pair it with another
            # window's title.
            observed = None

        # 1) 客户端在不在
        if not has_client_snapshot and not win32_api.is_netease_running():
            if self.state is not State.NO_CLIENT:
                self._reset(State.NO_CLIENT, "未检测到网易云音乐客户端")
                changed = True
            return changed

        # 2) 当前曲目
        if observed and observed.get('title'):
            from types import SimpleNamespace
            track = SimpleNamespace(name=observed['title'], artist=observed.get('artist') or '')
        else:
            track = win32_api.get_current_track()
        if not track or not track.name:
            # A background renderer can briefly lose its title while looping.
            # Retain the current cues only within the native freshness window
            # and with fresh audio. Require a matching title before wrapping.
            from ..netease_state import UIA_STATE_MAX_AGE
            sound_at = getattr(src, 'background_sound_at', float('-inf'))
            checked = time.monotonic()
            if (self.song and self._is_playing and self.lyrics.lines
                    and 0. <= checked - self._last_title_seen <= UIA_STATE_MAX_AGE
                    and 0. <= checked - sound_at <= .5):
                return changed
            if self.state is not State.NO_TRACK:
                self._reset(State.NO_TRACK, "等待播放…")
                changed = True
            return changed

        self._last_title_seen = time.monotonic()
        key = f"{track.name}\x00{track.artist}"
        if observed and observed.get('id'):
            key += f"\x00{observed['id']}"
        elif (self.song and self.song.song_id and self._last_title
              and (self._same_client_track(self._client_track, track.name, track.artist)
                   or (track.name == self.song.name and track.artist == self.song.artists))):
            # A short CDP outage must not turn the same known song back into
            # an anonymous search result and clear its already loaded assets.
            key = self._last_title
        if (self._last_title and observed and self.song
                and self.song.song_id and str(observed.get('id')) == str(self.song.song_id)):
            # The title API may resolve the first song before the stable ID
            # arrives. Upgrade that identity in place rather than clearing an
            # already visible lyric and starting the same network request twice.
            with self._lock:
                if key != self._last_title:
                    self._last_title = key
                    self._client_track = (track.name.strip(), track.artist.strip())
                    self.song.name, self.song.artists = track.name, track.artist
                    changed = True
                # Duration often arrives after the first ID. Native fractions
                # cannot resolve any cue until it is present, even though the
                # ID and title (and thus the poll key) have not changed.
                duration = int(observed.get('durationMs') or 0)
                if duration > 0 and duration != self.song.duration_ms:
                    self.song.duration_ms = duration
                    changed = True
                if observed.get('cover') and self.song.cover_url != observed['cover']:
                    self.song.cover_url = observed['cover']
                    changed = True
        if key != self._last_title:
            if (key == getattr(self, '_pending_track_key', None)
                    and now < getattr(self, '_track_retry_at', 0.0)):
                return changed
            self._pending_track_key = key
            self._track_retry_at = now + 2.0
            self._load_track(track.name, track.artist, observed=observed)
            if self.state is not State.NO_TRACK:
                self._last_title = key
            changed = True
            # **切歌后重新按真实状态确认一次，而不是沿用旧意图。**
            #
            # 用户反馈："暂停后再切下一首，音频条还是停着的"。
            # 原因是 _load_track 刻意"保留当前播放意图"，而网易云切歌后
            # **自己会开始播放** —— 于是音乐响了，程序却还认为在暂停，
            # 条子就一直停着。
            #
            # 不能立刻读：网易云更新界面按钮需要一两百毫秒，这时读到的
            # 还是旧值。所以延后一小段时间再确认（读不到就维持原状）。
            self._schedule_state_resync()
        elif self._sync_background_repeat():
            changed = True

        self._retry_due_assets()
        native_clock = getattr(src, 'use_native_clock', None)
        if callable(native_clock):
            native_clock(bool(has_client_snapshot and observed.get('positionMs') is None))
        self._bootstrap_client_cue(now)

        if observed and observed.get('positionMs') is not None:
            observed_identity = self._track_identity(observed.get('id'), track.name, track.artist)
            with self._lock:
                if self._same_track_identity(observed_identity, self._published_track_identity()):
                    self._last_track_position = max(0., float(observed['positionMs']) / 1000.)

        # 3) 当前行是否推进
        idx = self.current_index()
        if idx != self._index:
            self._index = idx
            changed = True

        return changed

    def _schedule_state_resync(self, delay: float = 0.55) -> None:
        """切歌后延后一次"按真实状态重新确认"。"""
        # The source read is cached. One replaceable deadline avoids creating
        # hundreds of sleeping threads during a burst of next/previous actions.
        with self._lock:
            if self._closed:
                return
            self._state_resync = (self._track_generation, self._intent_gen,
                                  time.monotonic() + delay)

    def _run_state_resync_due(self) -> bool:
        with self._lock:
            pending = self._state_resync
            if pending is None or time.monotonic() < pending[2]:
                return False
            if self._play_cmd_lock.locked():
                return False
            self._state_resync = None
            generation, intent, _ = pending
            if (self._closed or generation != self._track_generation
                    or intent != self._intent_gen):
                return False
        real = self._real_playing()
        with self._lock:
            if (real is None or self._closed or self._play_cmd_lock.locked()
                    or generation != self._track_generation
                    or intent != self._intent_gen or real == self._is_playing):
                return False
            self._detected_playing = bool(real)
            self._detected_at = time.monotonic()
            self._apply_playing(bool(real))
        log.info("切歌后按真实状态校正：%s", "播放中" if real else "已暂停")
        self._notify_assets()
        return True

    # ------------------------------------------------------------ 内部
    def _reset(self, state: State, message: str) -> None:
        with self._lock:
            if state is State.NO_CLIENT:
                self._is_playing = False
                self._rate = 0.0
                self._reanchor(0.0)
                self._detected_playing = None
                self._pending_play = None
                self._pending_relative = None
                self._intent_gen += 1
            self.state = state
            self.message = message
            self._track_generation += 1
            self._assets.discard_pending()
            self._cache_work.discard_pending()
            self._asset_retries.clear()
            self._asset_retry_attempts.clear()
            self._state_resync = None
            self.transition_direction = 1
            self._track_direction_intents.clear()
            self._track_direction_history.clear()
            self._track_direction_cursor = -1
            self._last_track_position = None
            self.song = None
            self._client_track = None
            self._native_progress_sample = None
            self._native_reanchor_candidate = None
            self._playback_end_at = None
            self._waiting_for_position = False
            self._repeat_restart = False
            self._panel_seek = None
            self._client_cue_index = -1
            self._client_cue_at = None
            self.cover = None
            self._cover_rev_counter += 1
            self.cover_rev = self._cover_rev_counter
            self._lyric_handover = ""
            self._no_lyric_resolved = True
            self._lyric_has_lines = False
            self.lyrics = netease.Lyrics()
            self._index = -1
            self._last_title = ""
            self._last_title_seen = float("-inf")
            self._pending_track_key = None
            self._track_retry_at = 0.0

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._intent_gen += 1
            self._panel_seek = None
            self.on_playing_changed = None
            self._track_generation += 1
            self._asset_retries.clear()
            self._state_resync = None
            self._track_direction_intents.clear()
        self._assets.close()
        self._cache_work.close()
        self._commands.close()

    def _notify_assets(self) -> None:
        # The app connects this callback to a queued Qt signal, never widgets.
        callback = self.on_playing_changed
        if callback is not None and not self._closed:
            try:
                callback()
            except Exception:
                log.debug("资源刷新通知失败", exc_info=True)

    def _schedule_asset_retry(self, generation, kind, callback):
        with self._lock:
            if self._closed or generation != self._track_generation:
                return
            attempt = self._asset_retry_attempts.get(kind, 0)
            self._asset_retry_attempts[kind] = attempt + 1
            delays = (2., 5., 15., 30., 60.)
            delay = delays[min(attempt, len(delays) - 1)]
            self._asset_retries[kind] = (generation, time.monotonic() + delay, callback)
        log.info("歌曲资源稍后重试：%s，%.0f 秒后", kind, delay)

    def _retry_due_assets(self):
        with self._lock:
            if self._closed:
                return
            online = bool(CONFIG.get('source.enabled', True))
            now = time.monotonic()
            for kind, (generation, deadline, callback) in list(self._asset_retries.items()):
                if generation != self._track_generation:
                    self._asset_retries.pop(kind, None)
                elif deadline <= now and (online or kind == 'resolve'):
                    self._asset_retries.pop(kind, None)
                    self._assets.submit(kind, callback)

    def _asset_succeeded(self, generation, kind):
        # Caller owns _lock so a previous song cannot clear the next song's retry.
        if generation == self._track_generation:
            self._asset_retries.pop(kind, None)
            self._asset_retry_attempts.pop(kind, None)

    def _load_track(self, name: str, artist: str, observed: dict | None = None) -> None:
        """Publish identity immediately; network work cannot hold up track polling."""
        observed = dict(observed or {})
        with self._lock:
            if self._closed:
                return
            # An ID arriving before the title lookup resolves is still the
            # same cold attachment. It does not prove playback started at 0.
            attaching = self.song is None or (
                self._waiting_for_position and not self.song.song_id
                and self._same_client_track(self._client_track, name, artist))
            self._waiting_for_position = (
                attaching and observed.get('positionMs') is None
                and (hasattr(self._nstate, 'progress_observation')
                     or hasattr(self._nstate, 'position_for_track')))
            self._client_cue_index = -1
            self._client_cue_at = None
            self._client_cue_checked_at = float("-inf")
            self._repeat_restart = False
            self._panel_seek = None
            self._bind_track_direction(self._track_identity(observed.get('id'), name, artist))
            self._track_generation += 1
            generation = self._track_generation
            self._assets.discard_pending()
            self._asset_retries.clear()
            self._asset_retry_attempts.clear()
            self._state_resync = None
            lines = self.lyrics.lines
            self._lyric_handover = (str(lines[self._index][1])
                                   if 0 <= self._index < len(lines) else "")
            self.song = netease.SongInfo(
                song_id=int(observed.get('id') or 0), name=name, artists=artist,
                cover_url=observed.get('cover') or '',
                duration_ms=int(observed.get('durationMs') or 0))
            self._client_track = (name.strip(), artist.strip())
            self._native_progress_sample = None
            self._native_reanchor_candidate = None
            self.cover = None
            self._cover_rev_counter += 1
            self.cover_rev = self._cover_rev_counter
            self.lyrics = netease.Lyrics()
            self._no_lyric_resolved = None
            self._lyric_has_lines = False
            self.state = State.RESOLVING
            self.message = "正在加载歌词…"
            self._index = -1
            self._offset_correction = 0.0
            self._reanchor(float(observed.get('positionMs') or 0) / 1000.0)
            info = self.song

        def current():
            return not self._closed and generation == self._track_generation

        def commit_lyrics(info, lyrics):
            with self._lock:
                if not current():
                    return
                self._asset_succeeded(generation, 'lyrics')
                if self._snapshot_row_type is tuple:
                    # The renderer reads published tracks many times. Freeze its
                    # own copy once; network/cache objects may still be reused.
                    lyrics = replace(lyrics, lines=tuple(lyrics.lines),
                                     trans_lines=tuple(lyrics.trans_lines))
                self.lyrics = lyrics
                self._no_lyric_resolved = not bool(lyrics.lines)
                self._lyric_has_lines = bool(lyrics.lines)
                self._offset_correction = -getattr(lyrics, 'offset_ms', 0) / 1000.0
                self.state = State.READY if lyrics.lines else State.NO_LYRIC
                self.message = ("" if lyrics.lines else
                                "纯音乐，请欣赏" if lyrics.is_instrumental else "暂无歌词")
                if not lyrics.lines:
                    self._lyric_handover = ""
                self._index = self.current_index()
            log.info("歌词已更新：%s (id=%s)，%d 行", name, info.song_id, len(lyrics.lines))
            self._notify_assets()

        def refresh_translation(info):
            if not current():
                return
            try:
                fresh = netease.fetch_lyrics(info.song_id, use_cache=False)
                if getattr(fresh, 'transient_error', False):
                    self._schedule_asset_retry(generation, 'translation', lambda: refresh_translation(info))
                    return
                with self._lock:
                    if current():
                        self._asset_succeeded(generation, 'translation')
                if fresh and fresh.trans_lines:
                    commit_lyrics(info, fresh)
            except Exception:
                log.debug("后台补取译文失败 %s", info.song_id, exc_info=True)
                self._schedule_asset_retry(generation, 'translation', lambda: refresh_translation(info))

        def load_lyrics(info):
            if not current():
                return
            try:
                lyrics = netease.fetch_lyrics(info.song_id)
            except Exception:
                log.warning("拉取歌词失败 %s", info.song_id, exc_info=True)
                self._schedule_asset_retry(generation, 'lyrics', lambda: load_lyrics(info))
                return
            if lyrics is None or getattr(lyrics, 'transient_error', False):
                self._schedule_asset_retry(generation, 'lyrics', lambda: load_lyrics(info))
                return
            publish_lyrics(info, lyrics)

        def publish_lyrics(info, lyrics):
            commit_lyrics(info, lyrics)
            with self._lock:
                if current() and netease.needs_translation_refresh(lyrics):
                    self._assets.submit('translation', lambda: refresh_translation(info))

        def load_cover(info):
            if not current():
                return
            try:
                data = netease.fetch_cover(info.song_id, info.cover_url)
            except Exception:
                log.warning("拉取封面失败 %s", info.song_id, exc_info=True)
                data = None
            if not data:
                self._schedule_asset_retry(generation, 'cover', lambda: load_cover(info))
                return
            commit_cover(data)

        def commit_cover(data):
            with self._lock:
                if not current():
                    return
                self._asset_succeeded(generation, 'cover')
                self.cover = data
                self._cover_rev_counter += 1
                self.cover_rev = self._cover_rev_counter
            self._notify_assets()

        def probe_cache(info):
            if not current():
                return
            try:
                lyrics = netease.fetch_cached_lyrics(info.song_id)
                data = netease.fetch_cached_cover(info.song_id)
            except Exception:
                log.debug('快速读取缓存失败 %s', info.song_id, exc_info=True)
                lyrics, data = None, None
            if not current():
                return
            if data is not None:
                commit_cover(data)
            if lyrics is not None:
                publish_lyrics(info, lyrics)
            with self._lock:
                if not current():
                    return
                if lyrics is None:
                    self._assets.submit('lyrics', lambda: load_lyrics(info))
                if data is None:
                    self._assets.submit('cover', lambda: load_cover(info))

        def enqueue(info):
            # Hold the generation lock across submission: a late resolver must
            # not replace the queued work of a newer song.
            with self._lock:
                if not current():
                    return
                self._asset_succeeded(generation, 'resolve')
                cursor = self._track_direction_cursor
                if 0 <= cursor < len(self._track_direction_history):
                    self._track_direction_history[cursor] = self._track_identity(info.song_id, info.name, info.artists)
                self.song = info
                self._cache_work.submit('cache', lambda: probe_cache(info))

        def resolve():
            if not current():
                return
            try:
                result = netease.resolve_song(name, artist)
            except Exception:
                log.warning("解析歌曲失败：%s", name, exc_info=True)
                result = None
            if result:
                enqueue(result)
            else:
                with self._lock:
                    if not current():
                        return
                    # The client still has a track. An empty playlist while
                    # starting or an offline search is not a track change.
                    self._schedule_asset_retry(generation, 'resolve', resolve)

        if info.song_id:
            enqueue(info)
        else:
            self._assets.submit('resolve', resolve)

    def snapshot(self) -> Snapshot:
        """生成界面用的快照。"""
        with self._lock:
            lines = self._snapshot_row_type(self.lyrics.lines)
            trans = self._snapshot_row_type(self.lyrics.trans_lines)
            raw = self.raw_position()
            position, index, offset_ms, remaining = self._lyric_sample(lines, raw)
            return Snapshot(
                state=self.state,
                song_id=self.song.song_id if self.song else 0,
                name=self.song.name if self.song else "",
                artist=self.song.artists if self.song else "",
                album=self.song.album if self.song else "",
                duration=self.song.duration_s if self.song else 0.0,
                position=position,
                cover_rev=self.cover_rev,
                index=index,
                lyric_offset_ms=offset_ms,
                next_lyric_in=remaining,
                lines=lines,
                trans=trans,
                message=self.message,
                is_playing=self.is_playing_now(),
                transition_direction=self.transition_direction,
                raw_position=raw,
                position_ready=not self._waiting_for_position,
                position_revision=self._position_revision,
                client_cue=self._waiting_for_position and index >= 0,
                repeat_restart=self._repeat_restart,
            )
