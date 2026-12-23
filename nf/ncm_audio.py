"""按进程的音频电平源：只跟网易云（cloudmusic.exe）的音频跳动。

来源
----
接入包里新增的 `audio.js` 用原生 loopback 模块**按进程**抓音频，
算出 12 个频段的强度，通过本机 HTTP 暴露：

    GET http://127.0.0.1:17866/api/audio
    -> {"available":true,"source":"cloudmusic.exe","pid":11260,
        "levels":[0.05,0.06,...12 个],"observedAt":...}

与原来 `nf/spectrum.py` 的区别
------------------------------
`spectrum.py` 抓的是**默认输出设备的混音** —— 浏览器、游戏、语音都算进去，
用户也多次反馈"条子跟着别的软件跳"。
这里的电平只来自网易云进程，正是用户要的效果。

本模块只做两件事：
  1. 把 12 个频段合并成界面需要的 6 根条
  2. 提供与 `SpectrumCapture` 相同的接口（open/read/flush/reopen/close），
     这样 overlay 里的采集线程不用改。
"""
from __future__ import annotations

import time


class NcmAudioSource:
    """从接入包读取"仅网易云"的频段电平。"""

    def __init__(self, bands: int = 6) -> None:
        self.bands = max(1, int(bands))
        self._last_error = ""
        self._closed = False
        self._next_probe = 0.0
        self._first_frame: list[float] | None = None
        self._first_frame_until = 0.0

    # ---- 与 SpectrumCapture 对齐的接口 ----
    def _query(self) -> dict | None:
        from . import ncm_console
        error = ""
        try:
            data = ncm_console.console().audio()
        except Exception as exc:
            error = str(exc)
            data = None
        if data and data.get("available"):
            self._next_probe = 0.0
            self._last_error = ""
        else:
            pending = bool(data and data.get("pending") is True)
            # Native capture needs one FFT window (~43ms) after attachment.
            # Poll briefly during setup; a disconnected bridge does not need
            # an HTTP request every visualizer frame.
            self._next_probe = time.monotonic() + (.03 if pending else .4)
            self._last_error = str((data or {}).get("error") or error or
                                   ("采集器正在准备" if pending else "音频接口不可用"))
        return data

    def _levels(self, data: dict | None) -> list[float] | None:
        if not data or not data.get("available") or not data.get("levels"):
            return None
        return self._downmix([float(value) for value in data["levels"]])

    def open(self) -> bool:
        if self._closed:
            return False
        data = self._query()
        if not data or not (data.get("available") or data.get("pending") is True):
            return False
        self._first_frame = self._levels(data)
        self._first_frame_until = time.monotonic() + .1
        return True

    def read(self) -> list[float] | None:
        """返回 `bands` 个 0~1 的电平；读不到返回 None。"""
        if self._closed:
            return None
        now = time.monotonic()
        if self._first_frame is not None:
            frame, self._first_frame = self._first_frame, None
            if now <= self._first_frame_until:
                return frame
        if now < self._next_probe:
            return None
        return self._levels(self._query())

    def _downmix(self, raw: list[float]) -> list[float]:
        """12 段 -> 6 段（每两根取最大值，避免漏掉能量）。"""
        n = len(raw)
        if n == self.bands:
            return list(raw)
        out = []
        for i in range(self.bands):
            a = int(i * n / self.bands)
            b = max(a + 1, int((i + 1) * n / self.bands))
            out.append(max(raw[a:b]))
        return out

    def flush(self) -> None:
        return

    def reopen(self) -> None:
        return

    def device_changed(self) -> bool:
        # 按进程采集与"默认输出设备"无关，不需要检测设备切换
        return False

    def close(self) -> None:
        self._closed = True

    @property
    def last_error(self) -> str:
        return self._last_error
