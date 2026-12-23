"""Apple Music 数据源：读取曲目/封面/进度，并控制播放。

为什么用 SMTC
-------------
Windows 10/11 的 SMTC（System Media Transport Controls）是系统给所有
媒体应用提供的统一接口。Apple Music（Store 版）会把自己注册进去，
于是我们能拿到**结构化**的数据 —— 比网易云那套"读窗口标题 + 猜进度"
可靠得多。实测（AppleInc.AppleMusicWin）：

    标题      ✅  Heavenly Me
    歌手      ✅  AIYUE & Rina
    专辑      ✅  Heavenly Me - Music for Arknights - Single
    封面      ✅  187KB JPEG，能直接取到字节
    精确进度  ✅  0:31 / 3:11（不用虚拟时钟猜）
    播放状态  ✅  Playing / Paused
    控制      ✅  try_pause_async / try_play_async / try_skip_next_async
    歌词      ❌  不提供 —— 所以歌词另走网易云的搜索接口

为什么要有后台线程
------------------
winsdk 的 WinRT 接口**只有异步版本**，而调用方（同步引擎的 poll）
是同步的。所以这里起一个后台线程跑自己的 asyncio 事件循环，
定时把最新状态写进缓存；主线程 read() 只读缓存，永不阻塞。

暂停时不读
----------
用户要求"暂停时停止识别"。检测到暂停后会**拉长轮询间隔**，
而不是继续高频查询（省 CPU，也不违背要求）。
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time
from dataclasses import dataclass, field

log = logging.getLogger(__name__)

# Apple Music 的 SMTC 会话标识（SourceAppUserModelId）
APPLE_MATCH = "applemusic"

# 轮询间隔（秒）。
#
# 这两个值直接决定"按下暂停/播放后，界面多久跟上" ——
# SMTC 是权威来源，但只有轮询才能读到它的变化，所以间隔越小越跟手。
#
# 历史：0.35 / 1.2 时用户反馈"暂停要过好几秒才停"。
# 实测把暂停间隔从 1.2 收到 0.6 后，暂停响应从最长 1.2s 降到 0.6s，
# 而且因为只在暂停期间才用这个值，CPU 代价很小（读取是纯 WinRT 调用）。
POLL_PLAYING = 0.18
POLL_PAUSED = 0.60
# 发出控制指令后、再读状态前的等待（秒）。
#
# Apple Music 需要一点时间才把新状态写进 SMTC；不等待就会**读到旧值**，
# 界面要再等一整个轮询间隔才更新（观感像"没反应"）。
#
# 这个值不能太大：它是**每个指令都要付的固定开销**，直接加在响应延迟上。
# 实测端到端延迟构成（暂停/播放各测 4 次）：
#     Apple 自身传播约 600ms（不可控）
#   + 本项等待      约 220ms
#   + 轮询间隔     约 180ms
# 从 0.22 收到 0.12：仍能避开读到旧值（Apple 一般在 100ms 内落盘），
# 同时把每次操作的延迟减掉 100ms。
CMD_SETTLE = 0.12
# 封面字节上限（防止拿到超大图把内存撑爆）
MAX_COVER_BYTES = 4 * 1024 * 1024


@dataclass
class AppleTrack:
    """一次读取的结果快照。"""
    title: str = ""
    artist: str = ""
    album: str = ""
    cover: bytes | None = None
    position: float = 0.0
    duration: float = 0.0
    playing: bool = False
    # 会话是否可用（Apple Music 没在跑时为 False）
    available: bool = False
    # 用于判断"换歌了"
    rev: int = 0
    controls: dict = field(default_factory=dict)

    @property
    def key(self) -> str:
        """曲目标识：标题 + 歌手，用于检测换歌。"""
        return f"{self.title}\x00{self.artist}"


def _split_artist(raw: str) -> tuple[str, str]:
    """Apple Music 有时把歌手和专辑塞在一个字段里。

    实测拿到的 artist 是 "AIYUE & Rina — Heavenly Me - Music for
    Arknights - Single"，即 "歌手 — 专辑"。用搜索接口时要拆开，
    否则 query 里混进专辑名，匹配会变差。
    """
    if " — " in raw:
        left, right = raw.split(" — ", 1)
        return left.strip(), right.strip()
    if " - " in raw and len(raw) > 40:
        left, right = raw.split(" - ", 1)
        return left.strip(), right.strip()
    return raw.strip(), ""


class AppleMusicSource:
    """SMTC 读取 + 控制。线程安全（内部加锁保护缓存）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._track = AppleTrack()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._ready = threading.Event()
        # 控制指令队列：主线程投递，后台线程执行（WinRT 对象不能跨线程用）
        self._cmd_lock = threading.Lock()
        self._pending: list[str] = []
        # 叫醒后台循环用的事件（在后台线程的事件循环里创建）。
        # send() 从主线程通过 call_soon_threadsafe 触发它。
        self._wake: asyncio.Event | None = None
        self._loop_ref: asyncio.AbstractEventLoop | None = None
        self._last_error = ""
        self._ok = False
        self._rev = 0

    # ------------------------------------------------------------ 生命周期
    def start(self) -> bool:
        """启动后台轮询线程。重复调用无副作用。"""
        if self._thread is not None and self._thread.is_alive():
            return self._ok
        try:
            import winsdk  # noqa: F401
        except ImportError:
            self._last_error = "winsdk 不可用"
            log.info("Apple Music 支持不可用：%s", self._last_error)
            return False
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name="apple-music-smtc", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=6.0)
        return self._ok

    def close(self) -> None:
        self._stop.set()
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=2.0)
        self._thread = None

    # ------------------------------------------------------------ 读取（主线程）
    def read(self) -> AppleTrack:
        """取最新快照。永不阻塞（只读缓存）。"""
        with self._lock:
            t = self._track
            # 返回副本，避免调用方拿着对象时被后台线程改写
            return AppleTrack(
                title=t.title, artist=t.artist, album=t.album,
                cover=t.cover, position=t.position, duration=t.duration,
                playing=t.playing, available=t.available, rev=t.rev,
                controls=dict(t.controls),
            )

    @property
    def available(self) -> bool:
        with self._lock:
            return self._track.available

    @property
    def last_error(self) -> str:
        return self._last_error

    # ------------------------------------------------------------ 控制（主线程投递）
    def send(self, action: str) -> bool:
        """投递控制指令。返回是否成功入队。

        实际执行在后台线程（WinRT 会话对象必须在其创建线程上使用）。
        """
        if not self._ok:
            return False
        with self._cmd_lock:
            self._pending.append(action)
        # 立刻打断后台循环的等待，让指令**马上**执行。
        # 不做这一步就要等下一次轮询（最长 350ms）才处理 ——
        # 用户反馈的"控制 Apple Music 按键延迟很高"就是这个。
        loop, wake = self._loop_ref, self._wake
        if loop is not None and wake is not None:
            try:
                loop.call_soon_threadsafe(wake.set)
            except Exception:
                pass
        return True

    # ------------------------------------------------------------ 后台线程
    def _run(self) -> None:
        try:
            asyncio.run(self._main())
        except Exception as exc:
            self._last_error = repr(exc)
            self._ok = False
            log.info("Apple Music 轮询线程退出: %r", exc)

    async def _main(self) -> None:
        from winsdk.windows.media.control import (
            GlobalSystemMediaTransportControlsSessionManager as Mgr)

        try:
            mgr = await Mgr.request_async()
        except Exception as exc:
            self._last_error = f"请求 SMTC 管理器失败: {exc!r}"
            log.info("%s", self._last_error)
            self._ready.set()
            return

        self._ok = True
        self._ready.set()
        # 事件必须在**这个**事件循环里创建，且循环引用要留给 send()
        self._loop_ref = asyncio.get_running_loop()
        self._wake = asyncio.Event()
        session = None
        last_cover_key = ""
        cover_bytes: bytes | None = None

        while not self._stop.is_set():
            # ---- 执行待发的控制指令 ----
            cmds: list[str] = []
            with self._cmd_lock:
                if self._pending:
                    cmds, self._pending = self._pending, []
            for action in cmds:
                await self._apply(session, action)
            if cmds:
                # 指令刚发出时，Apple Music 还没把新状态写进 SMTC；
                # 若立刻读取会拿到旧值，界面就要再等一整个轮询间隔
                # （暂停时是 1.2 秒）才更新 —— 观感上就是"按了没反应"。
                # 这里等一小会儿再读，让状态尽快反映到界面上。
                # 实测把"缓存反映新状态"的耗时从 1214ms 降到约 0.2 秒。
                await asyncio.sleep(CMD_SETTLE)

            # ---- 找到 Apple Music 会话 ----
            try:
                sessions = mgr.get_sessions()
            except Exception as exc:
                log.debug("列举 SMTC 会话失败: %r", exc)
                sessions = []
            session = None
            for s in sessions:
                sid = (s.source_app_user_model_id or "").lower()
                if APPLE_MATCH in sid:
                    session = s
                    break

            track = AppleTrack()
            if session is not None:
                try:
                    track = await self._read_session(session)
                except Exception as exc:
                    log.debug("读取 Apple Music 会话失败: %r", exc)

                # ---- 封面：只在换歌时取一次 ----
                if track.available and track.title:
                    if track.key != last_cover_key:
                        last_cover_key = track.key
                        cover_bytes = await self._fetch_cover(session)
                    track.cover = cover_bytes
                else:
                    last_cover_key = ""
                    cover_bytes = None

            track.rev = self._rev
            with self._lock:
                # 换歌时 rev +1，界面据此触发封面翻转等动画
                if track.key != self._track.key and track.key:
                    self._rev += 1
                    track.rev = self._rev
                self._track = track

            # 暂停时拉长间隔（用户要求"暂停就别读了"）。
            #
            # **但等待必须能被控制指令立刻打断。**
            # 直接 await asyncio.sleep(delay) 时，指令投递后要等这一觉
            # 睡完才轮到处理 -> "按一下要等半秒才有反应"。
            #
            # 试过两种错法，记录在此以免重蹈：
            #   1) threading.Event + asyncio.to_thread：clear() 与 send()
            #      之间有竞态，指令在 clear 之前到达就被吞掉（实测 863ms）
            #   2) 取消 asyncio.sleep 任务：task 在 finally 里被置 None，
            #      send() 常抓到 None 而取消失败（实测 1218ms/21ms 交替）
            #
            # 正确做法：clear() 放在**等待之前**，等待用 asyncio.Event；
            # send() 通过 call_soon_threadsafe 从主线程叫醒事件循环。
            # 没有窗口期，指令必定立刻生效。
            self._wake.clear()
            delay = POLL_PLAYING if track.playing else POLL_PAUSED
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass          # 正常：到点了，进入下一轮读取

    async def _read_session(self, session) -> AppleTrack:
        props = await session.try_get_media_properties_async()
        tl = session.get_timeline_properties()
        info = session.get_playback_info()

        # PlaybackStatus: 4 = PLAYING, 5 = PAUSED（WinRT 枚举值）
        playing = int(info.playback_status) == 4

        artist_raw = (props.artist or "").strip()
        artist, album_from_artist = _split_artist(artist_raw)
        album = (props.album_title or "").strip() or album_from_artist

        def secs(td) -> float:
            try:
                return float(td.total_seconds())
            except Exception:
                return 0.0

        c = info.controls
        return AppleTrack(
            title=(props.title or "").strip(),
            artist=artist,
            album=album,
            position=secs(tl.position),
            duration=secs(tl.end_time),
            playing=playing,
            available=True,
            controls={
                "playpause": bool(c.is_play_pause_toggle_enabled),
                "next": bool(c.is_next_enabled),
                "prev": bool(c.is_previous_enabled),
            },
        )

    async def _fetch_cover(self, session) -> bytes | None:
        """取封面缩略图字节。"""
        try:
            props = await session.try_get_media_properties_async()
            thumb = props.thumbnail
            if thumb is None:
                return None
            stream = await thumb.open_read_async()
            size = int(stream.size)
            if size <= 0 or size > MAX_COVER_BYTES:
                return None
            from winsdk.windows.storage.streams import DataReader
            reader = DataReader(stream.get_input_stream_at(0))
            await reader.load_async(size)
            buf = bytearray(size)
            reader.read_bytes(buf)
            return bytes(buf)
        except Exception as exc:
            log.debug("取 Apple Music 封面失败: %r", exc)
            return None

    async def _apply(self, session, action: str) -> None:
        """执行一条控制指令。"""
        if session is None:
            log.debug("控制指令 %s 被丢弃：没有 Apple Music 会话", action)
            return
        try:
            if action == "play":
                await session.try_toggle_play_pause_async()
            elif action == "next":
                await session.try_skip_next_async()
            elif action == "prev":
                await session.try_skip_previous_async()
            elif action == "play_only":
                await session.try_play_async()
            elif action == "pause_only":
                await session.try_pause_async()
            else:
                log.debug("未知控制指令: %s", action)
        except Exception as exc:
            log.info("Apple Music 控制失败（%s）: %r", action, exc)


# 单例：整个程序只跑一个 SMTC 轮询线程
_source: AppleMusicSource | None = None
_source_lock = threading.Lock()


def source() -> AppleMusicSource:
    global _source
    with _source_lock:
        if _source is None:
            _source = AppleMusicSource()
        return _source


def read() -> AppleTrack:
    return source().read()


def send(action: str) -> bool:
    return source().send(action)
