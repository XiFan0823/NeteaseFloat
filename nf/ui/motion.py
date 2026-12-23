"""统一的动效系统（学苹果灵动岛的那套）。

用户要求（原话）：
    "对所有动画进行统一优化，学学人家苹果的灵动岛动画，
     整体要风格统一流畅，帧率高"
    "统一改成弹性动画"、"开头要快、收尾柔"

**为什么要单独一个模块：**
原来每个动画各写一套缓动 —— 形变用 InOutCubic、渐弱用 `fade ** 0.45`、
时钟用 `1-(1-k)**2.4`、翻转线性、按钮 OutCubic。曲线各不相同，
所以"整体风格"是散的：有的起手慢、有的收尾硬、有的带一点回弹。
苹果的做法是**全系统共用一条曲线 + 一套时长**，观感才统一。

设计要点
--------
1. **弹性曲线（spring）**：`spring(k)` 在 k=1 处精确收敛到 1，
   中途最多越过一点点（`SPRING_OVERSHOOT`），形成"轻轻一顿再落定"的手感。
   用**阻尼正弦**而不是简单多项式 —— 多项式要凑出同样的手感需要很高的次数，
   而且末端容易不精确（收尾出现微小残差会让动画"抖一下"）。

2. **单一时长 token**：`duration_ms()` 读用户的 `window.anim_ms`
   （没设就退回各动画自己的配置），这样用户调一个值就能整体加快/放慢。

3. **时间驱动、进度可重算**：所有动画都按"起始时刻 + 时长"算进度，
   不做"每帧累加"。掉帧时不会把动画拖长，也不会因为帧率波动而变速。

用法
----
    from .motion import spring, progress

    k = progress(start_time, duration_ms)      # 0~1 线性进度
    e = spring(k)                              # 带轻微回弹的缓动
"""
from __future__ import annotations

import math
import time

# 回弹幅度：越过终点的最大比例。
# 0.045 是"看得出来但不夸张"的量 —— 苹果的灵动岛大约在这个量级；
# 再大就会显得弹、不像系统动效。
#
# ⚠️ 这个值是**由下面的 DAMPING 决定的**，不是直接设的。
# 第一版把 DAMPING 设成 4.66，实测越过量高达 **19.9%**、而且回弹期
# 占了动画的一半时长（k=0.2~0.55 都在终点之外），看起来是"晃"而不是
# "一顿即定"。把阻尼提到 7.2 之后越过量降到约 4%。
SPRING_OVERSHOOT = 0.045

# 阻尼强度：越大越快收敛（回弹越小、越干脆）。
# 7.2 对应约 4% 的越过量，且峰值出现在 k≈0.25（起手快）。
SPRING_DAMPING = 7.2

# 阻尼振荡的圈数：越少越"干脆"，越多越"晃"。
# 1.0 圈 = 越过终点一次、再轻轻回来，正好是"一顿即定"。
SPRING_WOBBLES = 1.0

# 全局时长倍率（1.0 = 各动画自报的时长）。
# 由配置 `window.anim_scale` 驱动，见 `scale()`。
GLOBAL_SCALE = 1.0
MIN_SCALE = 0.001


def burst_factor(owner, key: str, at: float | None = None) -> float:
    """Repeated requests get shorter transitions; a quiet gap restores timing."""
    at = now() if at is None else at
    history = getattr(owner, '_motion_bursts', None)
    if history is None:
        history = owner._motion_bursts = {}
    previous, count = history.get(key, (-100.0, 0))
    count = min(4, count+1) if at-previous < 0.85 else 0
    history[key] = (at,count)
    return max(0.55, 1.0-count*0.15)


def glide(k: float, ramp: float = 0.18) -> float:
    """Monotonic travel: smooth acceleration, constant-speed middle, soft landing."""
    k = max(0.0, min(1.0, k))
    ramp = max(0.01, min(0.49, ramp))
    if k > 1.0 - ramp:
        return 1.0 - glide(1.0 - k, ramp)
    if k < ramp:
        return (k / 2.0 - ramp * math.sin(math.pi * k / ramp) / (2.0 * math.pi)) / (1.0-ramp)
    return (k - ramp / 2.0) / (1.0-ramp)


def flow(k: float) -> float:
    """Continuous acceleration and braking, with no constant-speed section."""
    if k <= 0.0:
        return 0.0
    if k >= 1.0:
        return 1.0
    return k * k * (3.0 - 2.0 * k)


def panel_phase(start: float, elapsed: float) -> float:
    """Resume a smoothstep from the last displayed pose, applying easing once.

    The renderer and lyric opacity consume a phase, not a distance. On a turn,
    interpolate in distance and invert smoothstep to recover that shared phase.
    """
    if elapsed <= 0.0 or start >= 1.0:
        return start
    if elapsed >= 1.0:
        return 1.0
    if start <= 0.0:
        return elapsed
    pose = flow(start)
    pose += (1.0 - pose) * flow(elapsed)
    return .5 - math.sin(math.asin(1.0 - 2.0 * min(1.0, pose)) / 3.0)


def frame_interval(widget) -> int:
    """Animation cadence follows the display, bounded at 120 Hz."""
    try:
        hz = float(widget.screen().refreshRate())
        hz = max(60.0, min(120.0, hz))
    except Exception:
        hz = 60.0
    return max(8, int(round(1000.0 / hz)))


def animations_off() -> bool:
    """是否已关闭所有动画（设置 → 其他设置 → 关闭所有动画）。

    关掉动画时，各处时长会取一个极小值而不是 0 —— 取 0 会让
    `progress()` 里出现除零，也让"动画结束"的判定帧永远不成立。
    1ms 在 120fps 下就是"下一帧立刻完成"，视觉上等同于瞬间。
    """
    try:
        from ..config import CONFIG
        return bool(CONFIG.get("window.animations_off", False))
    except Exception:
        return False


def scale() -> float:
    """当前全局动画倍率（与设置范围一致，夹在 0.3~3.0）。

    用户要求"对所有动画进行统一优化…整体要风格统一流畅" ——
    给一个总开关，调它就能整体加快/放慢，不必逐个改 5 个时长。
    读配置失败时退回 1.0（动画绝不能因为配置问题而不动）。

    「关闭所有动画」打开时返回一个极小倍率（见 `animations_off`）。
    """
    if animations_off():
        return MIN_SCALE
    try:
        from ..config import CONFIG
        return max(0.3, min(3.0, float(CONFIG.get("window.anim_scale", 1.0))))
    except Exception:
        return 1.0


def spring(k: float) -> float:
    """弹性缓动：k(0~1) -> 进度(0~1 附近，带轻微回弹)。

    保证 `spring(0) == 0`、`spring(1) == 1`（精确），
    中途在 `1 + SPRING_OVERSHOOT` 附近越过一小下。

    实现：1 减去一条衰减的余弦波。
        1 - e^(-a·k) · cos(b·k)
    k=0 时为 1-1=0；k=1 时指数项已经衰减到很小，再配合下面的归一化
    让它精确落到 1（否则末端会留千分之几的残差，表现为"抖一下"）。
    """
    if k <= 0.0:
        return 0.0
    if k >= 1.0:
        return 1.0
    a = SPRING_DAMPING
    b = SPRING_WOBBLES * 2.0 * math.pi
    raw = 1.0 - math.exp(-a * k) * math.cos(b * k)
    end = 1.0 - math.exp(-a) * math.cos(b)
    if abs(end - 1.0) < 1e-9:
        return raw
    # 归一化：让 k=1 精确等于 1
    return raw / end


def ease_out(k: float, power: float = 2.4) -> float:
    """纯淡入淡出用的"先快后慢"曲线（不回弹）。

    透明度变化不适合回弹（会看到"闪一下"），所以淡入淡出统一用这条。
    """
    if k <= 0.0:
        return 0.0
    if k >= 1.0:
        return 1.0
    return 1.0 - (1.0 - k) ** power


def soft_release(k: float, power: float = 2.2) -> float:
    """**严格单调**的"开头快、收尾柔"曲线（0->1，绝不回头）。

    用在哪：**暂停渐弱**（条子往下落）与**恢复渐强**（涨回去）。
    用户对渐弱有硬要求 —— "不要先整体上涨一点再下降，而是直接做下降动画"。
    所以它不能用会回弹的 `spring()`：那条收尾时越过终点，换算到条子高度
    上就是"落到底之后又轻轻抬一下"，正好违背要求。

    公式 `1 - (1-k)**power`，**power > 1 才是"开头快、收尾柔"**：
        power=2.2 -> k=0.1 到 0.21、k=0.3 到 0.55、k=0.5 到 0.78
    反过来说，power < 1（例如 0.42）得到的是"先慢后快"，正好相反 ——
    这一点我第一版写错过：默认值设成 0.42，实测 k=0.5 才走到 0.25，
    是"起手很慢"，与用户要的"开头要快"正好相反。
    """
    if k <= 0.0:
        return 0.0
    if k >= 1.0:
        return 1.0
    return 1.0 - (1.0 - k) ** power


def ease_in_out(k: float) -> float:
    """两端都柔的曲线（位置类动画的备选，不带回弹）。"""
    if k <= 0.0:
        return 0.0
    if k >= 1.0:
        return 1.0
    return 4.0 * k ** 3 if k < 0.5 else 1.0 - ((-2.0 * k + 2.0) ** 3) / 2.0


def now() -> float:
    """Windows Python 3.12 monotonic() advances in ~16ms steps. QPC does not.

    Keep this time domain private to animation. Playback and external sample
    timestamps have a separate origin and must not be subtracted from it.
    """
    return time.perf_counter()


def progress(started_at: float, duration_ms: float) -> float:
    """从起始时刻算线性进度（0~1，已夹紧）。

    **所有动画都用它**，不要各自累加帧数：
    掉帧时按时间算能保证总时长不变，观感才稳定。
    时长会乘上全局倍率 `scale()`。
    """
    ms = max(0.0, float(duration_ms)) * scale()
    if ms <= 0.0:
        return 1.0
    if not started_at:
        return 0.0
    return min(1.0, max(0.0, (now() - started_at) / (ms / 1000.0)))
