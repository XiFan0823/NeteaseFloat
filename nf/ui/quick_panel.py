"""右键快捷面板：原生 Qt 绘制，1096x500 设计坐标。

按用户提供的原版截图校准三行布局：封面与双行文字、进度、五个按钮。
坐标在绘制和命中检测中共用，窗口尺寸与动画交接仍由岛管理。
播放控制沿用原有圆角图形，网易云标志使用用户提供的原图轮廓。

功能仍然走我们自己的引擎：
  · 上一首/下一首/播放暂停 -> engine
  · 进度条点击、拖动 -> /api/control seek
  · 网易云 -> 切到客户端或启动
  · 齿轮 -> 打开原设置面板（网页里那颗是 disabled 占位）
"""
from __future__ import annotations

import logging
import math
import time
import pathlib
import weakref
from functools import lru_cache

from PySide6.QtCore import QEvent, QPointF, QRectF, Qt, QTimer, Signal, Slot
from PySide6.QtGui import (QColor, QFont, QFontDatabase, QFontMetricsF, QGuiApplication, QImage, QPainter, QPainterPath, QPainterPathStroker,
                           QPen, QPixmap, QTransform)
from PySide6.QtWidgets import QToolTip, QWidget
from shiboken6 import isValid

from ..config import CONFIG
from . import motion

log = logging.getLogger(__name__)

# ---------------------------------------------------------------- 设计规格
DW, DH = 1096.0, 500.0
PAD = 0.0   # 卡片直接铺满窗口（曾为 16：网页版 body padding，桌面版不需要）
RADIUS = 70.0


def panel_corner_radius(scale: float) -> float:
    """The static panel and both animation endpoints share this setting."""
    try:
        amount = float(CONFIG.get('window.panel_radius', 1.0))
    except (TypeError, ValueError):
        amount = 1.0
    return RADIUS * scale * max(0.0, min(1.4, amount))

COVER_X, COVER_Y, COVER_S, COVER_R = 42.0, 42.0, 171.0, 22.0

SONG_X, SONG_TOP, SONG_W = 239.5, 69.5, 700.0
TITLE_SIZE, TITLE_LH = 52.0, 60.0
ARTIST_SIZE, ARTIST_LH = 42.0, 56.0

SPEC_RIGHT, SPEC_CENTER_Y, SPEC_W, SPEC_MAX_H = 1023.0, 110.0, 62.0, 57.6
SPEC_GAP_RATIO = 0.71

TIME_W, TIME_TOP, TIME_SIZE = 100.0, 249.5, 34.0
TIME_LEFT_X, TIME_RIGHT_X = 45.0, 939.0
BAR_X, BAR_Y, BAR_W, BAR_H, BAR_R = 157.0, 260.0, 762.0, 21.0, 20.0

BTN_TOP, BTN_W, BTN_H = 343.0, 106.0, 100.0
# The reference's control row is symmetric around the playback button.
BTN_X = (53.0, 274.0, 495.0, 716.0, 937.0)   # 中心 106/327/548/769/990
BTN_NAMES = ("netease", "prev", "toggle", "next", "settings")

# ---------------------------------------------------------------- 颜色
C_BG = QColor(0, 0, 0)
C_TITLE = QColor(255, 255, 255)
C_SUB = QColor(255, 255, 255, 176)
C_ARTIST = QColor(174, 178, 185)
C_SIDE = QColor(174, 176, 180)
C_TRACK = QColor(255, 255, 255, 70)
C_COVER_BG = QColor(0x15, 0x15, 0x15)

_ASSET = pathlib.Path(__file__).resolve().parent.parent / "assets" / "netease_brand_reference.png"


def _load_panel_fonts() -> None:
    """Register packaged faces once per Qt application, including display resets."""
    app = QGuiApplication.instance()
    if app is None or app.property('neteasePanelFontsLoaded'):
        return
    folder = pathlib.Path(__file__).resolve().parent.parent / 'assets' / 'fonts'
    for name in ('Inter.ttf', 'NotoSansSC.ttf'):
        if QFontDatabase.addApplicationFont(str(folder / name)) < 0:
            log.warning('面板字体加载失败，将使用系统字体: %s', name)
    # QFontDatabase retains application fonts across system font-list rebuilds.
    # Missing assets fall back without repeating disk I/O during every paint.
    app.setProperty('neteasePanelFontsLoaded', True)


def _fmt(ms: float) -> str:
    s = int(max(0, ms) // 1000)
    return "%d:%02d" % (s // 60, s % 60)


def _approach(value: float, target: float, rate: float, elapsed: float) -> float:
    """Time-based easing, continuous when the pointer reverses mid-gesture."""
    if value == target:
        return target
    delta = (value - target) * math.exp(-rate * elapsed)
    return target if abs(delta) < .01 else target + delta


class QuickPanel(QWidget):
    """展开后的大卡片（**岛的子控件**，不是独立窗口）。

    岛自己把窗口从"胶囊尺寸"动画放大到卡片尺寸，这个控件填满整个窗口，
    所以视觉上就是"灵动岛展开成了一整块大样式"。
    """

    _seek_finished = Signal(int, bool)

    def __init__(self, parent) -> None:
        super().__init__(parent)
        _load_panel_fonts()
        self.overlay = parent
        self.setMouseTracking(True)
        self.setAttribute(Qt.WA_TranslucentBackground, True)

        self._k = 1.0
        self._ox = 0.0
        self._oy = 0.0
        self._hover = ""
        self._pressed = ""
        self._live = False
        self._drag = False
        self._seek_ms: float | None = None
        self._seek_hold: tuple[int | None, float, float] | None = None
        self._seek_serial = 0
        self._seek_finished.connect(self._finish_seek_preview)
        self._snap = None
        self._cover: QPixmap | None = None
        self._cover_prev: QPixmap | None = None
        self._cover_fade = 1.0
        self._cover_token = None
        self._rejected_cover_token = None
        self._missing_cover_at: float | None = None
        self._brand: QPixmap | None = None
        self._text_glow_cache: dict[tuple, tuple[QPixmap, QPointF]] = {}
        self._text_layouts = {}
        self._time_font = None
        self._buttons: dict[str, QRectF] = {}
        # 交互反馈动画：按下缩放、进度条悬停变粗、拖动圆点
        self._btn_press: dict[str, float] = {}
        self._btn_target: dict[str, float] = {}
        self._bar_hover = 0.0
        self._bar_target = 0.0
        self._bar_drag = False
        self._hover_p = 0.0
        self._button_hover: dict[str, float] = {}
        self._content_e = 1.0        # 内容出现动效（0->1）
        self._open_fade = 1.0        # 截图交接时保持文字亮度一致
        self._last_refresh_signature = None

        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.PreciseTimer)
        self._timer.setInterval(100)
        self._timer.timeout.connect(self.refresh)

        # 拖动进度条时用 16ms 定时器跟随光标（不依赖 mouseMove 事件），
        # 否则只有 100ms 的刷新在动 —— 手感就是"拖不动/有牵扯感"。
        self._drag_timer = QTimer(self)
        self._drag_timer.setTimerType(Qt.PreciseTimer)
        self._drag_timer.setInterval(16)
        self._drag_timer.timeout.connect(self._drag_step)

        self._anim_timer = QTimer(self)
        self._anim_timer.setTimerType(Qt.PreciseTimer)
        self._anim_timer.setInterval(16)
        self._anim_timer.timeout.connect(self._anim_step)

        self._load_brand()

    # ------------------------------------------------------------ 交互动画
    def _start_anim(self) -> None:
        if not self._anim_timer.isActive():
            self._anim_tick_at = motion.now()
            self._anim_timer.start(motion.frame_interval(self))

    def _drag_step(self) -> None:
        if not self._bar_drag:
            self._drag_timer.stop()
            return
        try:
            from PySide6.QtGui import QCursor
            local = self.mapFromGlobal(QCursor.pos())
            if self._seek_to(float(local.x())):
                self.update()
        except Exception as exc:
            log.debug("拖动跟随失败: %r", exc)

    def _anim_step(self) -> None:
        now = motion.now()
        dt = max(0.0, min(0.1, now - getattr(self, '_anim_tick_at', now)))
        self._anim_tick_at = now
        scale = motion.scale()
        elapsed = dt / max(0.001, scale)
        moving = False
        for name, target in self._btn_target.items():
            cur = self._btn_press.get(name, 0.0)
            new = _approach(cur, target, 51.0 if target else 38.0, elapsed)
            self._btn_press[name] = new
            moving |= new != target
        self._bar_hover = _approach(self._bar_hover, self._bar_target,
                                    48.0 if self._bar_target else 34.0, elapsed)
        moving |= self._bar_hover != self._bar_target
        if self._cover_fade < 1.0:
            self._cover_fade = min(1.0, (now - self._cover_flip_at)
                                   / max(0.001, self._cover_flip_span))
            if self._cover_fade >= 1.0 or scale <= motion.MIN_SCALE:
                self._settle_cover()
            else:
                moving = True
        # Each button releases from its own visible scale. Sharing one value
        # made a pointer crossing instantly transfer the entire enlargement.
        if self._hover or self._hover_p:
            levels = getattr(self, "_button_hover", None)
            if levels is None:
                self._button_hover = levels = {}
            if self._hover:
                levels.setdefault(self._hover, 0.0)
            for name, cur in levels.items():
                target = float(name == self._hover)
                levels[name] = _approach(cur, target, 25.0, elapsed)
                moving |= levels[name] != target
            self._hover_p = max(levels.values(), default=0.0)
        # 内容出现动效
        # 展开文字淡入（独立进度，不会被内容变化重置）
        if self._content_e < 1.0:
            self._content_e = min(1.0, self._content_e + 6.25 * elapsed)
            moving = True
        self.update()
        if not moving:
            self._anim_timer.stop()

    # ------------------------------------------------------------ 资源
    def _load_brand(self) -> None:
        """Tint the original double-note artwork, preserving its antialiased edges."""
        try:
            from .image_decode import decode_image
            source = decode_image(_ASSET.read_bytes())
            if source.isNull():
                return
            image = QImage(source.size(), QImage.Format_ARGB32_Premultiplied)
            image.fill(Qt.transparent)
            x0, y0, x1, y1 = source.width(), source.height(), -1, -1
            for y in range(source.height()):
                for x in range(source.width()):
                    pixel = source.pixelColor(x, y)
                    # White drawn over the source's pure red field has R=255,
                    # G=B=coverage. The dark outer field and red tile yield zero.
                    if pixel.red() == 255 and pixel.green() == pixel.blue() and pixel.green() > 0:
                        ink = QColor(C_SIDE)
                        ink.setAlpha(pixel.green())
                        image.setPixelColor(x, y, ink)
                        x0, y0 = min(x0, x), min(y0, y)
                        x1, y1 = max(x1, x), max(y1, y)
            if x1 >= x0 and y1 >= y0:
                self._brand = QPixmap.fromImage(image.copy(x0, y0, x1-x0+1, y1-y0+1))
        except Exception as exc:
            log.warning("读取音乐按钮图案失败: %r", exc)

    # Inter covers Latin/numerals; Noto supplies CJK glyphs in the same line.
    # These bundled UI fonts do not replace the user's independent lyric font.
    FAMILIES = ("Inter", "Noto Sans SC", "Segoe UI Variable",
                "Microsoft YaHei UI", "Yu Gothic UI")

    def _make_font(self, px: int, weight: QFont.Weight = QFont.Normal) -> QFont:
        f = QFont()
        try:
            f.setFamilies(list(self.FAMILIES))
        except Exception:
            f.setFamily(self.FAMILIES[-1])
        f.setPixelSize(max(6, int(px)))
        f.setWeight(weight)
        strategy = QFont.PreferAntialias
        if self._uses_glass():
            strategy |= QFont.NoSubpixelAntialias
        f.setStyleStrategy(strategy)
        return f

    # ------------------------------------------------------------ 展开/收起
    def begin(self, w: int, h: int, *, prepared: bool = False) -> None:
        """Show the live panel at the same size and state as its last snapshot."""
        # 不再在展开时做"内容二次弹出"（用户反馈：展开完成后又跳两下）。
        # 抖动交给展开过程中的弹簧缩放，这里保持 1.0。
        self._content_e = 1.0
        # 展开截图中的文字已完全可见，真实面板接手时必须保持同一亮度。
        self._open_fade = 1.0
        self.resize(max(1, w), max(1, h))
        # Catch up while hidden. Changes since the last opening are not new
        # on-screen track switches and must not replay a cover flip.
        if not prepared:
            self.refresh()
            self._settle_cover()
        self._live = True
        self.show()
        self.raise_()
        if self.isVisible() and not self._timer.isActive():
            self._timer.start()

    def reset_content_anim(self) -> None:
        """展开抓图前调用：内容按最终状态渲染（避免二次弹出/进度条回抽）。"""
        self._content_e = 1.0
        self._open_fade = 1.0
        self._settle_cover()

    def _settle_cover(self) -> None:
        self._cover_fade = 1.0
        self._cover_prev = None
        self._cover_flip_start_scale = 1.0
        self._cover_flip_start_depth = 0.0

    def set_size(self, w: int, h: int) -> None:
        self.resize(max(1, w), max(1, h))

    def end(self) -> None:
        self._live = False
        self._reset_interaction()
        self.hide()

    def _reset_interaction(self) -> None:
        self._timer.stop()
        self._anim_timer.stop()
        self._cancel_drag()
        self._pressed = self._hover = ""
        self._bar_hover = self._bar_target = self._hover_p = 0.0
        self._btn_target.clear()
        self._btn_press.clear()
        self._button_hover.clear()
        self._settle_cover()

    def request_close(self) -> None:
        try:
            self.overlay._collapse_panel()
        except Exception as exc:
            log.debug("收起面板失败: %r", exc)

    # ------------------------------------------------------------ 数据
    def refresh(self) -> None:
        try:
            self._snap = self.overlay.engine.snapshot()
        except Exception as exc:
            log.debug("面板取快照失败: %r", exc)
            return
        self._sync_cover()
        # 换歌 -> 进度显示归零（否则会带着上一首的值"只增不减"）
        sid = getattr(self._snap, "song_id", None)
        track = sid or (getattr(self._snap, "name", ""), getattr(self._snap, "artist", ""))
        changed = track != getattr(self, "_disp_song", None)
        if changed:
            self._disp_song = track
            self._seek_serial += 1
            self._seek_hold = None
        if self._drag and (changed or not self._seekable()):
            self._cancel_drag()
        if self.isVisible():
            self._poll_cursor()
        # 播放中的逐帧绘制由岛的同一只时钟推进；状态轮询只处理内容变化。
        # 暂停且内容不变时，不要每 100ms 重画整张透明卡片。
        snap = self._snap
        paused_pos = round(self._pos_ms() / 1000.0, 2) if not self._playing_state() else None
        signature = (
            getattr(snap, "song_id", None), getattr(snap, "name", None),
            self._sub_text(snap), getattr(snap, "duration", None),
            self._playing_state(), paused_pos, getattr(snap, "position_ready", True), self._cover_token,
            CONFIG.get("window.panel_radius", 1.0),
            CONFIG.get("window.panel_bars", True),
            CONFIG.get("window.panel_progress", True),
            CONFIG.get("window.accent_color", "#FA5C5C"),
            self._uses_glass(), CONFIG.get("window.liquid_glass_strength", .55),
            CONFIG.get("window.liquid_glass_opacity", 1.0),
            CONFIG.get("window.liquid_glass_blur", .55),
            CONFIG.get("window.liquid_glass_tint", .08),
        )
        if signature != self._last_refresh_signature:
            self._last_refresh_signature = signature
            self.update()

    def _sync_cover(self) -> None:
        # The worker publishes bytes followed by a revision. Never cache old
        # bytes under a newer token or pair a new cover with an older title.
        engine = self.overlay.engine
        rev = getattr(engine, "cover_rev", 0)
        if rev and rev != getattr(self._snap, "cover_rev", rev):
            return
        try:
            data = getattr(engine, "cover", None)
        except Exception:
            return
        if rev != getattr(engine, "cover_rev", 0):
            return
        # 引擎每次更换封面都会递增版本号。按版本判断可省去每 100ms
        # 对整张图片复制并重新哈希；旧引擎没有版本号时才做字节哈希。
        token = ("rev", rev) if rev else (hash(bytes(data)) if data else None)
        if token == self._cover_token:
            return
        img = None
        if data and token != self._rejected_cover_token:
            from .image_decode import decode_image
            size = max(32, int(round(COVER_S * self._k * 2)))
            img = decode_image(bytes(data), max_side=size, square=True)
        if img is None or img.isNull():
            # Keep a short bridge for pending artwork, even if the first data
            # was corrupt. Repeated bad revisions cannot extend that bridge.
            self._rejected_cover_token = token
            now = time.monotonic()
            if self._missing_cover_at is None:
                self._missing_cover_at = now
            if self._cover is None or now - self._missing_cover_at >= .6:
                self._cover = None
                self._settle_cover()
                self._cover_token = token
                self.update()
            return
        self._rejected_cover_token = self._missing_cover_at = None
        self._cover_token = token
        new_pm = QPixmap.fromImage(img).scaled(
            size, size, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
        animate = self.isVisible() and not getattr(self.overlay, '_expand_anim', False)
        if animate and self._cover is not None and not self._cover.isNull():
            from .cover_flip import flip_pose
            progress = self._cover_fade
            old = self._cover_prev if progress < 0.5 else self._cover
            compression, depth = flip_pose(
                progress, getattr(self, '_cover_flip_direction', 1),
                getattr(self, '_cover_flip_start_scale', 1.),
                getattr(self, '_cover_flip_start_depth', 0.))
            self._cover_prev = old
            self._cover_flip_start_scale = max(0.015, compression)
            self._cover_flip_start_depth = depth
            direction = getattr(self._snap, 'transition_direction', 1)
            self._cover_flip_direction = -1 if direction < 0 else 1
            self._cover_flip_at = motion.now()
            burst = motion.burst_factor(self, 'cover', self._cover_flip_at)
            self._cover_flip_span = max(.08, float(CONFIG.get('window.cover_flip_ms', 520))
                                       / 1000 * motion.scale() * burst)
            self._cover_fade = 1.0 if CONFIG.get('window.animations_off', False) else 0.0
            if self._cover_fade < 1:
                self._start_anim()
            else:
                self._settle_cover()
        else:
            self._settle_cover()
        self._cover = new_pm

    def _pos_ms(self) -> float:
        """Show the shared media clock, including small corrections and backward seeks."""
        snap = self._snap
        if snap is None:
            return 0.0
        if self._seek_ms is not None:
            return float(self._seek_ms)
        sid = getattr(snap, 'song_id', None)
        engine = self.overlay.engine
        raw = None
        try:
            reader = getattr(engine, 'raw_position', None)
            position = reader(expected_song_id=sid) if reader is not None else engine.position()
            if position is not None:
                raw = float(position) * 1000.0
        except Exception:
            pass
        if raw is None:
            self._seek_hold = None
            return float(getattr(snap, 'raw_position', getattr(snap, 'position', 0.0))) * 1000.0
        if self._seek_hold is not None:
            hold_sid, hold_pos, hold_at = self._seek_hold
            elapsed = max(0.0, time.monotonic() - hold_at)
            # The client may already have played past the requested point by
            # the time its new slider sample reaches us.
            advanced = elapsed * 1000.0 if self._playing_state() else 0.0
            if sid == hold_sid and elapsed < 1.2 and not hold_pos - 100 <= raw <= hold_pos + advanced + 100:
                return hold_pos
            self._seek_hold = None
        return raw

    # ------------------------------------------------------------ 绘制
    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.TextAntialiasing, True)
        p.setRenderHint(QPainter.SmoothPixmapTransform, True)
        try:
            # 缩放取 min(宽比, 高比)：展开动画初期窗口又矮又窄，
            # 只按宽度算会把卡片上下裁掉（看起来从一条缝里长出来）。
            kx = max(0.03, (self.width() - 2 * PAD) / DW)
            ky = max(0.03, self.height() / DH)
            self._k = min(kx, ky)
            self._ox = max(0.0, (self.width() - DW * self._k) / 2.0)
            self._oy = max(0.0, (self.height() - DH * self._k) / 2.0)
            p.translate(self._ox, self._oy)
            snapshot = getattr(self, '_content_snapshot', False)
            if not snapshot:
                self._paint_card(p)
            if not snapshot and self._uses_glass():
                self._paint_glass_content_layer(p)
            else:
                self._paint_contents(p)
        except Exception as exc:
            log.info("面板绘制失败（跳过本帧）: %r", exc)
        finally:
            if p.isActive():
                p.end()

    def _card_path(self) -> QPainterPath:
        from .island import panel_path
        k = self._k
        return panel_path(QRectF(0, 0, DW * k, DH * k), panel_corner_radius(k))

    def _uses_glass(self) -> bool:
        active = getattr(self.overlay, '_liquid_glass_active', None)
        return bool(active and active())

    def _paint_contents(self, p: QPainter) -> None:
        p.setClipPath(self._card_path())
        self._paint_cover(p)
        self._paint_text(p)
        self._paint_spectrum(p)
        self._paint_progress(p)
        self._paint_buttons(p)

    def _paint_glass_content_layer(self, p: QPainter) -> None:
        # Draw glyphs and icons over the same transparent surface as snapshots.
        # Subpixel glyph blending against a moving backdrop causes a handoff flash.
        dpr = self.devicePixelRatioF()
        width, height = math.ceil(self.width() * dpr), math.ceil(self.height() * dpr)
        layer = getattr(self, '_glass_content_layer', None)
        if (layer is None or layer.width() != width or layer.height() != height
                or layer.devicePixelRatioF() != dpr):
            layer = QPixmap(width, height)
            layer.setDevicePixelRatio(dpr)
            self._glass_content_layer = layer
        layer.fill(Qt.transparent)
        with QPainter(layer) as contents:
            contents.setRenderHints(p.renderHints())
            contents.translate(self._ox, self._oy)
            self._paint_contents(contents)
        p.drawPixmap(QPointF(-self._ox, -self._oy), layer)

    def _paint_card(self, p: QPainter) -> None:
        path = self._card_path()
        if self._uses_glass():
            self.overlay._paint_liquid_glass(p, path, self.x() + self._ox, self.y() + self._oy)
            return
        p.setPen(Qt.NoPen)
        p.setBrush(C_BG)
        p.drawPath(path)
        from .background_contrast import stroke
        stroke(p, path, self.overlay, 1.0)
        if not getattr(self.overlay, '_suppress_contrast', False):
            self.overlay._contrast_sample_rect = path.boundingRect().translated(self.x() + self._ox, self.y() + self._oy)

    def _paint_cover(self, p: QPainter) -> None:
        k = self._k
        rect = QRectF(COVER_X * k, COVER_Y * k, COVER_S * k, COVER_S * k)
        p.save()
        if self._cover_fade < 1.0:
            from .cover_flip import apply_flip_pose, flip_pose
            apply_flip_pose(p, rect, flip_pose(
                self._cover_fade, getattr(self, '_cover_flip_direction', 1),
                getattr(self, '_cover_flip_start_scale', 1.),
                getattr(self, '_cover_flip_start_depth', 0.)))
        from .continuous_corners import continuous_rounded_path
        path = continuous_rounded_path(rect, COVER_R * k)
        p.save()
        p.setPen(Qt.NoPen)
        p.setBrush(C_COVER_BG)
        p.drawPath(path)
        def draw_cover(pm, opacity):
            if pm is None or pm.isNull():
                return
            p.save()
            p.setOpacity(opacity)
            r = max(rect.width() / pm.width(), rect.height() / pm.height())
            w, h = pm.width() * r, pm.height() * r
            p.drawPixmap(QRectF(rect.center().x() - w / 2,
                                rect.center().y() - h / 2, w, h),
                         pm, QRectF(pm.rect()))
            p.restore()

        p.setClipPath(path, Qt.IntersectClip)
        if self._cover_fade < 1.0 and self._cover_prev is not None:
            draw_cover(self._cover_prev if self._cover_fade < .5 else self._cover, 1.0)
        else:
            draw_cover(self._cover, 1.0)
        p.restore()

        p.restore()

    def _paint_text(self, p: QPainter) -> None:
        k = self._k
        snap = self._snap
        title = (getattr(snap, "name", "") or "") if snap else ""
        if not title:
            title = "暂无播放歌曲"
        sub = self._sub_text(snap)
        max_w = SONG_W * k
        # 内容出现动效：轻微上移 + 淡入（只有内容动，边框不动）
        ce = float(getattr(self, "_content_e", 1.0))
        dy = (1.0 - ce) * 8.0 * k
        fade = (0.25 + 0.75 * ce) * float(getattr(self, "_open_fade", 1.0))

        # A changing lyric invalidates only its own row, never the long title.
        # Use a baseline so a negative left bearing doesn't clip the first glyph.
        context = self._type_context(p)
        for text, size, center, weight, color, glow in (
            (title, TITLE_SIZE, SONG_TOP + TITLE_LH / 2, QFont.DemiBold, C_TITLE, 1.0),
            (sub, ARTIST_SIZE, SONG_TOP + TITLE_LH + ARTIST_LH / 2, QFont.Normal, C_ARTIST, .5),
        ):
            key = (context, text)
            row = self._text_layouts.get(size)
            if row is None or row[0] != key:
                font = self._make_font(round(size * k), weight)
                p.setFont(font)
                metrics = p.fontMetrics()
                line = metrics.elidedText(text, Qt.ElideRight, int(max_w))
                baseline = center * k + (metrics.ascent() - metrics.descent()) / 2
                bounds = QRectF(metrics.boundingRect(line)).adjusted(-2, -2, 2, 2)
                row = self._text_layouts[size] = (key, font, line, baseline, bounds)
            _, font, line, baseline, bounds = row
            origin = QPointF(SONG_X * k, baseline + dy)
            p.setFont(font)
            p.setPen(color)
            p.save()
            self._snapshot_text_backing(p, bounds.translated(origin))
            p.setOpacity(min(1.0, fade))
            self._paint_text_glow(p, line, font, origin, glow)
            p.drawText(origin, line)
            p.restore()

    def _type_context(self, p: QPainter) -> tuple:
        device = p.device()
        return (self._k, self._uses_glass(), device.devicePixelRatioF(),
                device.logicalDpiX(), device.logicalDpiY())

    def _paint_text_glow(self, p: QPainter, text: str, font: QFont,
                         origin: QPointF, strength: float) -> None:
        if not text:
            return
        transform = p.deviceTransform()
        dpr = max(0.001, math.hypot(transform.m11(), transform.m12()))
        key = (text, font.key(), dpr)
        cached = self._text_glow_cache.pop(key, None)
        if cached is None:
            # Build only when text/font/DPI changes. Stroking every glyph every
            # frame costs an entire frame budget on long mixed-language lines.
            metrics = QFontMetricsF(font, p.device())
            bounds = metrics.boundingRect(text)
            # Missing-font platforms can return a sentinel ink origin. Retain
            # negative bearings for real fonts, but keep a valid baseline box
            # for fallback glyphs so the halo stays behind the visible text.
            if (not -metrics.height() <= bounds.left() <= metrics.height()
                    or not -2 * metrics.height() <= bounds.top() <= 0):
                bounds = QRectF(0, -metrics.ascent(), metrics.horizontalAdvance(text), metrics.height())
            padding = 3.0 / dpr
            offset = QPointF(math.floor((bounds.left()-padding)*dpr) / dpr,
                             math.floor((bounds.top()-padding)*dpr) / dpr)
            width = max(1, math.ceil((bounds.right()+padding-offset.x())*dpr))
            height = max(1, math.ceil((bounds.bottom()+padding-offset.y())*dpr))
            image = QImage(width, height, QImage.Format_ARGB32_Premultiplied)
            image.setDevicePixelRatio(dpr)
            image.fill(Qt.transparent)
            with QPainter(image) as ink:
                ink.setRenderHint(QPainter.TextAntialiasing)
                ink.setFont(font)
                ink.setPen(Qt.white)
                ink.drawText(-offset, text)
            small = image.scaled(max(1, width//2), max(1, height//2),
                                 Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
            halo = small.scaled(width, height, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
            halo.setDevicePixelRatio(dpr)
            cached = (QPixmap.fromImage(halo), offset)
            if len(self._text_glow_cache) >= 8:
                self._text_glow_cache.pop(next(iter(self._text_glow_cache)))
        self._text_glow_cache[key] = cached
        p.save()
        p.setOpacity(p.opacity() * .20 * strength)
        p.drawPixmap(origin + cached[1], cached[0])
        p.restore()

    def _snapshot_text_backing(self, p: QPainter, rect: QRectF) -> None:
        # ClearType differs on a transparent device. Keep a black backing only
        # behind the glyphs, away from the outer edge painted by the transition.
        if (getattr(self, '_content_snapshot', False) and not rect.isEmpty()
                and not self._uses_glass()):
            p.save()
            p.setCompositionMode(QPainter.CompositionMode_DestinationOver)
            p.setOpacity(1.0)
            p.fillRect(rect, C_BG)
            p.restore()

    def _sub_text(self, snap) -> str:
        if snap is None:
            return ""
        try:
            idx = int(getattr(snap, "index", -1))
            lines = getattr(snap, "lines", ()) or ()
            if 0 <= idx < len(lines):
                txt = (lines[idx][1] or "").strip()
                if txt:
                    return txt
        except Exception as exc:
            log.debug("忽略异常（quick_panel）: %r", exc)
        return (getattr(snap, "artist", "") or "").strip()

    def _paint_spectrum(self, p: QPainter) -> None:
        """Use the island's live levels and palette with evenly spaced round bars."""
        if not bool(CONFIG.get("window.panel_bars", True)):
            return
        from . import island as _island
        k = self._k

        try:
            n = max(3, int(self.overlay._bar_count()))
        except Exception:
            n = 6
        levels = self._levels_n(n)
        # Keep the group width fixed and retain a gap even with 16 bands.
        bar_w = SPEC_W * k / (n + (n - 1) * SPEC_GAP_RATIO)
        gap = bar_w * SPEC_GAP_RATIO
        hi = max(bar_w, SPEC_MAX_H * k)
        heights = [bar_w + (hi - bar_w) * v for v in levels]
        accent = None
        color2 = None
        try:
            cache = self.overlay._island_cache()
            accent = cache.get("bar_color")
            color2 = cache.get("bar_color2")
        except Exception as exc:
            log.debug("取岛配色失败: %r", exc)
        if accent is None:
            try:
                accent = QColor(CONFIG.get("window.accent_color", "#FA5C5C"))
            except Exception:
                accent = QColor("#FA5C5C")
        if color2 is None:
            color2 = accent.darker(135)
        right, center = SPEC_RIGHT * k, SPEC_CENTER_Y * k
        colors_for = getattr(self.overlay, '_bar_colors_for', None)
        if colors_for is not None:
            area = QRectF(right - SPEC_W * k + self._ox,
                          center - hi / 2.0 + self._oy, SPEC_W * k, hi)
            accent, color2 = colors_for(accent, color2, area,
                                       snapshot=getattr(self, '_content_snapshot', False))
        _island.paint_bars(
            p, right, center, heights, accent,
            scale=1.0, bar_w=bar_w, gap=gap,
            color2=color2, corner_ratio=0.50)

    def _levels_n(self, n: int) -> list[float]:
        """把包络重采样成 n 根（和岛里取法一致）。"""
        env = getattr(self.overlay, "_band_env", None)
        vals = list(getattr(env, "values", []) or [])
        if not vals:
            return [0.0] * n
        out = []
        for i in range(n):
            a = int(i * len(vals) / n)
            b = max(a + 1, int((i + 1) * len(vals) / n))
            out.append(max(0.0, min(1.0, max(vals[a:b]))))
        return out

    def _levels(self) -> list[float]:
        env = getattr(self.overlay, "_band_env", None)
        vals = list(getattr(env, "values", []) or [])
        if not vals:
            return [0.4] * 12
        out = []
        for i in range(12):
            a = int(i * len(vals) / 12)
            b = max(a + 1, int((i + 1) * len(vals) / 12))
            out.append(max(0.06, min(1.0, max(vals[a:b]))))
        return out

    def _bar_rect(self) -> QRectF:
        """设计坐标（绘制用）。鼠标命中见 _hit_bar。"""
        k = self._k
        return QRectF(BAR_X * k, BAR_Y * k, BAR_W * k, BAR_H * k)

    def _bar_rect_win(self) -> QRectF:
        """窗口坐标（鼠标用）。"""
        r = self._bar_rect()
        return r.translated(self._ox, self._oy)

    def _paint_progress(self, p: QPainter) -> None:
        if not bool(CONFIG.get("window.panel_progress", True)):
            return
        k = self._k
        dur = float(getattr(self._snap, "duration", 0.0) or 0.0) * 1000.0
        known = getattr(self._snap, "position_ready", True) or self._bar_drag or self._seek_ms is not None
        pos = min(dur, self._pos_ms()) if dur > 0 and known else 0.0
        # The media clock already interpolates playback between observations.
        ratio = max(0.0, min(1.0, pos / dur)) if dur > 0 else 0.0

        bar = self._bar_rect()
        # 悬停/拖动时轻微变粗（1.0 -> 1.28），圆点同时放大
        grow = 1.0 + 0.28 * self._bar_hover
        if grow > 1.001:
            nh = bar.height() * grow
            bar = QRectF(bar.x(), bar.center().y() - nh / 2.0, bar.width(), nh)
        # 两端是**完整半圆**（半径 = 高度/2），中间是**直的**：
        # 网页用 linear-gradient 做硬切换，所以填充的右边界是一条竖线，
        # 不是一个圆头 —— 之前用两个圆角矩形叠，看起来就是"中间鼓一个圆"。
        r = bar.height() / 2.0
        path = QPainterPath()
        path.addRoundedRect(bar, r, r)
        p.save()
        p.setClipPath(path, Qt.IntersectClip)
        p.setPen(Qt.NoPen)
        p.fillPath(path, C_TRACK)
        if ratio > 0:
            p.fillRect(QRectF(bar.left(), bar.top(),
                              bar.width() * ratio, bar.height()), C_TITLE)
        p.restore()

        # 拖动/悬停时在填充末端显示圆点（苹果那种"抓手"）
        knob = max(self._bar_hover, 1.0 if self._bar_drag else 0.0)
        if knob > 0.05 and dur > 0:
            kr = bar.height() * 0.95 * knob
            kx = bar.left() + bar.width() * ratio
            p.save()
            p.setPen(Qt.NoPen)
            p.setBrush(C_TITLE)
            p.drawEllipse(QPointF(kx, bar.center().y()), kr, kr)
            p.restore()

        # Fit the track's longest possible label once by digit count. Using
        # duration keeps the size stable as seconds and remaining minutes tick.
        longest_time = '-' + _fmt(dur)
        key = (self._type_context(p), longest_time)
        if self._time_font is None or self._time_font[0] != key:
            f = self._make_font(round(TIME_SIZE * k))
            f.setFeature(QFont.Tag.fromString('tnum'), 1)
            while (f.pixelSize() > 6 and
                   QFontMetricsF(f, p.device()).horizontalAdvance(longest_time) > TIME_W * k):
                f.setPixelSize(f.pixelSize() - 1)
            self._time_font = (key, f)
        p.setFont(self._time_font[1])
        p.setPen(C_SUB)
        ty, th = TIME_TOP * k, 42.0 * k
        left_time = QRectF(TIME_LEFT_X * k, ty, TIME_W * k, th)
        right_time = QRectF(TIME_RIGHT_X * k, ty, TIME_W * k, th)
        self._snapshot_text_backing(p, left_time)
        self._snapshot_text_backing(p, right_time)
        p.drawText(left_time,
                   Qt.AlignCenter, _fmt(pos) if known else "–:––")
        p.drawText(right_time,
                   Qt.AlignCenter, "-" + _fmt(max(0.0, dur - pos)) if known else "–:––")

    # -- 图标 ------------------------------------------------------
    def _paint_buttons(self, p: QPainter) -> None:
        k = self._k
        for i, name in enumerate(BTN_NAMES):
            self._buttons[name] = QRectF(BTN_X[i] * k, BTN_TOP * k,
                                         BTN_W * k, BTN_H * k)
        playing = self._playing_state()
        def col(name: str) -> QColor:
            return C_SIDE if name in ("netease", "settings") else C_TITLE

        boost = 1.0
        def press(name: str) -> float:
            # 按下缩小 + 悬停微微放大（两者都平滑，用同一套进度值）
            k = 1.0 - 0.06 * self._btn_press.get(name, 0.0)
            return k + 0.025 * self._button_hover.get(name, 0.0)

        icon_size = 68.0 * k * boost
        # Both side controls use visible artwork bounds, not source-image padding.
        self._draw_brand(p, self._buttons["netease"].center(),
                         icon_size * (74.0 / 80.0) * press("netease"), col("netease"))
        self._draw_skip(p, self._buttons["prev"], col("prev"), -1,
                        boost * press("prev"))
        if playing:
            self._draw_pause(p, self._buttons["toggle"], col("toggle"),
                         boost * press("toggle"))
        else:
            self._draw_play(p, self._buttons["toggle"], col("toggle"),
                        boost * press("toggle"))
        self._draw_skip(p, self._buttons["next"], col("next"), +1,
                        boost * press("next"))
        self._draw_gear(p, self._buttons["settings"].center(),
                        icon_size * press("settings"), col("settings"))

    @staticmethod
    def _paint_glow(p: QPainter, path: QPainterPath, strength: float = 1.0) -> None:
        # Draw only a faint outer halo, then let the caller paint the crisp core.
        # Physical-pixel widths keep the bloom subtle at every display scaling.
        transform = p.deviceTransform()
        pixel_scale = max(0.001, math.hypot(transform.m11(), transform.m12()))
        for width, alpha in ((4.0, 6), (2.2, 14)):
            pen = QPen(QColor(255, 255, 255, round(alpha * strength)), width / pixel_scale,
                       Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
            p.strokePath(path, pen)

    @staticmethod
    def _paint_control_path(p: QPainter, path: QPainterPath, color: QColor,
                            glow: bool = False) -> None:
        if glow:
            QuickPanel._paint_glow(p, path)
        p.fillPath(path, color)

    def _draw_brand(self, p: QPainter, c: QPointF, size: float, color: QColor) -> None:
        if self._brand is None or self._brand.isNull():
            return
        source = QRectF(self._brand.rect())
        scale = size / max(source.width(), source.height())
        w, h = source.width() * scale, source.height() * scale
        p.save()
        p.setRenderHint(QPainter.SmoothPixmapTransform, True)
        p.drawPixmap(QRectF(c.x() - w / 2, c.y() - h / 2, w, h), self._brand, source)
        p.restore()

    @staticmethod
    @lru_cache(maxsize=1)
    def _skip_path() -> QPainterPath:
        """viewBox 106x100 的圆角三角路径（网页 SVG 原样）。"""
        path = QPainterPath()
        path.moveTo(0, 27)
        path.quadTo(0, 17, 9, 22)
        path.lineTo(48, 44)
        path.quadTo(59, 50, 48, 56)
        path.lineTo(9, 78)
        path.quadTo(0, 83, 0, 73)
        path.closeSubpath()
        path.moveTo(53, 27)
        path.quadTo(53, 17, 62, 22)
        path.lineTo(101, 44)
        path.quadTo(112, 50, 101, 56)
        path.lineTo(62, 78)
        path.quadTo(53, 83, 53, 73)
        path.closeSubpath()
        return path

    def _draw_skip(self, p: QPainter, box: QRectF, col: QColor, d: int, boost: float = 1.0) -> None:
        s = box.width() / 106.0 * boost
        p.save()
        path = self._skip_path()
        p.translate(box.center())
        p.scale(d * s, s)
        p.translate(-path.boundingRect().center())
        self._paint_control_path(p, path, col, glow=True)
        p.restore()

    def _draw_pause(self, p: QPainter, box: QRectF, col: QColor, boost: float = 1.0) -> None:
        s = box.height() / 100.0 * boost
        w = 75.0 * s
        x0 = box.center().x() - w / 2
        y0 = box.center().y() - 50.0 * s
        p.save()
        path = QPainterPath()
        path.addRoundedRect(QRectF(x0, y0, 30 * s, 100 * s), 8 * s, 8 * s)
        path.addRoundedRect(QRectF(x0 + 45 * s, y0, 30 * s, 100 * s), 8 * s, 8 * s)
        self._paint_control_path(p, path, col, glow=True)
        p.restore()

    def _draw_play(self, p: QPainter, box: QRectF, col: QColor, boost: float = 1.0) -> None:
        s = box.height() / 110.0 * boost
        path = QPainterPath()
        path.moveTo(19, 7)
        path.quadTo(19, 1, 25, 4)
        path.lineTo(85, 50)
        path.quadTo(90, 54, 85, 58)
        path.lineTo(25, 104)
        path.quadTo(19, 107, 19, 100)
        path.closeSubpath()
        p.save()
        p.translate(box.center())
        p.scale(s, s)
        p.translate(-45.0, -55.0)
        self._paint_control_path(p, path, col, glow=True)
        p.restore()

    @staticmethod
    @lru_cache(maxsize=1)
    def _gear_path() -> QPainterPath:
        # Merge the original teeth and rings once. A single fill avoids darker
        # seams from overlapping antialiased primitives at small screen sizes.
        path = QPainterPath()
        for i in range(12):
            tooth = QPainterPath()
            tooth.addRoundedRect(QRectF(-5, -37, 10, 15), 2, 2)
            path = path.united(QTransform().rotate(i * 30.0).map(tooth))
        for radius, width in ((25.0, 9.0), (14.0, 5.0)):
            circle = QPainterPath()
            circle.addEllipse(QPointF(), radius, radius)
            stroke = QPainterPathStroker()
            stroke.setWidth(width)
            path = path.united(stroke.createStroke(circle))
        return path

    def _draw_gear(self, p: QPainter, c: QPointF, size: float, col: QColor) -> None:
        p.save()
        p.translate(c)
        p.scale(size / 80.0, size / 80.0)
        self._paint_control_path(p, self._gear_path(), col)
        p.restore()

    # ------------------------------------------------------------ 交互
    def _poll_cursor(self) -> None:
        """用光标位置更新悬停状态。

        Qt 在非激活/工具窗口里不一定稳定派发 mouseMove，
        靠 100ms 的刷新定时器轮询更可靠（不然悬停动画永远不触发）。
        """
        try:
            from PySide6.QtGui import QCursor
            gp = self.mapFromGlobal(QCursor.pos())
            pt = QPointF(gp)
            inside = self.rect().contains(gp)
            over_bar = inside and self._hit_bar(pt)
            target = 1.0 if (over_bar or self._bar_drag) else 0.0
            if abs(target - self._bar_target) > 1e-6:
                self._bar_target = target
                self._start_anim()
            hit = self._hit(pt) if inside else ""
            if hit != self._hover:
                self._hover = hit
                self._start_anim()
                self.update()
        except Exception as exc:
            log.debug("轮询光标失败: %r", exc)

    def _seekable(self) -> bool:
        duration = getattr(self._snap, "duration", 0.) or 0.
        return duration > 0 and math.isfinite(duration) and bool(CONFIG.get("window.panel_progress", True))

    def _hit_bar(self, pt: QPointF) -> bool:
        """鼠标是否落在进度条（含上下 14px 余量）上。"""
        if not self._seekable():
            return False
        bar = self._bar_rect_win()
        return bar.adjusted(0, -14 * self._k, 0, 14 * self._k).contains(pt)

    def _hit(self, pt: QPointF) -> str:
        local = QPointF(pt.x() - self._ox, pt.y() - self._oy)
        for name, rect in self._buttons.items():
            if rect.contains(local):
                return name
        return ""

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() != Qt.LeftButton:
            return
        pt = event.position()
        name = self._hit(pt)
        if name:
            self._pressed = name
            self._btn_target[name] = 1.0     # 按下：缩小 + 回弹动画
            self._start_anim()
            self.update()
            return
        if self._hit_bar(pt):
            self._drag = True
            self._bar_drag = True
            self._drag_timer.start()
            self._bar_target = 1.0
            self._start_anim()
            self._seek_to(pt.x())
            self.update()

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        pt = event.position()
        if self._drag:
            if self._seek_to(pt.x()):
                self.update()
            return
        hit = self._hit(pt)
        if hit != self._hover:
            self._hover = hit
            self._start_anim()
            self.update()
        over_bar = self._hit_bar(pt)
        target = 1.0 if (over_bar or self._bar_drag) else 0.0
        if abs(target - self._bar_target) > 1e-6:
            self._bar_target = target
            self._start_anim()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if event.button() != Qt.LeftButton:
            return
        if self._drag:
            self._seek_to(event.position().x())
            self._drag = False
            self._bar_drag = False
            self._drag_timer.stop()
            self._bar_target = 1.0 if self._hit_bar(event.position()) else 0.0
            self._start_anim()
            self._commit_seek()
            return
        name = self._hit(event.position())
        pressed = self._release_pressed_button()
        if pressed and name == pressed:
            # Very short taps can start and finish between two paint ticks.
            # Give only successful taps a small release from the pressed pose.
            if not motion.animations_off():
                self._btn_press[name] = max(.38, self._btn_press.get(name, 0.0))
            self._activate(name)
        self.update()

    def _release_pressed_button(self) -> str:
        pressed, self._pressed = self._pressed, ""
        if pressed:
            self._btn_target[pressed] = 0.0
            self._start_anim()
        return pressed

    def _cancel_drag(self) -> None:
        self._drag = self._bar_drag = False
        self._seek_ms = None
        self._drag_timer.stop()

    def event(self, event) -> bool:
        if event.type() == QEvent.UngrabMouse:
            self._release_pressed_button()
            if self._drag:
                self._cancel_drag()
                self._bar_target = 0.0
                self._start_anim()
        return super().event(event)

    def hideEvent(self, event) -> None:  # noqa: N802
        # The overlay hides the child as soon as its collapse snapshot is
        # taken, potentially long before end() or a reversal back into begin().
        self._reset_interaction()
        super().hideEvent(event)

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if self._live:
            self._timer.start()

    def leaveEvent(self, event) -> None:  # noqa: N802
        if not self.isVisible():
            return
        if self._hover:
            self._hover = ""
        if not self._bar_drag:
            self._bar_target = 0.0
            self._start_anim()
        self.update()

    def contextMenuEvent(self, event) -> None:  # noqa: N802
        """在卡片上再右键一次 = 收起。"""
        self.request_close()
        event.accept()

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if event.key() == Qt.Key_Escape:
            self.request_close()
            return
        super().keyPressEvent(event)

    # ------------------------------------------------------------ 动作
    def _activate(self, name: str) -> None:
        """Delegate playback actions to the engine's command queue."""
        if name == "settings":
            self.request_close()
            try:
                self.overlay.request_settings.emit()
            except Exception as exc:
                log.info("打开设置失败: %r", exc)
            return
        if name == "netease":
            self._open_netease()
            self.update()
            return

        if name == "toggle":
            self.overlay.engine.toggle_play(origin="panel")
            self.refresh()
            return
        if name == "prev":
            self.overlay.engine.prev_track()
        elif name == "next":
            self.overlay.engine.next_track()
        # The live timer already follows asynchronous track changes. Scheduling
        # an additional refresh per click also woke the panel after collapse.

    def _playing_state(self) -> bool:
        """面板当前显示成"播放中"还是"暂停中"。"""
        return bool(getattr(self._snap, "is_playing", False)) if self._snap else False

    def _open_netease(self) -> None:
        self.overlay.request_open_client.emit()

    def _seek_to(self, x: float) -> bool:
        bar = self._bar_rect_win()
        dur = float(getattr(self._snap, "duration", 0.0) or 0.0) * 1000.0
        if not math.isfinite(dur) or dur <= 0 or bar.width() <= 0:
            return False
        ratio = max(0.0, min(1.0, (x - bar.left()) / bar.width()))
        preview = ratio * dur
        if self._seek_ms == preview:
            return False
        self._seek_ms = preview
        return True

    def _commit_seek(self) -> None:
        pos = self._seek_ms
        self._seek_ms = None
        if pos is None or not self._seekable():
            self.update()
            return
        # **松手后先保持预览值**，直到引擎位置追上（或超时 1.2 秒）。
        # 直接清空的话，下一帧会读回旧位置 -> 进度条先弹回去再跳过来。
        song_id = getattr(self._snap, 'song_id', None)
        duration = float(getattr(self._snap, 'duration', 0.0) or 0.0)
        engine = self.overlay.engine
        # Without a published song ID the displayed title and artist are the
        # only identity. The engine can already be resolving the next song.
        display_track = (getattr(self._snap, 'name', ''), getattr(self._snap, 'artist', ''))
        title, artist = (getattr(engine, '_client_track', None) if song_id else None) or display_track
        self._seek_serial += 1
        serial = self._seek_serial
        token = engine.begin_panel_seek(song_id, *display_track)
        if token is None:
            self._finish_seek_preview(serial, False)
            return
        self._seek_hold = (song_id, float(pos), time.monotonic())
        owner = weakref.ref(self)
        cancel = getattr(engine, "cancel_panel_seek", None)

        def send_seek():
            confirmed = False
            try:
                if not engine.panel_seek_current(token):
                    return
                from ..netease_seek import seek_with_receipt
                receipt = seek_with_receipt(title, artist, song_id, pos / 1000.0, duration)
                if receipt is not None:
                    confirmed = engine.apply_confirmed_seek(
                        token, receipt.position, receipt.observed_at, playing=receipt.playing)
            except Exception as exc:
                log.info("跳转失败: %r", exc)
            finally:
                if not confirmed and cancel is not None:
                    cancel(token)
            # The network receipt can outlive the native child during shutdown.
            # A queued command must not keep the panel alive or retry a deleted signal.
            panel = owner()
            if panel is not None and isValid(panel):
                try:
                    panel._seek_finished.emit(serial, confirmed)
                except RuntimeError:
                    if isValid(panel):
                        raise

        if not engine._commands.submit(send_seek, replace_key=('panel-seek', song_id)):
            if cancel is not None:
                cancel(token)
            self._finish_seek_preview(serial, False)
        self.update()

    @Slot(int, bool)
    def _finish_seek_preview(self, serial: int, confirmed: bool) -> None:
        if serial == self._seek_serial:
            self._seek_hold = None
            if confirmed and self.isVisible():
                # The expanded subtitle is drawn from _snap. Refresh it on the
                # GUI thread in the same update that releases the seek preview.
                self.refresh()
            if not confirmed and self.isVisible():
                point = self.mapToGlobal(self._bar_rect_win().center().toPoint())
                QToolTip.showText(point, '未能确认跳转，可在网易云内拖动进度条。', self,
                                  msecShowTime=1800)
            self.update()
