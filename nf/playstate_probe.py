"""播放状态逐帧采样（诊断用）。

诊断"暂停识别慢/没反应"时，只看"状态变化"那几行是不够的 ——
需要知道用户按下暂停之后，会话状态到底依次变成了什么。
所以这里以 100ms 为节拍，把**每一帧的原始读数**都写进日志，
事后可以直接对着时间轴看。

用法（安装目录下）：
    NeteaseFloat.exe --probe-playstate            # 采样 25 秒
    NeteaseFloat.exe --probe-playstate 60         # 采样 60 秒

运行期间请暂停 3~5 秒再恢复。
"""
from __future__ import annotations

import logging
import time

from . import win32_api

log = logging.getLogger(__name__)

SAMPLE_STEP = 0.1          # 100ms 一帧
HEARTBEAT_FRAMES = 20      # 每 2 秒留一条心跳，确认采样没停


def run(duration: float = 25.0, interval: float = 0.5) -> int:
    """逐帧记录会话状态，返回捕捉到的状态变化次数。

    interval 参数保留是为了兼容旧的调用方式，实际固定用 SAMPLE_STEP，
    因为诊断需要尽可能细的时间分辨率。
    """
    pids = win32_api.netease_window_pids()
    log.info("=" * 62)
    log.info("播放状态逐帧采样开始（%.0f 秒，每 %.0fms 一帧）",
             duration, SAMPLE_STEP * 1000)
    log.info("网易云 PID = %s", sorted(pids) or "未找到")
    log.info("pycaw 可用 = %s", getattr(win32_api, "_PYCAW_OK", False))
    log.info(">>> 请在此期间暂停 3~5 秒再恢复，每一帧都会被记录 <<<")
    log.info("=" * 62)

    if not pids:
        log.info("没找到网易云窗口，请先启动客户端")
        return 0

    start = time.monotonic()
    last = "?"
    changes = 0
    frame = 0

    while time.monotonic() - start < duration:
        st = win32_api.audio_state_of(pids)
        name = st.name if st is not None else "NONE"
        elapsed = time.monotonic() - start
        frame += 1

        # 同时记录"是否存在匹配会话"与"会话原始 state"，
        # 这样才能区分「会话不存在」和「会话存在但 Inactive」——
        # 这两者对"暂停为什么识别不到"是完全不同的结论。
        raw = None
        for s in win32_api.audio_sessions_snapshot():
            if s["pid"] in pids:
                raw = s["state"]
                break
        tag = f"{name}(raw={raw})"

        if tag != last:
            log.info("[%6.2fs] 帧%4d  %-22s  <<< 变化", elapsed, frame, tag)
            if last != "?":
                changes += 1
            last = tag
        elif frame % HEARTBEAT_FRAMES == 0:
            log.info("[%6.2fs] 帧%4d  %-22s", elapsed, frame, tag)

        time.sleep(SAMPLE_STEP)

    log.info("=" * 62)
    log.info("采样结束：共 %d 帧，状态变化 %d 次", frame, changes)
    if changes == 0:
        log.info("期间状态没有变化 —— 若你确实暂停过，说明会话状态根本没反映暂停")
    log.info("=" * 62)
    return changes
