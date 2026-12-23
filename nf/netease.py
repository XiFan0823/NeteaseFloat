"""网易云音乐数据层。

设计原则：
  * 只做「读」操作：解析当前曲目、拉取歌词与封面。不涉及任何音频获取或解密。
  * 音频播放完全交给用户已安装的官方客户端。
  * 所有网络请求都带本地缓存，避免重复请求，降低占用。

解析当前曲目 ID 的策略（按优先级）：
  1. playingList —— 网易云自己写的播放队列 JSON，含完整曲目元数据（最可靠、零网络开销）
  2. 搜索接口 —— 用「歌名 + 歌手」搜索，做模糊匹配
"""
from __future__ import annotations

import json
import logging
import re
import time
import os
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

import requests

from .config import CONFIG, cover_cache_dir, lyric_cache_dir

log = logging.getLogger(__name__)

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
_HEADERS = {
    "User-Agent": _UA,
    "Referer": "https://music.163.com/",
    "Cookie": "os=pc; appver=8.9.70; NMTID=0",
}
_TIMEOUT = 12

# 内存级缓存，减少磁盘与网络访问
_lyric_mem: dict[int, "Lyrics"] = {}
_cover_mem: dict[int, bytes] = {}
_playlist_mem: dict[str, Any] = {"path": "", "mtime": 0.0, "data": None}
_cache_lock = threading.RLock()


def _remember(cache: dict, key, value, limit: int):
    # Disk-cache hits must obey the same bound as downloads.
    with _cache_lock:
        cache.pop(key, None)
        cache[key] = value
        while len(cache) > limit:
            cache.pop(next(iter(cache)))
    return value


def _cached(cache: dict, key):
    with _cache_lock:
        value = cache.pop(key, None)
        if value is not None:
            cache[key] = value
        return value


def _resource_timeout() -> tuple[float, float]:
    try:
        configured = max(0.5, float(CONFIG.get("source.request_timeout", _TIMEOUT)))
    except (TypeError, ValueError):
        configured = float(_TIMEOUT)
    return min(3.0, configured), min(4.0, configured)


def _write_cache(path: Path, data: bytes) -> None:
    # A shutdown or concurrent refresh must not leave a partially written cache.
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as f:
            temp_path = Path(f.name)
            f.write(data)
        os.replace(temp_path, path)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


# ------------------------------------------------------------------ 数据结构
@dataclass
class Lyrics:
    song_id: int = 0
    raw: str = ""                       # 原始 LRC
    translated: str = ""                # 翻译 LRC
    roma: str = ""                      # 罗马音 LRC
    lines: list[tuple[float, str]] = field(default_factory=list)
    trans_lines: list[tuple[float, str]] = field(default_factory=list)
    offset_ms: int = 0                  # LRC 头部 offset 标签
    is_instrumental: bool = False
    transient_error: bool = False      # 请求失败，不能当作“这首歌没有歌词”

    @property
    def empty(self) -> bool:
        return not self.lines


@dataclass
class SongInfo:
    song_id: int = 0
    name: str = ""
    artists: str = ""
    album: str = ""
    duration_ms: int = 0
    cover_url: str = ""
    source: str = ""                    # 来自哪种解析策略

    @property
    def duration_s(self) -> float:
        return self.duration_ms / 1000.0


# ------------------------------------------------------------------ LRC 解析
_LRC_TIME = re.compile(r"\[(\d{1,3}):(\d{1,2})(?:[.:](\d{1,3}))?\]")
_LRC_OFFSET = re.compile(r"\[offset:\s*([+-]?\d+)\s*\]", re.I)
_YRC_LINE = re.compile(r"^\[(\d+),\d+\]")
_YRC_WORD = re.compile(r"\(\d+,\d+,\d+\)")

# 这些是网易云放在歌词里的元信息行，不参与滚动显示
_META_PREFIXES = ("作词", "作曲", "编曲", "制作人", "混音", "母带", "录音",
                  "吉他", "贝斯", "鼓", "键盘", "和声", "监制", "出品",
                  "发行", "统筹", "企划", "OP", "SP", "词", "曲", "原唱",
                  "翻唱", "后期", "封面", "文案", "策划", "录音室",
                  "演唱", "演奏", "混音师", "母带师", "人声", "伴唱",
                  "弦乐", "管乐", "打击乐", "钢琴", "小提琴", "大提琴",
                  "长笛", "萨克斯", "小号", "长号", "二胡", "古筝", "琵琶",
                  "笛子", "箫", "合音", "配唱", "音效", "设计", "插画",
                  "美术", "导演", "摄像", "剪辑", "调色", "艺人统筹",
                  "音乐总监", "制作统筹", "特别感谢", "版权", "词曲")


def _is_meta_line(text: str) -> bool:
    if not text:
        return True
    head = text.split(":", 1)[0].split("：", 1)[0].strip()
    if len(head) > 12:
        return False
    return any(head.upper().startswith(p.upper()) for p in _META_PREFIXES)


def parse_lrc(lrc: str, *, drop_meta: bool = True) -> tuple[list[tuple[float, str]], int]:
    """解析 LRC 文本 -> ([(秒, 文本)], offset_ms)。

    同一行可能带多个时间标签，会被展开成多条。
    """
    if not lrc:
        return [], 0

    offset_ms = 0
    m = _LRC_OFFSET.search(lrc)
    if m:
        try:
            offset_ms = int(m.group(1))
        except ValueError:
            offset_ms = 0

    out: list[tuple[float, str]] = []
    for line in lrc.splitlines():
        stamps = list(_LRC_TIME.finditer(line))
        if not stamps:
            continue
        text = _LRC_TIME.sub("", line).strip()
        if not text:
            continue
        if drop_meta and _is_meta_line(text):
            continue
        for st in stamps:
            minute = int(st.group(1))
            second = int(st.group(2))
            frac = st.group(3) or "0"
            # 兼容 [mm:ss.xx] 与 [mm:ss.xxx]
            if len(frac) == 1:
                ms = int(frac) * 100
            elif len(frac) == 2:
                ms = int(frac) * 10
            else:
                ms = int(frac[:3])
            out.append((minute * 60 + second + ms / 1000.0, text))

    out.sort(key=lambda x: x[0])
    # 去掉时间相同且文本重复的条目
    dedup: list[tuple[float, str]] = []
    for t, txt in out:
        if dedup and abs(dedup[-1][0] - t) < 0.001 and dedup[-1][1] == txt:
            continue
        dedup.append((t, txt))
    return dedup, offset_ms


# ------------------------------------------------------------------ 播放队列
def _candidate_playlist_files(client_dir: str = "") -> list[Path]:
    paths: list[Path] = []

    def add(base: Path) -> None:
        if not base.is_absolute() or base.drive.startswith("\\\\"):
            return
        for name in ("playingList", "lastTimePlayingList"):
            path = base / "webdata" / "file" / name
            try:
                if path not in paths and path.is_file():
                    paths.append(path)
            except (OSError, ValueError):
                continue

    if client_dir:
        base = Path(os.path.expandvars(str(client_dir).strip().strip('"')))
        if base.name.casefold() == "cloudmusic.exe":
            base = base.parent
        add(base)
        add(base / "CloudMusic")

    local = os.environ.get("LOCALAPPDATA") or ""
    if local:
        add(Path(local) / "Netease" / "CloudMusic")
        add(Path(local) / "Netease" / "CloudMusic" / "CloudMusic")

    return paths


def load_playlist() -> dict[str, Any] | None:
    """读网易云的播放队列 JSON，带 mtime 失效检查。"""
    candidates = []
    for p in _candidate_playlist_files(CONFIG.get("source.client_dir", "")):
        try:
            st = p.stat()
        except OSError:
            continue
        candidates.append((st.st_mtime_ns, st.st_size, p))
    # Choose the newest candidate *before* returning a cache hit. The
    # unchanged backup queue otherwise permanently hides a newer live queue.
    for stamp, size, path in sorted(candidates, key=lambda item: -item[0]):
        with _cache_lock:
            if (_playlist_mem["path"] == str(path)
                    and _playlist_mem.get("stamp") == (stamp, size)):
                return _playlist_mem["data"]
        try:
            data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        except Exception as exc:
            log.debug("读取队列文件失败 %s: %r", path, exc)
            continue
        if isinstance(data, (dict, list)):
            with _cache_lock:
                _playlist_mem.update(path=str(path), stamp=(stamp, size), data=data)
            return data
    return None


def _iter_tracks(node: Any) -> Iterable[dict]:
    """从队列 JSON 里深度遍历出所有看起来像曲目的字典。"""
    if isinstance(node, dict):
        if "track" in node and isinstance(node["track"], dict):
            yield node["track"]
        if "id" in node and ("name" in node or "artists" in node or "ar" in node):
            yield node
        for v in node.values():
            yield from _iter_tracks(v)
    elif isinstance(node, list):
        for v in node:
            yield from _iter_tracks(v)


def _track_name(t: dict) -> str:
    return str(t.get("name") or "").strip()


def _track_artists(t: dict) -> str:
    for key in ("artists", "ar"):
        arr = t.get(key)
        if isinstance(arr, list) and arr:
            names = [str(a.get("name", "")).strip() for a in arr if isinstance(a, dict)]
            names = [n for n in names if n]
            if names:
                return "/".join(names)
    return str(t.get("artist") or "").strip()


def _track_cover(t: dict) -> str:
    for key in ("album", "al"):
        al = t.get(key)
        if isinstance(al, dict):
            url = al.get("picUrl") or al.get("blurPicUrl") or al.get("pic_url") or ""
            if url:
                return str(url)
    return str(t.get("picUrl") or "")


def _track_duration(t: dict) -> int:
    for key in ("duration", "dt"):
        v = t.get(key)
        if isinstance(v, (int, float)) and v > 0:
            return int(v)
    return 0


def _norm(s: str) -> str:
    """归一化用于匹配：去空格、统一大小写、去掉常见标点。"""
    s = (s or "").lower()
    s = re.sub(r"[\s\u3000]", "", s)
    s = re.sub(r"[\(\)\[\]（）【】·、,，.。!！?？'\"“”‘’\-_~]", "", s)
    return s


def resolve_from_playlist(name: str, artist: str) -> SongInfo | None:
    """在本地播放队列里按歌名+歌手找曲目。"""
    data = load_playlist()
    if not data:
        return None

    want_name = _norm(name)
    want_artist = _norm(artist)
    if not want_name:
        return None

    exact: SongInfo | None = None
    loose: SongInfo | None = None

    for t in _iter_tracks(data):
        tname = _track_name(t)
        if not tname:
            continue
        n_norm = _norm(tname)
        exact_title = n_norm == want_name
        # Short accidental substrings (e.g. "A" in "Again") are not song IDs.
        loose_title = (len(min((n_norm, want_name), key=len)) >= 3
                       and (want_name in n_norm or n_norm in want_name))
        if not (exact_title or loose_title):
            continue
        artists = _track_artists(t)
        a_norm = _norm(artists)
        try:
            sid = int(t.get("id"))
        except (TypeError, ValueError):
            continue
        if sid <= 0:
            continue

        info = SongInfo(
            song_id=sid, name=tname, artists=artists,
            album=str((t.get("album") or t.get("al") or {}).get("name", "")
                      if isinstance(t.get("album") or t.get("al"), dict) else ""),
            duration_ms=_track_duration(t), cover_url=_track_cover(t),
            source="playinglist",
        )

        if exact_title:
            if want_artist and a_norm == want_artist:
                return info                      # 完全匹配，直接返回
            if exact is None:
                exact = info
        elif loose is None and (not want_artist or a_norm == want_artist):
            loose = info

    return exact or loose


# ------------------------------------------------------------------ 搜索
def search_song(name: str, artist: str, limit: int = 8) -> SongInfo | None:
    """用搜索接口解析曲目，回传模糊匹配到的最佳结果。"""
    if (not name or not _online_enabled()
            or CONFIG.get("source.resolve_mode", "auto") in ("local", "playinglist")):
        return None
    query = f"{name} {artist}".strip() if artist else name
    try:
        r = requests.post(
            "https://music.163.com/api/search/get",
            headers=_HEADERS,
            data={"s": query, "type": 1, "offset": 0, "limit": limit},
            timeout=int(CONFIG.get("source.request_timeout", _TIMEOUT)),
        )
        songs = ((r.json() or {}).get("result") or {}).get("songs") or []
    except Exception as exc:
        log.warning("搜索失败 %r: %r", query, exc)
        return None

    want_name = _norm(name)
    want_artist = _norm(artist)
    best: tuple[int, SongInfo] | None = None

    for s in songs:
        sname = str(s.get("name") or "")
        artists = "/".join(str(a.get("name", "")) for a in (s.get("artists") or [])
                           if isinstance(a, dict))
        try:
            sid = int(s.get("id"))
        except (TypeError, ValueError):
            continue
        n_norm = _norm(sname)
        a_norm = _norm(artists)

        score = 0
        if n_norm == want_name:
            score += 100
        elif len(want_name) >= 3 and want_name in n_norm:
            score += 55
        elif len(n_norm) >= 3 and n_norm in want_name:
            score += 40
        else:
            continue  # The same artist alone cannot identify a song.
        if want_artist and a_norm:
            if a_norm == want_artist:
                score += 100
            elif want_artist in a_norm or a_norm in want_artist:
                score += 50
            else:
                # 多歌手里命中任意一个也给分
                parts = {_norm(x) for x in re.split(r"[/、,&]", artists) if x.strip()}
                if parts & {_norm(x) for x in re.split(r"[/、,&]", artist) if x.strip()}:
                    score += 35
        if score <= 0:
            continue

        info = SongInfo(
            song_id=sid, name=sname, artists=artists,
            album=str((s.get("album") or {}).get("name", "")),
            duration_ms=int(s.get("duration") or 0),
            source="search",
        )
        if best is None or score > best[0]:
            best = (score, info)

    if best is None:
        return None
    # 分数太低说明匹配不可靠，宁可不显示歌词也不显示错的
    if best[0] < 45:
        log.info("搜索结果置信度不足 (%d): %s - %s", best[0], name, artist)
        return None
    return best[1]


def resolve_song(name: str, artist: str) -> SongInfo | None:
    """Resolve a missing track ID. Artwork and lyrics use the separate network switch."""
    mode = CONFIG.get("source.resolve_mode", "auto")

    if mode in ("auto", "local", "playinglist"):
        info = resolve_from_playlist(name, artist)
        if info or mode != "auto":
            return info

    if mode in ("auto", "search") and _online_enabled():
        return search_song(name, artist)
    return None


# ------------------------------------------------------------------ 歌曲详情
def fetch_song_detail(song_id: int) -> SongInfo | None:
    if not _online_enabled():
        return None
    try:
        r = requests.post(
            "https://music.163.com/api/v3/song/detail",
            headers=_HEADERS,
            data={"c": json.dumps([{"id": int(song_id)}])},
            timeout=_resource_timeout(),
        )
        songs = (r.json() or {}).get("songs") or []
    except Exception as exc:
        log.warning("获取歌曲详情失败 %s: %r", song_id, exc)
        return None
    if not songs:
        return None
    s = songs[0]
    al = s.get("al") or {}
    return SongInfo(
        song_id=int(s.get("id") or song_id),
        name=str(s.get("name") or ""),
        artists="/".join(str(a.get("name", "")) for a in (s.get("ar") or []) if isinstance(a, dict)),
        album=str(al.get("name") or ""),
        duration_ms=int(s.get("dt") or 0),
        cover_url=str(al.get("picUrl") or ""),
        source="detail",
    )


# ------------------------------------------------------------------ 歌词
def _lyric_cache_file(song_id: int) -> Path:
    return lyric_cache_dir() / f"{song_id}.json"


def _confirmed_empty_lyrics(payload: dict) -> bool:
    # Current API uses pureMusic; older variants use nolyric/uncollected.
    # Missing fields or malformed responses are never confirmation of no lyrics.
    return any(payload.get(flag) is True for flag in ('pureMusic', 'nolyric', 'uncollected'))


def _lyric_payload(song_id: int, *, word_timing: bool = False) -> dict:
    url = "https://music.163.com/api/song/lyric"
    params = {"id": int(song_id), "lv": 1, "kv": 1, "tv": -1, "rv": 1}
    if word_timing:
        url += "/v1"
        params.update(yv=1, ytv=1, yrv=1)
    response = requests.get(url, headers=_HEADERS, params=params, timeout=_resource_timeout())
    if getattr(response, "status_code", 200) != 200:
        raise ValueError("lyric HTTP status %s" % response.status_code)
    payload = response.json() or {}
    if not isinstance(payload, dict) or payload.get("code", 200) != 200:
        raise ValueError("invalid lyric response")
    return payload


def _lyric_text(payload: dict, key: str) -> str:
    item = payload.get(key)
    text = item.get("lyric") if isinstance(item, dict) else None
    return text if isinstance(text, str) else ""


def _has_timed_text(lrc: str) -> bool:
    """A timestamp alone is an empty cue; an instrument-only label is text."""
    return any(_LRC_TIME.search(line) and _LRC_TIME.sub("", line).strip()
               for line in lrc.splitlines())


def _prefer_timed_text(payload: dict, key: str, fallback: str) -> str:
    candidate = _lyric_text(payload, key)
    return candidate if _has_timed_text(candidate) else fallback


def _yrc_to_lrc(yrc: str) -> str:
    """Flatten NetEase's word-timed lines into the existing line-timed cache."""
    lines = []
    for line in yrc.splitlines():
        line = line.strip()
        stamp = _YRC_LINE.match(line)
        if stamp is None:
            continue
        text = _YRC_WORD.sub("", line[stamp.end():]).strip()
        if text:
            minutes, remainder = divmod(int(stamp[1]), 60_000)
            seconds, milliseconds = divmod(remainder, 1000)
            lines.append(f"[{minutes:02d}:{seconds:02d}.{milliseconds:03d}]{text}")
    return "\n".join(lines)


def _online_enabled() -> bool:
    """是否允许联网（设置 → 音乐源与缓存 → 联网获取歌词与封面）。

    关掉后只用本地缓存：完全离线、或不想让本程序联网时仍然能看到
    之前缓存过的歌词与封面。读配置失败时按"允许"处理（不影响正常使用）。
    """
    try:
        return bool(CONFIG.get("source.enabled", True))
    except Exception:
        return True


def fetch_cached_lyrics(song_id: int) -> Lyrics | None:
    """只读本地缓存，不发网络请求；未缓存或损坏返回 None。

    磁盘读取与歌词解析应在后台线程使用。缓存命中的纯音乐/暂无歌词
    同样是有效结果，不能凭 ``lyrics.empty`` 将其当成未加载。
    """
    cached = _cached(_lyric_mem, song_id)
    if cached is not None:
        return cached
    try:
        cache_file = _lyric_cache_file(song_id)
        if cache_file.is_file():
            raw = json.loads(cache_file.read_text(encoding="utf-8"))
            _remember(_translation_checks, song_id, float(raw.get('checked_at') or 0), 128)
            ly = _build_lyrics(song_id, raw.get("lrc", ""), raw.get("tlyric", ""), raw.get("romalrc", ""),
                               pure_music=raw.get('pureMusic') is True)
            if not ly.empty or (ly.is_instrumental and raw.get("lrc")) or _confirmed_empty_lyrics(raw):
                _remember(_lyric_mem, song_id, ly, 64)
                return ly
    except Exception:
        pass
    return None


def fetch_lyrics(song_id: int, use_cache: bool = True) -> Lyrics:
    """取歌词（原文 + 翻译 + 罗马音），带内存与磁盘缓存。"""
    if use_cache:
        cached = fetch_cached_lyrics(song_id)
        if cached is not None:
            return cached

    cache_file = _lyric_cache_file(song_id)

    # 联网开关关掉：缓存里没有就到此为止（不再发请求）
    if not _online_enabled():
        # The offline miss says nothing about availability once networking
        # is re-enabled. Leave a retry in the engine for this same track.
        return Lyrics(song_id=song_id, transient_error=True)

    # Failed refreshes should not be retried on every rapid track switch.
    _remember(_translation_checks, song_id, time.time(), 128)

    try:
        j = _lyric_payload(song_id)
        lrc, tlyric, romalrc = (_lyric_text(j, key) for key in ("lrc", "tlyric", "romalrc"))
        if not _has_timed_text(lrc) and not _confirmed_empty_lyrics(j):
            j = _lyric_payload(song_id, word_timing=True)
            lrc = _lyric_text(j, "lrc")
            tlyric = _prefer_timed_text(j, "tlyric", tlyric)
            romalrc = _prefer_timed_text(j, "romalrc", romalrc)
            if not _has_timed_text(lrc):
                lrc = _yrc_to_lrc(_lyric_text(j, "yrc"))
                if lrc:
                    # YRC and legacy LRC can use different line start times.
                    tlyric = _prefer_timed_text(j, "ytlrc", tlyric)
                    romalrc = _prefer_timed_text(j, "yromalrc", romalrc)
    except Exception as exc:
        log.warning("获取歌词失败 %s: %r", song_id, exc)
        return Lyrics(song_id=song_id, transient_error=True)

    cached = _cached(_lyric_mem, song_id)
    if not lrc and cached is not None:
        return cached

    if not lrc.strip() and not _confirmed_empty_lyrics(j):
        return Lyrics(song_id=song_id, transient_error=True)

    ly = _build_lyrics(song_id, lrc, tlyric, romalrc,
                       pure_music=j.get('pureMusic') is True)

    if lrc or _confirmed_empty_lyrics(j):
        try:
            _write_cache(cache_file,
                json.dumps({"lrc": lrc, "tlyric": tlyric, "romalrc": romalrc,
                            "pureMusic": j.get('pureMusic') is True,
                            "nolyric": j.get('nolyric') is True,
                            "uncollected": j.get('uncollected') is True,
                            "checked_at": time.time()},
                           ensure_ascii=False).encode("utf-8"),
            )
        except Exception:
            pass

    _remember(_lyric_mem, song_id, ly, 64)
    return ly


_translation_checks: dict[int, float] = {}


def needs_translation_refresh(lyrics: Lyrics) -> bool:
    """Retry old foreign-language caches, without blocking cached lyrics."""
    if not _online_enabled() or not lyrics.song_id or lyrics.trans_lines or not lyrics.lines:
        return False
    if time.time() - _translation_checks.get(lyrics.song_id, 0) < 86400:
        return False
    from .lang import classify, LANG_ZH
    return any(classify(text) != LANG_ZH for _, text in lyrics.lines)


def _build_lyrics(song_id: int, lrc: str, tlyric: str = "", romalrc: str = "", *,
                  pure_music: bool = False) -> Lyrics:
    raw_lines, offset = parse_lrc(lrc, drop_meta=False)
    lines = strip_leading_credits(raw_lines)
    trans, _ = parse_lrc(tlyric, drop_meta=False)
    roma, _ = parse_lrc(romalrc, drop_meta=False)
    trans = strip_leading_credits(trans)
    roma = strip_leading_credits(roma)

    # Match a complete placeholder, never an arbitrary substring in credits or
    # real lyrics (e.g. "Instrumental Recording Studio" at the end of a song).
    _real_lines = [(t, s) for (t, s) in lines if s.strip()]
    def placeholder(text):
        compact = re.sub(r"[\s,，.!！。:：;；、\[\]()（）-]+", "", text).casefold()
        return compact in {"纯音乐", "纯音乐请欣赏", "instrumental", "instrumentalversion"}
    _placeholder_hit = bool(_real_lines) and all(placeholder(s) for _, s in _real_lines)
    # An empty response alone does not prove this is instrumental: uncollected
    # lyrics and transient failures must not turn into the pure-music message.
    instrumental = (bool(pure_music) and not _real_lines) or bool(_placeholder_hit) or (
        bool(raw_lines) and not lines)
    if instrumental:
        lines, trans, roma = [], [], []

    return Lyrics(
        song_id=song_id, raw=lrc, translated=tlyric, roma=romalrc,
        lines=lines, trans_lines=trans, offset_ms=offset, is_instrumental=instrumental,
    )


# ------------------------------------------------------------------ 封面
def cover_cache_file(song_id: int) -> Path:
    return cover_cache_dir() / f"{song_id}.img"


def _valid_cover(data: bytes) -> bool:
    # A proxy can return a full-size HTML error page with HTTP 200. Use the
    # renderer's decoder on a tiny image before trusting a cache entry.
    from .ui.image_decode import decode_image
    return bool(data) and not decode_image(data, max_side=32, square=True).isNull()


def fetch_cached_cover(song_id: int) -> bytes | None:
    """只读内存/磁盘封面，不联网；未缓存或损坏返回 None（后台使用）。"""
    cached = _cached(_cover_mem, song_id)
    if cached is not None:
        return cached
    try:
        cache_file = cover_cache_file(song_id)
        if cache_file.is_file():
            data = cache_file.read_bytes()
            if _valid_cover(data):
                _remember(_cover_mem, song_id, data, 8)
                return data
    except OSError:
        pass
    return None


def fetch_cover(song_id: int, url: str = "") -> bytes | None:
    """取封面二进制，带内存与磁盘缓存。"""
    cached = fetch_cached_cover(song_id)
    if cached is not None:
        return cached

    cache_file = cover_cache_file(song_id)

    # 联网开关关掉：缓存里没有封面就到此为止（不再发请求）
    if not _online_enabled():
        return None

    if not url:
        info = fetch_song_detail(song_id)
        url = info.cover_url if info else ""
    if not url:
        return None

    # 网易云支持通过参数拿指定尺寸。
    #
    # 从 300 提到 500：用户要求"封面清晰度高一点"。
    # 300 在标准尺寸（封面 33px）下够用，但封面可自定义放大后
    # （比例最大 0.95、窗口放大、高 DPI 屏）会被拉伸，边缘发糊。
    # 500 的字节数只比 300 多约 30%，换静态图，代价可接受。
    # 若设置里另有指定（window.cover_source_px）则听设置的。
    want_px = 500
    try:
        want_px = int(CONFIG.get("window.cover_source_px", 500))
    except (TypeError, ValueError):
        pass
    want_px = max(200, min(1024, want_px))
    sized = f"{url}?param={want_px}y{want_px}" if "?" not in url else url
    urls = (sized,) if sized == url else (sized, url)
    for candidate in urls:
        try:
            response = requests.get(candidate, headers=_HEADERS, timeout=_resource_timeout())
            if response.status_code == 200 and _valid_cover(response.content):
                data = response.content
                break
        except requests.RequestException as exc:
            log.warning("下载封面失败 %s: %r", song_id, exc)
            return None
    else:
        return None

    _remember(_cover_mem, song_id, data, 8)
    try:
        _write_cache(cache_file, data)
    except Exception:
        pass
    return data


# ------------------------------------------------------------------ 维护
def clean_cache(max_age_days: int | None = None) -> int:
    """清理过期的歌词/封面缓存，返回删除文件数。"""
    days = max_age_days if max_age_days is not None else int(CONFIG.get("source.cache_days", 30))
    if days <= 0:
        return 0
    cutoff = time.time() - days * 86400
    removed = 0
    for d in (lyric_cache_dir(), cover_cache_dir()):
        for f in d.glob("*"):
            try:
                if f.is_file() and f.stat().st_mtime < cutoff:
                    f.unlink()
                    removed += 1
            except OSError:
                continue
    return removed


def cache_size_bytes() -> int:
    total = 0
    for d in (lyric_cache_dir(), cover_cache_dir()):
        for f in d.glob("*"):
            try:
                total += f.stat().st_size
            except OSError:
                pass
    return total


# ---- 开头"制作名单"过滤 ----------------------------------------------
# 很多歌的歌词前几行是"作词/作曲/音乐监制…"，播放到 0 秒会先显示它，
# 然后跳回第一句（用户看到的"第一句 -> 音乐监制 -> 第一句"）。
_CREDIT_RE = re.compile(
    r'(作词|作曲|编曲|制作人|制作|监制|混音|母带|录音|和声|出品|发行|统筹|'
    r'吉他|贝斯|鼓|键盘|弦乐|词|曲)(?:\s+[A-Za-z][A-Za-z /&().-]*)?\s*[:：]'
    r'|\b(?:OP|SP|Lyrics?|Composer|Arranger|Producer|Vocals?|'
    r'Mixing(?: Engineer)?|Mastering(?: Engineer)?|Instrumental Recording Studio)\s*[:：]',
    re.I)


def strip_leading_credits(lines):
    """去掉开头制作名单，包括夹在第一句附近的行；正文保留。"""
    out = list(lines or [])
    def text_of(item):
        return item[1] if isinstance(item, (tuple, list)) and len(item) > 1 else item

    first_real = next((i for i, item in enumerate(out)
                       if not _CREDIT_RE.search(str(text_of(item)))), len(out))
    if first_real == len(out):
        return []  # 只有制作名单，不当成可播放歌词
    first_item = out[first_real]
    first_time = (float(first_item[0]) if isinstance(first_item, (tuple, list))
                  and len(first_item) > 1 else None)
    result = []
    removed_between = False
    for i, item in enumerate(out):
        credit = bool(_CREDIT_RE.search(str(text_of(item))))
        intro = i < first_real
        if first_time is not None and i < 8 and isinstance(item, (tuple, list)):
            try:
                intro = intro or float(item[0]) <= first_time + 8.0
            except (TypeError, ValueError):
                pass
        if credit and intro:
            removed_between = True
            continue
        if removed_between and result and str(text_of(result[-1])) == str(text_of(item)):
            try:
                if float(item[0]) - float(result[-1][0]) <= 8.0:
                    removed_between = False
                    continue  # 名单两侧重复的第一句只保留一次
            except (TypeError, ValueError, IndexError):
                pass
        result.append(item)
        removed_between = False
    return result

