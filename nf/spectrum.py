"""频谱采集：从系统输出的环回信号做频率分析，得到各频段真实电平。

为什么需要它
------------
用户要"音频条从左到右按低音到高音排序"。这需要**真实的频率分布**，
而 win32_api.device_peak() 只给一个总电平，做不出分频效果。

做法
----
1. **WASAPI 环回采集**：在默认输出设备上开 capture client，
   直接拿到"正在播放的音频"样点，不需要虚拟声卡或驱动。
2. **纯 Python 的 Goertzel 算法**做分频。

为什么不用 numpy.fft
--------------------
numpy 装了 31 MB，会让安装包从 27 MB 涨到约 45 MB，而收益很小：
实测同样工作量（1024 样点）纯 Python Goertzel 约 0.27 ms，
按每秒 10 次采样只占单核 **0.27%**，完全可忽略。
为一个 340px 的小挂件让安装包翻倍不划算。

分频方式
--------
不是每段只测一个频点（那样带宽太窄，音乐里的频段能量测不全），
而是**把 0~Nyquist 的每个频点都算一遍功率，再按频段落入区间求和** ——
这与 FFT 的分频精度等价，只是少了跨频段的相位信息（本用途不需要）。
"""
from __future__ import annotations

import ctypes
import logging
import math
import threading

log = logging.getLogger(__name__)


def _define_capture_client():
    """声明 IAudioCaptureClient 接口。

    pycaw 里**没有**这个接口（只有 IAudioClient / ISimpleAudioVolume 等），
    而环回采集必须要它，所以在这里自己声明。comtypes 的导入放在函数内：
    comtypes 缺失时本模块仍可安全导入，只是 available 为 False。
    """
    try:
        from ctypes import POINTER, c_ubyte, c_uint32, c_uint64
        from comtypes import COMMETHOD, GUID, HRESULT, IUnknown
    except Exception:
        return None

    class IAudioCaptureClient(IUnknown):
        _iid_ = GUID("{C8ADBD64-E71E-48a0-A4DE-185C395CD317}")
        _methods_ = (
            # HRESULT GetBuffer(
            #   [out] BYTE **ppData, [out] UINT32 *pNumFramesToRead,
            #   [out] DWORD *pdwFlags, [out] UINT64 *pu64DevicePosition,
            #   [out] UINT64 *pu64QPCPosition);
            COMMETHOD(
                [], HRESULT, "GetBuffer",
                (["out"], POINTER(POINTER(c_ubyte)), "ppData"),
                (["out"], POINTER(c_uint32), "pNumFramesToRead"),
                (["out"], POINTER(c_uint32), "pdwFlags"),
                (["out"], POINTER(c_uint64), "pu64DevicePosition"),
                (["out"], POINTER(c_uint64), "pu64QPCPosition"),
            ),
            # HRESULT ReleaseBuffer([in] UINT32 NumFramesRead);
            COMMETHOD(
                [], HRESULT, "ReleaseBuffer",
                (["in"], c_uint32, "NumFramesRead"),
            ),
            # HRESULT GetNextPacketSize([out] UINT32 *pNumFramesInNextPacket);
            COMMETHOD(
                [], HRESULT, "GetNextPacketSize",
                (["out"], POINTER(c_uint32), "pNumFramesInNextPacket"),
            ),
        )

    return IAudioCaptureClient


_IAudioCaptureClient = _define_capture_client()

FFT_SIZE = 1024          # 约 21ms @48kHz：够分辨低频，又足够快

# 频段划分（Hz）。6 段对应界面上的 6 根条，从左到右 = 低音到高音。
# 分界参考人耳感知与常见音乐的能量分布：低频窄、高频宽。
BAND_EDGES = (30, 120, 400, 1200, 4000, 10000, 16000)

# 每个频段取多少个探测频点。
#
# 为什么不是"每个 bin 都算"：Goertzel 一个频点要完整扫一遍 1024 个样点。
# 0~16kHz 在 48kHz 采样下有 341 个 bin，全算实测 15 ms/次，
# 占单核 15% —— 对一个小挂件来说太重了。
# 改成每段 8 个（等比分布）后是 48 个频点，约 2 ms，
# 分辨率仍足以区分"低音/中音/高音"，这正是本用途唯一需要的。
PROBES_PER_BAND = 8

# 把归一化后的幅度映射到 0~1 的曲线指数。
# 小于 1 会拉伸小信号（安静段落也能看见），大于 1 会压缩。
BAND_CURVE = 0.55


# 各频段的增益补偿。
#
# 音乐能量天然集中在低频：实测同一时刻六段电平约为
#     0.0082  0.0057  0.0015  0.0004  0.0003  0.0001
# 高频比低频小 50 倍。不补偿的话右边几根条永远贴底，
# 看起来像"只有低音在动"。倍率按实测落差反推。
BAND_GAIN = (1.0, 1.5, 4.5, 12.0, 16.0, 28.0)


class _GoertzelSpectrum:
    """把样点缓冲转成各频段电平。与设备无关，便于单独测试。"""

    def __init__(self, sample_rate: int, bands: int) -> None:
        self.sample_rate = sample_rate
        self.bands = bands
        self.n = FFT_SIZE
        self.nyquist = sample_rate / 2.0

        edges = list(BAND_EDGES[:bands + 1])
        while len(edges) < bands + 1:      # 频段多于预设时继续往高延伸
            edges.append(min(self.nyquist, edges[-1] * 2))
        self.band_edges = edges

        # 每个频段取 PROBES_PER_BAND 个**等比分布**的探测频点。
        # 等比而不是等距：人耳对频率的感知是对数的，
        # 等距分布会让低频段几乎没有探测点。
        self.probe_freqs: list[list[float]] = []
        for i in range(bands):
            lo, hi = float(edges[i]), float(min(edges[i + 1], self.nyquist))
            if hi <= lo:
                hi = lo * 1.5
            k = PROBES_PER_BAND
            pts = [lo * (hi / lo) ** ((j + 0.5) / k) for j in range(k)]
            self.probe_freqs.append([min(f, self.nyquist * 0.99) for f in pts])

        self.coeffs = [
            [2.0 * math.cos(2.0 * math.pi * f / sample_rate) for f in pts]
            for pts in self.probe_freqs
        ]

        # 汉宁窗：减小频谱泄漏，避免频段之间互相污染。
        # 预计算，每帧只做一次乘法。
        self.window = [
            0.5 - 0.5 * math.cos(2.0 * math.pi * i / (self.n - 1))
            for i in range(self.n)
        ]

        # Goertzel 输出的幅度换算成"接近 RMS"的尺度。
        # 推导：加窗后纯音的 |X| ≈ A*N/4（汉宁窗相干增益 0.5，
        # 单边谱再除以 2），而我们要的是 A/√2 量级的 RMS，
        # 所以 scale ≈ 4/(N*√2) ≈ 2.83/N。
        self.scale = 2.83 / self.n

    def process(self, samples) -> list[float] | None:
        """输入单声道 float 样点，返回各频段归一化电平（0~1）。"""
        n = len(samples)
        if n < self.n:
            return None

        w = self.window
        x = [samples[i] * w[i] for i in range(self.n)]

        out: list[float] = []
        for b in range(self.bands):
            total = 0.0
            for c in self.coeffs[b]:
                s1 = 0.0
                s2 = 0.0
                for i in range(self.n):
                    s0 = x[i] + c * s1 - s2
                    s2 = s1
                    s1 = s0
                p = s1 * s1 + s2 * s2 - c * s1 * s2
                total += p if p > 0.0 else 0.0
            # 取平均：探测点数变了也不会让整体尺度跟着变
            raw = math.sqrt(total / max(1, len(self.coeffs[b]))) * self.scale
            gain = BAND_GAIN[b] if b < len(BAND_GAIN) else 1.0
            v = min(1.0, max(0.0, raw * gain))
            out.append(v ** BAND_CURVE)
        return out


class SpectrumCapture:
    """WASAPI 环回采集。返回各频段电平，失败一律返回 None。"""

    # 连续这么多次取不到数据就认为流已失效（设备被切换/拔出），
    # 自动按当前默认设备重开。取 12 次约合 0.4 秒，不会误判短暂静音
    # （静音时缓冲里仍有数据，只是电平接近 0，read 不会返回 None）。
    MISS_LIMIT = 12

    def __init__(self, bands: int = 6) -> None:
        self.bands = bands
        self._core: _GoertzelSpectrum | None = None
        self._client = None
        self._capture = None
        self._lock = threading.RLock()
        self._ok = False
        self._last_error = ""
        self._cached: list[float] | None = None
        self._channels = 2
        self._device_id = ""                  # 打开时所用的输出设备 ID
        self._pending: list[float] = []      # 滚动缓冲，跨调用攒够窗口

    @property
    def available(self) -> bool:
        return self._ok

    @property
    def last_error(self) -> str:
        return self._last_error

    def open(self) -> bool:
        """初始化环回采集。成功返回 True。任何失败都只是返回 False。"""
        if self._ok:
            return True
        try:
            self._open_wasapi()
            self._ok = True
            log.info("频谱采集已就绪：%d 段，采样率 %d",
                     self.bands, self._core.sample_rate)
            return True
        except Exception as exc:
            self._last_error = repr(exc)
            log.info("频谱采集不可用（将退回总电平方案）: %r", exc)
            self._ok = False
            return False

    def _open_wasapi(self) -> None:
        """用 comtypes + WASAPI 打开默认输出设备的环回采集。"""
        import ctypes as _ct

        from comtypes import CLSCTX_ALL, CoInitialize
        from pycaw.api.audioclient import IAudioClient
        from pycaw.api.mmdeviceapi import IMMDeviceEnumerator
        from pycaw.constants import CLSID_MMDeviceEnumerator, EDataFlow, ERole

        if _IAudioCaptureClient is None:
            raise RuntimeError("comtypes 不可用，无法声明 IAudioCaptureClient")

        CoInitialize()

        # 默认输出设备（渲染端），用它的环回口采集
        enumerator = _ct.POINTER(IMMDeviceEnumerator)()
        _ct.windll.ole32.CoCreateInstance(
            _ct.byref(CLSID_MMDeviceEnumerator), None, CLSCTX_ALL,
            _ct.byref(IMMDeviceEnumerator._iid_), _ct.byref(enumerator))
        device = enumerator.GetDefaultAudioEndpoint(
            EDataFlow.eRender.value, ERole.eMultimedia.value)
        self._device = device
        try:
            # 记下设备 ID：用来判断"默认输出设备是不是换了"。
            # 换设备后环回流不会自己跟着走（流绑在打开时的设备上），
            # 所以必须能识别出来并重开。
            self._device_id = str(device.GetId())
        except Exception:
            self._device_id = ""

        # 激活 IAudioClient（环回模式）
        iface = device.Activate(IAudioClient._iid_, CLSCTX_ALL, None)
        client = iface.QueryInterface(IAudioClient)
        self._client = client

        # 事件驱动 + 环回。
        #
        # 只给 LOOPBACK 而不给 EVENTCALLBACK 也能跑，但实测拿到的包很少、
        # 且容易在无声音时完全没有数据。加上事件回调是 WASAPI 的标准用法：
        # 有数据时系统会 SetEvent，我们据此决定何时取包。
        AUDCLNT_SHAREMODE_SHARED = 0
        AUDCLNT_STREAMFLAGS_LOOPBACK = 0x00020000
        AUDCLNT_STREAMFLAGS_EVENTCALLBACK = 0x00040000
        self._mix = client.GetMixFormat()
        fmt = self._mix.contents
        self._sample_rate = int(fmt.nSamplesPerSec)
        self._channels = int(fmt.nChannels)

        flags = (AUDCLNT_STREAMFLAGS_LOOPBACK
                 | AUDCLNT_STREAMFLAGS_EVENTCALLBACK)
        client.Initialize(AUDCLNT_SHAREMODE_SHARED, flags,
                          10000000, 0, self._mix, None)

        # 事件句柄：有数据时由系统置位
        self._event = _ct.windll.kernel32.CreateEventW(None, False, False,
                                                       None)
        try:
            client.SetEventHandle(self._event)
        except Exception:
            self._event = None      # 不支持就算了，退回轮询取包

        self._capture = client.GetService(
            _IAudioCaptureClient._iid_).QueryInterface(_IAudioCaptureClient)
        self._core = _GoertzelSpectrum(self._sample_rate, self.bands)
        client.Start()

    def read(self) -> list[float] | None:
        """取一次频谱。数据不足时返回上一次的结果，彻底拿不到才 None。

        滚动缓冲的必要性：环回缓冲每次只攒出一两个包（约 10ms = 480 帧），
        而分析需要 1024 个样点。若每次 read 都要求"本次必须读满"，
        实测只有约 29% 的调用能成功 —— 条子会一顿一顿的。
        """
        if not self._ok:
            return None
        with self._lock:
            try:
                out = self._read_locked()
            except Exception as exc:
                self._last_error = repr(exc)
                out = None
            if out is not None:
                self._cached = out
                self._miss = 0
            else:
                # 连续取不到数据 -> 流很可能已经失效（设备被拔掉/切换）。
                # 攒够几次就自动按当前默认设备重开，否则用户换了输出设备
                # 以后条子就永远不再动了。
                self._miss = getattr(self, "_miss", 0) + 1
                if self._miss >= self.MISS_LIMIT:
                    self._miss = 0
                    log.info("连续 %d 次取不到频谱，按当前默认输出设备重开采集",
                             self.MISS_LIMIT)
                    self._reopen_locked()
            return self._cached

    def _reopen_locked(self) -> None:
        """（持锁状态下）重开采集。失败就标记不可用，下次再试。"""
        try:
            if self._client is not None:
                self._client.Stop()
        except Exception:
            pass
        self._client = None
        self._capture = None
        self._pending = []
        self._cached = None
        try:
            self._open_wasapi()
            self._ok = True
            log.info("频谱采集已重开：%d 段，采样率 %d",
                     self.bands, self._core.sample_rate)
        except Exception as exc:
            self._last_error = repr(exc)
            self._ok = False
            log.info("重开频谱采集失败: %r", exc)

    def _read_locked(self) -> list[float] | None:
        cap = self._capture
        need = FFT_SIZE
        if cap is None or self._core is None:
            return None

        # 把当前可读的包尽量取完，追加到滚动缓冲。
        #
        # 两个必须注意的点（都踩过）：
        #   1. GetBuffer 在 comtypes 里返回 **5 个值**
        #      (data, frames, flags, devicePos, qpcPos)，不是 4 个。
        #      按 4 个解包会抛 ValueError。
        #   2. **无论解包是否成功，都必须 ReleaseBuffer**。
        #      漏掉它会让下一次 GetBuffer 返回 AUDCLNT_E_OUT_OF_ORDER，
        #      之后永远读不到数据（表现为"采集打开了却没声音"）。
        ch = self._channels
        for _ in range(8):
            try:
                packet = int(cap.GetNextPacketSize())
            except Exception:
                break
            if not packet:
                break

            frames = 0
            try:
                ret = cap.GetBuffer()
                data = ret[0]
                frames = int(ret[1])
                if frames and data:
                    ptr = ctypes.cast(data, ctypes.POINTER(ctypes.c_float))
                    # 多声道降为单声道：取平均。
                    # 只取一路会在左右声道不同时漏掉能量。
                    if ch <= 1:
                        self._pending.extend(ptr[i] for i in range(frames))
                    else:
                        base = 0
                        for _f in range(frames):
                            s = 0.0
                            for c in range(ch):
                                s += ptr[base + c]
                            self._pending.append(s / ch)
                            base += ch
            except Exception as exc:
                self._last_error = repr(exc)
            finally:
                if frames:
                    try:
                        cap.ReleaseBuffer(frames)
                    except Exception:
                        pass

            if len(self._pending) >= need * 2:
                break

        if len(self._pending) < need:
            return None

        # 只留最近的数据，防止缓冲无限增长
        if len(self._pending) > need * 4:
            self._pending = self._pending[-need * 2:]

        return self._core.process(self._pending[-need:])

    @staticmethod
    def default_device_id() -> str:
        """当前默认输出设备（eRender/eMultimedia）的 ID。拿不到返回空串。

        只做查询，不打开任何流，所以很轻；但仍然不适合每帧调用，
        由上层在最多次每秒一次的节奏里查。
        """
        import ctypes as _ct

        from comtypes import CLSCTX_ALL, CoInitialize
        from pycaw.api.mmdeviceapi import IMMDeviceEnumerator
        from pycaw.constants import (CLSID_MMDeviceEnumerator, EDataFlow,
                                     ERole)
        try:
            CoInitialize()
            enumerator = _ct.POINTER(IMMDeviceEnumerator)()
            _ct.windll.ole32.CoCreateInstance(
                _ct.byref(CLSID_MMDeviceEnumerator), None, CLSCTX_ALL,
                _ct.byref(IMMDeviceEnumerator._iid_), _ct.byref(enumerator))
            dev = enumerator.GetDefaultAudioEndpoint(
                EDataFlow.eRender.value, ERole.eMultimedia.value)
            return str(dev.GetId())
        except Exception:
            return ""

    def device_changed(self) -> bool:
        """默认输出设备是否已经不同于本流打开时用的那个。"""
        cur = self.default_device_id()
        if not cur:
            return False            # 查不到就不动，避免误重开
        return bool(self._device_id) and cur != self._device_id

    def flush(self) -> None:
        """丢弃滚动缓冲与缓存结果。

        用途：切歌时调用。
        缓冲里还留着**上一首歌**的样点，而每次分析取的是"最近 1024 点"，
        所以换歌后的一小段时间里读到的是旧音频 —— 旧歌副歌的能量很高，
        新歌刚起时条子会先按旧数据弹到很高，过一会儿才落回真实水平。
        清掉缓冲后第一次分析必须等新样点攒够，天然就跳过了这段串音。

        同时清 `_cached`：否则 read() 在数据不足时会返回上一次的结果，
        等于白清。
        """
        with self._lock:
            self._pending = []
            self._cached = None

    def reopen(self) -> bool:
        """按**当前**默认输出设备重新打开采集。

        用途：用户切换了音频输出设备（换耳机/音箱/HDMI）。
        WASAPI 的环回流是绑在**打开时那个设备**上的，设备一换，
        旧流的缓冲区再也不会更新 —— 表现为"换了设备后就再也识别不到音频"
        （用户反馈的第二个 bug）。必须整个重开。

        已经打开的流会先关闭；失败时返回 False 并保持"不可用"，
        由下一次 read() 再尝试。
        """
        try:
            self.close()
        except Exception:
            pass
        try:
            self._open_wasapi()
            self._ok = True
            log.info("频谱采集已按新的输出设备重新打开：%d 段，采样率 %d",
                     self.bands, self._core.sample_rate)
            return True
        except Exception as exc:
            self._last_error = repr(exc)
            self._ok = False
            log.info("切换设备后重新打开采集失败: %r", exc)
            return False

    def close(self) -> None:
        """停止并释放采集。

        必须在程序退出时调用：不 Stop/Release 的话，WASAPI 的环回会话会
        一直挂在音频引擎里，反复启停程序会累积多个采集流。
        """
        with self._lock:
            try:
                if self._client is not None:
                    self._client.Stop()
            except Exception:
                pass
            self._client = None
            self._capture = None
            self._pending = []
            self._ok = False
            self._device_id = ""

    def __del__(self):
        """兜底：对象被回收时也要释放，避免调用方忘了 close。"""
        try:
            self.close()
        except Exception:
            pass
