"""从封面图提取配色，让文字与强调色自动跟随封面。

设计要点
--------
用户要的是"文字和强调色同源但略有区别"，不是一个颜色套用到所有地方：

    text    提亮、略降饱和 -> 保证在黑色胶囊上清晰可读
    accent  更饱和         -> 用于强调（歌词、进度等），与文字形成层次

为什么不用"取平均色"：整张图的平均值往往是一片灰褐，缺乏辨识度。
这里用**量化投票 + 加权评分**：把像素按色相/饱和度/明度分桶，
出现最多的那个色相胜出，再结合饱和度与明度给出分数。
这样得到的是"这张封面的主色调"，而不是一团平均灰。

可读性兜底：黑底上的文字必须有足够亮度。若提取出的颜色偏暗，
会一路提亮到满足最小亮度为止，而不是直接把暗色画上去导致看不见。
"""
from __future__ import annotations

import colorsys
import logging
from functools import lru_cache

from PySide6.QtCore import Qt, QSize
from PySide6.QtGui import QColor, QImage

log = logging.getLogger(__name__)


def _iter_pixels(img: QImage, step: int):
    """Sample visible pixels. Neutral backgrounds still count toward cover area."""
    w, h = img.width(), img.height()
    for y in range(0, h, step):
        for x in range(0, w, step):
            c = img.pixelColor(x, y)
            if c.alpha() < 128:
                continue
            r, g, b = c.redF(), c.greenF(), c.blueF()
            mx, mn = max(r, g, b), min(r, g, b)
            v = mx
            s = 0.0 if mx <= 0 else (mx - mn) / mx
            yield r, g, b, s, v


def _quantize(img: QImage, bins: int = 24, step: int = 2):
    """量化投票，返回 [(票数, 该桶平均r,g,b, 平均s, 平均v), ...]。"""
    acc: dict[tuple[int, int, int], list] = {}
    for r, g, b, s, v in _iter_pixels(img, step):
        h, _s, _v = colorsys.rgb_to_hsv(r, g, b)
        key = (int(h * bins) % bins if s * v >= .02 else -1,
               min(bins - 1, int(s * bins)),
               min(bins - 1, int(v * bins)))
        e = acc.get(key)
        if e is None:
            acc[key] = [1, r, g, b, s, v]
        else:
            e[0] += 1
            e[1] += r
            e[2] += g
            e[3] += b
            e[4] += s
            e[5] += v

    out = []
    for n, sr, sg, sb, ss, sv in acc.values():
        out.append((n, sr / n, sg / n, sb / n, ss / n, sv / n))
    out.sort(key=lambda t: t[0], reverse=True)
    return out


def dominant_color(img: QImage | None) -> QColor | None:
    """取封面主色。拿不到就返回 None（调用方应保留用户原设置）。

    算法调过一版，记下来（用户反馈"识别的文本颜色不是很相似"）：

    旧版是**一次性打分**：
        score = share * (0.35 + 0.65*s) * val_w
    问题是 `share` 会被 `sat_w` 压得很厉害 —— 封面上一小块鲜艳的
    元素（标题字、logo、高饱和装饰）只要有 3% 面积、s≈0.9，就能打败
    占 40% 面积但 s≈0.35 的主色调。结果取出来的色**在封面上只占很小
    一块**，用户看着就是"跟封面不像"。

    新版改**两阶段**：
      ① 先按**面积**选出主色相家族（色相直方图取众数，邻近桶合并）；
      ② 在该家族内再按"面积 + 饱和度适中 + 明度适中"挑代表色。
    这样主色一定来自**封面占主导的那片颜色**，同时仍然避开
    灰扑扑的桶（同一家族里挑更鲜明的那个）。
    """
    if img is None or img.isNull() or img.width() < 4 or img.height() < 4:
        return None
    try:
        buckets = _quantize(img)
    except Exception as exc:
        log.info("封面取色失败: %r", exc)
        return None
    if not buckets:
        return None

    # Preserve the legacy 'no identifiable colour' result for featureless
    # black/white artwork. The player still distinguishes it from missing art.
    if all(s * v < .01 and (v < .12 or v > .97) for _, _, _, _, s, v in buckets):
        return None
    total = sum(b[0] for b in buckets)

    # ---- 0) 整张图的平均饱和度 ----
    #
    # ⚠️ **必须有这个基准，否则灰白封面会被配上艳色**。
    # 用户反馈"封面颜色识别是不是有很大问题"：一张近白（#E8EBDC，均饱和 0.07）
    # 的封面取出了砖红 #cc634e（饱和 0.57）。
    # 原因是投票只看"这类颜色占多少面积"，完全不管"它是不是比整张图鲜艳得多" ——
    # 封面上一小块红色标题字就能赢过占 40% 面积的浅色。
    # 有了 mean_sat 之后：比整张图鲜艳得多的桶会被压低，
    # 于是灰白封面给出的仍是灰白色。
    mean_sat = sum(n * s for n, r, g, b, s, v in buckets) / total

    # 15° hue bins with a narrow triangular vote. A broad purple region must
    # not lose to a uniform dark red background just because purple straddles
    # a bin boundary. Dim colors receive less weight, never more than area.
    NBINS = 24
    hue_mass: dict[int, float] = {}
    coloured_pixels = 0
    for n, r, g, b, s, v in buckets:
        if s * v < .02:
            continue
        coloured_pixels += n
        hh, _, _ = colorsys.rgb_to_hsv(r, g, b)
        hb = int(hh * NBINS) % NBINS
        hue_mass[hb] = hue_mass.get(hb, 0.0) + n * (0.35 + 0.65 * v)
    if hue_mass and coloured_pixels >= .08 * total:
        def hue_support(hb):
            return (hue_mass[hb] + 0.5 * hue_mass.get((hb - 1) % NBINS, 0)
                    + 0.5 * hue_mass.get((hb + 1) % NBINS, 0))
        best_hue = max(hue_mass, key=hue_support)
        family = {(best_hue - 1) % NBINS, best_hue, (best_hue + 1) % NBINS}
    else:
        family = set()

    def score(b, use_family: bool) -> float:
        n, r, g, b_, s, v = b
        if use_family:
            hh, _, _ = colorsys.rgb_to_hsv(r, g, b_)
            if s * v < .02 or int(hh * NBINS) % NBINS not in family:
                return -1.0
        share = n / total
        # 家族内：仍然偏好鲜明、明度适中的桶，但**面积是主导项**，
        # 避免又退回"小块鲜艳色胜出"的老问题。
        sat_w = 0.55 + 0.45 * min(1.0, s / 0.55)
        val_w = max(0.45, 1.0 - abs(v - 0.55) / 0.55)
        # **鲜艳度惩罚**：比整张图鲜艳得多的桶要扣分。
        #
        # 这一项是"灰白封面配艳色"的根治手段。没有它时，一张均饱和
        # 0.07 的封面里只要有一小块 s=0.6 的红字，红字就会赢；
        # 有了它，`excess` 会很大、分数被压下去，代表色回到占主导的浅色。
        # 上限 2.5 是为了不过度惩罚"封面本来就是高饱和"的情况
        # （那时 mean_sat 大，excess 自然小）。
        excess = min(2.5, max(0.0, s - mean_sat * 1.6))
        sat_w *= 1.0 / (1.0 + 2.2 * excess)
        return share * sat_w * val_w

    best, best_score = None, -1.0
    if family:
        for b in buckets:
            sc = score(b, True)
            if sc > best_score:
                best_score, best = sc, (b[1], b[2], b[3])
    if best is None:
        # 封面几乎没有彩色（纯黑白灰）：退回原来的一次性打分，
        # 至少给一个"最亮的那个桶"，而不是直接失败。
        for b in buckets:
            sc = score(b, False)
            if sc > best_score:
                best_score, best = sc, (b[1], b[2], b[3])
    if best is None:
        return None
    return QColor.fromRgbF(*best)


def _luminance(c: QColor) -> float:
    """感知亮度（Rec.601）。判断"在黑底上能不能看清"要用它，而不是 HSV 的 V。

    这里踩过坑：纯蓝 #0000FF 的 V=1.0 看着很亮，但感知亮度只有 0.11 ——
    只看 V 会误判为"足够亮"，实际在黑色胶囊上几乎看不见。
    """
    return 0.299 * c.redF() + 0.587 * c.greenF() + 0.114 * c.blueF()


def _srgb_to_linear(v: float) -> float:
    v = max(0.0, min(1.0, v))
    return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4


def _rel_luminance(c: QColor) -> float:
    """WCAG 相对亮度。对比度必须用它算，不能用感知亮度。"""
    return (0.2126 * _srgb_to_linear(c.redF())
            + 0.7152 * _srgb_to_linear(c.greenF())
            + 0.0722 * _srgb_to_linear(c.blueF()))


def contrast_with_black(c: QColor) -> float:
    """与纯黑背景的 WCAG 对比度（1~21）。"""
    return (_rel_luminance(c) + 0.05) / 0.05


def lyric_edge_color(color: QColor, *, dark: bool) -> QColor:
    """Shade or tint the lyric colour without rotating its hue."""
    r, g, b, a = color.getRgbF()
    if dark:
        return QColor.fromRgbF(.40 * r, .40 * g, .40 * b, a)
    return QColor.fromRgbF(.55 + .45 * r, .55 + .45 * g, .55 + .45 * b, a)


@lru_cache(maxsize=256)
def bar_dimming(first_rgba: int, second_rgba: int, backdrop: float) -> float:
    """Find a gentle dimming amount for the bars over light glass."""
    limit = (backdrop + .05) / 1.8 - .05
    colors = [QColor.fromRgba(rgba).getRgbF()[:3] for rgba in (first_rgba, second_rgba)]

    def brightest(scale):
        return max(.2126 * _srgb_to_linear(r * scale) + .7152 * _srgb_to_linear(g * scale)
                   + .0722 * _srgb_to_linear(b * scale) for r, g, b in colors)

    if brightest(1.0) <= limit:
        return 0.0
    lo, hi = .86, 1.0
    for _ in range(10):
        mid = (lo + hi) / 2
        if brightest(mid) > limit:
            hi = mid
        else:
            lo = mid
    return 1.0 - lo


@lru_cache(maxsize=256)
def bar_gradient_weights(first_rgba: int, second_rgba: int) -> tuple[float, float]:
    """Protect the lighter end in proportion to the original gradient span."""
    first = _rel_luminance(QColor.fromRgba(first_rgba)) ** (1 / 3)
    second = _rel_luminance(QColor.fromRgba(second_rgba)) ** (1 / 3)
    protection = min(.43, abs(first - second) * 2.2)
    return (1.0 - protection, 1.0) if first > second else (1.0, 1.0 - protection)


def _raise_to_contrast(c: QColor, target: float,
                       allow_desaturate: bool = True) -> QColor:
    """提高与黑底的对比度，直到达到 target。保留色相。

    **关键：光提亮是不够的。**
    高饱和的蓝、紫、深蓝在数学上就达不到高对比度 —— 纯蓝 #0000FF 即使
    明度拉满也只有 2.49:1，因为蓝色对相对亮度的贡献本来就低（系数 0.0722）。
    实测：
        蓝  S=1.00 -> 2.5    S=0.60 -> 5.2    S=0.45 -> 7.6
    所以必须**同时降低饱和度**。

    做法：先在"同色相 + 同饱和度"下二分提亮；若还达不到，
    再逐步降饱和并重新提亮，直到达标为止。降饱和是最后手段，
    因为那会削弱"跟封面同色系"的观感，只在必要时才做。

    allow_desaturate=False 时只提亮（用于希望保住鲜艳度的场合）。
    """
    if contrast_with_black(c) >= target:
        return c

    h, s, _v = colorsys.rgb_to_hsv(c.redF(), c.greenF(), c.blueF())

    def best_at(sat: float) -> QColor:
        """给定饱和度，二分找出刚好达到目标对比度的明度。"""
        lo, hi = 0.0, 1.0
        best = QColor.fromRgbF(*colorsys.hsv_to_rgb(h, sat, 1.0))
        for _ in range(24):
            mid = (lo + hi) / 2.0
            cand = QColor.fromRgbF(*colorsys.hsv_to_rgb(h, sat, mid))
            if contrast_with_black(cand) < target:
                lo = mid
            else:
                best = cand
                hi = mid
        return best

    # 先试原饱和度
    cand = best_at(s)
    if contrast_with_black(cand) >= target:
        return cand
    if not allow_desaturate:
        return cand

    # 逐步降饱和，每档重新二分提亮
    for step in range(1, 21):
        sat = s * (1.0 - step * 0.05)
        if sat < 0.05:
            sat = 0.05
        cand = best_at(sat)
        if contrast_with_black(cand) >= target:
            return cand
        if sat <= 0.05:
            break
    return cand


# WCAG 对比度下限（黑底）。
#
# 为什么必须设下限：用户反馈"有时候根据封面选的颜色太深，黑底上看不清"。
# 实测确认——深蓝/紫色封面提取出的强调色对比度只有 2.45:1，
# 而 WCAG 正文要求 ≥4.5:1。**歌词恰恰是最该看清的内容，却最容易偏低**。
#
#   ACCENT_CONTRAST  强调色（歌词、音频条）。取 5.0 —— 比标准略高一点，
#                    因为歌词常是细笔画的小字，容错要留够。
#   TEXT_CONTRAST    文字色（歌名）。取 7.0（AAA 级），
#                    且渲染时还有透明度，留出余量。
ACCENT_CONTRAST = 5.0
TEXT_CONTRAST = 7.0


def _scale_to_luminance(c: QColor, target_lum: float) -> QColor:
    """保持色相与饱和度，缩放明度直到感知亮度达到目标。

    比直接改 HSV 的 V 准确：V 与感知亮度不是线性关系，
    尤其对蓝、紫这类低感知亮度的色相。
    """
    h, s, v = colorsys.rgb_to_hsv(c.redF(), c.greenF(), c.blueF())
    best = QColor.fromRgbF(*colorsys.hsv_to_rgb(h, s, v))
    # 二分搜索：v 越大感知亮度越大，20 次足够精确
    lo, hi = 0.0, 1.0
    for _ in range(20):
        mid = (lo + hi) / 2.0
        cand = QColor.fromRgbF(*colorsys.hsv_to_rgb(h, s, mid))
        if _luminance(cand) < target_lum:
            lo = mid
        else:
            hi = mid
    out = QColor.fromRgbF(*colorsys.hsv_to_rgb(h, s, hi))
    return out if _luminance(out) > _luminance(best) else best


def _ensure_readable(c: QColor, min_lum: float = 0.58) -> QColor:
    """把颜色提亮到在黑底上清晰可读。

    保留色相与饱和度，只调明度 —— 这样"跟封面同色"的观感不丢。
    """
    if _luminance(c) >= min_lum:
        return c
    return _scale_to_luminance(c, min_lum)


def palette_from_cover(img: QImage | None) -> tuple[QColor, QColor] | None:
    """返回 (文字色, 强调色)，两者同源但明确可区分。

    文字色：提亮到可读、略降饱和 —— 用于歌名与一般文字
    强调色：更饱和、明显更暗或更亮 —— 用于歌词与强调元素

    两者必须在**亮度或色相**上拉开足够差距，否则在黑色胶囊上会糊成一片
    （实测紫、深蓝封面会出现这种情况，所以最后有一步强制拉开）。
    """
    base = dominant_color(img)
    if base is None:
        return None

    h, s, v = colorsys.rgb_to_hsv(base.redF(), base.greenF(), base.blueF())

    # Keep neutral and pastel artwork neutral or pastel. A minimum saturation
    # would colour all grey pixels red because HSV assigns them a nominal hue 0.
    t_s = .72 * s
    text = QColor.fromRgbF(*colorsys.hsv_to_rgb(h, t_s, min(1.0, v * 1.15 + .15)))
    text = _ensure_readable(text, .62)
    # Grey artwork has only brightness to distinguish one cover from another.
    neutral_v = .49 + .36 * v
    accent_v = .80 + (neutral_v - .80) * max(0.0, 1.0 - s / .3)
    accent = QColor.fromRgbF(*colorsys.hsv_to_rgb(h, min(.86, s), accent_v))
    accent = _raise_to_contrast(accent, ACCENT_CONTRAST)


    # ---- 与文字色拉开可辨识的差异 ----
    # 目标：两者都有足够对比度，但强调色明显比文字"重"，
    # 这样歌词（强调色）醒目、歌名（文字色）柔和，层次还在。
    if contrast_with_black(text) < TEXT_CONTRAST * 1.35:
        text = _raise_to_contrast(text, TEXT_CONTRAST * 1.35)

    # 若两者对比度太接近（看起来像同一个颜色），把文字再提亮一档
    ct, ca = contrast_with_black(text), contrast_with_black(accent)
    if ct < ca * 1.25:
        text = _raise_to_contrast(text, min(21.0, ca * 1.45))

    return text, accent


def _mix_colors(first: QColor, second: QColor, weight: float) -> QColor:
    return QColor.fromRgbF(*(a + (b - a) * weight
                             for a, b in zip(first.getRgbF(), second.getRgbF())))


@lru_cache(maxsize=256)
def _uniform_gradient_rgba(dark_rgba: int, light_rgba: int, amount: float,
                           from_cover: bool = False, anchor_rgba: int | None = None):
    """固定 CIE L* 深浅差，而不是按 HSV V 比例压暗（各色视觉差异很大）。"""
    strength = max(0.0, min(0.85, amount))
    # 默认强度 0.62 时 L*=56 -> 85；深端可读性不变，轻微增强明暗差。
    start = 56.0
    end = min(95.0, start + 29.0 * strength / .62)
    if from_cover:
        dark, light = QColor.fromRgba(dark_rgba), QColor.fromRgba(light_rgba)
        # The extractor already makes the lower stop readable against black.
        # A forced L*=85 turns even vivid reds and blues almost white. Scale
        # the slider across the lightness range available to this cover's hue.
        dark_y = max(_rel_luminance(dark), (ACCENT_CONTRAST - 1.0) * .05)
        dark_level = 116 * dark_y ** (1 / 3) - 16
        start = min(start, dark_level)
        min_sat = min(.58, .88 * light.hsvSaturationF())
        ceiling = QColor.fromHsvF(max(0.0, light.hsvHueF()), min_sat, 1.0)
        max_level = min(95.0, 116 * _rel_luminance(ceiling) ** (1 / 3) - 16)
        # A lighter tint of the same ink should still read as such in the
        # centre of a small glyph. Unrelated hues and flat fills keep their span.
        hue_gap = abs((dark.hsvHueF() - light.hsvHueF() + .5) % 1 - .5)
        tint = min(1.0, max(0.0, (dark.hsvSaturationF() - light.hsvSaturationF() - .10) / .40))
        tint *= max(0.0, 1 - hue_gap / .06)
        start = max(116 * ((ACCENT_CONTRAST - 1) * .05) ** (1 / 3) - 16, start - 2.6 * tint)
        max_level = min(95.0, max_level + 2.8 * tint)
        # With little hue information, the cover's own tone is its identity.
        neutral = max(0.0, 1 - max(dark.hsvSaturationF(), light.hsvSaturationF()) / .35)
        if neutral and anchor_rgba is not None:
            anchor = QColor.fromRgba(anchor_rgba)
            tone = 116 * _rel_luminance(anchor) ** (1 / 3) - 16
            start += neutral * max(0.0, min(74.0, tone - 13.0) - start)
            max_level -= neutral * max(0.0, max_level - max(73.0, tone + 25.0))
        t = strength / .85
        # A small lift in the middle of the slider; keep both ends in gamut.
        end = start + (max_level - start) * (t + .40 * t * (1 - t))
    result = []
    for rgba, level in zip((dark_rgba, light_rgba), (start, end)):
        source = QColor.fromRgba(rgba)
        h, s, _v, alpha = source.getHsvF()
        h = max(0.0, h)
        target = ((level + 16.0) / 116.0) ** 3
        # 色域不够时只降低必要的饱和度，保留原色相。
        if _rel_luminance(QColor.fromHsvF(h, s, 1.0)) < target:
            lo, hi = 0.0, s
            for _ in range(18):
                mid = (lo + hi) / 2
                if _rel_luminance(QColor.fromHsvF(h, mid, 1.0)) >= target:
                    lo = mid
                else:
                    hi = mid
            s = lo
        lo, hi = 0.0, 1.0
        for _ in range(18):
            mid = (lo + hi) / 2
            if _rel_luminance(QColor.fromHsvF(h, s, mid)) < target:
                lo = mid
            else:
                hi = mid
        stop = QColor.fromHsvF(h, s, hi, alpha)
        if from_cover and anchor_rgba is not None and strength < .62:
            # Fade in the colour difference as well as the lightness difference.
            # At zero the actual UI shows the primary accent, even on a blue/gold cover.
            t = strength / .62
            stop = _mix_colors(QColor.fromRgba(anchor_rgba), stop, t * t * (3 - 2 * t))
        result.append(stop.rgba())
    return tuple(result)


def uniform_gradient_pair(dark: QColor, light: QColor, amount: float = 0.62, *,
                          from_cover=False, anchor: QColor | None = None):
    """统一封面双色和兜底渐变的视觉强度；缓存计算，不增加逐帧开销。"""
    if amount <= 0:
        base = anchor if from_cover and anchor is not None else dark
        return QColor(base), QColor(base)
    rgba = _uniform_gradient_rgba(dark.rgba(), light.rgba(), round(amount, 4), from_cover,
                                  anchor.rgba() if anchor is not None else None)
    return tuple(QColor.fromRgba(value) for value in rgba)


def lyric_outline_needed(c1: QColor, c2: QColor) -> bool:
    """亮红等饱和色也可在深色背景上清晰可读，无需额外白边。"""
    return max(contrast_with_black(c1), contrast_with_black(c2)) < 4.5


def _cover_sample(data: bytes) -> QImage:
    """尽量在解码时缩小封面，避免超大 JPEG 的全尺寸内存分配。"""
    from .image_decode import decode_image
    image = decode_image(data, max_side=64, square=True)
    if not image.isNull() and image.size() != QSize(64, 64):
        image = image.scaled(64, 64, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
    return image


def cover_colors(png_bytes: bytes | None) -> tuple[QColor, QColor] | None:
    """从封面的图片字节直接取配色。拿不到返回 None。

    注意 scaled() 必须用**关键字或正确的枚举**传缩放模式：
    写成 `scaled(w, h, 1)` 会按位置匹配到别的重载，结果不可预期
    （实际踩过：整个取色静默失效，返回 None）。这里显式用
    Qt.AspectRatioMode.KeepAspectRatio。
    """
    if not png_bytes:
        return None
    try:
        small = _cover_sample(png_bytes)
        if small.isNull():
            log.debug("封面数据无法解析为图片（%d 字节）", len(png_bytes))
            return None
        return palette_from_cover(small)
    except Exception as exc:
        log.info("封面配色提取失败: %r", exc)
        return None


def neutral_cover_palette(data: bytes) -> tuple[QColor, QColor] | None:
    """Readable grey levels for visible black/white art with no identifiable hue."""
    if not data:
        return None
    sample = _cover_sample(data)
    buckets = _quantize(sample) if not sample.isNull() else []
    if not buckets or any(s * v >= .01 for _, _, _, _, s, v in buckets):
        return None
    tone = sum(n * v for n, _, _, _, _, v in buckets) / sum(b[0] for b in buckets)
    accent = _raise_to_contrast(QColor.fromHsvF(0, 0, .49 + .36 * tone), ACCENT_CONTRAST)
    text = QColor.fromHsvF(0, 0, .80 + .17 * tone)
    return text, accent


def _secondary_cover_color(buckets, primary: QColor) -> QColor | None:
    """Find a second ink supported by both visible area and the coloured pixels."""
    hue = primary.hsvHueF() * 360
    primary_chroma = primary.valueF() * primary.hsvSaturationF()
    if primary_chroma < .045:
        return None
    min_chroma = max(.045, min(.14, .24 * primary_chroma))
    sectors = [[] for _ in range(24)]
    primary_count = color_count = 0
    for n, r, g, b, s, v in buckets:
        if s * v < min_chroma or s < .075:
            continue
        h = colorsys.rgb_to_hsv(r, g, b)[0] * 360
        color_count += n
        if abs((h - hue + 180) % 360 - 180) < 23:
            primary_count += n
        else:
            sectors[int(h / 15) % 24].append((n, r, g, b))
    # Adjacent shades of the same printed colour often occupy several buckets.
    # Compare their combined area to the whole cover, including white and black.
    masses = [sum(p[0] for p in sector) for sector in sectors]
    def support(i):
        return masses[i] + masses[(i - 1) % 24] + masses[(i + 1) % 24]
    best = max(range(24), key=lambda i: (support(i), masses[i]))
    count = support(best)
    visible = sum(bucket[0] for bucket in buckets)
    required = max(.065 * visible, .135 * color_count, .16 * primary_count)
    if count <= required:
        return None
    family = sectors[(best - 1) % 24] + sectors[best] + sectors[(best + 1) % 24]
    secondary = QColor.fromRgbF(*(sum(p[0] * p[channel] for p in family) / count
                                  for channel in (1, 2, 3)))
    # A borderline patch influences the ramp gently; two large regions keep
    # their own hues. A tiny logo cannot become a gradient endpoint.
    transition = max(.08 * visible, .19 * color_count)
    weight = min(1.0, (count - required) / transition)
    return _mix_colors(primary, secondary, weight * weight * (3 - 2 * weight))


def _same_hue_pair(buckets, base: QColor) -> tuple[QColor, QColor] | None:
    items = []
    for n, r, g, b, s, v in buckets:
        if n < 24:
            continue
        # _quantize 已返回 0..1；重复除以 255 会把所有色桶误判为黑色。
        hh, ss, vv = colorsys.rgb_to_hsv(r, g, b)
        # 高明度的红/蓝仍有色相；只有低饱和的白/灰需要排除。
        if ss < 0.22 or vv < 0.14:
            continue
        items.append((hh, ss, vv, n))
    if len(items) < 2:
        return None

    # 与文字/强调色使用同一个主色，避免某个小色块独占一个桶后胜出。
    if base.hsvSaturationF() < 0.22:
        return None
    h0 = base.hsvHueF()

    def gap(a, b):
        d = abs(a - b) % 1.0
        return min(d, 1.0 - d) * 360.0

    # 60° 会把红、橙、黄混成一组。仅保留主色附近的自然深浅变化。
    near = [t for t in items if gap(t[0], h0) <= 12.0]
    if near:
        # A grey shadow can share the dominant hue. Where vivid ink
        # accounts for most of that hue, select both stops from that ink.
        vivid = [t for t in near if t[1] >= .68 * base.hsvSaturationF()]
        if (base.hsvSaturationF() >= .60 and
                sum(t[3] for t in vivid) > sum(t[3] for t in near) * .5):
            near = vivid
        min_support = max(24, max(t[3] for t in near) * 0.10)
        near = [t for t in near if t[3] >= min_support]
    if len(near) < 2:
        return None
    deep = min(near, key=lambda t: t[2])
    light = max(near, key=lambda t: t[2])
    dh, ds, dv = deep[0], deep[1], deep[2]
    lh, ls, lv = light[0], light[1], light[2]

    # 明度：上端不能太暗（否则整体发灰），下端要够亮
    dv = max(0.55, min(0.72, dv))            # 上端保底 0.55
    lv = min(1.0, max(dv + 0.26, min(0.96, lv)))
    # 饱和度：保底 0.42，避免"灰调"
    ds = min(1.0, max(0.42, ds))
    ls = min(1.0, max(0.38, ls))
    dcol = QColor.fromRgbF(*colorsys.hsv_to_rgb(dh, ds, dv))
    lcol = QColor.fromRgbF(*colorsys.hsv_to_rgb(lh, ls, lv))
    # 渐变现在会真正生效；深端也必须保留歌词在黑底上的可读性。
    dcol = _raise_to_contrast(dcol, ACCENT_CONTRAST)
    lcol = _raise_to_contrast(lcol, max(TEXT_CONTRAST,
                                      contrast_with_black(dcol) * 1.20))
    return dcol, lcol


def _include_cover_highlight(buckets, base: QColor, shades):
    """Include a sizeable, lighter tint of the main ink, pooling its shades."""
    hue, saturation, _, _ = base.getHsvF()
    if saturation < .38:
        return shades
    min_luminance = 1.10 * _rel_luminance(base) + .025
    family_count = tint_count = 0
    red = green = blue = 0.0
    for n, r, g, b, s, v in buckets:
        # White lettering and black shadows give no reliable hue.
        if s * v < .085 or abs((colorsys.rgb_to_hsv(r, g, b)[0] - hue + .5) % 1 - .5) > .055:
            continue
        family_count += n
        if v < .70 or s > .74 * saturation:
            continue
        if _rel_luminance(QColor.fromRgbF(r, g, b)) < min_luminance:
            continue
        tint_count += n
        red += n * r
        green += n * g
        blue += n * b
    visible = sum(bucket[0] for bucket in buckets)
    onset = max(.035 * visible, .08 * family_count)
    if tint_count <= onset:
        return shades
    full = max(.13 * visible, .30 * family_count)
    support = min(1.0, (tint_count - onset) / (full - onset))
    tint = QColor.fromRgbF(red / tint_count, green / tint_count, blue / tint_count)
    dark, light = shades or (base, base)
    if tint.hsvSaturationF() >= light.hsvSaturationF():
        return shades
    light = _mix_colors(light, tint, .84 * support * support * (3 - 2 * support))
    return _raise_to_contrast(dark, ACCENT_CONTRAST), _raise_to_contrast(light, TEXT_CONTRAST)


def gradient_pair_from_cover(png_bytes: bytes | None) -> tuple[QColor, QColor] | None:
    """Use two substantial cover colours, or natural shades of one dominant hue."""
    if not png_bytes:
        return None
    try:
        small = _cover_sample(png_bytes)
        if small.isNull():
            return None
        buckets = _quantize(small, step=1)
        base = dominant_color(small)
        if base is None:
            return None
        second = _secondary_cover_color(buckets, base)
        if second is not None:
            dark, light = sorted((base, second), key=_rel_luminance)
            return _raise_to_contrast(dark, ACCENT_CONTRAST), _raise_to_contrast(light, TEXT_CONTRAST)

        return _include_cover_highlight(buckets, base, _same_hue_pair(buckets, base))
    except Exception as exc:  # noqa: BLE001
        log.debug("封面渐变取色失败: %r", exc)
        return None
