"""运行时可开关的"详细日志"。

用户要求（原话）：
    "你直接做个日志到应用里啊，我说停止记录再停"

所以日志不再需要改代码或重启 —— 右键菜单里就能开始/停止记录，
默认**关闭**（避免平时刷屏）。

用法
----
    from .diag import diag, diag_log
    diag(True)                    # 开始记录
    diag_log("计时 fade", "高度 %s", heights)   # 只有开着才写

写出来的行统一带 `[诊断]` 前缀，方便过滤。
"""
from __future__ import annotations

import logging
import time

log = logging.getLogger(__name__)

# 是否记录详细日志（右键菜单可切换；默认关闭）
_enabled = False
# 上次写日志的时刻，用于限流（某些每帧路径不能无限制地写）
_last: dict[str, float] = {}


def diag(on: bool | None = None) -> bool:
    """读取/设置详细日志开关。返回当前状态。"""
    global _enabled
    if on is not None:
        _enabled = bool(on)
        _last.clear()
        log.info("详细日志已%s", "开始记录" if _enabled else "停止记录")
    return _enabled


def enabled() -> bool:
    return _enabled


def diag_log(tag: str, msg: str, *args, min_gap: float = 0.0) -> None:
    """写一条诊断日志（仅在开关打开时）。

    min_gap 用来限流：同一 tag 在该秒数内最多写一条，
    避免"每帧都写"把日志撑爆（例如 120fps 的绘制路径）。
    """
    if not _enabled:
        return
    now = time.monotonic()
    if min_gap > 0.0:
        last = _last.get(tag, 0.0)
        if now - last < min_gap:
            return
        _last[tag] = now
    try:
        text = msg % args if args else msg
    except Exception:
        text = f"{msg} {args!r}"
    log.info("[诊断] %s %s", tag, text)
