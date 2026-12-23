"""独立歌词窗 —— 在悬浮窗之外单独显示歌词。

需求（用户原话）：
    "在设置中可以让歌词在原本的悬浮窗之外单独开一个窗，不需要背景，
     颜色可以自定义，也可以选择和音频条一样，根据封面的渐变色，
     两者颜色要一样，渐变程度也是。字幕做成两行，有翻译的就一行歌词
     一行翻译，没有的就一行当前的歌词，一行下一句。歌词之间的过渡动画
     是从下往上推动，把上一句歌词推消失。歌词大小可以自定义"

澄清后的四点（用户逐条确认过）：
  1. 颜色：**歌词文字本身做竖向渐变**，颜色与渐变程度**都与音频条一致**
  2. 两行：有翻译 -> 上行原文、下行翻译；无翻译 -> 上行当前句、下行下一句
  3. 位置：设置里一个开关，用户自己选"跟随悬浮窗"或"自由位置"
  4. 时机：**默认关闭**，在设置里手动打开

架构要点
--------
* **无背景**：`WA_TranslucentBackground` + 每帧只画文字，
  窗口的其余像素完全不绘制（保持全透明）。
* 整组淡入淡出时两行一起上移。逐行上推时把预告行移到主行，双语时分行滚动。
  换句时窗口保持静止，按字形在固定窗口内剩余的空间限制位移。
* **文字渐变**：`QPainterPath.addText` 取字形轮廓，再用
  `QLinearGradient` 填充 —— `drawText` 只能用纯色画刷，
  想要"文字本身渐变"必须走轮廓填充这条路。
* 帧驱动复用 `nf.ui.motion` 那套（时间驱动 + 统一曲线），
  与主窗口的动画风格保持一致。
"""
from __future__ import annotations

import logging
import math

from PySide6.QtCore import QPoint, QPointF, QRect, QRectF, QTimer, Qt
from PySide6.QtGui import (QBrush, QColor, QFont, QFontMetrics, QGuiApplication, QImage,
                           QLinearGradient, QPainter, QPainterPath, QPen)
from PySide6.QtWidgets import QWidget

from ..config import CONFIG
from . import motion

log = logging.getLogger(__name__)

_INK_MASK = b"\x00" + b"\xff" * 255


class LyricWindow(QWidget):
    """无背景的两行歌词窗，切换时从下往上推动。"""

    # 两行都空时窗口至少保留这么高，避免窗口塌成 0 高后无法再显示
    MIN_H = 24

    def __init__(self, overlay, parent=None):
        super().__init__(parent)
        from .background_contrast import BackgroundContrast
        self._background_contrast = BackgroundContrast(self, bright_outline=True)
        self.overlay = overlay          # 取颜色/歌词/跟随位置都从它拿
        locked = self._position_locked()
        self.setWindowFlags(
            Qt.FramelessWindowHint        # 无边框
            | Qt.Tool                     # 不占任务栏
            | (Qt.WindowStaysOnTopHint if CONFIG.get('window.always_on_top', True) else Qt.Widget)
            | Qt.WindowDoesNotAcceptFocus  # 不抢焦点
            | (Qt.WindowTransparentForInput if locked else Qt.Widget)
        )
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, locked)

        # ---- 当前显示的两行 ----
        self._line1 = ""
        self._line2 = ""
        # ---- "推动"动画状态 ----
        # Nominal travel; each strip keeps within its own ink margins.
        self._anim_from = 0.0
        self._anim_to = 0.0
        self._anim_direction = 1
        self._continuous = False
        self._anim_at = 0.0
        self._anim_ms = 0
        self._anim_active = False
        self._anim_k = 0.0
        self._anim_scale_at = 1.0
        self._phase_start = 0.0
        self._phase_slope = 1.0
        # 动画期间要显示的**旧两行**（推动时上半部分是它）
        self._old1 = ""
        self._old2 = ""
        self._pending_pair = None
        self._pending_direction = 1
        # 防止同一次切换被重复播放（重复显示两次）
        self._snap_next = False      # 拖动进度/连跳时：直接落位
        self._last_anim_pair = None
        self._last_anim_at = 0.0
        self._prev_anim_pair = None
        self._cue = None             # (歌曲, 行号)：同一句文字补全不再滚第二次

        # Independent timers use the screen cadence when they start.
        self._push_timer = QTimer(self)
        self._push_timer.setTimerType(Qt.PreciseTimer)
        self._push_timer.setInterval(16)
        self._push_timer.timeout.connect(self.tick)

        self._follow_timer = QTimer(self)
        self._follow_timer.setTimerType(Qt.PreciseTimer)
        self._follow_timer.setInterval(16)
        self._follow_timer.timeout.connect(self._follow_step)
        self._follow_to: QPoint | None = None
        self._follow_pos = QPointF()
        self._follow_at = 0.

        self._drag_from: QPointF | None = None
        self._drag_display = None
        self._dragged = False
        # ---- 文字位图缓存（消除每帧重画字形的开销，见 _text_strip）----
        self._strip = None
        self._strip_key = None
        self._old_strip = None
        self._strip_shown = self._old_strip_shown = ("", "")
        self._contrast_sample_lines = self._old_contrast_sample_lines = ()
        self._strip_travel = self._old_strip_travel = (0.0, 0.0)
        self._pair_colors = None
        self._pair_color_cue = None
        self._old_colors = None
        self._line_boxes = {}

    # ------------------------------------------------------------ 配置
    def _cfg(self, key: str, default=None):
        return CONFIG.get(f"lyric.{key}", default)

    def enabled(self) -> bool:
        return bool(self._cfg("enabled", False))

    def _align_horizontal(self) -> bool:
        return bool(self._cfg("align_horizontal", False)) and not self._cfg("follow", True)

    def tracks_overlay(self) -> bool:
        return bool(self._cfg("follow", True)) or self._align_horizontal()

    def scale(self) -> float:
        """整体缩放（lyric.scale）。之前这个设置**根本没被读取**，
        所以滑杆拖到哪都没反应。"""
        try:
            v = float(self._cfg("scale", 1.0))
        except (TypeError, ValueError):
            v = 1.0
        return max(0.3, min(3.0, v))

    def line_px(self) -> int:
        """主行字号（像素）= 设定字号 × 整体缩放。"""
        try:
            v = int(self._cfg("size", 30))
        except (TypeError, ValueError):
            v = 30
        return max(10, min(240, int(round(v * self.scale()))))

    def _trans_px(self) -> int:
        try:
            r = float(self._cfg("trans_scale", 0.72))
        except (TypeError, ValueError):
            r = 0.72
        return max(8, int(round(self.line_px() * max(0.4, min(1.0, r)))))

    def _line_gap(self) -> int:
        try:
            return max(0, min(40, int(self._cfg("line_gap", 8))))
        except (TypeError, ValueError):
            return 8

    def _pad(self) -> tuple[int, int]:
        try:
            px = max(0, min(200, int(self._cfg("pad_x", 24))))
        except (TypeError, ValueError):
            px = 24
        try:
            py = max(0, min(120, int(self._cfg("pad_y", 14))))
        except (TypeError, ValueError):
            py = 14
        return px, py

    def _anim_span_ms(self) -> float:
        try:
            ms = float(self._cfg("anim_ms", 400))
        except (TypeError, ValueError):
            ms = 400
        # 与全局动画倍率联动（设置里的"动画速度"）
        # motion.progress applies the global scale exactly once.
        return max(60.0, min(1500.0, ms))

    def _line_box(self, px: int) -> tuple[float, float]:
        """(行盒高, 行内留白)。行盒高含 ascent 上方的空白。

        `FontMetrics.height() = ascent + descent`，但**字形**只占
        `ascent - 字形上界`（实测 size=26 时字形高 28，而行盒高 33 ——
        顶部那 5px 是给无上伸部字符留的空）。用行盒高算窗口会让底部
        多出一块看不见的空白，用户看着就是"字体偏上、下面空一截"
        （反馈："歌词最下面还是显示不完全"）。
        """
        font = self._font(px)
        key = (font.key(), self.devicePixelRatioF(), self.logicalDpiY())
        if key in self._line_boxes:
            return self._line_boxes[key]
        fm = QFontMetrics(font)
        box = float(fm.height())
        path = QPainterPath()
        path.addText(QPointF(0.0, 0.0), font, "Ag汉jQ")
        glyph = float(path.boundingRect().height()) if not path.isEmpty() \
            else box
        if len(self._line_boxes) >= 4:
            self._line_boxes.clear()
        result = box, max(0.0, box - glyph)
        self._line_boxes[key] = result
        return result

    def heights(self) -> tuple[float, float, float]:
        """(主行行盒高, 副行行盒高, 行步长)。

        行步长取 **max(两行行盒高) + 行距**，保证任何两行之间净空隙
        不小于 `line_gap`（早先写成"主行高 + 行距"，副行接近主行高度时
        两行会重叠，实测推动动画只量到 2 个文字段、本该 4 段）。
        """
        h1 = float(QFontMetrics(self._font(self.line_px())).height())
        h2 = float(QFontMetrics(self._font(self._trans_px())).height())
        # 注意：这个 `step` 是**行对内部**"主行顶 -> 副行顶"的距离，
        # `_sub_top()` 会用它摆副行位置。**不要把它当成"对与对之间的
        # 推动距离"** —— 那个由 `_pair_step()` 负责。
        return h1, h2, max(h1, h2) + float(self._line_gap())

    def _pair_step(self) -> float:
        """Maximum travel of a fading cue, in logical pixels."""
        return min(23.0, 0.64 * self.line_px())

    def StepH(self) -> float:            # noqa: N802  （行步长，供测试引用）
        """一个"行步长"：任一行顶部到**下一行**顶部的距离。

        推动时整条带子上移一个步长：旧主行被推出顶部，
        旧副行来到主行位置，新主行来到副行位置，新副行从底部进入 ——
        行与行的相对间距全程不变。
        """
        return self.heights()[2]

    def _font(self, px: int) -> QFont:
        fam = str(CONFIG.get("window.font_family", "") or "")
        f = QFont(fam) if fam else QFont()
        f.setPixelSize(max(6, int(px)))
        f.setBold(True)
        return f

    # ------------------------------------------------------------ 颜色
    def text_colors(self) -> tuple[QColor, QColor]:
        """歌词与音频条共用配色和感知亮度差；自定义色保留自己的色相。"""
        # A new cover can arrive before its lyrics. The old displayed cue
        # belongs to the previous track, so repaint it with its own last colours.
        # The same rule also survives palette-driven cache invalidations.
        cue = self._cue
        song = getattr(getattr(self.overlay, 'engine', None), 'song', None)
        current_song = getattr(song, 'song_id', 0)
        known_song = bool(current_song or getattr(song, 'name', ''))
        if (cue is not None and self._pair_color_cue is not None
                and cue[0] == self._pair_color_cue[0]
                and known_song and cue[0] != current_song
                and self._pair_colors is not None):
            return tuple(QColor(c) for c in self._pair_colors)
        pair = self._live_text_colors()
        self._pair_colors = tuple(QColor(c) for c in pair)
        self._pair_color_cue = cue
        return pair

    def _live_text_colors(self) -> tuple[QColor, QColor]:
        try:
            text_color, accent = self.overlay._colors()
        except Exception as exc:
            log.debug("取色失败，回退白色: %r", exc)
            text_color = QColor("#FFFFFF")
            accent = QColor("#FA5C5C")
        mode = str(self._cfg("color_mode", "bar"))
        if mode == "bar":
            base = QColor(accent)
        else:
            # 自定义色：**用自己的 `lyric.color`**。
            # 早先这里取的是 `text_color`（悬浮窗的文字色），
            # 于是"自定义"其实改不了、还和窗内文字绑在一起（真 bug）。
            own = str(self._cfg("color", "") or "").strip()
            base = QColor(own) if own else QColor(text_color)
            if not base.isValid():
                base = QColor(text_color)
        if not bool(self._cfg("gradient", True)):
            return base, base           # 纯色：两端相同 = 无渐变
        # 与音频条共用强度，忽略旧版遗留的歌词独立强度。
        try:
            amount = float(CONFIG.get("window.gradient_strength",
                                      CONFIG.get("window.bar_gradient", 0.62)))
        except (TypeError, ValueError):
            amount = 0.62
        amount = max(0.0, min(0.85, amount))
        if amount == 0:
            return base, QColor(base)
        # **与音频条共用同一套渐变**（上深下浅、两端取自封面配色）
        try:
            if mode == "bar":
                return self.overlay.gradient_pair(QColor(base), amount)
            dark, light = QColor(base), QColor(base)
        except Exception:
            dark, light = self.overlay._gradient_end(base, max(0.30, amount)), QColor(base)
        from .colors import uniform_gradient_pair
        return uniform_gradient_pair(dark, light, amount)

    # ------------------------------------------------------------ 内容
    def current_pair(self) -> tuple[str, str]:
        """算当前该显示的两行（转发到 overlay，保证只有一处实现）。

        规则（用户确认过）：
          · 有翻译 -> (原文, 翻译)
          · 无翻译 -> (当前句, 下一句)
        取不到歌词时返回空串（调用方据此决定不显示窗口）。
        """
        try:
            return self.overlay._lyric_pair_now()
        except Exception as exc:
            log.debug("取两行歌词失败: %r", exc)
            return "", ""

    # ------------------------------------------------------------ 切换
    def _drop_rasters(self, *, old: bool) -> None:
        """Drop the text, edge masks and composite together at the layer boundary."""
        prefix = "_old" if old else ""
        for name in ("_strip", "_white_outline", "_dark_outline", "_edged_strip"):
            attr = prefix + name
            setattr(self, attr, None)
            setattr(self, attr + "_key", None)
            if name.endswith("_outline"):
                setattr(self, attr + "_source_key", None)

    def _finish_push(self) -> None:
        """Retire the outgoing layer. The caller owns the disposition of any pending cue."""
        self._push_timer.stop()
        self._pending_pair = None
        self._anim_active = False
        self._anim_from = 0.0
        self._old1 = self._old2 = ""
        self._old_colors = None
        self._old_cue = None
        self._old_contrast_sample_lines = ()
        self._drop_rasters(old=True)

    def _replace_pair(self, line1: str, line2: str, cue) -> None:
        """Settle directly for scrubbing or when transition motion is off."""
        self._finish_push()
        self._line1, self._line2 = line1, line2
        self._cue = cue
        self._strip_key = None
        self.apply_geometry()
        self.update()

    def set_pair(self, line1: str, line2: str, cue=None, direction=None) -> None:
        """普通换句向上推；跨曲跟随该首歌已确认的进入方向。"""
        across_tracks = (cue is not None and self._cue is not None
                         and cue[0] != self._cue[0])
        if direction is None:
            direction = (getattr(getattr(self.overlay, '_snap', None),
                                 'transition_direction', 1) if across_tracks else 1)
        direction = -1 if direction < 0 else 1
        # **拖动进度/歌词连跳**：一次要跨好几句时不做翻页，直接落位。
        # 否则会看到连跳几句，和实际歌词对不上。
        if getattr(self, "_snap_next", False):
            self._snap_next = False
            self._replace_pair(line1, line2, cue)
            return
        pending = self._pending_pair
        pending_cue = pending[2] if pending is not None else None
        # Back/forward in quick succession can return to the current song
        # while a different song is still queued. Do not replay it later.
        if (cue is not None and pending_cue is not None
                and cue[0] != pending_cue[0] and cue == self._cue):
            self._pending_pair = None
        # 一个时间戳的文字可能先到原文、稍后才补到译文；这是同一句的
        # 内容完善，直接替换位图，不能当成下一句再滚一次。
        if cue is not None and cue == self._cue:
            if (line1, line2) != (self._line1, self._line2):
                self._line1, self._line2 = line1, line2
                self._strip_key = None
                self.apply_geometry()
                self._text_strip()
                self.update()
            return
        # 进度在歌词边界附近短暂回退时，旧句不能重新排入动画队列。
        # 真正拖动进度会走上面的 _snap_next 分支。
        if (cue is not None and self._cue is not None
                and cue[0] == self._cue[0] and cue[1] < self._cue[1]
                and motion.now() - self._last_anim_at < 0.8):
            return
        if (line1, line2) == (self._line1, self._line2):
            if cue is not None:
                if (pending_cue is not None and pending_cue[0] == cue[0]
                        and pending_cue[1] > cue[1]):
                    return
                self._pending_pair = None
                self._cue = cue
                if across_tracks:
                    # Identical instrumental captions still need the new palette.
                    self._strip_key = None
                    self.update()
            return
        if motion.animations_off():
            self._replace_pair(line1, line2, cue)
            return
        # 动画中只排真正的新行；重复的当前行、同一行的翻译补全已在上面消化。
        if getattr(self, "_anim_active", False):
            if (cue is not None and pending_cue is not None
                    and cue[0] == pending_cue[0] and cue[1] < pending_cue[1]):
                return
            same_pending = pending is not None and (
                pending_cue == cue if cue is not None else pending[:2] == (line1, line2))
            if not same_pending:
                self._shorten_push(across_tracks)
                self._pending_direction = direction
            self._pending_pair = (line1, line2, cue)
            return
        if not self._line1 and not self._line2:
            # 清空后第一次有内容必须立刻显示；旧动画的防抖记录
            # 不能把重新出现的歌词拦掉。
            self._line1, self._line2 = line1, line2
            self._cue = cue
            self._anim_active = False
            self._strip_key = None
            # A freely positioned window receives no follow callback from
            # the island. Size and place it before showing the first cue.
            self.apply_geometry(snap_follow=True)
            self.update()
            return
        # **同一次切换不要播两遍**：500ms 内又收到同样的目标，直接忽略。
        if cue is None and (line1, line2) == getattr(self, "_last_anim_pair", None) and \
                motion.now() - getattr(self, "_last_anim_at", 0.0) < 0.5:
            return
        # **来回抖动**：刚从这个内容切走（250ms 内）又切回来，忽略这一次。
        if cue is None and (line1, line2) == getattr(self, "_prev_anim_pair", None) and \
                motion.now() - getattr(self, "_last_anim_at", 0.0) < 0.25:
            return
        self._old1, self._old2 = self._line1, self._line2
        self._old_cue = self._cue
        # 旧句上一帧已经是位图；沿用它，避免每次切句在主线程再光栅化一次。
        old_strip = self._strip if self._strip_key is not None \
            and self._strip_key[:2] == (self._old1, self._old2) else None
        old_palette = self._strip_colors if old_strip is not None else self.text_colors()
        self._old_colors = tuple(QColor(c) for c in old_palette)
        self._old_strip = old_strip
        self._old_strip_key = self._strip_key if old_strip is not None else None
        if old_strip is not None:
            self._old_strip_travel = self._strip_travel
            self._old_contrast_sample_lines = self._contrast_sample_lines
            self._old_strip_shown = self._strip_shown
            # The outgoing line can reuse the outlines it was just showing.
            source_key = old_strip.cacheKey()
            for attr in ('_white_outline', '_dark_outline'):
                key = getattr(self, attr + '_source_key', None)
                if key == source_key:
                    setattr(self, '_old' + attr, getattr(self, attr, None))
                    setattr(self, '_old' + attr + '_source_key', key)
        self._line1, self._line2 = line1, line2
        self._cue = cue
        self._strip_key = None          # 新文字 -> 渲染缓存失效
        self._prev_anim_pair = (self._old1, self._old2)
        self._last_anim_pair = (line1, line2)
        self._anim_from = 0.0
        self._anim_to = self._pair_step()
        self._anim_direction = direction
        # 与时长一起在换句时读取。切歌仍跟随封面的前进或后退方向。
        self._continuous = (not across_tracks and direction > 0
                            and self._cfg("transition", "classic") == "continuous")
        self._anim_ms = self._anim_span_ms() * motion.burst_factor(self, 'lyric', at=motion.now())
        self._anim_scale_at = motion.scale()
        self._phase_start = 0.0
        self._phase_slope = 1.0
        self._anim_k = 0.0
        self._anim_active = True
        self.apply_geometry()
        # **预热位图**：把 20~24ms 的构图开销放在"内容刚变"这一刻，
        # 先确定最终宽度，避免自适应布局让预热的位图立即失效。
        try:
            self._text_strip()
            self._old_text_strip()
        except Exception as exc:  # noqa: BLE001
            log.debug("歌词位图预热失败: %r", exc)
        self._last_anim_at = self._anim_at = motion.now()
        self.update()
        self._push_timer.start(motion.frame_interval(self))

    def clear(self) -> None:
        """清空（换歌/停止时用）：不做动画，直接空。"""
        self._stop_follow()
        self._snap_next = False
        if (not self._line1 and not self._line2
                and not self._anim_active and self._pending_pair is None
                and self._strip is None):
            self._cue = None
            self._push_timer.stop()
            return
        # **中断推动动画并丢掉排队内容**：否则换歌时旧句还在推、
        # 新句排在队里，画面上会把两行同时画出来（重复/闪烁）。
        self._finish_push()
        self._drop_rasters(old=False)
        self._line1 = self._line2 = ""
        self._cue = None
        self._contrast_sample_lines = ()
        self._pair_colors = None
        self._pair_color_cue = None
        self._last_anim_pair = None
        self._prev_anim_pair = None
        self._last_anim_at = 0.0
        self.update()

    def freeze_for_pause(self) -> None:
        """Stop a queued/unfinished push at the line visible when paused."""
        self._pending_pair = None
        if not self._anim_active:
            return
        # Travel is clamped to the available space. Only the actual fade
        # weights tell us which of the two lines is dominant at this frame.
        if self._can_scroll():
            keep_old = self._anim_from < self._anim_to * .5
        else:
            (_, old_alpha), (_, new_alpha) = self._push_layers()
            keep_old = old_alpha > new_alpha
        if keep_old and (self._old1 or self._old2):
            self._line1, self._line2 = self._old1, self._old2
            self._cue = getattr(self, "_old_cue", self._cue)
            self._strip_key = None
            self._pair_colors = self._old_colors
            self._pair_color_cue = self._cue
        self._finish_push()
        self.apply_geometry()
        self.update()

    def settle(self) -> None:
        """把正在进行的"推动"动画**立刻落到终态**。

        转场（右键展开/收起）期间歌词窗会被隐藏，如果此时正好在推句，
        再显示出来会看到"半推"/跳一下（用户反馈的闪烁）。
        隐藏前先 settle，等同于"这一句已经切完了"。
        """
        if not self._anim_active and self._pending_pair is None:
            return
        if self._pending_pair is not None:
            self._line1, self._line2, self._cue = self._pending_pair
            self._strip_key = None
        self._finish_push()
        self.apply_geometry()
        self.update()

    def _push_phase(self, now: float, duration: float) -> tuple[float, float]:
        """Return the current phase and phase speed in units per second."""
        elapsed = max(0.0, now - self._anim_at)
        if elapsed >= duration:
            return 1.0, 0.0
        t = elapsed / duration
        slope = self._phase_slope
        growth = (1.0 - slope) * t
        span = 1.0 - self._phase_start
        return (self._phase_start + span * t * (slope + growth),
                span * (slope + 2.0 * growth) / duration)

    def _shorten_push(self, across_tracks: bool) -> None:
        """Leave room for the latest cue without a jump in position or speed."""
        now = motion.now()
        duration = max(.001, self._anim_ms * self._anim_scale_at / 1000.0)
        remaining = self._anim_at + duration - now
        new_duration = min(.070, remaining) if across_tracks else max(.090, remaining * .72)
        if new_duration >= remaining:
            return
        phase, speed = self._push_phase(now, duration)
        self._phase_start = phase
        # The quadratic phase mapping starts with the measured slope and
        # accelerates smoothly. The eased travel still stops at zero speed.
        self._phase_slope = min(1.0, speed * new_duration / (1.0 - phase))
        self._anim_at = now
        self._anim_ms = new_duration * 1000.0 / self._anim_scale_at

    def tick(self) -> bool:
        """Advance a push with an early acceleration and a soft landing."""
        if not self._anim_active:
            self._push_timer.stop()
            return False
        duration = max(.001, self._anim_ms * self._anim_scale_at / 1000.0)
        k = 1.0 if motion.animations_off() else self._push_phase(motion.now(), duration)[0]
        self._anim_k = k
        # Integrated 12*k*(1-k)^2 velocity: both ends have zero speed and
        # the peak comes at one third of the motion, without reversing.
        self._anim_from = self._anim_to * (1.0 - (1.0 - k)**3 * (1.0 + 3.0*k))
        if k >= 1.0:
            pend = self._pending_pair
            pending_direction = self._pending_direction
            self._finish_push()
            if pend is not None:
                # Late translation can make two consecutive rows identical.
                # set_pair still needs to advance their distinct timestamps.
                self.set_pair(pend[0], pend[1], cue=pend[2], direction=pending_direction)
            if not self._anim_active:
                # Auto-width may shrink once the outgoing lyric is gone.
                self.apply_geometry()
        self.update()
        return self._anim_active

    # ------------------------------------------------------------ 绘制/布局
    #
    # 坐标体系（**改过一版，把结论写清楚，别再混**）：
    #
    #   一行文字占的垂直高度，用字体的 `line_h = metrics.height()` 表示。
    #   文字顶部 = `line_h - metrics.descent()`（height 含行距，descent 之下
    #   是行距，不算字形）。所以两行文字顶部之间的距离必须是
    #       step = max(h1, h2) + line_gap
    #   —— 取两行里**较高**的那个再加行距。早先写成 `h1 + line_gap`，
    #   在 size=30 / trans=72% / gap=8 时 step 只有 46px，而副行自己就
    #   28px 高、两行顶部间距只有 46px，于是**两行重叠**，推动动画里
    #   新旧行也叠在一起（实测只量到 2 个文字段，本该 4 段）。
    #
    #   一张"两行位图"的内容高度（从主行顶到副行底）：
    #       (h1 - h2) / 2 + step + descent2
    #   再各留 pad_y 的上下边距。

    def _line_h(self, px: int) -> float:
        return float(QFontMetrics(self._font(px)).height())

    def _sub_top(self) -> float:
        """副行在**位图内**的绘制起点 y（主行在 `pad_y`）。

        与 `_strip_for` 里实际用的表达式必须**完全一致**，
        否则这里算出来的底部余量与实际画出来的对不上。
        """
        h1, h2, step = self.heights()
        _b1, air1 = self._line_box(self.line_px())
        return float(self._pad()[1]) + step + (h1 - h2) / 2.0 - air1

    def _strip_h(self) -> int:
        """一张两行位图的高度（**含上下 `pad_y` 留白**）。

        位图内部自带留白，是为了让"位图里的第 0 行 = 窗口内容区的第 0 行"。
        这样 `_paint` 把位图贴到窗口的 `pad_y - shift` 处，就与
        不走缓存的绘制路径（从 `pad_y` 开始画字形）**逐像素对齐**。
        早先把留白只算进高度、却没算进绘制位置，导致缓存版整体下偏
        14px（实测差异 3212 像素）。

        **高度自下而上算**，不再用"两个 pad_y + 各项"去凑：
            · 主行字形底 = pad_y + (行盒高 - 字形上方空白)
            · 副行字形底 = 副行绘制起点 + (副行盒高 - 副行字形上方空白)
            · 取两者较大者，再留一个 pad_y
        这样底部**一定**有 pad_y 的可见余量。
        早先按"pad_y*2 + …"凑，把 ascent 的空白重复算了两次，
        结果末行贴死窗口底边（用户反馈："歌词最下面还是显示不完全"）。
        """
        py = self._pad()[1]
        b1, air1 = self._line_box(self.line_px())
        b2, air2 = self._line_box(self._trans_px())
        main_bottom = py + (b1 - air1)          # 主行字形底
        sub_bottom = self._sub_top() + (b2 - air2)
        return max(1, int(round(max(main_bottom, sub_bottom) + py)))

    def _content_height(self) -> int:
        """Both the moving and resting lyrics share the same viewport."""
        return self._strip_h()

    def _draw_line(self, p: QPainter, text: str, y_top: float,
                   px: int, c1: QColor, c2: QColor) -> str | None:
        """在 y_top 处画一行**带竖向渐变**的文字。

        为什么走 QPainterPath 而不是 drawText：
        `drawText` 只接受纯色画刷，做不出"文字本身渐变"。
        取字形轮廓再用 QLinearGradient 填充，才能让一个字内部
        从上到下变色 —— 这正是用户要的"和音频条一样的渐变"。
        """
        if not text:
            return
        f = self._font(px)
        fm = QFontMetrics(f)
        w = self.width()
        # 太长就省略号收尾，不让它撑破窗口
        avail = max(10, w - self._pad()[0] * 2)
        shown = fm.elidedText(text, Qt.ElideRight, avail)
        if not shown:
            return
        tw = fm.horizontalAdvance(shown)
        x = (w - tw) / 2.0
        path = QPainterPath()
        # 用字体的 ascent 作为基线，保证同字号下基线一致
        path.addText(QPointF(x, y_top + fm.ascent()), f, shown)
        # 粗体中文字形可包含相交轮廓。按环绕数填充，避免横竖笔画交点被挖空。
        path.setFillRule(Qt.WindingFill)

        ink = path.boundingRect()
        # Use this line's actual ink bounds for both brushes, including the
        # shorter translation. Their gradient stops must coincide at every row.
        if c1 == c2:
            brush = QBrush(c1)
        else:
            gradient = QLinearGradient(QPointF(0, ink.top()),
                                       QPointF(0, ink.top() + max(1.0, ink.height())))
            gradient.setColorAt(0.0, c1)
            gradient.setColorAt(1.0, c2)
            brush = QBrush(gradient)
        outline = getattr(self, '_render_outline_only', None)
        if outline:
            pen = QPen(brush, 1.05 if outline == 'dark' else 1.0)
            pen.setJoinStyle(Qt.RoundJoin)
            p.strokePath(path, pen)
            return

        lines = getattr(self, '_collect_contrast_lines', None)
        if lines is not None and ink.isValid():
            lines.append(ink)
        p.fillPath(path, brush)
        return shown

    def _blank_amount(self) -> float:
        """主窗口"收成纯黑"的进度（0~1，与岛共用同一个 morph 值）。"""
        ov = getattr(self, "overlay", None)
        if ov is None:
            return 0.0
        try:
            return max(0.0, min(1.0, float(getattr(ov, "_blank_morph", 0.0))))
        except Exception:
            return 0.0

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.TextAntialiasing, True)
        p.setRenderHint(QPainter.SmoothPixmapTransform, True)
        try:
            amt = self._blank_amount()
            if amt > 0.002:
                # 与岛同步的"缩小 + 淡出"：
                #   缩放 1.0 -> 0.65（和岛的收缩同向，观感一致）
                # 与岛内内容使用同一透明度。旧公式 amt/0.40 会让
                # 形变中歌词比音频条更暗，甚至在条子仍可见时已全透明。
                p.save()
                p.setOpacity(max(0.0, 1.0 - amt))
                cx, cy = self.width() / 2.0, self.height() / 2.0
                k = 1.0 - 0.35 * amt
                p.translate(cx, cy)
                p.scale(k, k)
                p.translate(-cx, -cy)
                try:
                    self._paint(p)
                finally:
                    p.restore()
            else:
                self._paint(p)
        except Exception as exc:
            # 绘制里抛异常而留下未结束的 painter，会让之后每一帧都报
            # "a paint device can only be painted by one painter at a time"，
            # 整个窗口就废了 —— 宁可这一帧不画。
            log.info("歌词窗绘制失败（跳过本帧）: %r", exc)
        finally:
            if p.isActive():
                p.end()

    # ------------------------------------------------------------ 文字缓存
    #
    # **为什么必须缓存**（用户反馈"歌词的切换太不流畅了，很卡"）：
    # 文字是"竖排渐变"效果，只能走 `QPainterPath.addText` 取字形轮廓
    # 再用 QLinearGradient 填充 —— 实测**每帧 4.14ms**（两行合计），
    # 而 120fps 的预算是 8.33ms，一半预算就没了，加上别的必然掉帧。
    #
    # 关键观察：**动画期间文字内容并不变，变的只是"整体移动了多少像素"**。
    # 所以把"两行文字"渲染成一张 pixmap，动画期间只做位图位移
    # （drawPixmap 是纯 blit，微秒级），开销直接降一个数量级。
    #
    # 缓存键必须覆盖所有影响渲染结果的东西：
    #   两行文本 + 字号 + 颜色(c1/c2) + 窗口宽度（决定省略号）+ 行距
    def _text_key(self, l1: str, l2: str, colors=None) -> tuple:
        """位图缓存的键。**必须覆盖所有影响渲染结果的东西**：
        两行文本 + 字号 + 颜色 + 窗口宽度（决定省略号位置）+ 行距。
        漏掉任何一项都会出现"改了设置但画面没变"或"文字被旧宽度截断"。
        """
        c1, c2 = colors if colors is not None else self.text_colors()
        return (l1, l2, self.line_px(), self._trans_px(), self._line_gap(),
                c1.name(), c1.alpha(), c2.name(), c2.alpha(), self.width(),
                round(self.devicePixelRatioF(), 2))

    def _strip_for(self, l1: str, l2: str, cache_attr: str, outline=None, colors=None) -> "QPixmap":
        """把指定的两行渲染成一张透明位图（带缓存）。

        `cache_attr` 决定缓存存在哪个属性上：正文用 `_strip`，
        推动动画里的"旧两行"用 `_old_strip`。两者都是**从传入的文本**
        生成的 —— 这一点很关键：早先 `_old_strip` 是直接复用正文那张，
        于是动画里"旧行"画出来的其实是新文字，与不走缓存的绘制路径
        对不上（实测差异 5767 像素）。
        """
        if colors is None:
            colors = (self._old_colors if cache_attr.startswith('_old_')
                      and self._old_colors is not None else self.text_colors())
        key = self._text_key(l1, l2, colors)
        if getattr(self, cache_attr + "_key", None) == key:
            pm = getattr(self, cache_attr, None)
            if pm is not None:
                return pm
        from PySide6.QtGui import QPixmap
        w = max(1, self.width())
        h = self._strip_h()
        # **按屏幕 DPR 渲染位图**（实测：1x 时逻辑墨迹 324x24 物理也是 324x24，
        # 被系统 1.5 倍放大 -> 发虚；改成 1.5 倍位图后物理墨迹 485x35，
        # 逻辑尺寸仍是 323x23，尺寸不变、像素密度提升）。
        # Qt 对设了 devicePixelRatio 的 pixmap 会自动按逻辑坐标绘制，
        # 所以**不要**再手工 p.scale()，贴图代码也不用改。
        _dpr = float(self.devicePixelRatioF() or 1.0)
        pm = QPixmap(max(1, int(round(w * _dpr))), max(1, int(round(h * _dpr))))
        if _dpr != 1.0:
            pm.setDevicePixelRatio(_dpr)
        pm.fill(Qt.transparent)          # **无背景**：只画文字
        c1, c2 = colors
        p = QPainter(pm)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.TextAntialiasing, True)
        if outline:
            p.setOpacity((164 if outline == 'dark' else 195) / 255)
        self._render_outline_only = outline
        self._collect_contrast_lines = [] if outline is None else None
        try:
            # **位图内部自带 `pad_y` 留白**（见 _strip_h）：这样位图里的
            # 第 0 行就等于窗口内容区的第 0 行，`_paint` 把它贴到
            # 窗口左上角即与直接绘制路径逐像素对齐。
            # 两行文字**顶部**相距一个 step；副行的位置统一走 `_sub_top()`，
            # 保证"渲染位置"与"算高度用的位置"是**同一处定义**
            # （早先两处各写一遍，改了一处忘另一处，底部余量就算错了）。
            first = self._draw_line(p, l1, float(self._pad()[1]), self.line_px(), c1, c2)
            second = self._draw_line(p, l2, self._sub_top(), self._trans_px(), c1, c2)
            if outline is None:
                setattr(self, cache_attr + '_shown', (first, second))
        finally:
            p.end()
            self._render_outline_only = None
            lines = self._collect_contrast_lines
            if lines is not None:
                if cache_attr == '_strip':
                    self._contrast_sample_lines = tuple(lines)
                    self._strip_colors = (QColor(c1), QColor(c2))
                else:
                    self._old_contrast_sample_lines = tuple(lines)
                # Allow for the outline and the subpixel filter outside the ink.
                up = down = 0.0
                if lines:
                    up = max(0.0, min(line.top() for line in lines) - 2.0)
                    down = max(0.0, h - max(line.bottom() for line in lines) - 2.0)
                setattr(self, cache_attr + '_travel', (up, down))
            self._collect_contrast_lines = None
        setattr(self, cache_attr, pm)
        setattr(self, cache_attr + "_key", key)
        return pm

    def _text_strip(self) -> "QPixmap":
        """正文两行的位图（缓存）。"""
        key = self._strip_key
        if (key is not None and self._strip is not None
                and key[:2] == (self._line1, self._line2)
                and key[-2:] == (self.width(), round(self.devicePixelRatioF(), 2))):
            return self._strip
        return self._strip_for(self._line1, self._line2, "_strip")

    def _old_text_strip(self) -> "QPixmap":
        """上一句两行的位图（缓存），推动动画用它画被推出去的部分。"""
        key = getattr(self, "_old_strip_key", None)
        if (key is not None and self._old_strip is not None
                and key[:2] == (self._old1, self._old2)
                and key[-2:] == (self.width(), round(self.devicePixelRatioF(), 2))):
            return self._old_strip
        return self._strip_for(self._old1, self._old2, "_old_strip")

    def _island_insets(self):
        top = bottom = 0.0
        if isinstance(self.overlay, QWidget):
            island = getattr(self.overlay, '_collapse_host_target', None) or self.overlay.frameGeometry()
            window = self.geometry()
            if window.left() <= island.right() and island.left() <= window.right():
                # Keep a five-DIP gap on the side facing the island. A freely
                # placed window elsewhere keeps its full range of motion.
                if window.center().y() >= island.center().y():
                    top = max(0, island.bottom() + 1 + 5 - window.top())
                else:
                    bottom = max(0, window.bottom() + 1 + 5 - island.top())
        return top, bottom

    def _push_layers(self):
        """Outgoing and incoming (vertical offset, opacity) at one motion phase."""
        phase = max(0.0, min(1.0, self._anim_from / max(1.0, self._anim_to)))
        top, bottom = self._island_insets()
        old_up, old_down = self._old_strip_travel
        new_up, new_down = self._strip_travel
        if self._anim_direction > 0:
            old_room, new_room = old_up - top, new_down - bottom
        else:
            old_room, new_room = old_down - bottom, new_up - top
        # Let more of the safe travel happen while the ink is still visible.
        # The extra term is zero at both ends and never takes a strip past
        # its own ink limit, even when a nearby island caps the total travel.
        lift = 0.40 * phase * (1.0 - phase)
        old_y = -self._anim_direction * max(0.0, min(old_room, self._anim_to)) * (phase + lift)
        new_y = self._anim_direction * max(0.0, min(new_room, self._anim_to)) * (1.0 - phase + lift)
        old_alpha = max(0.0, 1.0 - phase / .85) ** 1.7
        # Position already accelerates from rest. A second slow start left
        # both sentences dim midway through the handover.
        new_alpha = motion.flow(phase ** .70)
        return (old_y, old_alpha), (new_y, new_alpha)

    def _can_scroll(self) -> bool:
        if not self._continuous:
            return False
        old, new = self._old_contrast_sample_lines, self._contrast_sample_lines
        dpr = self.devicePixelRatioF()

        def separable(rows):
            # Leave at least one whole transparent pixel for filtered sampling.
            return (len(rows) == 2 and math.ceil(rows[0].bottom()*dpr)
                    < math.floor(rows[1].top()*dpr))

        last_line = len(new) == 1 and not self._line2 and self._old2 == self._line1
        return separable(old) and (last_line or separable(new))

    def _paint_scroll(self, p, old_strip, strip):
        """逐行上推。复用整张字形缓存，只对当前行做裁切和变换。"""
        v = self._anim_from / self._anim_to  # tick 已经缓动过
        old, shared = self._old_contrast_sample_lines
        current = self._contrast_sample_lines
        new = current[0]
        top, bottom = self._island_insets()
        up = max(0., self._old_strip_travel[0] - top)
        down = max(0., self._strip_travel[1] - bottom)

        def draw(previous, index, dy, opacity, scale=1., dx=0.):
            if opacity <= .001:
                return
            image = old_strip if previous else strip
            rows = self._old_contrast_sample_lines if previous else current
            p.save()
            try:
                p.setOpacity(p.opacity() * opacity)
                p.translate(dx, dy)
                if scale != 1.:
                    center = rows[index].center()
                    p.translate(center)
                    p.scale(scale, scale)
                    p.translate(-center)
                if len(rows) == 2:
                    dpr = image.devicePixelRatio()
                    cut = round((rows[0].bottom()+rows[1].top()) * .5 * dpr) / dpr
                    y, end = (cut, self.height()) if index else (0., cut)
                    p.setClipRect(QRectF(0., y, self.width(), end-y), Qt.IntersectClip)
                self._draw_cached_strip(p, QPointF(), image, previous)
            finally:
                p.restore()

        def fade(start, end):
            return motion.flow((v-start) / (end-start))

        # 字号不同可能使同一句在不同位置被截断，此时也按两组文字滚动。
        if self._old2 == self._line1 and self._old_strip_shown[1] == self._strip_shown[0]:
            draw(True, 0, -min(self._anim_to, up/.49)*v, 1.-fade(0., .49), 1.-.06*v)
            # 预告行只画一次，沿两个实际字形中心之间的路径放大成主行。
            delta = (shared.center() - new.center()) * (1.-v)
            scale = v + (1.-v) * shared.height()/new.height()
            draw(False, 0, delta.y(), 1., scale, delta.x())
            if len(current) == 2:
                draw(False, 1, min(16., down)*(1.-v), fade(.26, 1.))
        else:
            # 双语歌词分开进出，译文始终跟随对应的原文。
            h = self.height() * .68
            lift = min(h, max(0., shared.top()-top-2.)/.72)
            drop = min(h, max(0., self.height()-new.bottom()-bottom-2.)/.67)
            draw(True, 0, -min(h, up)*fade(0., .37), 1.-fade(0., .33))
            draw(True, 1, -lift*v, 1.-fade(.25, .72))
            draw(False, 0, drop*(1.-v), fade(.33, .66))
            if len(current) == 2:
                enter = fade(.65, 1.)
                draw(False, 1, down*(1.-enter), enter)

    def _paint(self, p: QPainter) -> None:
        if not self._anim_active and not (self._line1 or self._line2):
            return
        strip = self._text_strip()
        if not self._anim_active:
            self._draw_cached_strip(p, QPointF(), strip)
            return
        old_strip = self._old_text_strip()
        if self._can_scroll() and 0. < self._anim_from < self._anim_to:
            self._paint_scroll(p, old_strip, strip)
            return
        (old_y, old_alpha), (new_y, new_alpha) = self._push_layers()
        opacity = p.opacity()
        p.save()
        try:
            if old_alpha > .001:
                p.setOpacity(opacity * old_alpha)
                self._draw_cached_strip(p, QPointF(0.0, old_y), old_strip, True)
            if new_alpha > .001:
                p.setOpacity(opacity * new_alpha)
                self._draw_cached_strip(p, QPointF(0.0, new_y), strip)
        finally:
            p.restore()

    def _draw_cached_strip(self, p, point, strip, old=False):
        alpha = self._contrast_alpha or -self._dark_contrast_alpha
        if abs(alpha) > .001:
            outline = self._outline_for_strip(strip, old, dark=alpha < 0)
            if outline is not None:
                strip = self._inner_edge_strip(strip, outline, abs(alpha), old)
        self._blit_strip(p, point, strip)

    def _inner_edge_strip(self, strip, outline, amount, old):
        # Composite the stroke into the original alpha mask, before the lyric
        # layer is translated or faded. Outlines must never fill glyph counters
        # or add coverage to a partially transparent antialiased edge.
        from PySide6.QtGui import QPixmap
        attr = '_old_edged_strip' if old else '_edged_strip'
        key = (strip.cacheKey(), outline.cacheKey(), amount)
        result = getattr(self, attr, None)
        if getattr(self, attr + '_key', None) == key:
            return result
        if (result is None or result.size() != strip.size()
                or result.devicePixelRatio() != strip.devicePixelRatio()):
            result = QPixmap(strip.size())
            result.setDevicePixelRatio(strip.devicePixelRatio())
            result.fill(Qt.transparent)
            setattr(self, attr, result)
        with QPainter(result) as brush:
            brush.setCompositionMode(QPainter.CompositionMode_Source)
            brush.drawPixmap(QPointF(), strip)
            brush.setCompositionMode(QPainter.CompositionMode_SourceAtop)
            brush.setOpacity(amount)
            brush.drawPixmap(QPointF(), outline)
        setattr(self, attr + '_key', key)
        return result

    def _outline_for_strip(self, strip, old, *, dark):
        prefix = '_old' if old else ''
        outline_type = 'dark' if dark else 'white'
        attr = f'{prefix}_{outline_type}_outline'
        key = strip.cacheKey()
        source_key = attr + '_source_key'
        if getattr(self, source_key, None) == key:
            return getattr(self, attr, None)
        colors = self._old_colors if old and self._old_colors is not None else self._strip_colors
        # During the fade, the old and new palettes may be completely different.
        # Skip a stroke that would be indistinguishable from the strip's own ink.
        from .colors import contrast_with_black, lyric_edge_color
        edge_colors = tuple(lyric_edge_color(color, dark=dark) for color in colors)
        ratios = [contrast_with_black(color) / contrast_with_black(edge)
                  for color, edge in zip(colors, edge_colors)]
        edge_contrast = max(ratios) if dark else 1.0 / min(ratios)
        if edge_contrast < 2.0:
            setattr(self, attr, None)
            setattr(self, source_key, key)
            return None
        bounds = self._old_contrast_sample_lines if old else self._contrast_sample_lines
        if (bounds and all(c.alpha() == 255 for c in colors)
                and (len(bounds) == 1 or bounds[0].toAlignedRect().bottom()
                     < bounds[1].toAlignedRect().top())):
            # Reuse the shaped glyphs, including their exact elision and hinting.
            outline = self._edge_from_alpha(strip, bounds, edge_colors, dark)
            setattr(self, attr, outline)
        else:
            # A translucent custom fill encodes both opacity and coverage
            # in its alpha channel. Keep the vector stroke for that case.
            lines = (self._old1, self._old2) if old else (self._line1, self._line2)
            setattr(self, attr + '_key', None)
            outline = self._strip_for(*lines, attr, outline=outline_type, colors=edge_colors)
        setattr(self, source_key, key)
        return outline

    @staticmethod
    def _edge_from_alpha(strip, bounds, colors, dark):
        """Tint only the inner half of the pen, without re-shaping either line."""
        dpr = strip.devicePixelRatio()
        radius = (.525 if dark else .5) * dpr
        result = strip.copy()
        with QPainter(result) as p:
            # Intersect shifted masks to get the glyph core. Only integer
            # physical offsets are used; opacity weights the final fraction.
            p.setCompositionMode(QPainter.CompositionMode_DestinationIn)
            for step in range(1, math.ceil(radius) + 1):
                p.setOpacity(min(1., radius - step + 1.))
                shift = step / dpr
                for x, y in ((shift, 0.), (-shift, 0.), (0., shift), (0., -shift)):
                    p.drawPixmap(QPointF(x, y), strip)
            p.setOpacity(1.)
            p.setCompositionMode(QPainter.CompositionMode_SourceOut)
            top, bottom = (QColor(c) for c in colors)
            top.setAlpha(164 if dark else 195)
            bottom.setAlpha(top.alpha())
            for line in bounds:
                gradient = QLinearGradient(QPointF(0, line.top()), QPointF(0, line.bottom()))
                gradient.setColorAt(0., top)
                gradient.setColorAt(1., bottom)
                p.fillRect(line.toAlignedRect(), QBrush(gradient))
            # SourceAtop in _inner_edge_strip applies coverage once. Here
            # only remove empty pixels, so antialiasing is never squared.
            mask = strip.toImage().convertToFormat(QImage.Format_Alpha8)
            mask.bits()[:] = bytes(mask.constBits()).translate(_INK_MASK)
            p.setCompositionMode(QPainter.CompositionMode_DestinationIn)
            p.drawImage(QPointF(), mask)
        return result

    @staticmethod
    def _blit_strip(p, point, strip):
        transform = p.deviceTransform()
        physical_y = transform.m22() * point.y() + transform.dy()
        if math.isclose(physical_y, round(physical_y), rel_tol=0.0, abs_tol=1e-6):
            p.drawPixmap(point, strip)
            return
        # Qt rounds a pure pixmap translation to the nearest device pixel,
        # even with smooth filtering enabled. A sub-thousandth-pixel change
        # in destination height selects its filtered resampling path.
        size = strip.deviceIndependentSize()
        target = QRectF(point.x(), point.y(), size.width(), size.height() + 1.0 / 8192.0)
        p.drawPixmap(target, strip, QRectF(strip.rect()))

    def _paint_uncached(self, p: QPainter) -> None:
        """不走缓存的绘制（**仅供对照与排错**，正常路径不用）。

        保留它是为了能在测试里对比"缓存版与直接版画出来一样"
        （见 tests/test_lyric_window.py），从而证明位图缓存
        没有为了提速而改变观感。

        ⚠️ 坐标必须与缓存路径**完全对齐**。两者共用 `_sub_top()` 来定位
        副行，避免"两处各写一遍、改一处忘另一处"（踩过：缓存路径改用
        `_sub_top()` 后忘了同步这里，两条路径副行差 3~7px）。
        """
        c1, c2 = self.text_colors()
        _px, py = self._pad()
        # 副行相对主行的偏移（同一个定义，缓存路径也用它）
        dy2 = self._sub_top() - py
        if self._anim_active:
            self._text_strip()
            self._old_text_strip()
            (old_y, old_alpha), (new_y, new_alpha) = self._push_layers()
            old_c1, old_c2 = self._old_colors or (c1, c2)
            opacity = p.opacity()
            p.save()
            try:
                p.setOpacity(opacity * old_alpha)
                self._draw_line(p, self._old1, py + old_y, self.line_px(), old_c1, old_c2)
                self._draw_line(p, self._old2, py + dy2 + old_y,
                                self._trans_px(), old_c1, old_c2)
                p.setOpacity(opacity * new_alpha)
                self._draw_line(p, self._line1, py + new_y, self.line_px(), c1, c2)
                self._draw_line(p, self._line2, py + new_y + dy2,
                                self._trans_px(), c1, c2)
            finally:
                p.restore()
            return
        self._draw_line(p, self._line1, py, self.line_px(), c1, c2)
        self._draw_line(p, self._line2, py + dy2,
                        self._trans_px(), c1, c2)

    # ------------------------------------------------------------ 位置
    def reload_config(self) -> None:
        """Apply position, input policy and typography together."""
        self._cancel_drag()
        self._line_boxes.clear()
        if motion.animations_off():
            self.settle()
        elif self._anim_active:
            # 字号/行距改变后继续同一次推动，不沿用旧行高导致末帧跳变。
            fraction = self._anim_from / max(1.0, self._anim_to)
            self._anim_to = self._pair_step()
            self._anim_from = self._anim_to * fraction
            self._push_timer.setInterval(motion.frame_interval(self))
        locked = self._position_locked()
        self.setAttribute(Qt.WA_TransparentForMouseEvents, locked)
        flags = self.windowFlags() & ~(Qt.WindowStaysOnTopHint | Qt.WindowTransparentForInput)
        if CONFIG.get("window.always_on_top", True):
            flags |= Qt.WindowStaysOnTopHint
        if locked:
            flags |= Qt.WindowTransparentForInput
        if self.windowFlags() != flags:
            visible = self.isVisible()
            self.setWindowFlags(flags)
            if visible:
                self.show()
        try:
            self._drop_rasters(old=False)
            self._drop_rasters(old=True)
            self.apply_geometry()
            self.update()
            log.debug("歌词窗已按新设置重算: %dx%d 字号=%d 缩放=%.2f",
                      self.width(), self.height(), self.line_px(), self.scale())
        except Exception as exc:
            log.debug("歌词窗按新设置重算失败: %r", exc)

    def apply_geometry(self, *, snap_follow: bool = False,
                       compact_target: QRect | None = None) -> None:
        """Update size and position, optionally using a pending collapse target."""
        # A layered-window resize during a transition can block the UI.
        if compact_target is None and getattr(self.overlay, "_expand_anim", False):
            return
        w = self._want_width()
        h = max(self.MIN_H, self._content_height())
        if (w, h) != (self.width(), self.height()):
            # Width can change while a translation arrives. Recenter at
            # the same time, or the first frame shifts by half the delta.
            snap_follow = True
            # 宽度变了 -> 省略号位置变 -> 文字位图缓存必须失效，
            # 否则会贴着旧宽度画（表现为"文字被切掉/位置偏"）
            if w != self.width():
                self._strip_key = None
                self._old_strip_key = None
            self.resize(w, h)

        if self._drag_from is not None:
            if not self._position_locked() and self._drag_display == self._display_layout():
                return
            self._cancel_drag()
        follow = bool(self._cfg("follow", True))
        if follow:
            self._place_under_overlay(snap=snap_follow, compact_target=compact_target)
        else:
            self._stop_follow()
            self._place_saved(compact_target=compact_target)

    def _want_width(self) -> int:
        """窗口宽度。

        **默认固定 `lyric.width`（760）**，不按文字自适应 —— 原因见配置
        注释：自适应会让窗口每换一句就 resize 一次，触发 Qt 重新布局与
        DWM 重建合成层，既卡又会让文字位置跳（用户反馈"歌词显示不全"）。
        `lyric.width = 0` 时才退回"按当前两行文字量出来"的自适应模式。
        """
        px, _py = self._pad()
        try:
            fixed = int(self._cfg("width", 760) or 0)
        except (TypeError, ValueError):
            fixed = 760
        if self.tracks_overlay() and self.overlay is not None:
            scr = self.overlay.screen()
        else:
            scr, _, _ = self._saved_display()
        scr = scr or QGuiApplication.primaryScreen()
        cap = 1200
        if scr is not None:
            cap = int(scr.availableGeometry().width() * 0.92)
        if fixed > 0:
            return max(160, min(cap, fixed))
        # 自适应（用户显式把宽度设成 0 时）
        fm1 = QFontMetrics(self._font(self.line_px()))
        fm2 = QFontMetrics(self._font(self._trans_px()))
        texts = [t for t in (self._line1, self._old1) if t]
        texts2 = [t for t in (self._line2, self._old2) if t]
        w1 = max((fm1.horizontalAdvance(t) for t in texts), default=0)
        w2 = max((fm2.horizontalAdvance(t) for t in texts2), default=0)
        need = max(w1, w2) + px * 2
        return max(160, min(cap, int(need)))

    def _stop_follow(self) -> None:
        self._follow_to = None
        self._follow_timer.stop()

    def check_follow_position(self) -> None:
        """Repair a window moved by the shell after the display settled."""
        if self._drag_from is not None:
            # A dropped release must not suspend placement indefinitely.
            if (QGuiApplication.mouseButtons() & Qt.LeftButton
                    and not self._position_locked() and self._drag_display == self._display_layout()):
                return
            self._cancel_drag()
        if self._cfg("follow", True):
            self._place_under_overlay(snap=not self._follow_timer.isActive())
        else:
            self._place_saved()

    def _follow_step(self) -> None:
        """向目标位置平滑靠近（缓动），到了就停。"""
        ov = self.overlay
        tgt = self._follow_to
        if (tgt is None or not self._cfg("follow", True) or getattr(ov, "_expanded", False)
                or getattr(ov, "_expand_anim", False)):
            self._stop_follow()
            return
        now = motion.now()
        elapsed = max(0., now - self._follow_at)
        self._follow_at = now
        if self._drag_from is not None:
            return
        # Match the old 45% per 16 ms decay, even at 120 Hz or after
        # missed frames. Round only on presentation to avoid a stuck tail.
        amount = 1. - .55 ** (elapsed / .016)
        self._follow_pos += (QPointF(tgt) - self._follow_pos) * amount
        pos = self._follow_pos.toPoint()
        if pos == tgt or motion.animations_off():
            self._stop_follow()
            pos = tgt
        if self.pos() != pos:
            self.move(pos)

    def _place_under_overlay(self, *, snap: bool = False,
                             compact_target: QRect | None = None) -> None:
        """跟随模式：贴在悬浮窗正下方、水平居中对齐。"""
        ov = self.overlay
        # 转场期间 overlay 的几何是"大卡片"，此时按它定位会把歌词窗摆到卡片下面。
        # 转场结束后 `_finish_collapse` 会显式 apply_geometry() 重新摆一次。
        try:
            if compact_target is None and (getattr(ov, "_expanded", False)
                                           or getattr(ov, "_expand_anim", False)):
                return
        except Exception as exc:
            log.debug("忽略异常（lyric_window）: %r", exc)
        try:
            g = compact_target or getattr(ov, "_collapse_host_target", None) or ov.frameGeometry()
        except Exception:
            return
        gap = int(self._cfg("gap", 6) or 0)
        x = g.x() + (g.width() - self.width()) // 2
        y = g.y() + g.height() + gap
        # 不放它超出屏幕（贴到底就往上顶）
        scr = ov.screen() or QGuiApplication.primaryScreen()
        if scr is not None:
            if CONFIG.get("window.always_on_top", True):
                # The first line starts inside the transparent lyric window.
                # Align its resting capital height to the island's top margin.
                # Keep one baseline across cues so changing text cannot move the window.
                metrics = QFontMetrics(self._font(self.line_px()))
                ink_inset = self._pad()[1] + metrics.ascent() - metrics.capHeight()
                top_margin = max(0, g.top() - scr.geometry().top())
                y -= max(0, ink_inset - top_margin)
            x, y = self._bounded_position(x, y, scr.availableGeometry())
        if (x, y) == (self.x(), self.y()):
            self._stop_follow()
        elif snap or motion.animations_off():
            self._stop_follow()
            self.move(x, y)
        else:
            self._follow_to = QPoint(int(x), int(y))
            if not self._follow_timer.isActive():
                self._follow_pos = QPointF(self.pos())
                self._follow_at = motion.now()
                self._follow_timer.start(motion.frame_interval(self))

    def _bounded_position(self, x: int, y: int, area: QRect) -> tuple[int, int]:
        if area.isEmpty():
            return x, y
        return (max(area.left(), min(area.right() - self.width() + 1, x)),
                max(area.top(), min(area.bottom() - self.height() + 1, y)))

    def _saved_display(self):
        """Find the monitor and work area where this independent position was set."""
        x, y = int(self._cfg("x", -1)), int(self._cfg("y", -1))
        saved = self._cfg("position_display")
        if isinstance(saved, list) and len(saved) == 8 and saved[-2:] == [x, y]:
            name, left, top, width, height, window_width, _, _ = saved
            if all(type(v) is int for v in (left, top, width, height, window_width)):
                area = QRect(left, top, width, height)
                if not area.isEmpty() and window_width > 0:
                    screen = next((s for s in QGuiApplication.screens() if s.name() == name), None)
                    return screen or QGuiApplication.primaryScreen(), area, window_width
        screen = (QGuiApplication.screenAt(QPoint(x + self.width() // 2, y))
                  if (x, y) != (-1, -1) else None)
        return screen or QGuiApplication.primaryScreen(), None, self.width()

    def _remember_position_display(self, screen, *, position: QPoint | None = None) -> None:
        area = screen.availableGeometry() if screen is not None else QRect()
        if not area.isEmpty():
            position = self.pos() if position is None else position
            CONFIG.set("lyric.position_display", [screen.name(), *area.getRect(),
                                                   self.width(), position.x(), position.y()], save=False)

    def _place_saved(self, *, compact_target: QRect | None = None) -> None:
        x = int(self._cfg("x", -1))
        y = int(self._cfg("y", -1))
        screen, previous, saved_width = self._saved_display()
        area = screen.availableGeometry() if screen is not None else QRect()
        unset = (x, y) == (-1, -1)
        if not unset and previous is None and not area.isEmpty():
            self._remember_position_display(screen, position=QPoint(x, y))
            previous = area

        compact = None
        overlay = self.overlay
        if self._align_horizontal() and overlay is not None:
            if compact_target is None and getattr(overlay, "_expand_anim", False):
                return
            compact = compact_target or (getattr(overlay, "_island_rect_before", None)
                                         if getattr(overlay, "_expanded", False)
                                         else getattr(overlay, "_collapse_host_target", None))
            compact = compact or overlay.frameGeometry()
            target_screen = overlay.screen() or QGuiApplication.primaryScreen()
            if target_screen is not None:
                area = target_screen.availableGeometry()

        remapped = previous is not None and (area != previous or self.width() != saved_width)
        if unset:
            if not area.isEmpty():
                x = area.left() + (area.width() - self.width()) // 2
                y = area.bottom() - max(self.MIN_H, self._strip_h()) - int(area.height() * 0.12)
            else:
                x, y = 100, 100
        elif remapped and not area.isEmpty():
            if compact is None:
                # Preserve the visual center's offset from the monitor center.
                x += (area.x() + area.width() // 2 - previous.x() - previous.width() // 2
                      + saved_width // 2 - self.width() // 2)
            y += area.top() - previous.top()
        if compact is not None:
            x = compact.x() + compact.width() // 2 - self.width() // 2
        # Old saves may already be outside the work area on the same display.
        # Clamp presentation without replacing the user's reference monitor.
        x, y = self._bounded_position(x, y, area)
        if (x, y) != (self.x(), self.y()):
            self.move(x, y)

    def reset_position(self) -> None:
        screen = self.overlay.screen() if self.overlay is not None else self.screen()
        screen = screen or QGuiApplication.primaryScreen()
        if screen is None:
            return
        area = screen.availableGeometry()
        top = area.top() + 16
        if self._align_horizontal() and self.overlay is not None:
            top = max(top, self.overlay.y() + self.overlay.height() + int(self._cfg("gap", 6) or 0))
        self.move(area.left() + (area.width() - self.width()) // 2, top)
        self.save_position()
        self.apply_geometry(snap_follow=True)

    def save_position(self) -> None:
        screen = QGuiApplication.screenAt(self.geometry().center()) or self.screen()
        if screen is not None:
            x, y = self._bounded_position(self.x(), self.y(), screen.availableGeometry())
            if (x, y) != (self.x(), self.y()):
                self.move(x, y)
        CONFIG.set("lyric.x", self.x(), save=False)
        CONFIG.set("lyric.y", self.y(), save=False)
        CONFIG.set("lyric.follow", False, save=False)
        self._remember_position_display(screen)
        CONFIG.save()

    # ------------------------------------------------------------ 拖动
    @staticmethod
    def _position_locked() -> bool:
        return bool(CONFIG.get("window.lock_position", False))

    @staticmethod
    def _display_layout():
        # Coordinates from a press before a display/DPI change are no longer valid.
        return tuple((s.name(), s.availableGeometry().getRect(), s.devicePixelRatio())
                     for s in QGuiApplication.screens())

    def _cancel_drag(self) -> None:
        if self._drag_from is None:
            return
        self._drag_from = None
        self._drag_display = None
        if self._dragged:
            self._dragged = False
            self.move(self._drag_origin)

    def hideEvent(self, event) -> None:  # noqa: N802
        self._cancel_drag()
        super().hideEvent(event)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            self._cancel_drag()
            if self._position_locked():
                return
            self._drag_from = event.globalPosition()
            self._drag_origin = self.pos()
            self._drag_display = self._display_layout()
            self._dragged = False

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._drag_from is None:
            return
        if self._position_locked() or not (event.buttons() & Qt.LeftButton):
            self._cancel_drag()
            return
        d = event.globalPosition() - self._drag_from
        # Detaching to adjust the height must respect the saved alignment.
        dx = 0 if self._cfg("align_horizontal", False) else int(d.x())
        if not self._dragged:
            if abs(dx) + abs(d.y()) <= 3:
                return
            self._dragged = True
            self._stop_follow()
        self.move(self._drag_origin.x() + dx, self._drag_origin.y() + int(d.y()))

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if event.button() != Qt.LeftButton or self._drag_from is None:
            return
        if self._position_locked() or self._drag_display != self._display_layout():
            self._cancel_drag()
            return
        moved = self._dragged and self.pos() != self._drag_origin
        self._drag_from = None
        self._drag_display = None
        self._dragged = False
        if moved:
            self.save_position()
