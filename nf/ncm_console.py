"""网易云控制通道 —— 直接对接「网易云音乐控制台_AI接入包」的本地服务。

来源
----
桌面上那个接入包提供了一套实测可用的方案：

    启动网易云时带 `--remote-debugging-port`，由它的 Node 服务
    （`server.js`）通过 CDP 驱动客户端，并对外暴露一个只监听本机的
    HTTP 接口：

        GET  http://127.0.0.1:17866/api/health   -> {"ready":true,...}
        GET  http://127.0.0.1:17866/api/state    -> 曲目/进度/播放状态/歌词
        POST http://127.0.0.1:17866/api/control  -> play/pause/next/previous/seek

    所有时间单位都是**毫秒**；接口只绑 127.0.0.1，不碰账号/Cookie。

本模块只做两件事：
  1. 保证那个服务在跑（通过 Node 启动本地服务，网易云客户端由 ncm_boot 管理）
  2. 用 requests 调它的 HTTP 接口，翻译成项目内部的调用约定

为什么不再自己实现 CDP
----------------------
自己实现要维护 WebSocket 握手、webpack 模块注入、歌词接口定位这些细节，
客户端一升级就可能失效。用这个服务等于把那些坑交给已经验证过的实现。
"""
from __future__ import annotations

import logging
import math
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

log = logging.getLogger(__name__)

HOST = "127.0.0.1"
PORT = 17866
BASE = "http://%s:%d" % (HOST, PORT)

# 单次请求超时（本机回环，正常几十毫秒）
TIMEOUT = 6.0


def observed_monotonic(stamp, requested_at: float, received_at: float) -> float:
    """Map this computer's service timestamp to the interval of its state request."""
    if type(stamp) in (int, float):
        age = time.time() - stamp / 1000.0
        if -.002 <= age <= received_at - requested_at + .002:
            return max(requested_at, received_at - max(0., age))
    return received_at


# ------------------------------------------------------------------ 路径探测
def _pkg_candidates() -> list[Path]:
    """找出接入包（server.js 所在目录）可能的位置。"""
    out: list[Path] = []
    base = getattr(sys, "_MEIPASS", None)      # 打包后：datas 落在 _internal/ncm_pkg
    if base:
        out.append(Path(base) / "ncm_pkg")
    here = Path(__file__).resolve().parent
    out.append(here.parent / "ncm_pkg")        # 源码运行：项目根/ncm_pkg
    out.append(here / "ncm_pkg")
    desk = Path(os.environ.get("USERPROFILE", "")) / "Desktop"
    out.append(desk / "网易云音乐控制台_AI接入包")
    exe_dir = Path(sys.executable).resolve().parent
    out.append(exe_dir / "_internal" / "ncm_pkg")
    out.append(exe_dir / "ncm_pkg")
    return out


def _pkg_dir() -> Path | None:
    for p in _pkg_candidates():
        try:
            if (p / "server.js").is_file():
                return p
        except Exception:
            continue
    return None


def _node_exe() -> str:
    bundle = getattr(sys, "_MEIPASS", None)
    if bundle:
        runtime = Path(bundle) / "node-runtime" / "node.exe"
        if runtime.is_file():
            return str(runtime)
    # Login startup launches pythonw directly, without Start.cmd's local PATH.
    runtime = Path(__file__).resolve().parents[1] / ".runtime" / "tools" / "node.exe"
    if runtime.is_file():
        return str(runtime)
    for name in ("node.exe", "node"):
        p = shutil.which(name)
        if p:
            return p
    for cand in (r"C:\Program Files\nodejs\node.exe",
                 r"C:\Program Files (x86)\nodejs\node.exe"):
        if os.path.isfile(cand):
            return cand
    return ""


# ------------------------------------------------------------------ 服务进程
_proc: subprocess.Popen | None = None
_proc_lock = threading.Lock()
_service_stopped = False


def stop_owned_service() -> None:
    """Reap only the child this instance started. A shared external bridge stays up."""
    global _proc, _service_stopped
    with _proc_lock:
        _service_stopped = True
        child, _proc = _proc, None
    if child is None or child.poll() is not None:
        return
    try:
        child.terminate()
        child.wait(timeout=1)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait(timeout=1)
    except OSError as exc:
        if child.poll() is None:
            log.warning("控制服务退出失败: %s", exc)


def _spawn_server() -> bool:
    """Start the local bridge without requesting a client launch."""
    global _proc
    with _proc_lock:
        if _service_stopped:
            return False
        if _proc is not None and _proc.poll() is None:
            return True
        pkg = _pkg_dir()
        if pkg is None:
            log.info("找不到控制台服务目录（server.js），无法启动")
            return False
        node = _node_exe()
        if not node:
            log.info("找不到 node.exe，无法启动控制台服务")
            return False
        try:
            _proc = subprocess.Popen(
                [node, "server.js"],
                cwd=str(pkg), close_fds=True,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            log.info("已启动控制台服务: %s（pid=%s）", pkg, _proc.pid)
            return True
        except Exception as exc:
            log.info("启动控制台服务失败: %r", exc)
            return False


# ------------------------------------------------------------------ HTTP 客户端
class NcmConsole:
    """控制台的 HTTP 客户端（接口名与旧实现保持一致）。"""

    def __init__(self, port: int = PORT) -> None:
        self.port = port
        self.base = "http://%s:%d" % (HOST, port)
        self._lock = threading.Lock()
        self._lyric_cache: dict[int, list] = {}
        self._last_ok = 0.0
        self._last_err = ""
        # **长连接**：每次 requests.get() 都会重建 TCP 连接，实测首次 1 秒、
        # 后续 100~400ms；换成 Session 后稳定在 10~40ms。
        self._session = None
        self._sessions = threading.local()

    # ---- 底层 ----
    def _http(self):
        """惰性创建并复用 requests.Session（keep-alive）。"""
        if getattr(self._sessions, 'session', None) is None:
            import requests
            self._sessions.session = requests.Session()
            # This client only speaks to loopback. A system proxy/PAC must not
            # capture music control or make the local service appear offline.
            self._sessions.session.trust_env = False
            self._sessions.session.headers.update({"Connection": "keep-alive"})
        return self._sessions.session

    def _get(self, path: str, timeout: float = TIMEOUT):
        r = self._http().get(self.base + path, timeout=timeout)
        if r.status_code != 200:
            raise RuntimeError("HTTP %d: %s" % (r.status_code, r.text[:120]))
        return r.json()

    def _post(self, path: str, body: dict, timeout: float = TIMEOUT):
        r = self._http().post(self.base + path, json=body, timeout=timeout)
        if r.status_code != 200:
            raise RuntimeError("HTTP %d: %s" % (r.status_code, r.text[:120]))
        return r.json()

    # ---- 对外 ----
    def available(self) -> bool:
        try:
            d = self._get("/api/health", timeout=1.0)
            ok = bool(d.get("ready"))
            if not ok:
                self._last_err = str(d.get("error") or "not ready")
            return ok
        except Exception as exc:
            self._last_err = str(exc)
            return False

    def recover_service(self) -> bool:
        """Recreate a lost local service without restarting the music client.

        A 503 health response still means the service is alive: the client may
        just be reloading its page. Only a missing HTTP service needs respawn.
        This method is called by the state worker, never by the GUI thread.
        """
        try:
            response = self._http().get(self.base + "/api/health", timeout=2.0)
            if response.status_code in (200, 503):
                return True
        except Exception:
            pass
        return _spawn_server()

    def state(self, timeout: float = TIMEOUT) -> dict | None:
        """当前快照（毫秒单位，字段名与旧实现一致）。"""
        try:
            d = self._get("/api/state?lyrics=0", timeout=timeout)
        except Exception as exc:
            self._last_err = str(exc)
            log.debug("读状态失败: %r", exc)
            return None
        if not isinstance(d, dict):
            return None
        self._last_ok = time.monotonic()
        raw = d.get("positionMs")
        try:
            position = float(raw) if raw is not None and not isinstance(raw, bool) else -1.
        except (ValueError, TypeError, OverflowError):
            position = -1.
        valid = math.isfinite(position) and position >= 0
        position_ms = int(position) if valid else 0
        # Older services used 0 for both a missing slider and a real 0:00.
        known = valid and d.get("positionKnown", position_ms > 0) is True
        try:
            duration = max(0, int(d.get("durationMs") or 0))
        except (TypeError, ValueError, OverflowError):
            duration = 0
        return {
            "id": d.get("id"),
            "title": d.get("title") or "",
            "artist": d.get("artist") or "",
            "cover": d.get("cover") or "",
            "durationMs": duration,
            "positionMs": position_ms,
            "positionKnown": known,
            "playing": bool(d.get("playing")),
            "observedAt": d.get("observedAt"),
        }

    def playing(self) -> bool | None:
        st = self.state()
        return None if st is None else bool(st.get("playing"))

    def lyrics(self, song_id: int) -> list:
        """逐行歌词（含翻译）。接口只在带 lyrics 的 state 里给，按歌曲缓存。"""
        if not song_id:
            return []
        with self._lock:
            if song_id in self._lyric_cache:
                return self._lyric_cache[song_id]
        out: list = []
        try:
            d = self._get("/api/state")
            if isinstance(d, dict) and int(d.get("id") or 0) == int(song_id):
                for row in (d.get("lyrics") or []):
                    out.append({"ms": int(row.get("ms") or 0),
                                "text": row.get("text") or "",
                                "translation": row.get("translation") or ""})
        except Exception as exc:
            log.debug("取歌词失败(%s): %r", song_id, exc)
        with self._lock:
            # A timeout, a track switch during the request, or temporarily
            # unavailable lyrics must not poison this track for the session.
            if out:
                self._lyric_cache[song_id] = out
            if len(self._lyric_cache) > 40:
                for k in list(self._lyric_cache)[:-20]:
                    del self._lyric_cache[k]
        return out

    def audio(self) -> dict | None:
        """按进程的音频电平（只跟网易云）。

        接入包的 GET /api/audio 返回 12 个频段强度；不可用时返回 None。
        """
        try:
            d = self._get("/api/audio", timeout=2.0)
        except Exception as exc:
            self._last_err = str(exc)
            return None
        return d if isinstance(d, dict) else None

    def control(self, action: str, ms: int | None = None) -> bool:
        """play / pause / next / previous / seek（毫秒）。"""
        body: dict = {"action": action}
        if action == "seek":
            if ms is None:
                return False
            body["ms"] = int(ms)
        try:
            d = self._post("/api/control", body)
            return bool(d.get("ok"))
        except Exception as exc:
            self._last_err = str(exc)
            log.debug("控制失败(%s): %r", action, exc)
            return False

    def stats(self) -> dict:
        return {"port": self.port, "ok_age": time.monotonic() - self._last_ok,
                "err": self._last_err}


_singleton: NcmConsole | None = None


def console() -> NcmConsole:
    global _singleton
    if _singleton is None:
        _singleton = NcmConsole()
    return _singleton
