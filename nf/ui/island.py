"""灵动岛（Dynamic Island）样式的绘制工具。

设计要点
--------
参考 iPhone 灵动岛：**纯黑胶囊** + 内容紧贴两端。与经典卡片样式相比：

    card   : 圆角矩形背景、封面、歌名/时间/两行歌词，信息密度高
    island : 纯黑胶囊、封面在左、跳动音频条在右，视觉重心是"现在在放什么"

两处关键实现选择：

1. **纯黑而不是半透明背景**。灵动岛是 OLED 黑，压在其他窗口上像一块
   实心区域。若跟随 bg_opacity 变淡，反而不像了。所以岛样式的背景
   固定不透明（仍受整窗 opacity 影响，那是用户主动设的）。

2. **音频条按真实播放状态动**。它只有两个可用输入：是否在播放、
   以及当前歌词进度。所以做成"播放时按正弦相位起伏、暂停时压平"，
   相位由播放位置驱动 —— 这样它看起来与音乐同步，
   而不是一个和内容无关的装饰动画。
   （本机拿不到实时频谱：音频会话检测已验证不可用，见 sync_engine 文档）
"""
from __future__ import annotations

import math
from functools import lru_cache

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import (QColor, QLinearGradient, QPainter, QPainterPath,
                           QPixmap)

from .continuous_corners import continuous_rounded_path, panel_path

# 岛样式的基准尺寸。
#
# 唯一真实来源在 nf/config.py 的 STYLE_BASE —— 配置迁移与设置面板都要用它，
# 而 config 不能反向导入 UI 模块（会循环导入）。这里读过来，
# 保证"迁移用的基准"与"实际画图用的基准"永远是同一个数字。
#
# 数值是**量参考图**得到的：参考图 576px 宽，而窗口应是 340pt，
# 缩放约 1.69。换算回来：
#     胶囊 110px / 1.69 ≈ 65pt
#     封面  85px / 1.69 ≈ 50pt   ->  50/65 = 77%
#     胶囊 564px / 1.69 ≈ 333pt
# 早先取 54pt / 44pt（封面占 81%），封面偏大、胶囊偏扁，与参考图不符。
from ..config import STYLE_BASE as _STYLE_BASE

ISLAND_W, ISLAND_H = _STYLE_BASE["island"]
# 封面与边距。
#
# 注意三个边距的含义不同，不要混用：
#   ISLAND_PAD     上下留白（由"封面竖直居中"决定）
#   ISLAND_PAD_L   左边距
#   ISLAND_BARS_PAD_R  音频条右边距
#
# 本轮调整目标（用户要求，参照图二）：
#   * 封面小一点、往右一点（占比从 83% 降到 ~70%）
#   * 上下留白略增，让封面不顶满
#   * 文字区不要那么长（限制最大宽度，右侧留白）
ISLAND_COVER = 33        # 封面边长（33/46 ≈ 72%）
ISLAND_PAD = (ISLAND_H - ISLAND_COVER) // 2   # = 6，上下留白
ISLAND_PAD_L = 12        # 左边距（比上版 10 大 -> 封面右移）
# 圆角比例：0.28 时接近圆形（几乎是个圆点），0.16 是圆角方形。
ISLAND_COVER_RADIUS = 0.16

# 文字区的最大宽度（缩放到基准尺寸的比例）。
#
# 为什么要有上限：文字框原本一直延伸到音频条左边，短歌词时右侧
# 是一大片空白，长歌词又会贴到条子上（用户反馈"文字区域不用这么长"）。
# 限制到 62% 宽后，文字集中在中段，右侧自然留白，视觉更透气。
ISLAND_TEXT_MAX = 0.62

ISLAND_BARS = 6          # 音频条数量（6 根，对应 6 个频段）
# 单条宽度与间距。
#
# 按用户给的参考图实测校准：参考图里
#     条宽 ≈ 15px、条距 ≈ 12.2px  ->  条宽/条距 ≈ 1.23
# 取 2.5/2.0 = 1.25 与之吻合（保持"条比缝略宽"的观感）。
#
# 演变记录：
#   3.0 / 3.0  等宽，用户反馈条子偏细、缝偏大
#   4.0 / 3.0  比例对了但整体偏粗，用户要求"都稍微调小一点点"
#   2.5 / 2.0  当前：比例不变、整体收窄约 22%
# 允许小数：绘制是矢量抗锯齿，不像素对齐也没有锯齿问题。
ISLAND_BAR_W = 2.5       # 单条宽度
ISLAND_BAR_GAP = 2.0     # 条间距
# 高度范围：胶囊矮、封面占比高 -> 条子也要收，否则会顶到上下边
ISLAND_BAR_MAX = 32      # 最高条的高度（留出更大的上下起伏范围）
ISLAND_BAR_MIN = 3       # 最低条的高度
# 音频条右边距
ISLAND_BARS_PAD_R = 12


def cover_left_inset(height: float, cover_size: float) -> float:
    """Align the cover inside the curved end, using the actual capsule height."""
    # Small covers center slightly inward from the circular cap's center.
    # Large square covers still need enough room for their top-left corner.
    safe_inset = max(3.0, ISLAND_PAD_L * float(height) / ISLAND_H)
    centered_inset = (float(height) - cover_size) / 2.0 + float(height) * 0.05
    return max(safe_inset, centered_inset)

# 封面与文字之间、文字与音频条之间的空隙
ISLAND_TEXT_GAP_L = 15   # 封面右边缘 -> 文字起点
ISLAND_TEXT_GAP_R = 16   # 文字终点 -> 音频条左边缘


def island_bars_width(scale: float = 1.0) -> float:
    """音频条区域的宽度（含条与间隔），用于给它留位置。"""
    n = ISLAND_BARS
    return (n * ISLAND_BAR_W + (n - 1) * ISLAND_BAR_GAP) * scale


# 胶囊两端的圆角比例。
#
# 用户要求"两边圆角统一弧度，曲率稍微小一点点"：
# 早先半径取 h/2（完整胶囊，两端是半圆），现在改成**与封面一致的
# 圆角方形** —— 两端弧度统一，且比半圆更"方"一点。
# 取值略小于封面圆角（0.16），所以看起来比封面转角更收敛。
ISLAND_CORNER_RATIO = 0.13


def _island_corner_geometry(w: float, h: float, ratio: float):
    """Keep full-height curved ends while varying the corner's smoothing.

    The setting remains 0..0.5: smaller values are squarer, larger rounder.
    Unlike the old exponent-based shape, every value uses cubic continuous
    corners; 0.5 is the roundest smooth outline, not an unsmoothed semicircle.
    Keep smoothing restrained near the rounded end of the slider (.45 -> .12).
    Wide islands ramp only at top/bottom edges: their side midpoint stays on a
    circular section with nonzero curvature. Nearly square/narrow islands add
    the vertical ramp gradually to keep all corners inside the available space.
    """
    ratio = max(0.0, min(0.5, float(ratio or 0.0)))
    smoothing = 0.06 + 1.20 * (0.5 - ratio)
    budget = max(0.0, min(w, h) * 0.5)
    vertical_smoothing = max(0.0, min(smoothing, 1.0 + smoothing - w / h)) if h > 0 else smoothing
    return budget / (1.0 + vertical_smoothing), smoothing, vertical_smoothing


def island_capsule_path(w: float, h: float, ratio: float = 0.5) -> QPainterPath:
    # Callers translate the returned path, so never expose the cached instance.
    return QPainterPath(_cached_capsule_path(float(w), float(h), float(ratio)))


def transition_path(rect: QRectF, radius: float, ratio: float,
                    island_weight: float) -> QPainterPath:
    """One continuous-corner family for static panels, islands and every frame."""
    k = max(0.0, min(1.0, island_weight))
    if k >= 1.0:
        path = island_capsule_path(rect.width(), rect.height(), ratio)
        path.translate(rect.x(), rect.y())
        return path
    if k <= 0.0:
        return panel_path(rect, radius)
    budget = max(0.0, min(rect.width(), rect.height()) * 0.5)
    _, island_smoothing, island_vertical_smoothing = _island_corner_geometry(
        rect.width(), rect.height(), ratio)
    panel_radius = max(0.0, min(float(radius), budget))
    panel_smoothing = min(0.6, max(0.0, budget / panel_radius - 1.0)) if panel_radius > 0 else 0.6
    smoothing = panel_smoothing * (1.0 - k) + island_smoothing * k
    vertical_smoothing = panel_smoothing * (1.0 - k) + island_vertical_smoothing * k
    # Blend even when a caller passes a fixed radius: neither endpoint may jump
    # because the other frame's parameters happened to use a different radius.
    nominal_radius = max(0.0, float(radius)) * (1.0 - k) + budget * k
    return continuous_rounded_path(rect, nominal_radius / (1.0 + k * vertical_smoothing),
                                    smoothing, vertical_smoothing=vertical_smoothing)


@lru_cache(maxsize=128)
def _cached_capsule_path(w: float, h: float, ratio: float) -> QPainterPath:
    """Wide ends keep a circular middle; narrow frames blend to generic corners."""
    radius, smoothing, vertical_smoothing = _island_corner_geometry(w, h, ratio)
    return continuous_rounded_path(QRectF(0.0, 0.0, w, h), radius, smoothing,
                                    vertical_smoothing=vertical_smoothing)


def make_island_background(w: int, h: int, radius: float = 0.0) -> QPixmap:
    """画一块纯黑背景，两端是完整曲线（`radius` 现在表示**曲率设置**）。

    参数语义变化：以前 `radius` 是圆角半径（像素），现在传的是
    `window.corner_ratio` 那个 0~0.5 的曲率值 —— 对应连续圆角端帽，
    不直接当成可能退化为直边的像素半径。
    """
    pm = QPixmap(max(1, w), max(1, h))
    pm.fill(Qt.transparent)
    ratio = float(radius or 0.0)
    if ratio > 0.5:                 # 兼容旧调用（传的可能是像素半径）
        ratio = min(0.5, ratio / max(1.0, float(h)) * 0.5)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing, True)
    p.fillPath(island_capsule_path(w, h, ratio), QColor(0, 0, 0, 255))
    p.end()
    return pm


def rounded_rect_pixmap(src: QPixmap, w: int, h: int,
                        radius: int) -> QPixmap:
    """任意宽高的圆角裁切（封面翻转动画用）。

    为什么不能复用 rounded_cover_pixmap：
    那个函数是**正方形专用**的 —— 它建的是 QPixmap(size, size)，还用
    KeepAspectRatioByExpanding 再居中裁剪，所以**高度会被强制等于宽度**。
    翻牌时卡片的投影是"窄而高"的矩形（例如 16x28），交给它会被裁成
    16x16，表现就是卡片一边变窄一边**纵向也缩**、锚点跑到顶边。

    src 已经按目标尺寸缩放过，这里只负责**圆角裁切**，不再做缩放/裁剪。
    """
    w = max(1, int(w))
    h = max(1, int(h))
    out = QPixmap(w, h)
    out.fill(Qt.transparent)
    p = QPainter(out)
    p.setRenderHint(QPainter.Antialiasing, True)
    p.setRenderHint(QPainter.SmoothPixmapTransform, True)
    # Cover clipping uses the same continuous corner as the surrounding shell.
    r = max(0.0, min(float(radius), w / 2.0, h / 2.0))
    path = continuous_rounded_path(QRectF(0, 0, w, h), r)
    p.setClipPath(path)
    if src is not None and not src.isNull():
        p.drawPixmap(0, 0, w, h, src)
    else:
        p.fillPath(path, QColor(40, 42, 48))
    p.end()
    return out


def rounded_cover_pixmap(src: QPixmap, size: int, radius: int, *, dpr: int = 1) -> QPixmap:
    """把封面裁成圆角正方形。

    灵动岛里的封面是"圆角方块"而不是直角方块；不裁的话深色封面的
    直角会顶到胶囊的弧形边缘上，看起来像溢出。
    """
    size *= dpr
    radius *= dpr
    out = QPixmap(size, size)
    out.fill(Qt.transparent)
    p = QPainter(out)
    p.setRenderHint(QPainter.Antialiasing, True)
    p.setRenderHint(QPainter.SmoothPixmapTransform, True)

    path = continuous_rounded_path(QRectF(0, 0, size, size), radius)
    p.setClipPath(path)

    if src is not None and not src.isNull():
        scaled = src.scaled(size, size, Qt.KeepAspectRatioByExpanding,
                            Qt.SmoothTransformation)
        # 居中裁剪：KeepAspectRatioByExpanding 会让一边超出，取中间那块
        x = max(0, (scaled.width() - size) // 2)
        y = max(0, (scaled.height() - size) // 2)
        p.drawPixmap(QRectF(0, 0, size, size), scaled, QRectF(x, y, size, size))
    else:
        p.fillPath(path, QColor(40, 42, 48))

    p.end()
    out.setDevicePixelRatio(dpr)
    return out


def bar_heights(phase: float, playing: bool, level: float = 1.0,
                count: int = ISLAND_BARS,
                lo: float = ISLAND_BAR_MIN, hi: float = ISLAND_BAR_MAX,
                ) -> list[float]:
    """算出一组音频条的高度。

    参数
    ----
    phase   : 播放位置（秒）。用于让每根条有各自的节奏差异。
    playing : 暂停时把全部条压到最低，一眼看出"停了"。
    level   : **0~1 的真实音频电平**（经采样与平滑后的包络）。
              这是"跟着音乐跳"的关键输入 —— 由调用方从
              win32_api.device_peak() 采样得到。
    lo/hi   : 高度的下限与上限（像素）。

    做法：整体高度由真实电平决定，每根条再乘一个随相位变化的权重，
    这样五根条不会整齐划一地一起动，看起来才像频谱而不是进度条。

    注意 level 已经在调用方做过"快起慢落"包络处理，
    所以这里的曲线要尽量线性，否则会二次压缩、动态变小。
    """
    n = max(1, count)
    if not playing:
        return [lo for _ in range(n)]

    amp = max(0.0, min(1.0, level))
    out: list[float] = []
    for i in range(n):
        # 每根条取一个不同频率的正弦对，让它们的峰值出现在不同时刻。
        # 早先用统一频率只错开相位，结果五根条几乎同高（实测极差仅 4~6px），
        # 看起来像一条粗线而不是频谱。
        f1 = 2.9 + i * 0.55
        f2 = 5.3 + i * 0.85
        w1 = math.sin(phase * f1 + i * 1.1)
        w2 = math.sin(phase * f2 + i * 2.3)
        w = 0.50 + 0.36 * w1 + 0.26 * w2
        # 权重下限 0.28：太低时安静段落的条子会缩到贴底、五根一样高，
        # 看起来像坏了而不是"音乐轻"。
        w = max(0.28, min(1.0, w))
        # 中间略高、两端略低，形成自然的包络
        center = 1.0 - abs(i - (n - 1) / 2.0) / max(1.0, (n - 1) / 2.0) * 0.18
        # amp 放大 3.6 倍：用户要求"对音量更敏感、动静更大"。
        # 早先 2.2 倍时安静段落几乎不动，看不出在跟音乐走。
        h = lo + (hi - lo) * min(1.0, amp * 3.6) * w * center
        out.append(max(lo, min(hi, h)))
    return out


class BandEnvelope:
    """逐频段的电平包络：每根条各自做"快起慢落"。

    频谱每段都是独立信号，必须**各段单独平滑**。
    早先用单一包络驱动全部条子时，动静是整体的（一起涨一起落），
    看起来仍像装饰动画，而不是频谱。
    """

    def __init__(self, count: int, attack: float = 0.90,
                 release: float = 0.20) -> None:
        """attack 要大、release 要小。

        采样约每 60ms 一次，attack=0.90 意味着一两次采样就能贴上新电平，
        鼓点不会"慢半拍"；release=0.20 让回落平滑，避免闪烁。
        早先用 0.75/0.14，实测用户反馈"响应延时很大" ——
        包络爬升太慢是主因之一。
        """
        self.values = [0.0] * max(1, count)
        self.attack = attack
        self.release = release

    def update(self, levels: list[float] | None) -> list[float]:
        """喂入各段电平（0~1）。levels 为 None 时整体缓慢回落。"""
        if levels is None:
            self.values = [v * (1.0 - self.release) for v in self.values]
            return list(self.values)

        n = len(self.values)
        for i in range(n):
            v = float(levels[i]) if i < len(levels) else 0.0
            v = max(0.0, min(1.0, v))
            cur = self.values[i]
            if v > cur:
                cur += (v - cur) * self.attack
            else:
                cur += (v - cur) * self.release
            self.values[i] = cur
        return list(self.values)

    def flatten(self, step: float = 0.25) -> list[float]:
        """暂停时把各段平滑压平。"""
        self.values = [max(0.0, v - step) for v in self.values]
        return list(self.values)


class BarsAnimator:
    """让条子跳出**苹果那种**感觉：瞬间顶上去、停一下、再匀速落下来。

    为什么不能用"包络跟随"（`BandEnvelope` 那种）
    ------------------------------------------------

    用户原话："条子改怎么跳你不会去学学别的音乐软件还有苹果吗"。

    包络跟随的做法是"当前值朝目标值插值"，问题是：

      · 音乐是**脉冲**的。电平冲到顶只用了几十毫秒，插值还没追上去
        音乐就已经落回来了 —— 条子永远追不上，看起来"软绵绵、慢半拍"，
        正是用户说的"延迟巨大"
      · 电平回落时它也跟着平滑回落，于是六根条**永远贴在一起**，
        没有高低差，看起来像装饰动画而不是频谱

    苹果/网易云那种频谱的做法（本类实现的）
    ----------------------------------------

      · **上升：瞬时**。收到比当前高的值就直接跳上去 —— 鼓点在屏幕上
        是"啪"地出现，而不是爬上去
      · **保持：一小段时间不动**。这就是那种"顶住"的观感
      · **下落：恒定速度**（每帧固定像素，不是按比例）。
        比例式下落会在接近底部时变得极慢，看着黏；恒速下落才有
        那种整齐的"往下掉"
      · 每根条各自独立计时 —— 所以同一时刻有高有低，像真频谱

    时间用 `dt` 推进（不是每帧固定量），所以 60Hz 与 120Hz 下
    下落速度一致。
    """

    # 下落速度：每秒落掉的比例。0.85 ≈ 从满格落到最低约 1.2 秒。
    FALL_PER_SEC = 0.85
    # 顶部保持时间（秒）：跳到新峰值后先停这么久再开始落。
    HOLD_SEC = 0.045
    # 抖动幅度（占满格比例）：让条子"活"起来，不是死板的三段式。
    JITTER = 0.035
    # 振幅下限：有声音时至少留这么高，避免细碎段落条子几乎看不见。
    FLOOR = 0.055
    # 静音判定：电平低于这个值算"没声音"。
    SILENT_LEVEL = 0.02
    # 静音多久之后开始整体收掉（秒）。短促的间隙不该让条子塌下去。
    SILENT_GRACE = 0.28
    # 静音时整体收掉的速度（每秒，比正常下落慢，收得柔和些）
    SILENT_FALL_PER_SEC = 0.55

    def __init__(self, count: int = ISLAND_BARS) -> None:
        self.n = max(1, count)
        self.levels = [0.0] * self.n     # 平滑后的输入电平（上升瞬时）
        self.peaks = [0.0] * self.n      # 当前显示值
        self.peak_at = [0.0] * self.n    # 各自到达峰值的时间（用于保持计时）
        self._last_t = 0.0
        self.silent_since = 0.0
        self._phase = 0.0

    # ---------------------------------------------------------------- 输入
    def feed(self, levels: list[float] | None, now: float) -> None:
        """喂入一次采样（可以由后台线程持有锁调用）。

        上升**瞬时**：只做"取最大值"，不插值。
        """
        if levels is None:
            return
        for i in range(self.n):
            v = float(levels[i]) if i < len(levels) else 0.0
            v = max(0.0, min(1.0, v))
            if v >= self.levels[i]:
                self.levels[i] = v
                self.peak_at[i] = now
                self.peaks[i] = v           # 瞬时顶上
            else:
                self.levels[i] = v          # 输入本身可以直接降
        if max(self.levels) >= self.SILENT_LEVEL:
            self.silent_since = 0.0
        elif self.silent_since <= 0.0:
            self.silent_since = now

    # ---------------------------------------------------------------- 推进
    def tick(self, now: float) -> None:
        """按时间推进下落。每帧调用一次。"""
        if self._last_t <= 0.0:
            self._last_t = now
            return
        dt = now - self._last_t
        self._last_t = now
        if dt <= 0.0:
            return
        dt = min(0.12, dt)                 # 挂起/卡顿后不要一次落太多
        self._phase += dt

        silent = (self.silent_since > 0.0
                  and (now - self.silent_since) >= self.SILENT_GRACE)
        for i in range(self.n):
            cur = self.peaks[i]
            if silent:
                cur -= self.SILENT_FALL_PER_SEC * dt
            elif (now - self.peak_at[i]) >= self.HOLD_SEC:
                cur -= self.FALL_PER_SEC * dt
            # 目标：不低于"输入电平"，也不低于地板（有声音时）
            target_lo = self.levels[i]
            if silent:
                target_lo = 0.0
            elif target_lo > 0.0:
                target_lo = max(target_lo * 0.55, self.FLOOR)
            if cur < target_lo:
                cur = target_lo
            self.peaks[i] = max(0.0, min(1.0, cur))

    # ---------------------------------------------------------------- 输出
    def values(self) -> list[float]:
        """当前显示值（含抖动），供绘制使用。"""
        if self.JITTER <= 0.0:
            return list(self.peaks)
        out = []
        for i, v in enumerate(self.peaks):
            # 每根条的抖动相位错开，避免整体一起晃
            ph = self._phase * 6.0 + i * 1.7
            j = math.sin(ph) * self.JITTER * (0.35 + 0.65 * v)
            out.append(max(0.0, min(1.0, v + j)))
        return out

    def reset(self) -> None:
        self.levels = [0.0] * self.n
        self.peaks = [0.0] * self.n
        self.peak_at = [0.0] * self.n
        self.silent_since = 0.0
        self._last_t = 0.0


class AutoGain:
    """把"系统音量小 / 素材本身轻"的电平自动抬到看得见的范围。

    为什么需要它（实测数据，别再退回固定灵敏度）
    --------------------------------------------

    用户反馈"音频识别的很烂，延迟巨大，而且非常不准确"。
    实测当时六个频段的真实电平：

        0.030  0.041  0.042  0.044  0.031  0.025

    两个问题同时出现：
      · **太低** —— 0.04 的电平经 `gain=6 + curve=0.75` 只得到约 40%
        高度，而且六根挤在一起
      · **区分度本来就小**（0.025~0.044，只差 1.7 倍）——
        因为那一句本来就没有明显的高低音落差

    固定灵敏度倍数救不了这个：调大了，副歌一来就六根全贴顶
    （所有条一样长，等于没有频谱）。**必须按当前响度自适应。**

    标定（推导过程，改参数前先看这里）
    ----------------------------------

    条高公式是 `lo + (hi-lo) * min(1, level*gain_bars)**curve`，
    其中 `gain_bars=6`、`curve=0.75`（见 `bars_from_bands`）。
    反推"要让条子到 X% 高度，电平得多大"：

        电平 = ((X)**(1/0.75)) / 6
        50% 高度 -> 0.087      70% -> 0.148

    实测用户那台机器放歌时六段电平是 **0.030~0.044**（系统音量不大）。
    0.04 只到约 41% 高度、而且六段只差 1.7 倍 —— 这就是"一排看上去
    差不多高的静止柱子"的来历。

    所以把**标定响度定在 0.05**：这一档给约 2.8 倍增益，六段均值从
    41% 高度抬到约 60%（看得见了），同时**保住高低差** ——
    实测增益给到 4 倍时均值能到 70%，但六根条的极差从 6.4px 掉到 5.0px，
    因为高电平段被推到了曲线顶部、互相挤压。2.8 是这两者的折中
    （用户要的核心是"跳"，不是"高"，所以宁可留出差别）。

    `MAX_GAIN=2.8` 同时保证：

      · 安静段落的底噪（约 0.005）最多放大到 0.014 —— 不会变成"一直在跳"
      · 响到 `LOUD_FADE=0.28` 以上时增益自动收向 1.0 —— 副歌不会全贴顶，
        而且与"用户手动调灵敏度"的旧行为平滑接续，不冲突
    """

    REF_LOUD = 0.05        # 标定响度：这一档给 MAX_GAIN
    MAX_GAIN = 2.8         # 增益上限（安静素材最多放大 2.8 倍）
    MIN_GAIN = 1.0         # 只提升不衰减
    LOUD_FADE = 0.28       # 响度到这一档时增益收到 1.0（自动退场）
    RISE_PER_SEC = 2.4     # 变轻时抬增益的速度（每秒）
    FALL_PER_SEC = 4.0     # 变响时收增益的速度（每秒，收得比抬快）

    def __init__(self) -> None:
        self.gain = 1.0
        self._last_t = 0.0
        self.loud = 0.0                # 整体响度的慢包络

    def update(self, levels: list[float] | None, now: float) -> float:
        """喂一次电平，返回这一帧应该乘的增益。"""
        if not levels:
            return self.gain
        # ⚠️ 先把上一帧的时刻取出来、**再**更新时间戳。
        # 踩过：先写 `self._last_t = now` 再算 `now - self._last_t`，
        # dt 恒为 0，增益永远不动（看着像"自动增益没生效"）。
        prev_t = self._last_t
        self._last_t = now
        dt = 1.0 / 120.0 if prev_t <= 0.0 else max(0.0, min(0.25, now - prev_t))

        loud = max(0.0, min(1.0, max(levels)))
        # 响度包络：起得快（跟着音乐）、落得慢（抗间隙）
        if dt > 0.0:
            k = (1.0 - math.exp(-12.0 * dt)) if loud > self.loud \
                else (1.0 - math.exp(-1.8 * dt))
            self.loud += (loud - self.loud) * k

        if self.loud <= 0.004:
            # 几乎没声音：给上限。真静音会由 BarsAnimator 的静音判定收掉，
            # 所以这里放大一点没关系（不会有噪声被放大成条子）。
            want = self.MAX_GAIN
        else:
            # 增益 = sqrt(REF / loud)，夹在 [1, MAX]。
            #
            # 为什么用**平方根**而不是直接 REF/loud：
            # 直接取比值太激进 —— 电平掉到 0.01 时要 5 倍，掉到 0.005 时要 10 倍，
            # 底噪会被放得和音乐一样响。开方之后 0.01 只给 2.2 倍，
            # 曲线平缓得多，安静段落的相对差也更容易保住。
            want = math.sqrt(self.REF_LOUD / max(1e-4, self.loud))
        want = max(self.MIN_GAIN, min(self.MAX_GAIN, want))
        # 响到 LOUD_FADE 以上时**自动退场**：把增益线性收向 1.0。
        # 这样副歌不会被放大到全贴顶，也与用户手动调灵敏度的旧行为接续。
        if self.loud >= self.LOUD_FADE:
            want = self.MIN_GAIN
        elif self.loud > self.REF_LOUD:
            t = ((self.loud - self.REF_LOUD)
                 / max(1e-6, self.LOUD_FADE - self.REF_LOUD))
            want = want + (self.MIN_GAIN - want) * max(0.0, min(1.0, t))

        if dt > 0.0:
            rate = self.FALL_PER_SEC if want < self.gain else self.RISE_PER_SEC
            step = rate * dt
            if want > self.gain:
                self.gain = min(want, self.gain + step)
            else:
                self.gain = max(want, self.gain - step)
        return self.gain

    def reset(self) -> None:
        self.gain = 1.0
        self.loud = 0.0
        self._last_t = 0.0


def bars_from_bands(levels: list[float], playing: bool,
                    lo: float = ISLAND_BAR_MIN, hi: float = ISLAND_BAR_MAX,
                    gain: float = 6.0, curve: float = 0.75) -> list[float]:
    """以真实频段强度绘制音频条，左低音、右高音。"""
    n = len(levels)
    if n == 0:
        return []
    if not playing or gain <= 0.0:
        return [lo] * n
    values = [max(0.0, float(value)) for value in levels]
    peak = max(values)
    if peak <= 0.0 or not math.isfinite(peak):
        return [lo] * n

    # 最高条继续跟随整体强度与灵敏度。其余条以真实峰值为基准拉开
    # 高低差，保留频段排序与音乐起伏，弱音也不会每帧被拉到满格。
    peak_height = (peak * gain) ** curve
    # A soft knee keeps loud peaks responsive without parking them at full height.
    if peak_height > 0.68:
        peak_height = 0.68 - 0.22 * math.expm1(-(peak_height - 0.68) / 0.22)
    span = (hi - lo) * peak_height
    relative_curve = curve + 0.9
    # Keep a little movement in quieter bands while the signal is active.
    return [lo + span * (0.10 + 0.90 * (value / peak) ** relative_curve)
            for value in values]


class LevelEnvelope:
    """把离散的音频采样平滑成连续的"电平包络"。

    为什么需要它
    ------------
    device_peak() 单次调用约 6ms（最坏 16ms），**不能每帧调**；
    而它返回的是瞬时值，直接用来画会让条子抖成噪点。

    所以要"少采样 + 平滑"：
      * 调用方按较低频率（约每 3 帧）采样一次喂进来
      * 这里做**快起慢落**：声音变响立刻跟上（听众能感到"打在点上"），
        变轻则缓慢回落（避免闪烁）。这也是音频电平表的标准做法。
    """

    def __init__(self, attack: float = 0.80, release: float = 0.14) -> None:
        self.attack = attack       # 每次更新最多吸收多少比例（快起）
        self.release = release     # 每次更新最多回落多少比例（慢落）
        self.value = 0.0           # 当前包络值 0~1
        self.raw = 0.0             # 最近一次原始采样（调试用）

    def update(self, peak: float | None) -> float:
        """喂入一个新的峰值采样（0~1），返回平滑后的包络值。"""
        if peak is None:
            # 拿不到就慢慢回落，而不是立刻归零 —— 否则设备查询偶发失败
            # 会让条子瞬间塌掉，看起来像卡顿。
            self.value *= (1.0 - self.release)
            return self.value

        v = float(peak)
        self.raw = v
        # 电平刻度：实测音乐峰值多在 0.002~0.05 之间，
        # 直接线性映射会几乎贴底，所以做一次幂压缩把动态铺开。
        x = max(0.0, min(1.0, v / LEVEL_FULL))
        v = x ** 0.45

        if v > self.value:
            self.value += (v - self.value) * self.attack
        else:
            self.value += (v - self.value) * self.release
        return self.value


# 认为是"满格"的电平。实测音乐峰值可到 0.4~0.6（副歌），
# 取 0.30 让常见的段落（0.01~0.1）也能占到明显高度。
# 数值越小 → 同样音量下条子越高（更敏感）。
LEVEL_FULL = 0.30


def paint_bars(p: QPainter, right_x: float, center_y: float,
               heights: list[float], color: QColor,
               scale: float = 1.0,
               bar_w: float = ISLAND_BAR_W,
               gap: float = ISLAND_BAR_GAP,
               color2: QColor | None = None,
               corner_ratio: float = 0.50) -> None:
    """在 (right_x 为右边界, center_y 为竖直中心) 处画音频条。

    color2 给出时画**竖直渐变**（上 color -> 下 color2），见 overlay 的
    _gradient_end。

    普通粗细的条以半宽为上、下圆帽半径。细条的半径可能不到一个物理
    像素，默认圆帽沿纵向略拉长，让抗锯齿能画出弧度。半径始终限制在
    条子自身的宽高以内，较小的自定义圆角仍保持原样。
    """
    n = len(heights)
    if n == 0:
        return
    bw = bar_w * scale
    gp = gap * scale
    total = n * bw + (n - 1) * gp
    x = right_x - total
    ratio = max(0.0, min(1.0, corner_ratio))
    radius = min(bw * ratio, bw / 2.0)
    cap_depth = radius
    if ratio >= .5:
        transform = p.deviceTransform()
        pixels_per_y = math.hypot(transform.m21(), transform.m22())
        if pixels_per_y > 0.0:
            cap_depth = max(radius, 1.25 / pixels_per_y)
    p.setPen(Qt.NoPen)
    p.setBrush(color)
    for h in heights:
        hh = max(1.0, h * scale)
        rect = QRectF(x, center_y - hh / 2.0, bw, hh)
        if color2 is not None and not color2.isValid():
            color2 = None
        if color2 is not None:
            # 渐变从顶端到底端；每根条自成渐变，
            # 而不是整排共用一个大渐变（那会让高条和矮条颜色不一样）。
            g = QLinearGradient(rect.topLeft(), rect.bottomLeft())
            g.setColorAt(0.0, color)
            g.setColorAt(1.0, color2)
            p.setBrush(g)
        else:
            p.setBrush(color)
        p.drawRoundedRect(rect, min(radius, hh / 2.0), min(cap_depth, hh / 2.0))
        x += bw + gp
    p.setBrush(Qt.NoBrush)


def paint_island_cover(p: QPainter, pm: QPixmap, x: float, y: float,
                       size: float) -> None:
    if pm is None or pm.isNull():
        return
    p.drawPixmap(QPointF(x, y), pm)
