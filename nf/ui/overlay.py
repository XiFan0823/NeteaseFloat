"""悬浮窗主界面。

窗口构成
--------
    ┌──────┐  歌名 · 1:09 / 2:18
    │ 封面 │  当前歌词（强调色高亮，切换有动画）
    └──────┘  下一句歌词（淡色预览）

设计要点
--------
* **逐像素透明背景**，背景层有独立不透明度，与整窗不透明度分开控制。
* **整体缩放**：窗口宽高、封面、字号、圆角、行距都按 `window.scale` 等比缩放，
  所以放大窗口时看起来是"整个窗被拉大"，而不是只多出空白。
* **歌词切换动画**：旧行淡出上滑、新行淡入上滑，只在动画期间重绘。
* **按需重绘**：歌词行没变、进度文本没变就不重画。

尺寸约定
--------
下面所有 BASE_* 常量都是「缩放 100% 时」的像素值。
真正使用时一律经 _s() / _fs() 换算，不要直接使用常量。
"""
from __future__ import annotations

import logging
import math
import os
from collections import deque
from pathlib import Path
from queue import Empty, SimpleQueue
import threading
import time

from PySide6.QtCore import (QAbstractAnimation, QEasingCurve, QObject, QPoint, QPointF,
                            QRect, QRectF, Qt, QTimer, QVariantAnimation, Signal)
from PySide6.QtGui import (QBitmap, QColor, QFont, QFontDatabase, QFontMetrics, QGuiApplication, QImage,
                           QLinearGradient, QMouseEvent, QPainter, QPainterPath, QPixmap,
                           QTransform, QRegion)
from PySide6.QtWidgets import (QGraphicsOpacityEffect, QMenu, QPushButton,
                               QWidget)

from .. import win32_api
from ..config import CONFIG
from ..latest_work import LatestWork
from . import icons, island, motion, widgets
from .lyric_window import LyricWindow
from .styles import overlay_style, overlay_text_cfg, style_enabled, style_text_cfg
from .sync_engine import Snapshot, State, SyncEngine


# ------------------------------------------------------------------ 形态辅助
#
# 用户要求把应用拆成"按功能划分的组件"，其中**卡片（悬浮窗）与灵动岛是两个
# 独立组件**：各有开关、互不排斥（两个都开就同时显示两个窗口），
# 而且"每个形态里的文字和歌词要可以单独设置"。
#
# 于是每个 overlay 实例用 `_own_style` 记住自己是哪个形态，下面三个小函数
# 就是"按自己的形态取配置"的统一入口（替掉了原先散落各处的
# `CONFIG.get("window.style")` / `window.show_text` / `window.lyric_size`）。
# 写成模块级函数而不是方法，是为了让绘制热点路径少一层属性查找。
def _style_is(win, want: str) -> bool:
    """该窗口是不是指定形态。"""
    return overlay_style(win) == want


def _style_is_island(win) -> bool:
    """该窗口是不是灵动岛（最高频的一个判断，单独包一层）。"""
    return overlay_style(win) == "island"


def _text_cfg(win) -> dict:
    """该窗口要用的"文字 / 歌词"配置（没单独设过就回落共享值）。"""
    return overlay_text_cfg(win)


def _on(key: str, default: bool = True) -> bool:
    """读一个组件开关。

    存在的意义：让"组件的开关"在绘制代码里**一眼可辨**，
    并且**永远有默认值**（旧配置里没有这个键时按 `default` 走，
    所以升级后行为不变）。设置界面首页的每张卡片都对应一个这样的键。
    """
    try:
        return bool(CONFIG.get(key, default))
    except Exception:
        return default

log = logging.getLogger(__name__)
# 展开面板的设计常量（和 quick_panel.py 保持一致）
PANEL_DW = 1096.0
PANEL_DH = 500.0
PANEL_PAD = 0.0


# 换歌空档里用"上一首最后一句"顶住的**时间窗口**（秒）。
#
# 为什么用时间而不是"用一次就清"的标志：那种标志在第一帧就被消费掉，
# 第二帧起空档就没东西顶了，歌词窗一看两行全空就把内容清掉 ——
# 中间断开（实测 2 帧空白）。用户要求过"上一首最后一句直接滚到
# 下一首第一句，中间不要断"，所以这段时间里要**一直**顶着。
# 0.6s 足够覆盖"取歌词"的耗时（实测多在 5~500ms），
# 又不会在真的没歌词时把旧句子留太久。
_HANDOVER_HOLD_S = 0.6
_UI_SAMPLE_MS = 60
_MEDIA_CLOCK_QUANTUM = time.get_clock_info('monotonic').resolution

# ---- 基准尺寸（缩放 100% 时的像素值）----
BASE_W = 340           # 窗口基准宽
BASE_PAD = 10          # 窗口内边距（**四边相同**）
BASE_COVER = 62        # 封面边长
# 窗口基准高 = 封面 + 上下内边距 × 2。
# 这样封面到上、下、左、右四条边的距离完全相等。
# 早先写成 76（= 62 + 7×2），上下只有 7px 而左右 10px，封面看起来偏下。
BASE_H = BASE_COVER + BASE_PAD * 2      # = 82
BASE_GAP = 9           # 封面与文字之间的间距
BASE_BTN = 20          # 控制按钮边长
BASE_COVER_RADIUS = 7  # 封面圆角

def _pick_cjk_font() -> str:
    """挑一个系统里存在的中文字体。"""
    prefer = ["Microsoft YaHei UI", "Microsoft YaHei", "微软雅黑",
              "PingFang SC", "Source Han Sans SC", "Noto Sans CJK SC",
              "SimHei", "SimSun"]
    try:
        families = set(QFontDatabase.families())
        for p in prefer:
            if p in families:
                return p
    except Exception as exc:
        log.debug("忽略异常（overlay）: %r", exc)
    return "Microsoft YaHei"


def _overlay_font_family() -> str:
    family = str(CONFIG.get('window.font_family') or '')
    if family != 'Resource Han Rounded CN':
        return family or _pick_cjk_font()

    app = QGuiApplication.instance()
    app_data = os.environ.get('LOCALAPPDATA')
    if app_data and app is not None and not app.property('resourceHanRoundedLoaded'):
        # Register both faces in Qt as application fonts. Qt restores these
        # when the system font database is rebuilt after a display change.
        folder = Path(app_data) / 'Microsoft' / 'Windows' / 'Fonts'
        loaded = []
        for weight in ('Regular', 'Bold'):
            face = folder / f'ResourceHanRoundedCN-{weight}.ttf'
            font_id = QFontDatabase.addApplicationFont(str(face))
            if font_id >= 0:
                loaded.append(font_id)
        if len(loaded) == 2:
            app.setProperty('resourceHanRoundedLoaded', True)
        else:
            for font_id in loaded:
                QFontDatabase.removeApplicationFont(font_id)
            log.debug('无法直接加载资源圆体的常规和粗体，使用系统字体匹配')
    return family


def _fmt_time(seconds: float) -> str:
    seconds = max(0, int(seconds))
    return f"{seconds // 60}:{seconds % 60:02d}"


class _PollChanged(QObject):
    """一个只用来发信号的隐藏 QObject（后台轮询 -> 主线程）。

    为什么不直接在 `Overlay` 上定义信号：`_poll` 的 worker 线程
    可能在窗口析构过程中才回来，那时往 `Overlay` 发信号不安全。
    用一个**不依赖窗口生命周期**的轻量对象更稳妥，语义也更清楚
    （它只负责"轮询发现变化了"这一件事）。
    """
    fired = Signal()


class _SpectrumOpened(QObject):
    """音频接口探测结果从工作线程送回界面线程。"""
    fired = Signal(object, bool)


class IconButton(QPushButton):
    """无背景图标按钮，悬停高亮。"""

    def __init__(self, svg: str, tip: str = "", size: int = BASE_BTN,
                 icon_size: int = 13, parent=None):
        super().__init__(parent)
        self._svg = svg
        self._icon_size = icon_size
        self.setFixedSize(size, size)
        self.setCursor(Qt.PointingHandCursor)
        self.setToolTip(tip)
        self.setFlat(True)
        # **不要焦点**：快速点暂停时按钮会拿到焦点，Qt 会画一圈白色焦点框，
        # 在胶囊外面的透明区域看就是一个"白色小圆环"。
        self.setFocusPolicy(Qt.NoFocus)
        self.setStyleSheet(
            "QPushButton { border: none; background: transparent; outline: none; }"
            "QPushButton:focus { border: none; outline: none; }"
            "QPushButton:hover { background: rgba(255,255,255,45); border-radius: 5px; }"
            "QPushButton:pressed { background: rgba(255,255,255,75); border-radius: 5px; }"
        )
        self.set_icon_color("#FFFFFF")

        # "持续没在播放"的起始时刻（0 = 当前在播放或还没开始计时）。
        # 与 window.blank_after_idle_ms 配合：超过阈值就切成纯色界面。
        self._idle_since = 0.0

        # 形变目标方向（1 = 朝纯色，0 = 朝正常态）。
        # 时钟的"要不要显示"用它判断 —— 只看"是否已到终点"会在
        # 两侧切换时各空出几帧纯黑（见 _sync_blank_clock 的注释）。
        self._blank_morph_dir = 0.0
        # 形变**起点进度**：弹性曲线从"当前实际进度"插值到目标，
        # 这样中途反向也不会跳（见 _update_blank_morph）
        self._blank_morph_from = 0.0


    def set_icon_color(self, color: str) -> None:
        self.setIcon(icons.icon(self._svg, color, self._icon_size))

    def set_svg(self, svg: str) -> None:
        self._svg = svg
        self.set_icon_color("#FFFFFF")

    def apply_scale(self, scale: float) -> None:
        """按整体缩放调整按钮与图标大小。

        下限 12px 是为了让极小缩放下按钮仍然点得到；
        这也意味着 60% 以下按钮不会严格等比（会有意偏大一点）。
        """
        self._icon_size = max(8, int(round(13 * scale)))
        size = max(12, int(round(BASE_BTN * scale)))
        self.setFixedSize(size, size)
        self.set_icon_color("#FFFFFF")


class Overlay(QWidget):
    """歌词悬浮窗。"""

    BAR_CONTRAST_DWELL_S = .30

    request_quit = Signal()
    request_settings = Signal()
    request_open_client = Signal()

    def __init__(self, engine: SyncEngine, parent=None, style: str = ""):
        super().__init__(parent)
        from .background_contrast import BackgroundContrast
        self._background_contrast = BackgroundContrast(self)
        self._glass_backdrop = None
        self._glass_material = None
        self._bar_backdrop = None
        self._bar_glass_rect = None
        self._bar_dim = 0.0
        self._bar_bright_backdrop = False
        self._bar_pending_since = None
        self._bar_backdrop_lightness = 0.0
        self._bar_confirm_timer = QTimer(self)
        self._bar_confirm_timer.setSingleShot(True)
        self._bar_confirm_timer.setTimerType(Qt.PreciseTimer)
        self._bar_confirm_timer.timeout.connect(self._recheck_bar_backdrop)
        self._bar_contrast_fade = None
        self.engine = engine
        self._snap = Snapshot()
        self._pause_lyric_hold: tuple[int, int, float] | None = None
        self._lyric_clock_waiting = False
        self._lyric_clock_revision = 0
        self._seek_in_intro = False
        self._lyric_window_clock_waiting = False
        self._lyric_window_clock_revision = 0
        # **这个窗口自己的形态**。空 = 跟随全局 `window.style`。
        # 卡片与灵动岛可以同时开着、各是一个窗口，所以每个实例必须
        # 记住自己是谁，否则两个窗口会长得一模一样（见 styles.overlay_style）。
        self._own_style = style if style in ("card", "island") else None
        # 只有一个窗口负责挂"独立歌词窗 / 独立唱片窗"等辅助窗口；
        # 另一个窗口只画自己，否则会重复创建一堆辅助窗。
        self._owns_aux = True

        self._bg: QPixmap | None = None
        self._bg_key: tuple = ()
        self._cover_pm: QPixmap | None = None
        self._cover_rev = -1
        # 岛样式的圆角封面缓存（裁剪有成本，尺寸没变就复用）
        self._island_cover: QPixmap | None = None
        self._island_cover_key: tuple = ()
        # 岛歌词横向滚动的状态
        self._island_scroll = 0.0        # 当前左移像素
        self._island_scroll_text = ""    # 这些滚动状态属于哪一句
        self._island_scroll_hold = 0.0   # 滚到末尾后的停留计时
        self._island_dt = 1.0 / 120.0    # 上一帧的间隔（秒），滚动按它推进
        # 封面翻转过渡：切歌时旧封面翻出、新封面翻入
        self._flip_active = False
        self._flip_t = 1.0
        self._flip_old: QPixmap | None = None
        self._flip_new: QPixmap | None = None
        # ---- 翻转由**岛帧率定时器**按时间推进（不用 QVariantAnimation）----
        #
        # 用户反馈："有些切换动画的帧率还是不够高，还有卡顿，去提高"。
        # 实测原因：`QVariantAnimation` 走 Qt 内部的统一定时器，
        # 默认按 **16ms（约 60fps）** 触发 —— 实测翻转期间驱动帧率只有
        # **62.5 fps**、中位帧间隔 15.97ms，而且偶发 22.5ms 的尖峰
        # （120fps 的预算本来是 8.33ms）。渲染本身只要 0.26ms，
        # 所以瓶颈完全在"多久驱动一次"。
        #
        # 改成与暂停渐弱/纯黑形变同一套做法：**记起始时刻 + 时长，
        # 每帧按时间算进度**，由岛定时器（默认 120fps）驱动。
        # 这样既拿到高帧率，也天然做到"掉帧不拖慢动画"（按时间算而不是按帧数累加）。
        self._flip_at = 0.0
        self._flip_ms = 520

        # 切歌/加载期间：条子短暂压平，加载完再起来。
        # 用条子的压平来暗示"正在切换"，比文字更早被看到。
        self._loading_until = 0.0
        # 歌名切换动画：切歌时旧歌名淡出上移、新歌名淡入
        self._anim_old_title: str | None = None
        # 旧句是否真的是"歌词行"。换歌时 _anim_old_island 里留的是上一首
        # 的歌词，若拿它跟新歌第一句做交叉动画，两首歌的句子会同时可见
        # （用户看到的"先显示第一句、再闪成别的、又闪回来"）。
        self._anim_old_is_lyric = False

        # 译文映射缓存：key 是 (原文行数, 译文行数)，换歌自然失效。
        # 注意这两个字段**必须在这里初始化** —— _display_line 会在
        # 第一帧绘制时就读它们，晚一步就是 AttributeError。
        self._trans_map_key: tuple[int, int] | None = None
        self._trans_map_val: dict | None = None

        # 岛样式每帧要用的字体/颜色/布局：只在尺寸或样式变化时重算。
        # 不缓存的话，QFont/QFontMetrics/QColor 的构造占了整帧约一半时间。
        self._island_cache_key: tuple = ()
        self._island_cache_val: dict = {}
        # 胶囊背景也是固定图形，缓存后不必每帧重画
        self._island_bg: QPixmap | None = None
        self._island_bg_key: tuple = ()
        # 从封面提取的配色（开启"跟随封面取色"时用）。
        # 缓存起来：取色要遍历像素，不能每帧都算。
        self._cover_palette: tuple[QColor, QColor] | None = None
        self._palette_results = SimpleQueue()
        # One worker also produces the gradient. Rapid skips replace pending
        # work instead of spawning a decoder thread for every intermediate song.
        self._palette_work = LatestWork(1)
        self._cover_palette_rev = -1
        # 岛样式歌词动画要用到"上一句"（岛上只显示一行，
        # 无法像卡片那样从 snapshot 里直接取到旧行）
        self._anim_old_island: str | None = None

        # ---- 补齐重建时丢失的字段初始化 ----
        # 这些字段在绘制/事件里会被读到，但重建后的 __init__ 漏了赋值，
        # 会直接抛 AttributeError（首帧绘制就崩）。默认值按实际用法取。
        self._anim = None
        self._anim_from = -1
        self._anim_t = 1.0
        self._anim_to = 0.0
        self._band_env = None
        self._bar_fall_at = None
        self._blank_clock_at = 0.0
        self._blank_clock_want = False
        self._blank_clock_span = 0.0
        self._blank_clock_level = 0.0
        self._blank_clock_anim = False
        self._blank_morph = 0.0
        self._blank_morph_anim = False
        self._blank_morph_from = 0.0
        self._blank_morph_want = 0.0
        self._blank_morph_at = 0.0
        self._btn_fade_k = 0.0
        self._btn_fade_timer = None
        # 轮询 / UI / 岛帧率三个定时器。重建时 __init__ 里漏掉了这次调用，
        # 导致 _island_timer 为 None，apply_config 直接崩在 .start()。
        self._cover_palette_token = "<未取色>"
        self._cover_token_cached = None
        self._cover_hold = QTimer(self)
        self._cover_hold.setSingleShot(True)
        self._cover_hold.setInterval(600)
        self._cover_hold.timeout.connect(self._expire_cover_handover)
        # Only the newest track owns a handover deadline. Reuse these timers
        # instead of retaining a callback and a native timer per skipped song.
        self._palette_hold = QTimer(self)
        self._lyric_hold = QTimer(self)
        for timer in (self._palette_hold, self._lyric_hold):
            timer.setSingleShot(True)
            timer.setTimerType(Qt.PreciseTimer)
            timer.setInterval(round(_HANDOVER_HOLD_S * 1000) + 10)
        self._palette_hold.timeout.connect(self._expire_palette_handover)
        self._lyric_hold.timeout.connect(self._sync_lyric_window)
        self._drag_from = None
        self._drag_win = None
        self._font_family = _overlay_font_family()
        self._hidden_by_fullscreen = False
        self._hover = False
        self._idle_since = 0.0
        self._index_for_scroll = -1
        self._island_fps_now = 0
        self._island_last_paint = 0.0
        self._island_timer = None
        self._lyric_empty_frames = 0
        self._lyric_win = None
        self._pause_fade_frames = None
        self._pause_fade_timer = None
        self._poll_changed = None
        self._poll_timer = None
        self._progress_text = ""
        self._resume_rise_frames = None
        self._scroll_at = 0.0
        self._scroll_hold = 0.0
        self._scroll_offset = 0.0
        self._spec_stop = None
        self._spec_thread = None
        self._spec_wanted = False
        self._spectrum = None
        self._ui_timer = None
        self._user_hidden = False

        # ---- 定时器与按钮必须**最后**建 ----
        # 上面那些占位赋值（_poll_timer/_island_timer/_buttons 等）会把
        # 先建好的对象清成 None，所以构建放在最后一行。

        self._drag_from: QPoint | None = None
        self._drag_win: QPoint | None = None
        self._progress_text = ""
        self._hover = False
        # 用户可以通过右键菜单把控制按钮固定显示（默认只在悬停时出现，
        # 很多人找不到）
        self._buttons_pinned = bool(CONFIG.get('behavior.always_show_buttons', False))
        self._user_hidden = False
        self._hidden_by_fullscreen = False

        # 歌词动画状态
        self._anim_from = -1
        self._anim_to = -1
        self._anim_t = 1.0

        # 长歌词横向滚动状态
        self._scroll_offset = 0.0        # 当前已左移的像素
        self._scroll_hold = 0.0          # 到末尾后的停留计时
        self._scroll_at = 0.0            # 上次推进时间
        self._index_for_scroll = -1      # 这些滚动状态属于哪一行
        self._anim = QVariantAnimation(self)
        # 时长 420ms（原 260ms）：太短的话视觉上几乎察觉不到，
        # 用户会以为"动画没了"。与封面翻转用同一个时长，观感统一。
        self._anim.setDuration(420)
        self._anim.setStartValue(0.0)
        self._anim.setEndValue(1.0)
        self._anim.setEasingCurve(QEasingCurve.OutCubic)
        self._anim.valueChanged.connect(self._on_anim)

        self.setWindowFlags(
            Qt.FramelessWindowHint
            | Qt.Tool
            | (Qt.WindowStaysOnTopHint if CONFIG.get("window.always_on_top", True)
               else Qt.Widget)
        )
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setMouseTracking(True)
        self.setWindowTitle("NeteaseFloat")
        self.setContextMenuPolicy(Qt.DefaultContextMenu)

        self._apply_geometry_from_config()
        self._apply_opacity()
        self._build_buttons()
        self._build_timers()
        # 显示设置可在程序运行中变化；只在屏幕几何真的变化时重定位。
        self._screen_signature = self._current_screen_signature()
        self._screen_check_timer = QTimer(self)
        self._screen_check_timer.setInterval(250)
        self._screen_check_timer.timeout.connect(self._check_screen_geometry)
        self._screen_check_timer.start()

        # ---- 独立歌词窗（懒创建：第一次真正要用时才 new）----
        # 默认关闭，所以绝大多数用户不会因为多一个窗口而多耗资源。
        self._lyric_win: LyricWindow | None = None
        # ---- 独立唱片窗（同样懒创建）----
        # 跨歌歌词交接用的状态（见 _lyric_pair_now）
        self._pair_song = 0
        self._pair_handover = False
        self._lyric_empty_frames = 0
        self._applied_settings = self._settings_snapshot()
        self._settings_pending = False

    # ------------------------------------------------------------ 配色
    def _colors(self) -> tuple[QColor, QColor]:
        """返回 (文字色, 强调色)。

        开启"跟随封面取色"且封面可分析时，两者都来自封面，
        **同源但略有区别**（文字提亮偏柔和、强调色更饱和并错开色相），
        这样一眼看出与封面同色系，文字与强调元素又分得清。
        提取失败（封面接近纯黑/纯白）时自动保留用户设置的颜色。
        """
        base_text = QColor(CONFIG.get("window.text_color", "#FFFFFF"))
        base_accent = QColor(CONFIG.get("window.accent_color", "#FA5C5C"))
        if not CONFIG.get("window.color_from_cover", False):
            return base_text, base_accent

        # ⚠️ **取色的失效判据是"封面字节变了"，不是引擎的版本号。**
        #
        # 用户反馈："从有歌词的歌切到纯音乐时会变色，
        #           但两首纯音乐直接切换时却没变色"。
        #
        # 这里原来比的是 `_cover_palette_rev != _cover_rev`（引擎给的版本号）。
        # 版本号在"换歌时归零 / 取不到封面"等情况下会**停在同一个值**，
        # 于是取色不重算，颜色一直是上一首的 —— 正是用户看到的现象。
        #
        # 改成用**封面字节的指纹**：数据变了必然重算，数据没变就不重算。
        # 这比任何上游计数器都可靠（计数器只是"意图"，字节才是事实）。
        song = getattr(self.engine, 'song', None)
        token = (getattr(song, 'song_id', 0), getattr(song, 'name', ''), self._cover_token())
        if self._cover_palette_token != token:
            if self._cover_palette is not None:
                self._cover_palette_last = self._cover_palette
            self._cover_palette = None
            self._cover_palette_token = token
            self._palette_hold_until = time.monotonic() + _HANDOVER_HOLD_S
            if not self._resources_closed():
                self._palette_hold.start()
            data = self.engine.cover
            if data:
                # **取色放到后台**：`cover_colors()` 实测 9.8ms，
                # 在绘制线程里跑会让切歌那一帧直接掉出去（60fps 预算 16ms）。
                # 这里先留着上一首的配色，后台算完由 _tick 换上去。
                self._kick_palette_job(token, data)
            else:
                self._cover_palette = None

        if self._cover_palette is None:
            # **不要回退默认色**：取色是后台算的，换歌那几十毫秒里如果返回
            # 默认色（#FFFFFF / #FA5C5C），歌词会突然变白/变红，和音频条不一致。
            # 沿用上一份有效配色，等新配色算好再换。
            last = getattr(self, "_cover_palette_last", None)
            if last is not None and time.monotonic() < getattr(self, '_palette_hold_until', 0.0):
                return last
            return base_text, base_accent
        self._cover_palette_last = self._cover_palette
        return self._cover_palette

    def _expire_palette_handover(self) -> None:
        if self._cover_palette is None and time.monotonic() >= getattr(self, '_palette_hold_until', 0.0):
            self._cover_palette_last = None
            self._island_cache_key = None
            if self._lyric_win is not None:
                self._lyric_win._strip_key = self._lyric_win._old_strip_key = None
                self._lyric_win.update()
            if self._quick_panel is not None:
                self._quick_panel.update()
            self.update()
    def scale(self) -> float:
        """当前整体缩放系数。"""
        try:
            s = float(CONFIG.get("window.scale", 1.0))
        except (TypeError, ValueError):
            s = 1.0
        return max(0.5, min(3.0, s))

    def _s(self, base: float) -> int:
        """基准像素值 -> 当前缩放下的整数像素值。"""
        return max(1, int(round(base * self.scale())))

    def _cached_font(self, px: int, bold: bool = False) -> QFont:
        """复用岛内常用字号的字体，减少逐帧创建开销。"""
        cache = getattr(self, "_font_cache", None)
        if cache is None:
            cache = self._font_cache = {}
        key = (self._font_family, int(px), bool(bold))
        font = cache.get(key)
        if font is None:
            if len(cache) >= 64:
                cache.clear()
            font = QFont(self._font_family)
            font.setPixelSize(max(1, int(px)))
            font.setBold(bool(bold))
            cache[key] = font
        return font

    def _fs(self, base: float) -> float:
        """基准像素值 -> 当前缩放下的浮点像素值。"""
        return base * self.scale()

    # ------------------------------------------------------------ 构建
    def _build_buttons(self) -> None:
        self.btn_prev = IconButton(icons.PREV_ICON, "上一首", parent=self)
        self.btn_play = IconButton(icons.PAUSE_ICON, "播放 / 暂停", parent=self)
        self.btn_next = IconButton(icons.NEXT_ICON, "下一首", parent=self)
        self.btn_settings = IconButton(icons.SETTINGS_ICON, "设置", parent=self)
        self.btn_close = IconButton(icons.CLOSE_ICON, "退出", parent=self)

        self.btn_prev.clicked.connect(self.engine.prev_track)
        self.btn_play.clicked.connect(self._fast_toggle_play)
        self.btn_next.clicked.connect(self.engine.next_track)
        self.btn_settings.clicked.connect(self.request_settings.emit)
        # 右键快捷面板（懒创建，见 contextMenuEvent）
        self._quick_panel = None
        # 展开态：岛本身放大成整块卡片
        self._expanded = False
        self._expand_anim = False
        self._pending_panel_toggle = False
        self._expand_k = 0.0
        self._user_moved = False
        self._geometry_ready = False
        self._hover_k = 0.0      # 悬停提亮进度
        self._press_k = 0.0      # 按下压暗进度
        self._press_target = 0.0
        self._pulse_at = 0.0
        self._expand_from = None
        self._expand_to = None
        self._expand_at = 0.0
        self._expand_dir = 1
        self._expand_clock_on = False
        self._island_rect_before = None
        # 收起动画用的截图缓存（每帧重绘整卡太慢，改成缩放一张图）
        self._collapse_pm = None
        self._expand_pm = None
        self._island_pm = None
        self._shared_header = None
        self._expand_snapshot_requested = False
        self._expand_snapshot_fresh = False
        self._collapse_show_lyric = False
        self._expand_timer = QTimer(self)
        self._expand_timer.setTimerType(Qt.PreciseTimer)
        self._expand_timer.setInterval(16)
        self._expand_timer.timeout.connect(self._expand_step)
        self.btn_close.clicked.connect(self.request_quit.emit)

        self._buttons = [self.btn_prev, self.btn_play, self.btn_next,
                         self.btn_settings, self.btn_close]
        # 控制按钮的淡入淡出状态（见 _set_buttons_visible）
        self._btn_fade_k = 0.0
        self._btn_fade_want = 0.0
        self._btn_fade_at = 0.0
        self._btn_fade_timer: QTimer | None = None
        for b in self._buttons:
            b.apply_scale(self.scale())
            b.hide()

    def _build_timers(self) -> None:
        # 后台轮询发现变化 -> 主线程刷界面（Qt 控件只能主线程碰）
        self._poll_busy = False
        self._poll_work = LatestWork(workers=1, name="nf-poll")
        self._poll_changed = _PollChanged(self)
        self._poll_changed.fired.connect(self._on_poll_changed)
        self._poll_timer = QTimer(self)
        self._poll_timer.setTimerType(Qt.PreciseTimer)
        self._poll_timer.timeout.connect(self._poll)
        self._poll_timer.start(max(100, min(5000, int(CONFIG.get('behavior.reflow_interval_ms', 120)))))

        self._ui_timer = QTimer(self)
        self._ui_timer.setTimerType(Qt.PreciseTimer)
        self._ui_timer.timeout.connect(self._tick)
        self._last_cue_deadline = None
        self._cue_deadline_since = 0.
        self._ui_timer.start(_UI_SAMPLE_MS)

        # 灵动岛的音频条需要更密的帧才显得在"跳"。
        # 只在**岛样式 + 正在播放**时工作，其余情况立即返回，
        # 所以卡片样式和暂停状态的耗电与之前完全一致。
        self._island_last_paint = 0.0
        self._island_last_spectrum = 0.0
        # 频谱只跟随网易云；接口就绪前显示静止的条子。
        self._spectrum = None
        self._band_env = None
        self._spectrum_open_busy = False
        self._spectrum_opened = _SpectrumOpened(self)
        self._spectrum_opened.fired.connect(self._on_spectrum_opened)
        self._island_timer = QTimer(self)
        # **必须用 PreciseTimer**：默认 CoarseTimer 在 Windows 上会被
        # 量化到约 15.6ms，请求 8ms（120fps）实际只有 17~60fps，
        # 实测帧间隔中位 51ms —— 这就是动画一顿一顿的根源。
        self._island_timer.setTimerType(Qt.PreciseTimer)
        self._island_timer.timeout.connect(self._island_tick)
        # 当前生效的岛帧率（由 _sync_island_timer 按状态升降）
        self._island_fps_now = 0
        self._island_fps_want = 120
        self._apply_island_fps()

    def _apply_island_fps(self) -> None:
        """按设置调整岛的刷新间隔。

        设置项 window.island_fps：0 = 跟随显示器刷新率。
        运行时不超过显示器刷新率和 120fps，避免定时器提交多于屏幕
        能显示的帧，导致 Qt 事件队列拥堵、收缩动画实际掉帧。
        """
        want = int(CONFIG.get("window.island_fps", 120) or 0)
        try:
            scr = self.screen() or QGuiApplication.primaryScreen()
            hz = float(scr.refreshRate()) if scr else 60.0
        except Exception:
            hz = 60.0
        if hz < 30 or hz > 360:
            hz = 60.0
        if want <= 0:
            want = int(round(hz))
        want = max(30, min(120, int(round(hz)), want))
        self._island_fps_want = want
        self._island_fps_now = want
        self._island_interval = 1.0 / want
        self._island_timer.start(max(4, int(1000.0 / want)))

    # 静止状态下的**降频帧率**。
    #
    # 用户要求："自己找找有什么可以添加优化的过渡动画以及减少占用提升速度的地方"，
    # 性能方向选的是"静止时降帧率/停定时器" + "播放中降开销"。
    #
    # 为什么可以降：岛在"暂停且渐弱已结束"和"纯色态"下画面完全静止
    # （条子不动、没有动画在跑），此时按 120fps 空转重绘纯属浪费。
    # 状态一变由 update() 立刻重绘，不依赖这个定时器的频率。
    # 静止时的帧率。原为 8，但暂停态的恢复展开、悬停按钮淡入都要帧，
    # 8fps 等于把它们变成幻灯片（用户反馈很卡顿）。
    IDLE_FPS = 30
    # 纯色态还要更低：画面完全静止，只有（可选）分钟数会变。
    # 显示秒时需要 1Hz 才够，否则 2fps 绰绰有余。
    BLANK_FPS = 2

    def _sync_island_timer(self, playing: bool, busy: bool,
                           blank: bool = False) -> None:
        """按当前状态调整岛定时器的频率。

        busy=True 表示有动画在进行（形变/渐弱/滚动），必须保持高帧率。
        只在目标频率真的变了时才动定时器 —— 频繁 start() 会重置计时、
        反而让动画掉帧。
        """
        want = int(getattr(self, "_island_fps_want", 120) or 120)
        if blank and not self._blank_morph_anim and not busy:
            want = min(want, 10 if bool(CONFIG.get("window.blank_clock_seconds", False))
                       else self.BLANK_FPS)
        elif busy:
            pass                       # 动画中：保持用户设定的帧率
        elif not playing:
            want = min(want, self.IDLE_FPS)
        if want == self._island_fps_now:
            return
        self._island_fps_now = want
        self._island_interval = 1.0 / want
        self._island_timer.stop()
        self._island_timer.start(max(4, int(1000.0 / want)))

    def _ensure_spectrum(self) -> None:
        """按需打开仅网易云的音频采集；网络探测不阻塞界面线程。"""
        setting = "window.panel_bars" if self._expanded else "window.bars_enabled"
        wanted = (self._snap.is_playing and self.isVisible()
                  and str(CONFIG.get("window.style", "card")) == "island"
                  and bool(CONFIG.get(setting, True)))
        self._set_spectrum_demand(wanted)
        if not wanted:
            return
        if self._spectrum_open_busy:
            return
        # 失败后先快速重试，再退避到 5 秒：开机时服务可能还没抓到进程，
        # 之前一次失败就把音频条永久关掉（用户看到"重开电脑后条子不动"）。
        if self._spectrum is False:
            now_r = time.monotonic()
            if now_r - getattr(self, "_spectrum_retry_at", 0.0) < getattr(self, "_spectrum_retry_delay", 1.0):
                return
            self._spectrum = None          # 允许重新尝试
        if self._spectrum is not None:
            # 已有采集：顺便检查默认输出设备是不是换了。
            #
            # ⚠️ **必须节流**：spectrum.device_changed() 底层要枚举音频设备
            # （COM + WASAPI），实测单次约 **9ms**。原来每帧都调，
            # 120fps 的预算只有 8.3ms —— 结果每帧光查设备就超时，
            # 实测 _island_tick 平均 11.7ms、帧率被压到 20fps。
            # 设备变化本来就不需要毫秒级发现，2 秒查一次足够。
            if self._spectrum is not False:
                now = time.monotonic()
                if now - getattr(self, "_dev_check_at", 0.0) >= 2.0:
                    self._dev_check_at = now
                    self._reopen_spectrum_if_device_changed()
            return
        # **优先用按进程的音频电平**（只跟网易云，不混入浏览器/游戏）。
        # 接入包里的 audio.js 用原生模块抓 cloudmusic.exe 的音频，
        # 走本机 HTTP 暴露，比原来抓默认设备混音更符合预期。
        self._spectrum_open_busy = True
        bands = self._bar_count()

        def worker():
            cap = None
            ok = False
            try:
                from .. import ncm_audio
                cap = ncm_audio.NcmAudioSource(bands=bands)
                ok = cap.open()
            except Exception as exc:
                log.debug("音频接口探测失败: %r", exc)
            try:
                self._spectrum_opened.fired.emit(cap, ok)
            except RuntimeError:
                if cap is not None:
                    cap.close()

        try:
            threading.Thread(target=worker, daemon=True,
                             name="nf-audio-open").start()
        except Exception as exc:
            self._spectrum_open_busy = False
            self._spectrum = False
            self._spectrum_retry_at = time.monotonic()
            log.debug("音频接口探测线程启动失败: %r", exc)

    def _on_spectrum_opened(self, cap, ok: bool) -> None:
        self._spectrum_open_busy = False
        if getattr(self, '_resources_released', False):
            if cap is not None:
                cap.close()
            return
        if cap is None:
            self._spectrum = False
            self._spectrum_retry_at = time.monotonic()
            self._spectrum_retry_delay = min(5.0, getattr(self, "_spectrum_retry_delay", 0.5) * 2.0)
            return
        if not self._spec_wanted or not self.isVisible():
            cap.close()
            self._spectrum = None
            return
        if ok and cap.bands != self._bar_count():
            # Settings changed during a successful open. A fresh reader can
            # start immediately; there is no transport failure to back off.
            cap.close()
            self._spectrum = None
            self._ensure_spectrum()
            return
        if not ok:
            cap.close()
            self._spectrum = False
            self._spectrum_retry_at = time.monotonic()
            self._spectrum_retry_delay = min(5.0, getattr(self, "_spectrum_retry_delay", 0.5) * 2.0)
            if not ok:
                log.info("按进程采集不可用（%s），%.0f 秒后重试", cap.last_error, self._spectrum_retry_delay)
            return
        self._spectrum = cap
        self._spectrum_retry_delay = 1.0
        self._band_env = island.BandEnvelope(cap.bands)
        self._bar_fall_at = None
        self._band_target = None
        try:
            self._start_spectrum_thread()
        except Exception as exc:
            cap.close()
            self._spectrum = False
            self._band_env = None
            self._spectrum_retry_at = time.monotonic()
            log.debug("音频采样线程启动失败: %r", exc)
            return
        log.info("音频条数据源：按进程采集（仅网易云）")

    def closeEvent(self, event) -> None:  # noqa: N802
        """关闭时释放资源，避免定时器与音频采集悬挂。"""
        try:
            self.release_resources()
        except Exception as exc:
            # 退出路径上不能抛（会卡住关闭），但也别静默吞掉：
            # 资源没释放干净的表现是"进程退不掉"，要能查到原因。
            log.debug("释放资源时出错（不影响退出）: %r", exc)
        super().closeEvent(event)

    def release_resources(self) -> None:
        """释放占用的系统资源（退出时调用）。

        目前只有频谱采集需要显式关闭：WASAPI 的环回会话不 Stop 的话
        会一直挂在音频引擎里，反复启停程序会累积多个采集流。
        """
        if getattr(self, '_resources_released', False):
            return
        self._resources_released = True
        self._poll_work.close()
        self._palette_work.close()
        self._island_timer.stop()
        self._expand_timer.stop()
        self._anim.stop()
        if self._btn_fade_timer is not None:
            self._btn_fade_timer.stop()
        self._shared_header = None
        self._island_pm = self._expand_pm = self._collapse_pm = None
        self._pending_panel_toggle = False
        self._expand_anim = False
        if self._quick_panel is not None:
            self._quick_panel.end()
        self._cancel_bar_confirmation()
        if self._bar_contrast_fade is not None:
            self._bar_contrast_fade.stop()
        self._background_contrast.close()
        if self._glass_backdrop is not None:
            self._glass_backdrop.close()
            self._glass_material.clear()
        if self._lyric_win is not None:
            self._lyric_win._background_contrast.close()
            self._lyric_win._push_timer.stop()
        self._screen_check_timer.stop()
        self._poll_timer.stop()
        self._ui_timer.stop()
        self._cover_hold.stop()
        self._palette_hold.stop()
        self._lyric_hold.stop()
        if self._pause_fade_timer is not None:
            self._pause_fade_timer.stop()
        # 先停采样线程并等它退出，再释放底层音频接口。
        # 否则窗口已关闭而线程仍在 read()/wait()，Qt/Python 回收对象时
        # 偶发原生内存访问错误（组合检查的 python.exe 崩溃）。
        self._retire_spectrum()
        self._spectrum = False

    # 切歌/加载期间把音频条压平多久（秒）。
    # 用"条子短暂压平"来暗示"正在切换"，比文字更早被看到。
    LOADING_FLAT_SEC = 0.45

    def _pause_fade_seconds(self) -> float:
        """暂停渐弱的时长（秒）。设置项 window.pause_fade_ms 可调。

        同样乘**全局动画倍率**（见 motion.scale），这样"动画速度"这一个
        设置项能统一加快/放慢所有过渡，不用逐个去调。
        """
        try:
            ms = int(CONFIG.get("window.pause_fade_ms", 1000))
        except (TypeError, ValueError):
            ms = 1000
        return max(0.1, min(3.0, ms / 1000.0)) * motion.scale()

    # ------------------------------------------------------- 频谱后台采集
    def _set_spectrum_demand(self, wanted: bool) -> None:
        """Publish visibility and settings on the GUI thread; wake on resume."""
        if wanted == getattr(self, "_spec_wanted", False):
            return
        self._spec_wanted = wanted
        # In-flight reads retain the previous mailbox. A late packet can
        # never replace the first result after resume or a settings change.
        self._spec_levels = deque(maxlen=1) if wanted else None
        ready = getattr(self, "_spec_ready", None)
        if ready is not None:
            if wanted:
                ready.set()
            else:
                ready.clear()
        wake = getattr(self, "_spec_wake", None)
        if wake is not None:
            wake.set()
        if not wanted:
            self._band_target = None

    def _spectrum_sample_once(self, capture=None) -> bool:
        """Read once for the current visible bars without touching QWidget state."""
        spec = self._spectrum if capture is None else capture
        inbox = getattr(self, "_spec_levels", None)
        if not spec or inbox is None or not self._snap.is_playing:
            return False
        try:
            lv = spec.read()
        except Exception:
            return False
        if lv is not None and spec is self._spectrum and self._snap.is_playing:
            inbox.append(lv)
        return True

    def _spectrum_manual_mode(self) -> None:
        """**测试用**：停掉后台采集线程，改为由调用方同步驱动采样。

        采样挪到后台线程后，测试无法再靠"调 N 次 `_island_tick` 数
        `read()` 次数"来判断开关时机（线程的节奏不受测试控制）。
        这个方法让测试把采样拉回同步路径，语义完全一致：
        之后每次 `_island_tick()` 会自己调一次 `_spectrum_sample_once()`。

        生产代码不会调它（`_spec_manual` 默认 False）。
        """
        self._stop_spectrum_thread()
        thread = getattr(self, "_spec_thread", None)
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=0.5)
        self._spec_thread = None
        self._spec_manual = True

    def _start_spectrum_thread(self) -> None:
        """把频谱读取放到**后台线程**（这是"掉帧"的根治手段）。

        为什么必须这么做（实测数据）：
            `_spectrum.read()`  中位 **3.30ms**（WASAPI 抓包 + Goertzel）
            你的采样间隔 12ms -> 每秒约 83 次 -> **275ms/s 在 UI 线程上**
        120fps 每帧预算 8.33ms，被这 3.3ms 一挤，Qt 的 paintEvent 就被
        推到下一周期 —— 实测 **63/s**（而不是 125/s）。
        摘掉 tick 的工作量后立刻回到 125/s，所以瓶颈就是这里。

        挪到后台之后：
          · 采集线程按 `bar_sample_ms` 节奏读，结果放进 `_spec_levels`
          · UI 线程只做一次赋值 + `_band_env.update()`（约 0.002ms）
          · 掉帧问题从根上消失，且采样间隔可以更密而不再拖累 UI

        每次恢复采样使用新的单帧队列，旧请求不会覆盖恢复后的新帧。
        """
        if getattr(self, "_spec_thread", None) is not None:
            return
        if getattr(self, "_spec_manual", False):
            return                      # 测试手动模式：不起线程
        self._spec_levels = deque(maxlen=1) if getattr(self, "_spec_wanted", True) else None
        self._spec_stop = threading.Event()
        stop = self._spec_stop
        ready = self._spec_ready = threading.Event()
        wake = self._spec_wake = threading.Event()
        if getattr(self, "_spec_wanted", True):
            ready.set()
        capture = self._spectrum

        def worker():
            while not stop.is_set():
                ready.wait()
                wake.clear()
                if stop.is_set():
                    break
                if not ready.is_set():
                    continue
                if getattr(self, '_spec_recheck', False) and capture is self._spectrum:
                    self._spec_recheck = False
                    try:
                        if capture.device_changed():
                            capture.reopen()
                    except Exception as exc:
                        log.debug('音频设备后台检查失败: %r', exc)
                try:
                    # 默认 16ms（约 60Hz）：音频源的帧率本身约 43ms，
                    # 取快一点才能"取到最新的那一帧"，而不是等它落两拍。
                    iv = float(CONFIG.get("window.bar_sample_ms", 16)) / 1000.0
                except (TypeError, ValueError):
                    iv = 0.033
                iv = max(0.008, min(0.20, iv))
                t0 = time.monotonic()
                # 采样逻辑统一在 _spectrum_sample_once 里
                # （暂停/纯色态它自己会拒绝，不用在这里判断）
                self._spectrum_sample_once(capture)
                # 补足间隔（读得快就多睡一会儿，读得慢就立刻再来）
                rest = iv - (time.monotonic() - t0)
                if rest > 0:
                    # A new visible playback interval owns a fresh mailbox
                    # and should not inherit the previous interval's deadline.
                    wake.wait(rest)

        try:
            self._spec_thread = threading.Thread(
                target=worker, daemon=True, name="nf-spectrum")
            self._spec_thread.start()
            log.info("频谱采集已移到后台线程（避免读 WASAPI 阻塞绘制）")
        except Exception as exc:
            self._spec_thread = None
            log.debug("频谱采集线程启动失败，退回 UI 线程采样: %r", exc)

    def _stop_spectrum_thread(self) -> None:
        st = getattr(self, "_spec_stop", None)
        if st is not None:
            st.set()
            wake = getattr(self, "_spec_wake", None)
            if wake is not None:
                self._spec_wake = None
                wake.set()
            ready = getattr(self, "_spec_ready", None)
            if ready is not None:
                self._spec_ready = None
                ready.set()

    def _retire_spectrum(self) -> None:
        """Detach the old reader immediately; release only after its last read."""
        self._stop_spectrum_thread()
        thread, capture = getattr(self, '_spec_thread', None), self._spectrum
        self._spec_thread = None
        self._spectrum = None
        self._spec_levels = None
        if not capture:
            return
        def cleanup():
            if thread is not None and thread is not threading.current_thread():
                thread.join()
            try:
                capture.close()
            except Exception as exc:
                log.debug('释放旧音频接口失败: %r', exc)
        threading.Thread(target=cleanup, name='nf-audio-close', daemon=True).start()

    def _take_spectrum_levels(self) -> list[float] | None:
        """取后台线程采到的最新一帧电平（取走即清，避免重复更新）。"""
        inbox = getattr(self, "_spec_levels", None)
        if not inbox:
            return None
        return inbox.pop()

    def _track_frame_health(self, now: float) -> None:
        """记录**这一帧开始绘制**的时刻（真正的绘制节奏由 `_paint_island`
        上报，见 `_note_frame_painted`）。

        ⚠️ 第一版这里量的是 `_island_tick` 的间隔，**量错了对象**：
        tick 由 QTimer 驱动，间隔被调度抖动主导（正常在 6~12ms 之间跳），
        用它算"掉帧"会把正常抖动全算进去 —— 实测日志里出现
        "125 帧，掉 56 帧（45%）"这种恒定数字，最差帧永远是 16.0ms，
        看着像严重掉帧，其实绘制是好的。
        真正要盯的是**两次 `_paint_island` 之间隔了多久**。
        """
        if not log.isEnabledFor(logging.DEBUG):
            return
        last = getattr(self, "_fh_last", 0.0)
        self._fh_last = now
        if not last:
            return
        # 播放时定时器实际按 8ms 驱动（约 125fps），即使设置为 240fps。
        # 用配置值 4.2ms 判掉帧会把每个正常 8ms 间隔都误报成卡顿。
        target = max(1, self._island_timer.interval()) / 1000.0
        gap = now - last
        # 暂停/纯黑时帧率本来就低（8fps / 2fps），不算掉帧
        if abs(gap - target) > target * 6:
            return
        acc = getattr(self, "_fh_acc", None)
        if acc is None:
            acc = self._fh_acc = {"t0": now, "frames": 0, "drops": 0,
                                  "worst": 0.0}
        acc["frames"] += 1
        acc["worst"] = max(acc["worst"], gap)
        # 8ms 定时器遇到窗口合成时会出现短间隔/16ms 交替；
        # 真正要统计的画面间隔由 _note_frame_painted 记录。
        if gap > target * 3.0:
            acc["drops"] += 1
        if now - acc["t0"] >= 1.0:
            n, d, w = acc["frames"], acc["drops"], acc["worst"]
            if d > 0:
                log.info("[帧率] 最近 1s：%d 帧，掉 %d 帧（%.0f%%），"
                         "最差帧 %.1fms（目标 %.1fms，岛帧率 %d）",
                         n, d, d * 100.0 / max(1, n), w * 1000,
                         target * 1000, round(1.0 / target))
            self._fh_acc = {"t0": now, "frames": 0, "drops": 0, "worst": 0.0}

    def _note_frame_painted(self) -> None:
        """由 `_paint_island` 每帧调用：记录**真实绘制间隔**。

        这是判断"卡不卡"的唯一可信数据 —— 它直接对应屏幕上的画面节奏。
        每秒总结一行；只要最差绘制间隔没超过目标 1.6 倍就不写日志，
        所以平时日志是干净的，真卡了才留痕。
        """
        if not log.isEnabledFor(logging.DEBUG):
            return
        now = motion.now()
        last = getattr(self, "_fp_last", 0.0)
        self._fp_last = now
        if not last:
            return
        target = max(1, self._island_timer.interval()) / 1000.0
        gap = now - last
        # 窗口在后台或暂停时可能数秒不绘制；恢复后的第一帧不算卡顿。
        if gap > 0.5:
            self._fp_acc = None
            return
        acc = getattr(self, "_fp_acc", None)
        if acc is None:
            acc = self._fp_acc = {"t0": now, "frames": 0, "worst": 0.0,
                                  "slow": 0}
        acc["frames"] += 1
        acc["worst"] = max(acc["worst"], gap)
        # 16ms 间隔在当前 Windows 合成器下很常见；只报告可感知的
        # 40ms 以上停顿，避免正常 60Hz 节奏每秒刷一行误报。
        if gap > max(0.04, target * 3.0):
            acc["slow"] += 1
        if now - acc["t0"] >= 1.0:
            n, w, s = acc["frames"], acc["worst"], acc["slow"]
            if s > 0:
                log.info("[绘制帧率] 最近 1s：%d 帧（%.0f fps），慢帧 %d，"
                         "最差绘制间隔 %.1fms（目标 %.1fms）",
                         n, n / max(1e-6, now - acc["t0"]), s,
                         w * 1000, target * 1000)
            self._fp_acc = {"t0": now, "frames": 0, "worst": 0.0, "slow": 0}

    def _reassert_anchor(self) -> None:
        """把窗口按**固定锚点中心**摆回原位。

        宽度在播放态/纯黑态之间切换时是奇偶交替的，运行时中心
        `x + 宽//2` 会有 ±0.5 的取整，累计起来就是"每次动设置往右偏 1~2px"。
        这里每帧用启动时记下的锚点校正一次，代价只有一次整数比较。
        """
        if getattr(self, "_collapse_host_target", None) is not None:
            return
        if getattr(self, "_expanded", False) or getattr(self, "_expand_anim", False):
            return
        if getattr(self, "_drag_from", None) is not None:
            return
        try:
            anchor = getattr(self, "_anchor_cx", None)
            if anchor is None:
                return
            nx = anchor - self.width() // 2
            if nx != self.x():
                self.move(nx, self.y())
        except Exception as exc:
            log.debug("锚点回正失败: %r", exc)

    def _glass_paints_on_playback_clock(self) -> bool:
        """Both playing island layouts already queue a paint on every tick."""
        if not self._snap.is_playing or self._island_timer is None or not self._island_timer.isActive():
            return False
        if self._expanded:
            panel = self._quick_panel
            return panel is not None and panel.isVisible()
        return CONFIG.get("window.style", "card") == "island" and not self._morph_to_blank()

    def _island_tick(self) -> None:
        if self._resources_closed():
            return
        if not self.isVisible():
            if self._island_fps_now > self.IDLE_FPS:
                self._sync_island_timer(playing=False, busy=False)
            return
        if getattr(self, "_show_fade_at", 0.):
            self._show_fade_step()
        if self._expand_anim:
            return
        self._reassert_anchor()
        # 面板只在展开动画末帧由 begin() 接手。预热后若在这里 show()，
        # 收起状态也会显示一层面板，右键展开初段就出现双层闪烁。
        # ---- 亮度动画 + 动态帧率（省 CPU、又不牺牲观感）----
        feedback_changed = False
        if not self._expanded and _style_is_island(self):
            # 用光标位置判断悬停（tool window 的 enter/leave 不可靠）
            try:
                from PySide6.QtGui import QCursor
                hit = getattr(self, "_collapse_host_target", None) or self.geometry()
                pos = QCursor.pos()
                width = self._capsule_width()
                self._hover = (hit.y() <= pos.y() < hit.y() + hit.height()
                               and abs(pos.x() - (hit.x() + hit.width()*.5)) <= width*.5)
            except Exception as exc:
                log.debug("忽略异常（overlay）: %r", exc)
            now = motion.now()
            dt = max(0., min(.034, now - getattr(self, "_feedback_at", now - .016)))
            self._feedback_at = now
            ht, pt = float(self._hover), self._press_target
            hk, pk = self._hover_k, self._press_k
            feedback_changed = hk != ht or pk != pt or bool(self._pulse_at)
            if feedback_changed:
                instant = motion.animations_off()
                self._hover_k = (ht if instant or abs(ht-hk) < .004 else
                                 ht + (hk-ht) * math.exp(-dt/.045))
                self._press_k = (pt if instant or abs(pt-pk) < .004 else
                                 pt + (pk-pt) * math.exp(-dt/.029))
                if instant or now - self._pulse_at >= .20:
                    self._pulse_at = 0.

        # 展开态：岛的画面交给面板子控件，但它**仍要拿到实时的音频条数据**，
        # 否则面板里那 6 根条子是静止的（"打开时音频条不会跳"）。
        if self._expanded:
            try:
                self._ensure_spectrum()
                playing = bool(self._snap.is_playing)
                spectrum_changed = self._advance_spectrum(motion.now())
                self._sync_island_timer(playing=playing, busy=spectrum_changed)
                qp = self._quick_panel
                if qp is not None and qp.isVisible() and (playing or spectrum_changed):
                    qp.update()
            except Exception as exc:
                log.debug("展开态刷新音频条失败: %r", exc)
            return
        # **辅助窗（独立歌词窗 / 独立唱片窗）每帧推进。**
        # 它们各自有淡入淡出、推动、转动、探针动画，必须跟着帧循环走；
        # 重建后这个调用点丢了，于是唱片窗的 `_vis_alpha` 永远停在 0
        # （窗口可见、paintEvent 也正常，但屏幕上什么都没有）。
        if getattr(self, "_owns_aux", True):
            try:
                # 换歌时重绘歌词；配色只由封面指纹驱动，不能在这里
                # 无条件清空，否则后台结果刚应用就会被再次抹掉。
                try:
                    _sid = getattr(self._snap, "song_id", None)
                    if _sid != getattr(self, "_song_change_seen", None):
                        self._song_change_seen = _sid
                        self._island_cache_key = None
                        _lw = getattr(self, "_lyric_win", None)
                        if _lw is not None:
                            _lw._strip_key = None
                            _lw._old_strip_key = None
                            _lw.update()
                except Exception as _exc:  # noqa: BLE001
                    log.debug("换歌刷新失败: %r", _exc)
                self._tick_lyric_window()
            except Exception as exc:
                log.debug("辅助窗推进失败: %r", exc)

        if not _style_is_island(self):
            self._set_spectrum_demand(False)
            return

        now = motion.now()
        # 记录帧间隔供滚动使用（限幅，避免卡顿后一帧跳很远）
        # **帧间隔要平滑**：播放态定时器是 8ms，但实际绘制可能 8/16ms 交替，
        # 直接用原始间隔会让滚动速度一顿一顿（用户反馈"切歌时滚动抖动"）。
        # 这里做 EMA + 限幅，让速度稳定。
        raw = (now - self._island_last_paint) if self._island_last_paint else 1.0 / 120.0
        raw = max(0.004, min(0.05, raw))
        prev = getattr(self, "_island_dt_smooth", raw)
        self._island_dt = 0.75 * prev + 0.25 * raw
        self._island_dt_smooth = self._island_dt
        self._track_frame_health(now)
        self._ensure_spectrum()
        spectrum_changed = self._advance_spectrum(now)

        # ---- 按状态升降帧率（降占用的主要手段）----
        # **必须放在所有提前 return 之前**：纯黑态在下面第一个分支就
        # return 了，放在它后面会导致纯黑时永远保持高帧率（实测确认）。
        #
        # 有动画在跑就必须保持高帧率；完全静止时降到 IDLE_FPS。
        # 状态一变由 update() 直接重绘，不依赖这个定时器的频率。
        #
        blank = self._morph_to_blank()
        clock_was_active = self._blank_clock_anim
        morph_changed = self._update_blank_morph(blank, now)
        # 封面翻转也算"忙"：它必须保持高帧率，否则翻牌会一顿一顿
        flipping = bool(self._flip_active)
        # The lyric window and button fades have their own clocks. Do not
        # keep the compact timer running at full rate for a paused marquee.
        active = (self._blank_morph_anim or self._blank_clock_anim or feedback_changed
                  or bool(getattr(self, "_show_fade_at", 0.))
                  or (not blank and (flipping or spectrum_changed)))
        self._sync_island_timer(playing=bool(self._snap.is_playing) and not blank,
                                busy=active, blank=blank)
        # 推进封面翻转（时间驱动，跟渐弱/形变同一套）
        if flipping:
            self._tick_flip()
        # 推进独立歌词窗已经由 `_island_tick` **开头**统一做了
        # （那里在形态守卫之前，卡片与灵动岛都会走到）。
        # 这里不要再调一次：每帧多推进一次会让动画快一倍、
        # 也会让"忙"判定重复触发。见 `_island_tick` 的说明。

        # Repaint the final frame as well as intermediate frames.
        if morph_changed:
            self._sync_blank_width()
            self._sync_pause_visibility()
            lyric = self._lyric_win
            if lyric is not None and lyric.isVisible():
                lyric.update()
            self._island_last_spectrum = now
            self._blank_painted = False
            self._island_last_paint = now
            self.update()
            return

        # A custom clock fade can outlast the resize in either direction.
        # Redraw its final frame too, without relaying out the island or lyrics.
        if self._blank_clock_anim or clock_was_active:
            self._blank_painted = False
            self._island_last_paint = now
            self.update()
            return

        # ---- 已经切成纯色界面：不重绘、不采样 ----
        # 开启"长时间没播放就变纯色"后，界面只是一块纯色，
        # 没有任何会变的东西，继续按帧率空转重绘纯属浪费。
        # 状态一变（恢复播放 / 1 分钟到了）会由 _tick 或播放状态回调
        # 触发一次 update()，那时再画。
        if blank:
            # 纯色稳定态只在时间变化时重绘，设置与形变另行触发绘制。
            self._island_last_spectrum = now
            # Redraw when the displayed minute or second changes.
            stamp = ""
            if bool(CONFIG.get("window.blank_clock", False)):
                stamp = self._blank_clock_text()
                if stamp != getattr(self, "_blank_clock_stamp", ""):
                    self._blank_clock_stamp = stamp
                    self._blank_painted = False
            if feedback_changed or not getattr(self, "_blank_painted", False):
                self._blank_painted = True
                self.update()
            return
        self._blank_painted = False

        if not self._snap.is_playing:
            if spectrum_changed or flipping or feedback_changed:
                self._island_last_paint = now
                self.update()
            return

        # 重绘间隔按**目标帧率**算，不再硬编码 30ms。
        # 原来那句 `if now - last < 0.030: return` 等于把 120fps
        # 压成 33fps —— 这是动画卡顿的另一半原因。
        # **不再自己节流**：定时器间隔已经是目标帧率（1/fps 秒），
        # 再按 1/fps 做一次门槛判断会隔帧才更新——
        # 实测 8ms 定时器 + 8.3ms 门槛 = 只有 60fps（正好是一半）。
        # Qt 自己会合并同一轮事件循环里的 update()，不需要我们再加一层。
        self._island_last_paint = now
        compact = getattr(self, "_collapse_host_target", None)
        if compact is not None and not self._expanded and not self._expand_anim:
            self.update(compact.translated(-self.pos()))
        else:
            self.update()

    # ------------------------------------------------------------ 配置
    def _advance_spectrum(self, now: float) -> bool:
        """Advance the displayed amplitudes and request the final rest frame."""
        env = self._band_env
        if self._snap.is_playing:
            self._bar_fall_at = None
            self._flush_spectrum()
            target = getattr(self, "_band_target", None)
            if env is not None and target and len(target) == len(env.values):
                self._smooth_bands(now, target)
            return False

        self._band_target = None
        self._take_spectrum_levels()
        if env is None:
            self._bar_fall_at = None
            return False
        if self._bar_fall_at is None or len(self._bar_fall_from) != len(env.values):
            if not any(env.values):
                self._bar_fall_at = None
                return False
            self._bar_fall_at = now
            self._bar_fall_from = list(env.values)
            try:
                fall_ms = int(CONFIG.get("window.bar_fall_ms", 260))
            except (TypeError, ValueError):
                fall_ms = 260
            self._bar_fall_span = max(60, min(2000, fall_ms)) / 1000.0
        progress = (now - self._bar_fall_at) / self._bar_fall_span
        remaining = 1.0 - motion.glide(progress)
        env.values = [value * remaining for value in self._bar_fall_from]
        if progress >= 1.0 - 1e-9:
            env.values = [0.0] * len(env.values)
            self._bar_fall_at = None
        return True

    def _smooth_bands(self, now, target):
        # A pause or a stopped capture is not time spent approaching a new
        # sample. Use one frame of attack when the first fresh packet arrives.
        dt = max(0.0, now - getattr(self, '_band_smooth_at', now - .008))
        if dt > .1:
            dt = min(.017, self._island_interval)
        self._band_smooth_at = now
        response = max(0.0, min(1.0, float(CONFIG.get('window.bar_response', .9))))
        attack = .16 + (.014 - .16) * response
        release = .30 + (.065 - .30) * response
        try:
            sensitivity = max(.3, min(4., float(CONFIG.get('window.bar_sensitivity', 1.0))))
        except (TypeError, ValueError):
            sensitivity = 1.0
        target = island.bars_from_bands(target, True, lo=0.0, hi=1.0,
                                        gain=6.0 * sensitivity, curve=.72)
        self._band_env.values = [
            c + (t - c) * (1.0 - math.exp(-dt / (attack if t > c else release)))
            for c, t in zip(self._band_env.values, target)]

    # 默认位置：**顶部居中、往下留一点**（用户要求，参考截图）。
    #
    # 早先默认在右下角，用户每次装完都得手动拖到顶部。
    # 现在默认就落在顶部居中，离屏幕可用区顶端 TOP_MARGIN 像素。
    #
    # TOP_MARGIN 取 16：用户实际手调出来的位置就是"离顶 16px"，
    # 比 8px 更"稍微往下一点"，与用户想要的观感一致。
    TOP_MARGIN = 16

    def _default_position(self, w: int, h: int) -> tuple[int, int]:
        """算出"顶部居中"的默认坐标。"""
        screen = QGuiApplication.primaryScreen()
        if screen is None:
            return (60, self.TOP_MARGIN)
        geo = screen.availableGeometry()
        # **用可用区而不是整块屏幕**：可用区已经扣掉了任务栏，
        # 而任务栏通常在最下方，所以可用区的 top() 就等于屏幕顶部；
        # 若用户把任务栏放在顶部，这里也会自动让开，不会压在下面。
        return (geo.left() + (geo.width() - w) // 2,
                geo.top() + self.TOP_MARGIN)

    def _blank_width_px(self) -> int:
        """纯色状态下的可见宽度（像素）。0 表示暂停时不绘制。

        **必须支持放大也支持缩小**（用户原话："暂停时的纯黑岛的长度
        要可以缩小也可以放大"）。
        所以这里的上限只是防呆（避免填个 99999 把窗口撑到屏幕外），
        不跟着 window.width 走 —— 之前的 min(base * 4, v) 就是按正常
        宽度的倍数卡的，正常宽度小的时候根本放不大。
        """
        try:
            v = int(CONFIG.get("window.blank_width", 0) or 0)
        except (TypeError, ValueError):
            v = 0
        if v <= 0:
            return 0
        # 绘制宽度独立于原生窗口的最小尺寸，允许短胶囊和隐藏态。
        return max(2, self._even(min(4000, v)))

    @staticmethod
    def _even(w: int) -> int:
        """把窗口宽度取成**偶数**。

        ⚠️ 为什么必须偶数（用户反馈："还是会有细小的偏移啊"）：

        窗口位置只能是**整数像素**，所以窗口中心 = `x + w/2`：
          · `w` 偶数 -> 中心是整数（例如 x=1592, w=400 -> 中心 1792.0）
          · `w` 奇数 -> 中心带 .5（例如 x=1592, w=401 -> 中心 1792.5）

        纯黑态宽度若为奇数，窗口中心就与播放态的整数中心差 **0.5px**；
        而胶囊宽度是浮点、能落在半像素上，于是两者的中心对不齐 ——
        实测：`732 / 401` 偏差 **+0.6px**，`732 / 400` 只有 **+0.1px**。
        用户眼睛能看出这半像素的错位（"还是会有细小的偏移"）。

        取偶数后，两态的中心都能落在整数上，偏差降到 0.1px（绘图取整误差）。

        对视觉没有影响：宽 401 与 400 的胶囊差 1px，肉眼分不出；
        而"两态同心"是用户明确在意的。
        """
        w = int(w)
        return w if w % 2 == 0 else w - 1

    def _target_width(self) -> int:
        """当前状态应使用的窗口宽度。

        用户要求："在关闭音乐或停止播放而整个显示纯黑的时候，
        也要单独自定义长度"—— 纯色时用 window.blank_width。
        """
        normal = int(CONFIG.get("window.width", BASE_W))
        reserve = self._blank_width_px() if (
            CONFIG.get('window.blank_when_idle', False) or self._should_blank()) else 0
        # 形变共用足够大的透明画布，不在暂停终点裁掉更长的胶囊。
        return max(60, normal, reserve)

    def _center_x(self) -> float:
        """当前窗口的水平中心。

        **只认运行时几何**：配置里的 `cx` 曾经被当成"权威"，导致用户拖动/复位后
        窗口又被旧 cx 拽回去（"位置自己跑"）。现在 x 是唯一真相，cx 只做兼容记录。
        """
        target = getattr(self, "_collapse_host_target", None)
        g = target if target is not None else self.geometry()
        return g.x() + g.width() / 2.0

    def _settle_center(self) -> None:
        """保留接口但**什么都不做**。

        它以前会把窗口强行挪到配置里的 cx —— 用户拖动、点"移回顶部中间"之后
        又会被它拽回去（"位置自己跑 / 按钮没用"）。现在位置只由 window.x 决定，
        改宽度的地方各自保持中心即可，不需要事后校正。
        """
        return

    def _remember_center(self) -> None:
        """把当前中心写回配置（任何移动/缩放后调用）。

        **窗口还没显示时不要记**：启动阶段几何还没按配置摆好，
        这时记下的是"默认位置的中心"，会把用户存的位置覆盖掉
        （表现为每次启动悬浮窗都跑到屏幕中间）。
        """
        if not self.isVisible():
            return
        if getattr(self, "_expanded", False) or getattr(self, "_expand_anim", False):
            return
        # **只有用户拖动过才回写**：启动/宽度同步阶段窗口可能还在默认居中位置，
        # 那时写回会把用户原来的位置覆盖成屏幕中心（表现为启动后往中间跑）。
        if not getattr(self, "_geometry_ready", False):
            return
        try:
            target = getattr(self, "_collapse_host_target", None)
            g = target if target is not None else self.geometry()
            self._anchor_cx = g.x() + g.width() // 2
            CONFIG.set("window.x", g.x(), save=False)
            CONFIG.set("window.y", g.y(), save=False)
        except Exception as exc:
            log.debug("忽略异常（overlay）: %r", exc)

    def _set_window_width(self, w: int, keep_anchor: bool = True) -> None:
        if getattr(self, "_expanded", False) or getattr(self, "_expand_anim", False):
            return
        """改窗口宽度，并保持**锚点**不动。

        锚点规则（按窗口当前水平中心落在屏幕的哪一侧决定）：
          · 靠左半屏  -> 固定左边缘（右边缘伸缩）
          · 靠右半屏  -> 固定右边缘（左边缘伸缩）
          · 中间       -> 固定中心（两侧对称伸缩）
        这样缩小/放大看起来是"从贴边的那一侧收放"，不会整块跳走。

        ⚠️ **`keep_anchor=False` 表示"强制以中心为锚"**（两侧对称伸缩）。
        纯黑形变必须用它 —— 见下面 `_sync_blank_width` 的说明。
        """
        w = max(60, int(w))
        compact = getattr(self, "_collapse_host_target", None)
        if compact is not None:
            if w != compact.width():
                cx = compact.x() + compact.width() // 2
                self._collapse_host_target = QRect(cx - w // 2, compact.y(), w, compact.height())
                self._reserve_panel_surface()
                self.update()
            return
        if w == self.width():
            return
        old = self.geometry()
        screen = QGuiApplication.primaryScreen()
        geo = screen.availableGeometry() if screen is not None else None
        # **一律保持视觉中心**：之前按"屏幕左/中/右三分之一"选锚点，
        # 用户的岛落在右三分之一时用的是"固定右边缘"，于是宽度一缩
        # （暂停变纯黑、改设置）整颗岛的中心就往右跳一截 —— 就是那个"往右偏"。
        # 现在无论在哪，都以中心为锚，出界再由下面的夹取处理。
        # 整数中心：x + w//2（用浮点中心再 round 会每轮 +1）
        nx = (self.x() + self.width() // 2) - w // 2
        self.resize(w, old.height())
        self.move(nx, old.y())
        self._settle_center()

        # **安全网：改完宽度必须确认窗口还在屏幕内。**
        # 纯黑收缩时窗口会为"保持胶囊居中"而左右移动，一旦坐标算出界，
        # 整个悬浮窗就跑到屏幕外了 —— 实测出现过 x=-1598（屏幕宽 1920），
        # 用户侧看到的就是"悬浮窗不见了"。
        try:
            scr = QGuiApplication.primaryScreen()
            if scr is not None:
                g = scr.availableGeometry()
                cx = max(g.left(), min(self.x(), g.right() - self.width() + 1))
                cy = max(g.top(), min(self.y(), g.bottom() - self.height() + 1))
                if (cx, cy) != (self.x(), self.y()):
                    log.info("窗口越界，已夹回屏幕内: (%d,%d) -> (%d,%d)",
                             self.x(), self.y(), cx, cy)
                    self.move(cx, cy)
        except Exception as exc:
            log.debug("窗口夹回失败: %r", exc)
        # 宽度变了，岛布局缓存与背景图都必须重算
        self._island_cache_key = None
        self._island_cache_val = None
        self._island_bg = None
        self._island_bg_key = None

        # ⚠️ **每次宽度变化都记下位置**。
        #
        # 为什么必须在这里做：纯黑态窗口比播放态窄（例如 732 -> 401），
        # 若不记录，重启后应用会按**播放态的坐标 + 纯黑态的宽度**摆窗口，
        # 于是"纯黑时看起来又位移了"。
        # 记下之后，重启能还原到刚才那个中心。
        try:
            self._remember_center()
        except Exception as exc:
            log.debug("忽略异常（overlay）: %r", exc)

        # **立刻重绘**，别等下一次定时器 —— 这是"闪一下"的直接原因：
        # `resize()` 之后 Qt 手上还是**旧尺寸的那一帧**，它会把这帧内容
        # 拉伸到新尺寸去合成（286px 宽的画面被压成 94px，胶囊横向挤扁），
        # 直到下一次 update 才画对。所以几何一变就马上按新尺寸重画，
        # 那一帧的"拉伸中间态"就不会被看到。
        self.update()

    def _current_screen_signature(self):
        """窗口所在屏幕的可用区域；按屏幕名区分用户主动跨屏拖动。"""
        screen = self.screen() or QGuiApplication.primaryScreen()
        if screen is None:
            return None
        area = screen.availableGeometry()
        return (screen.name(), area.left(), area.top(), area.width(),
                area.height(), round(screen.devicePixelRatio(), 3))

    def _check_screen_geometry(self) -> None:
        """Rebase layout, native clipping, and lyrics on the same display."""
        if self._expand_anim or self._drag_from is not None:
            return
        try:
            current = self._current_screen_signature()
            previous = self._screen_signature
            if current is None:
                return
            if current == previous:
                # Windows may relocate the two top-level windows separately,
                # after it has already reported the new work area.
                if self._lyric_win is not None:
                    self._lyric_win.check_follow_position()
                return
            self._screen_signature = current
            if previous is None:
                return
            area = QRect(*current[1:5])
            if area.isEmpty():
                self._screen_signature = previous
                return
            logical = (self._island_rect_before if self._expanded else
                       getattr(self, "_collapse_host_target", None)) or self.geometry()
            crossing = current[0] != previous[0] and any(
                screen.name() == previous[0] for screen in QGuiApplication.screens())
            center = (logical.x() + logical.width() // 2 if crossing else
                      area.left() + area.width() // 2)
            top = logical.top() if crossing else area.top() + logical.top() - previous[2]
            h = min(area.height(), int(CONFIG.get("window.height", BASE_H)))
            w = self._target_width()
            if _style_is_island(self):
                w = max(60, self._want_window_width(height=h))
                if CONFIG.get("window.blank_when_idle", False) or self._should_blank():
                    w = max(w, self._blank_width_px())
            w = min(area.width(), w)
            x = max(area.left(), min(center - w // 2, area.right() - w + 1))
            y = max(area.top(), min(top, area.bottom() - h + 1))
            target = QRect(x, y, w, h)

            self.setUpdatesEnabled(False)
            try:
                if QGuiApplication.platformName() != "offscreen":
                    self.clearMask()
                self._collapse_host_target = None
                self._island_cache_key = None
                self._island_cache_val = None
                self._island_bg = None
                self._island_bg_key = None
                self._island_cover_key = None
                self._hold_window_width = w
                self._anchor_cx = target.x() + w // 2
                if self._expanded:
                    panel = self.geometry()
                    panel.moveTopLeft(panel.topLeft() + target.topLeft() - logical.topLeft())
                    panel.setWidth(min(panel.width(), area.width()))
                    panel.setHeight(min(panel.height(), area.height()))
                    panel.moveLeft(max(area.left(), min(panel.left(), area.right() - panel.width() + 1)))
                    panel.moveTop(max(area.top(), min(panel.top(), area.bottom() - panel.height() + 1)))
                    self._island_rect_before = target
                    if getattr(self, '_panel_surface_enabled', False):
                        panel = self._expanded_geometry(target)
                        host = target.united(panel)
                        self.setGeometry(host)
                        self._panel_viewport = panel.translated(-host.topLeft())
                    else:
                        self.setGeometry(panel)
                        self._panel_viewport = self.rect()
                    if self._quick_panel is not None:
                        self._quick_panel.setGeometry(self._panel_viewport)
                        self._quick_panel.update()
                else:
                    self.setGeometry(target)
                    if getattr(self, '_panel_surface_enabled', False):
                        self._reserve_panel_surface()
                    else:
                        self._update_window_mask()
                if self._glass_backdrop is not None:
                    self._glass_backdrop.geometry_changed()
                lyric = self._lyric_win
                if lyric is not None:
                    lyric._follow_anchor = None
                    lyric.apply_geometry(snap_follow=True)
                    lyric.update()
            finally:
                self.setUpdatesEnabled(True)
            if self._owns_aux:
                CONFIG.set("window.x", target.x(), save=False)
                CONFIG.set("window.y", target.y(), save=False)
                CONFIG.set("window.screen_w", area.width(), save=False)
                CONFIG.save()
            self.update()
            log.info("屏幕可用区域变化，已重建窗口区域 (%d, %d; %d×%d)", x, y, w, h)
        except Exception as exc:
            log.debug("屏幕变化重定位失败: %r", exc)

    def _apply_geometry_from_config(self) -> None:
        logical_before = getattr(self, "_collapse_host_target", None)
        self._collapse_host_target = None
        # **先记住当前视觉中心**：宽度一变（比如打开"显示歌名与歌词"）
        # 只改宽度、保持左边缘的话，整颗岛会往右（或往左）平移一截 ——
        # 就是用户说的"每次动设置就从中间往右偏一点"。
        prev = (QRect(logical_before) if logical_before is not None
                else self.geometry() if self.isVisible() else None)
        w = self._target_width()
        h = int(CONFIG.get("window.height", BASE_H))
        x = int(CONFIG.get("window.x", -1))
        y = int(CONFIG.get("window.y", -1))
        # resize 的同步事件不能把中间尺寸的位置写回设置。
        self._geometry_ready = False
        self.resize(w, h)
        if x == -1 or y == -1:
            x, y = self._default_position(w, h)
        else:
            # ---- 一次性搬到新的默认位置 ----
            # 默认位置从"右下角"改成了"顶部居中"，但用户配置里存的是
            # **绝对坐标**，光改默认值对已装过的用户不起作用。
            # 所以这里比一下：如果当前位置正好落在**旧的默认位置**
            # （右下角、边距 24），说明用户从没手动挪过，就帮他搬到新默认；
            # 手动拖过的位置一律保留（用户自己的摆放不该被覆盖）。
            screen = QGuiApplication.primaryScreen()
            if screen is not None:
                geo = screen.availableGeometry()
                old_x = geo.right() - w - 24
                old_y = geo.bottom() - h - 24
                if abs(x - old_x) <= 3 and abs(y - old_y) <= 3:
                    x, y = self._default_position(w, h)
                    CONFIG.set("window.x", x, save=False)
                    CONFIG.set("window.y", y, save=False)
                    CONFIG.save()
                    log.info("位置迁移：右下角默认 -> 顶部居中 (%d, %d)", x, y)
        if prev is not None and w != prev.width() and x == prev.x():
            # 用整数中心（prev.center() 对偶数宽度取 (x1+x2)//2，会少 1px）
            cx = getattr(self, '_anchor_cx', prev.x() + prev.width() // 2)
            x = int(cx - w // 2)
            if prev.y() == y:
                y = prev.y()
            try:
                CONFIG.set("window.x", x, save=False)
                CONFIG.save()
            except Exception as exc:
                log.debug("保存居中后的 x 失败: %r", exc)
            log.info("宽度 %d -> %d，保持中心 %d（x=%d）",
                     prev.width(), w, cx, x)
        # **分辨率变了就重新居中**：配置里存的是绝对坐标，换分辨率/换显示器后
        # 会把岛留在偏右（或偏左）的位置 —— 用户反馈的"改了分辨率又往右偏"。
        try:
            scr2 = QGuiApplication.primaryScreen()
            if scr2 is not None:
                sw = scr2.availableGeometry().width()
                last = int(CONFIG.get("window.screen_w", 0) or 0)
                if last and abs(last - sw) > 2:
                    geo2 = scr2.availableGeometry()
                    x = geo2.left() + (geo2.width() - w) // 2
                    CONFIG.set("window.x", x, save=False)
                    log.info("分辨率变化 %d -> %d，已重新水平居中 x=%d", last, sw, x)
                CONFIG.set("window.screen_w", sw, save=False)
                CONFIG.save()
        except Exception as exc:  # noqa: BLE001
            log.debug("分辨率适配失败: %r", exc)

        x, y = self._clamp_to_screen(x, y, w, h)
        self.move(x, y)
        self._anchor_cx = x + w // 2
        self._geometry_ready = True     # 之后才允许把位置写回配置
        self._settle_center()

    def _clamp_to_screen(self, x: int, y: int, w: int, h: int) -> tuple[int, int]:
        screens = QGuiApplication.screens()
        for s in screens:
            g = s.availableGeometry()
            if (g.left() - w + 60 <= x <= g.right() - 60
                    and g.top() - 10 <= y <= g.bottom() - 40):
                return (max(g.left() - w + 60, min(x, g.right() - 60)),
                        max(g.top(), min(y, g.bottom() - 40)))
        if screens:
            g = screens[0].availableGeometry()
            return (g.right() - w - 24, g.bottom() - h - 24)
        return x, y

    def _apply_opacity(self) -> None:
        self.setWindowOpacity(float(CONFIG.get("window.opacity", 1.0)))

    def _sync_bar_shape(self) -> None:
        """条数变了就重建包络与数据源（长度必须一致，否则插值会错位）。"""
        env = self._band_env
        # Only resize an existing envelope. Startup/resume opens the source
        # on first demand and constructs it with the current configured size.
        if env is None or self._spectrum_open_busy:
            return
        want = self._bar_count()
        if len(env.values) == want:
            return
        try:
            self._retire_spectrum()
            self._band_env = None
            self._band_target = None
            self._ensure_spectrum()
            log.info("音频条数量已切换为 %d 根", want)
        except Exception as exc:
            log.info("重建音频条包络失败: %r", exc)

    @staticmethod
    def _settings_snapshot():
        return {section + '.' + key: value
                for section in ('window', 'lyric', 'behavior')
                for key, value in CONFIG.get(section, {}).items()}

    def apply_config(self) -> None:
        # Timing has no effect on window layout. Apply it even if the panel
        # currently owns the surface and geometry changes must wait.
        self._apply_lyric_offset()
        # 不在截图转场中改变宿主尺寸或遮罩，否则结束交接会错位。
        if self._expand_anim or self._expanded:
            self._settings_pending = True
            if not self._expand_anim and self._quick_panel is not None:
                self._quick_panel.update()
            return
        self._settings_pending = False
        current = self._settings_snapshot()
        previous = getattr(self, '_applied_settings', {})
        changed = {key for key in current if current[key] != previous.get(key)}
        if not changed:
            return
        if changed & {'window.liquid_glass_enabled', 'window.bg_enabled'}:
            if self._glass_backdrop is not None and not self._liquid_glass_active():
                self._glass_backdrop.reset()
                self._glass_material.clear()
        if 'behavior.reflow_interval_ms' in changed:
            self._poll_timer.setInterval(max(100, min(5000, int(
                CONFIG.get('behavior.reflow_interval_ms', 120)))))
        if 'behavior.always_show_buttons' in changed:
            self._buttons_pinned = bool(CONFIG.get('behavior.always_show_buttons', False))
            self._show_buttons(self._buttons_pinned or self._hover)
        geometry_keys = {'window.' + key for key in (
            'width', 'height', 'scale', 'x', 'y', 'show_text', 'show_title',
            'island_show_text', 'text_hidden_gap', 'no_text_width', 'cover_ratio',
            'cover_enabled', 'bars_enabled', 'bar_count', 'bar_width', 'bar_gap',
            'bar_scale', 'bar_right_pad', 'blank_width', 'blank_clock',
            'blank_clock_scale', 'blank_clock_seconds', 'text_width_ratio')}
        geometry_changed = bool(changed & geometry_keys)
        lyric_changed = any(k.startswith('lyric.') for k in changed) or bool(
            changed & {'window.font_family', 'window.scale', 'window.always_on_top', 'window.lock_position',
                       'window.text_color', 'window.accent_color', 'window.color_from_cover',
                       'window.gradient_strength', 'window.animations_off'})
        if 'window.font_family' in changed:
            self._font_family = _overlay_font_family()
        # 设置应用后让独立歌词窗按新参数重算（字号/缩放/宽度等）
        try:
            lw = getattr(self, "_lyric_win", None)
            if lw is not None and lyric_changed:
                lw.reload_config()
        except Exception as exc:
            log.debug("通知歌词窗刷新失败: %r", exc)
        """设置面板改动后重新应用。

        缩放与尺寸可能同时被改过，所以这里统一走一遍：
        先按配置定尺寸，再让按钮/封面按当前 scale 重算，
        否则会出现"窗口变大了但按钮还是旧尺寸"。
        """
        self._bg_key = ()
        cover_changed = bool(changed & {'window.scale', 'window.cover_border',
                                       'window.cover_ratio', 'window.height'})
        if cover_changed:
            self._cover_rev = -1
        # 帧率与取色都可能在设置里改过，重新应用
        if 'window.island_fps' in changed:
            self._apply_island_fps()
        # **让岛样式的布局缓存失效**。
        # 缓存键是一组配置值的快照，设置里改了任何一项（例如
        # "显示歌名与歌词"）都必须重算，否则界面还是旧布局 ——
        # 用户报的"关闭显示歌名歌词的设置无效"就是这个原因：
        # 配置改了，但缓存里还留着按旧配置算好的布局。
        self._island_cache_key = None
        self._island_cache_val = None
        # 背景图也要重画：它的外观受「两端圆角」影响，
        # 不清就会留着按旧圆角画好的那张（用户报过"设置里无法调整"）。
        self._island_bg = None
        self._island_bg_key = None

        s = self.scale()
        if geometry_changed:
            self._apply_geometry_from_config()
        if 'window.scale' in changed:
            for b in self._buttons:
                b.apply_scale(s)
        if cover_changed:
            self._maybe_rebuild_cover()
        # 设置生效当帧就对齐窗口和胶囊尺寸，避免首次暂停沿用旧宽度。
        if geometry_changed:
            self._sync_capsule_window()
            self._layout_buttons()
        if getattr(self, "_panel_surface_enabled", False) and (geometry_changed or "window.expand_scale" in changed):
            self._reserve_panel_surface()

        if 'window.opacity' in changed:
            self._apply_opacity()
        flags = self.windowFlags()
        if CONFIG.get("window.always_on_top", True):
            flags |= Qt.WindowStaysOnTopHint
        else:
            flags &= ~Qt.WindowStaysOnTopHint
        # Settings may be saved while the logical island lives inside a larger
        # transparent host. Drop its old mask before resizing, then install the
        # mask at the new size. Otherwise the clock is cropped at the old x.
        self.setUpdatesEnabled(False)
        try:
            if geometry_changed and QGuiApplication.platformName() != "offscreen":
                self.clearMask()
            self._config_show = True
            try:
                was_visible = self.isVisible()
                if flags != self.windowFlags():
                    self.setWindowFlags(flags)
                    if was_visible:
                        self.show()
            finally:
                self._config_show = False
            self._update_window_mask()
        finally:
            self.setUpdatesEnabled(True)
        # 独立歌词窗的字体/字号/颜色/位置都可能刚被改过，重算一次。
        # 关掉开关时这里也会把它收起来（_sync_lyric_window 内部处理）。
        self._sync_lyric_window()
        if (geometry_changed or lyric_changed) and self._lyric_win is not None and self._lyric_win.isVisible():
            self._lyric_win.apply_geometry()
            self._lyric_win.update()
        self._sync_pause_visibility()
        self._sync_bar_shape()
        self._applied_settings = self._settings_snapshot()
        self.update()

    # ------------------------------------------------------------ 轮询/时钟
    def _poll(self) -> None:
        """轮询播放器状态。

        **放到后台线程跑**（用户反馈"从暂停到正常的过程还是会掉帧卡顿"）。

        实测定位：恢复播放后每约 185ms 会出现一次 15~18ms 的 `tick`，
        而绘制只要 0.3ms —— 卡顿来自 UI 线程上跑的 `engine.poll()`。
        它内部会读窗口标题、走 UIA、必要时还会**载入新曲**
        （`_load_track` -> `resolve_song` / `fetch_lyrics` / `fetch_cover`，
        这些是网络请求；缓存命中时是十几毫秒的 JSON 解析，
        缓存未命中的第一次会卡住整个界面几百毫秒）。

        120fps 的预算是 8.33ms，所以只要 poll 花 16ms，那一帧必掉。
        把它挪出 UI 线程后，动画不再被轮询打断。

        并发保护：`_poll_busy` 保证同一时刻只有一次 poll 在跑
        （poll 会改引擎状态，重入会读到半更新的数据）。
        """
        if self._resources_closed() or getattr(self, "_poll_busy", False):
            return
        self._poll_busy = True

        def worker():
            changed = False
            try:
                changed = bool(self.engine.poll())
            except Exception as exc:
                log.exception("轮询异常: %r", exc)
            if changed and not self._resources_closed():
                # **回到主线程**刷界面：Qt 控件只能在主线程碰。
                try:
                    self._poll_changed.fired.emit()
                except Exception as exc:
                    log.debug("轮询变化信号发送失败: %r", exc)
            self._poll_busy = False

        try:
            self._poll_work.submit("poll", worker)
        except Exception as exc:
            self._poll_busy = False
            log.warning("轮询线程启动失败，等待下一轮重试: %r", exc)
        self._sync_bar_shape()


    def _on_poll_changed(self) -> None:
        """后台轮询发现变化 -> 主线程刷新界面。"""
        try:
            self._refresh_snapshot()
        except Exception as exc:
            log.debug("刷新快照失败: %r", exc)

    def _apply_lyric_offset(self) -> None:
        offset = int(CONFIG.get("behavior.lyric_offset_ms", 0))
        if getattr(self._snap, "lyric_offset_ms", 0) == offset:
            return
        self._refresh_snapshot()

    def _schedule_lyric_boundary(self, snap: Snapshot) -> None:
        """Land the next UI sample on a near cue instead of quantizing it to 60 ms."""
        timer = self._ui_timer
        if not timer.isActive():
            return
        remaining = getattr(snap, "next_lyric_in", None)
        interval = _UI_SAMPLE_MS
        if remaining is not None and 0. < remaining < _UI_SAMPLE_MS / 1000.:
            # On Windows the media clock may still report the same 15.6 ms
            # tick after a precise Qt timeout. Allow one clock quantum before
            # treating it as a stalled source, then revert to the normal rate.
            deadline = (snap.song_id, snap.index, remaining)
            now = time.perf_counter()
            if deadline != self._last_cue_deadline:
                self._last_cue_deadline = deadline
                self._cue_deadline_since = now
            elapsed = now - self._cue_deadline_since
            if elapsed < _MEDIA_CLOCK_QUANTUM + .002:
                interval = max(4, math.ceil((remaining - elapsed) * 1000))
        else:
            self._last_cue_deadline = None
        if timer.interval() != interval:
            timer.setInterval(interval)

    def _refresh_snapshot(self) -> None:
        was_playing = self._snap.is_playing
        previous_cue = self._snap.index
        snap = self.engine.snapshot()
        self._schedule_lyric_boundary(snap)
        self._stabilize_paused_lyric(snap)
        self._settle_lyric_clock(snap)
        self._snap = snap
        if snap.is_playing != was_playing:
            self._sync_playback_demand()
        self._maybe_rebuild_cover()
        self._update_play_button()
        self._sync_lyric_window()
        if snap.is_playing != was_playing:
            # 暂停时由岛的动画时钟读到旧标志后启动条子渐落。
            if snap.is_playing:
                self._island_was_playing = True
        panel = self._quick_panel
        if panel is not None and ((self._expanded and snap.index != previous_cue)
                                  or (snap.is_playing != was_playing and panel.isVisible())):
            panel.refresh()
        self.update()

    def _sync_playback_demand(self) -> None:
        """Wake the island on the observed playback edge, including from zero width."""
        if not self._snap.is_playing:
            self._set_spectrum_demand(False)
            return
        self._idle_since = 0.0
        if self._resources_closed() or not _style_is_island(self):
            return
        self._update_blank_morph(False)
        if getattr(self, "_pause_auto_hidden", False):
            self._sync_pause_visibility(refresh_lyrics=False)
        if self.isVisible():
            self._sync_island_timer(playing=True, busy=True)
            self._ensure_spectrum()

    def _settle_lyric_clock(self, snap: Snapshot) -> bool:
        """Cancel scrolling on clock acquisition or a confirmed position jump."""
        ready = getattr(snap, "cue_ready", getattr(snap, "position_ready", True))
        revision = getattr(snap, "position_revision", 0)
        same_song = snap.song_id == self._snap.song_id and snap.name == self._snap.name
        retimed = (same_song and getattr(snap, "lyric_offset_ms", 0)
                   != getattr(self._snap, "lyric_offset_ms", 0))
        if retimed:
            # Manual timing changes can go backwards inside the normal
            # anti-jitter window. Discard pre-adjustment animations and queues.
            self._lyric_window_clock_waiting = True
        if snap.index >= 0 or not same_song:
            self._seek_in_intro = False
        if not ready:
            self._lyric_window_clock_waiting = True
            if self._lyric_clock_waiting:
                return False
            self._lyric_clock_waiting = True
        elif snap.lines and (retimed or self._lyric_clock_waiting
                             or revision != self._lyric_clock_revision):
            # A natural repeat previews the opening pair like a fresh track.
            # A deliberate seek into the intro still waits for the first cue.
            if not retimed or revision != self._lyric_clock_revision:
                self._seek_in_intro = (same_song and snap.index < 0 and not self._lyric_clock_waiting
                                       and not getattr(snap, "repeat_restart", False))
            self._lyric_clock_waiting = False
            self._lyric_clock_revision = revision
        else:
            return False
        self._anim.stop()
        self._anim_t = 1.0
        self._anim_from = self._anim_to = -1
        self._anim_old_is_lyric = False
        self._anim_old_island = None
        self._scroll_offset = self._scroll_hold = 0.0
        self._scroll_at = time.monotonic()
        self._index_for_scroll = snap.index if ready else -1
        self._island_scroll_text = ""
        self._sync_island_scroll(self._island_lyric_text(snap), animate=False)
        return True

    # -------------------------------------------------------- 独立歌词窗
    def _lyric_pair_now(self) -> tuple[str, str]:
        """算当前该显示的两行（**不依赖歌词窗是否已创建**）。

        规则（用户确认过）：
          · 有翻译 -> (原文, 翻译)
          · 无翻译 -> (当前句, 下一句)
        抽出来放在 overlay 上，是因为"要不要显示歌词窗"必须先知道
        有没有内容 —— 没内容就不该创建/显示窗口。

        **跨歌连续**（用户要求："上一首歌结束时，最后一句歌词直接滚动到
        下一首的第一句歌词，中间不要断"）：
        换歌那一瞬间，把"新歌第一句"当成当前句、"旧歌最后一句"当成它的
        上一句 —— 也就是新歌第一句是从**旧歌最后一句**的位置被推上来的，
        视觉上就是一句话连续滚过去，中间没有空白帧。
        """
        snap = getattr(self, "_snap", None)
        if snap is None:
            return "", ""
        if not getattr(snap, "cue_ready", getattr(snap, "position_ready", True)) and snap.state is not State.NO_LYRIC:
            preview = getattr(snap, "lyric_preview", "")
            if preview:
                return preview, "歌词预览 · 等待同步"
            return "", ""
        lines = getattr(snap, "lines", ())
        idx = int(getattr(snap, "index", -1))
        song = int(getattr(snap, "song_id", 0) or 0)

        # 换歌：新歌还没有当前行（index=-1）时，先拿第一句顶上，
        # 让动画从"旧歌最后一句 -> 新歌第一句"接上
        pair_song = (song, getattr(snap, 'name', ''))
        if pair_song != getattr(self, "_pair_song", None):
            self._pair_song = pair_song
            self._pair_handover = True
            # 粘性交接的起点（见下面"空档用上一句顶住"那段）
            self._pair_handover_at = time.monotonic()
            # A slow request must not leave the previous text on screen until
            # the next cue. There may be no poll change during the wait.
            if not self._resources_closed():
                self._lyric_hold.start()
        # Loading is not a lyric cue. Keep the displayed pair unchanged for
        # the bounded handover in _sync_lyric_window; never enqueue a status
        # message or relabel the old line as cue -1 of the new song.
        if not lines and snap.state is State.RESOLVING:
            return "", ""
        if not lines or not (0 <= idx < len(lines)):
            # 新歌还没有当前行（index=-1）：先拿第一句顶上，
            # 让动画从"旧歌最后一句 -> 新歌第一句"接上
            if lines and idx < 0:
                if self._seek_in_intro:
                    return "", ""
                idx = 0
            else:
                # ⚠️ **一行都没有时，用"粘性交接"顶住整段空档。**
                #
                # 踩过的坑（用户反馈："纯音乐怎么还在显示上一首的歌词"，
                # 测试里则是"换歌空档旧内容被提前清掉、中间断帧"）：
                #
                # ① `_pair_handover` 原来只在"有行"那条分支里被消费，
                #    而换歌瞬间 `lines` 正好是空的 —— 交接文本白白放着。
                # ② 改成在这条分支消费之后**又踩了一次**：那个标志是
                #    "用一次就清"，于是空档的第 1 帧顶住了、第 2 帧就没了，
                #    歌词窗看到两行全空就把内容清掉 —— 中间断开
                #    （实测 2 帧空白）。
                #
                # 所以这里用**时间窗口**而不是"用一次就清"：
                # 换歌后的 `_HANDOVER_HOLD_S` 秒内，只要还没有新歌词，
                # 就一直用交接的那一句顶着。新歌第一句一到，下面正常
                # 分支立刻接手，交接自然失效。
                #
                # ⚠️⚠️ **两条硬约束（用户第五次反馈"纯音乐还是在显示上一句"
                # 就是因为缺了它们）**：
                #
                #   ① **不许退回 `_last_lyric_shown`。**
                #      原来这里在 `_lyric_handover` 为空时退回"上一次显示过的
                #      那一句" —— 而引擎一判定"这首歌没歌词"就会把
                #      `_lyric_handover` 清成空，正好触发这个兜底，
                #      于是旧歌词**永远有得顶**、窗口永不关闭。
                #   ② **引擎已确认"没歌词"时立刻停止顶替。**
                #      时间窗口只是给"取歌词那几百毫秒"留的，
                #      不是给"这首歌没歌词"留的。
                #
                # 判据必须是 `is True`（三态标志：None=解析中 / False=有歌词 /
                # True=确认没歌词）。写成 `bool(...)` 会把"解析中(None)"
                # 也算成没歌词，切歌交接就整段失效了。
                _resolved_no_lyric = (
                    getattr(self.engine, "_no_lyric_resolved", None) is True)
                handover = str(
                    getattr(self.engine, "_lyric_handover", "") or "")
                since = getattr(self, "_pair_handover_at", 0.0)
                if (handover.strip() and since and not _resolved_no_lyric
                        and (time.monotonic() - since) <= _HANDOVER_HOLD_S):
                    return handover, ""

                # ⚠️ **确认没歌词时，歌词窗也要显示那一句提示语。**
                #
                # 用户反馈（第六次，截图）："岛里的是变了，单独的没有" ——
                # 岛走 `_island_lyric_text`（已经会显示"纯音乐，请欣赏"），
                # 独立歌词窗走**本函数**；这里原来一律返回空，
                # 于是歌词窗只能被收起，那片旧文字就留在屏幕上。
                # 现在返回与岛**同一句**提示语，两个窗口保持一致。
                #
                # 判据用 `_lyric_has_lines`（最直接："这首歌现在有没有行"）
                # 加上三态值，避免"还没解析"被误判成"没歌词"。
                if _resolved_no_lyric or not bool(
                        getattr(self.engine, "_lyric_has_lines", False)):
                    msg = str(getattr(self._snap, "message", "") or "")
                    if not msg.strip():
                        msg = ("纯音乐，请欣赏"
                               if getattr(self.engine.lyrics,
                                          "is_instrumental", False)
                               else "暂无歌词")
                    return msg, ""
                return "", ""

        ts, original = lines[idx]
        trans = ""
        try:
            from .. import lang as _lang
            trans = _lang.lookup_translation(self._trans_map(), ts) or ""
        except Exception as exc:
            log.debug("取翻译失败: %r", exc)

        # 旧歌的最后一句仍在歌词窗上一张位图中。这里直接给新歌第一句，
        # 一次滚动就能把旧句推出、新句带入；插入过渡专用的中间行会造成
        # "旧句→中间行→新句"连续滚两遍。
        self._pair_handover = False

        if trans.strip():
            return str(original), str(trans)
        nxt = str(lines[idx + 1][1]) if idx + 1 < len(lines) else ""
        return str(original), nxt

    def _sync_lyric_window(self) -> None:
        if not self._owns_aux:
            return
        if getattr(self, '_user_hidden', False):
            if self._lyric_win is not None:
                self._lyric_win.hide()
            return
        # **转场动画期间冻结歌词窗**：这几天它本来就要被隐藏，
        # 继续跑同步/resize 只会和动画抢合成资源（收起卡顿的来源之一）。
        if getattr(self, "_expand_anim", False):
            return

        # **换歌后强制刷新歌词窗**：两首纯音乐之间文字都是"纯音乐，请欣赏"，
        # set_pair 会因为"内容没变"直接返回，导致颜色不跟着新封面更新。
        try:
            sid = getattr(self._snap, "song_id", None)
            lw = getattr(self, "_lyric_win", None)
            if lw is not None and sid != getattr(self, "_lyric_sid_seen", None):
                self._lyric_sid_seen = sid
                lw._strip_key = None        # 文字位图缓存失效 -> 用新颜色重画
                lw._old_strip_key = None
                lw.update()
        except Exception as exc:  # noqa: BLE001
            log.debug("换歌刷新歌词窗失败: %r", exc)

        # **拖动进度 / 大跳**：位置变化超过 2.5 秒时，歌词窗直接落位，
        # 不做逐句翻页（否则会"连跳几句"，和实际歌词对不上）。
        try:
            # Keep the position and cue from the same playback sample. A seek
            # can land before Qt receives the corresponding snapshot.
            pos_now = self._snap.position
            last_pos = getattr(self, "_lyric_pos_seen", None)
            song_now = getattr(self._snap, "song_id", None)
            last_song = getattr(self, "_lyric_pos_song_seen", None)
            index_now = int(getattr(self._snap, "index", -1))
            last_index = getattr(self, "_lyric_index_seen", None)
            self._lyric_pos_seen = pos_now
            self._lyric_pos_song_seen = song_now
            self._lyric_index_seen = index_now
            lw0 = getattr(self, "_lyric_win", None)
            # 普通换句即使状态轮询间隔较长，也只跨一行，仍应向上滚动。
            # 只有同歌一次跳过多句时才按拖动/大跳直接落位。
            if (lw0 is not None and last_pos is not None
                    and song_now == last_song and last_index is not None
                    and ((abs(index_now - last_index) > 1
                          and abs(pos_now - last_pos) > 2.5)
                         or (index_now < last_index
                             and pos_now < last_pos - 0.6))):
                lw0._snap_next = True
        except Exception as exc:  # noqa: BLE001
            log.debug("歌词大跳检测失败: %r", exc)

        """把当前歌词推进独立歌词窗（内容 / 显隐 / 位置）。

        **默认关闭**（用户选择"默认关闭，设置里手动开"），
        所以没开时这里立刻返回，不创建任何窗口、不产生任何开销。
        """
        # 快捷面板打开时不显示/不重建歌词窗（面板会盖住它）
        # 面板展开 **或正在做展开/收起动画** 时都让位：
        # 之前只在面板可见时让位，收起动画一开始面板就隐藏了，
        # 歌词窗立刻弹回来贴到正在缩小的卡片上。
        # 转场期间由 _expand_step 统一控制歌词窗的淡入淡出。
        # 常规同步若在中途 show/hide，会覆盖转场进度并产生跳帧。
        if getattr(self, "_expand_anim", False):
            return
        if getattr(self, "_expanded", False):
            try:
                lw = self._lyric_win
                if lw is not None and lw.isVisible():
                    lw.hide()
            except Exception as exc:
                log.debug("忽略异常（overlay）: %r", exc)
            return
        if not bool(CONFIG.get("lyric.enabled", False)):
            if self._lyric_win is not None and self._lyric_win.isVisible():
                self._lyric_win.hide()
            return
        ready = getattr(self._snap, "cue_ready", getattr(self._snap, "position_ready", True))
        if not ready:
            self._lyric_window_clock_waiting = True
        l1, l2 = self._lyric_pair_now()
        has_text = bool(l1.strip() or l2.strip())
        # **两行都空时不创建也不显示**（前奏还没到第一句、或这首歌没歌词）。
        # 否则屏幕上会留一个 120x273 的透明空窗 —— 看不见但确实存在，
        # 既不美观，也让"歌词窗到底开没开"难以判断。
        #
        # **但换歌的短暂空档不能清空**（用户要求："上一首歌结束时，
        # 最后一句歌词直接滚动到下一首的第一句歌词，中间不要断"）：
        # 换歌后 `lines` 会先空一下（歌词还在解析），这时若把窗口清掉，
        # 旧歌最后那句就"消失"了，下一首第一句再凭空冒出来 —— 正是要避免的。
        # 所以短暂空档先留着旧内容；持续为空（真的没歌词）才收起。
        if not has_text:
            self._lyric_empty_frames = getattr(
                self, "_lyric_empty_frames", 0) + 1
        else:
            self._lyric_empty_frames = 0
        # 40 帧 ≈ 0.33s（按 120fps 算）：够覆盖"换歌取歌词"的空档，
        # 又不至于在真的没歌词时留下一个空窗太久。
        #
        # ⚠️ **"留住旧内容"只对"换歌那一小段"有效，且有明确的时间上限。**
        #
        # 用户反馈（第四次）："纯音乐怎么还在显示上一首的歌词"。
        # 这个保留机制的本意是"换歌解析的一小段先用旧句顶住"，可
        # **纯音乐永远等不到新歌词** —— 于是旧内容一直留着；
        # 而且 `_lyric_empty_frames` 是**按帧**计的，帧率低的时候
        # 40 帧能拖到几秒。
        #
        # 现在改成：只有"换歌窗口内（`_HANDOVER_HOLD_S`）**并且确实有
        # 交接文本可顶**"时才保留。窗口一过就放弃，让窗口按空内容收起。
        #
        # ⚠️ **而且引擎一旦判定"这首歌没有歌词"，立刻停止保留。**
        # 否则 `_lyric_empty_frames` 要数到 40 帧（实测约 0.8s）才收起，
        # 用户在这段时间里看到的仍然是上一首的歌词 ——
        # 这正是他反复反馈的"纯音乐还是在显示上一句"。
        #
        # 注意判据必须是 `is True`（三态标志：None=解析中 / False=有歌词 /
        # True=确认没歌词）。写成 `bool(...)` 会把"解析中"也算成没歌词，
        # 把换歌交接整个禁掉，表现就是"中间断一下"（实测踩过）。
        _resolved_no_lyric = self._snap.state is State.NO_LYRIC
        _since = getattr(self, "_pair_handover_at", 0.0)
        _has_handover = bool(self._lyric_win is not None and
                             (self._lyric_win._line1 or self._lyric_win._line2))
        _in_window = bool(_since) and (time.monotonic() - _since) <= _HANDOVER_HOLD_S
        hold_old = (not has_text and self._snap.state is State.RESOLVING
                    and not _resolved_no_lyric
                    and _in_window and _has_handover
                    and self.isVisible()
                    and self._lyric_win is not None
                    and self._lyric_win.isVisible())
        if hold_old:
            return
        show_wanted = (has_text and self.isVisible()
                       and not getattr(self, "_user_hidden", False))
        if not show_wanted and self._lyric_win is None:
            return
        win = self._ensure_lyric_window()
        if win is None:
            return
        if not show_wanted:
            # 空内容直接清空并隐藏，避免先启动一次“滚向空白”的动画。
            win.clear()
            if win.isVisible():
                win.hide()
            return
        cue = (getattr(self._snap, "song_id", None),
               int(getattr(self._snap, "index", -1)))
        revision = getattr(self._snap, "position_revision", 0)
        clock_pending = (self._lyric_window_clock_waiting
                         or revision != self._lyric_window_clock_revision)
        if ready and self._snap.lines and clock_pending:
            # Don't consume a clock correction while lyrics are still loading.
            self._lyric_window_clock_waiting = False
            self._lyric_window_clock_revision = revision
            win._snap_next = True
        elif getattr(self._snap, "lyric_preview", "") and cue != win._cue:
            win._snap_next = True
        elif not self._snap.is_playing and cue != win._cue:
            # A seek or fresh lyric data may update a paused view, without a push.
            win._snap_next = True
        win.set_pair(l1, l2, cue=cue)
        # 内容变化时 set_pair 自己重算；这里只在主岛位置改变时跟随。
        if win.tracks_overlay():
            anchor = (self.x(), self.y(), self.width(), self.height())
            visible = win.isVisible()
            if not visible or anchor != getattr(win, "_follow_anchor", None):
                win._follow_anchor = anchor
                win.apply_geometry(snap_follow=not visible)
        # Transitions own windowOpacity until they hand the lyric back.
        # A cancelled panel reveal can leave a visible QWidget fully transparent.
        if not getattr(self, "_lyric_ramp_at", 0.) and win.windowOpacity() < .01:
            win.setWindowOpacity(1.)
        if not win.isVisible():
            win.show()
            # **显示后立刻抬到最上层**：两个窗口都带置顶标志时，
            # "谁最后被激活谁在上面"。主悬浮窗一旦被激活（按热键、
            # 点托盘、点它自己）就会压住歌词窗 —— 而两窗在纵向是有
            # 重叠的（歌词窗比悬浮窗高得多），被压住时**上半行整行看不见**，
            # 表现就是用户说的"有时候显示有时候不显示"。
            try:
                self._maintain_component_stack(force=True)
            except Exception as exc:
                log.debug("歌词窗置顶失败: %r", exc)



    def _ensure_lyric_window(self) -> LyricWindow | None:
        """惰性创建歌词窗。创建失败返回 None（不影响主窗口）。"""
        if self._lyric_win is not None:
            return self._lyric_win
        try:
            self._lyric_win = LyricWindow(self)
            log.info("独立歌词窗已创建（跟随=%s，颜色=%s，字号=%d）",
                     bool(CONFIG.get("lyric.follow", True)),
                     CONFIG.get("lyric.color_mode", "bar"),
                     int(CONFIG.get("lyric.size", 30) or 30))
        except Exception as exc:
            log.info("独立歌词窗创建失败: %r", exc)
            self._lyric_win = None
        return self._lyric_win

    def _tick_lyric_window(self) -> None:
        if self._expand_anim:
            return  # The panel transition owns position and opacity until handoff.
        # 不可见就什么都不用推进（每帧省 0.3~0.5ms）
        lw = getattr(self, "_lyric_win", None)
        if lw is not None and not lw.isVisible():
            return
        """推进歌词窗与唱片窗的动画。由岛定时器每帧调用。"""
        # 收起结束后歌词窗的 150ms 淡入
        try:
            at = float(getattr(self, "_lyric_ramp_at", 0.0) or 0.0)
            if at:
                r = (time.monotonic() - at) / 0.15
                lw = self._lyric_win
                if r >= 1.0:
                    self._lyric_ramp_at = 0.0
                    if lw is not None:
                        lw.setWindowOpacity(1.0)
                elif lw is not None:
                    lw.setWindowOpacity(max(0.0, min(1.0, r)))
                    self.update()
        except Exception as exc:
            log.debug("忽略异常（overlay）: %r", exc)
        # **快捷面板打开时，歌词窗让位**：
        # 它每秒会自己 show()/raise_() 一次，会把面板盖住。
        # 面板展开 **或正在做展开/收起动画** 时都让位：
        # 之前只在面板可见时让位，收起动画一开始面板就隐藏了，
        # 歌词窗立刻弹回来贴到正在缩小的卡片上。
        if getattr(self, "_expanded", False):
            try:
                lw = self._lyric_win
                if lw is not None and lw.isVisible():
                    lw.hide()
            except Exception as exc:
                log.debug("忽略异常（overlay）: %r", exc)
            return
        win = self._lyric_win
        if win is not None and win.isVisible():
            # 上滚由歌词窗自己的 16ms 时钟推进；主岛帧率变化不再拖慢歌词。
            # 跟随模式下悬浮窗可能刚被拖动，位置要跟上
            if win.tracks_overlay():
                anchor = (self.x(), self.y(), self.width(), self.height())
                if anchor != getattr(win, "_follow_anchor", None):
                    win._follow_anchor = anchor
                    win.apply_geometry()
            # Group stacking is maintained by _tick for both windows, also
            # while paused or expanded. Raising only lyrics splits the group.
        # ---------------- 唱片窗 ----------------

    def _start_pause_fade(self) -> None:
        """启动暂停渐弱（独立定时器驱动，16ms 一帧）。

        为什么不挂在 _island_tick 里：那样要求它在暂停期间被**反复调用**，
        而实测只要有任何一条路径提前 return（或被别的定时器饿死），
        整个动画就不会发生 —— 用户反馈"调到 3 秒也一瞬间就停"就是这个。
        独立定时器由 Qt 直接驱动，不依赖别的逻辑，稳得多。

        **起点用"屏幕上每条当时的实际高度"，不是包络电平。**
        用户要求："每条音频条分别从暂停时对应的高度开始减弱"。
        用包络电平的问题：各频段电平可能凑巧相近（甚至同值），
        于是六根条从同一个高度一起降，看起来像"先都到最大再一起减弱"。
        直接记高度就没有这个偏差 —— 暂停那一刻屏幕上多高，就从多高落下。
        """
        heights = list(getattr(self, "_island_last_heights", []) or [])
        if len(heights) != island.ISLAND_BARS or max(heights) <= 0:
            # 还没有有效高度（例如刚启动）时，退回包络/峰值兜底
            lv = None
            if self._band_env is not None:
                try:
                    lv = [max(0.0, float(v))
                          for v in (self._band_env.values or [])]
                except Exception:
                    lv = None
            if not lv or max(lv) < 0.02:
                lv = [float(getattr(self, "_island_peak_level", 0.12))] \
                    * island.ISLAND_BARS
            heights = island.bars_from_bands(lv, True, lo=1.0,
                                             hi=float(island.ISLAND_BAR_MAX))

        # ---- 起点太低时用"近期可见高度"兜底 ----
        #
        # ⚠️ 这是"暂停动画好像没有了"的真正原因（用户两次反馈：
        #    "条子暂停时的动画是没有了懂吗，不是太短了"）。
        # 日志实证：
        #     [计时 fade] 启动：时长 1.30s  各条起点高度 [3.0, 3.0, 3.0, 3.0, 3.0, 3.0]
        # 3px 是**最低高度**（bar_lo）—— 在**安静段落**按暂停时，
        # 条子本来就贴着底线，从 3px 收到 3px 等于什么都没发生，
        # 时长调到 3 秒也看不出来。
        #
        # 修法：用**近期（约 2 秒内）见过的最高条高**作为参照，
        # 形状仍按当前各条的相对高低，只是整体抬到那个高度再落下。
        # 这样无论在哪一刻暂停，渐弱都看得见。
        c = self._island_cache()
        lo, hi = float(c["bar_lo"]), float(c["bar_hi"])
        ref = float(getattr(self, "_recent_bar_top", 0.0) or 0.0)
        cur_top = max(heights) if heights else lo
        ref = max(ref, cur_top)
        if ref > cur_top + 1.5 and ref > lo + 3.0:
            # 当前太矮 -> 按比例抬到近期高度（保留各条相对高低）
            scale = (ref - lo) / max(1e-6, cur_top - lo)
            heights = [lo + (h - lo) * scale for h in heights]
            log.info("[计时 fade] 起点过低（%0.1fpx），按近期高度抬到 %0.1fpx",
                     cur_top, max(heights))

        self._pause_fade_heights = [float(h) for h in heights]
        self._pause_fade_from = max(heights)
        self._pause_fade_start = time.monotonic()
        self._pause_fade_frames = 0
        # 播放中见过的最高条高（约 2 秒窗口）——暂停渐弱的起点参照
        self._recent_bar_top = 0.0
        self._recent_bar_top_at = 0.0

        if self._pause_fade_timer is None:
            self._pause_fade_timer = QTimer(self)
            self._pause_fade_timer.timeout.connect(self._pause_fade_step)
        # **间隔要用"目标帧率"，不能用当前岛间隔。**
        #
        # 用户反馈"有些切换动画的帧率还是不够高，还有卡顿"。
        # 渐弱原来写死 16ms（约 62fps），改成跟岛帧率一致之后又踩了一个坑：
        # 暂停发生的那一刻，岛可能正处在**降频状态**（暂停静止是 8fps、
        # 纯黑是 2fps），于是抄到的间隔是 125ms —— 渐弱自己变成了 8fps，
        # 卡得比以前更厉害（实测 frames=2 / 350ms）。
        # 正确做法：用 `_island_fps_want`（用户设定的帧率），
        # 因为 `_sync_island_timer` 一旦发现渐弱在跑就会立刻把岛拉回满帧。
        want = int(getattr(self, "_island_fps_want", 120) or 120)
        self._pause_fade_timer.start(max(4, int(round(1000.0 / want))))
        log.info("[计时 fade] 启动：时长 %.2fs  各条起点高度 %s",
                 self._pause_fade_seconds(),
                 [round(h, 1) for h in heights])
        self.update()
        from ..diag import diag_log
        diag_log("开始渐弱", "时长=%.2fs 起点高度=%s 当前条高=%s",
                 self._pause_fade_seconds(),
                 [round(h, 1) for h in heights],
                 [round(h, 1) for h in (getattr(self, "_island_last_heights",
                                               []) or [])])

    def _pause_fade_step(self) -> None:
        """渐弱的一帧：重绘；到时间就停下并释放定时器。

        **最后一帧必须落在"暂停态"上**（各条 = bar_lo）。
        这里踩过一个观感很差的坑：结束时只把状态清掉就去重绘，
        于是那一帧走的是"暂停静态"分支 —— 各条是 bar_lo（约 4px）
        的**实心**矮条；而上一帧还是"旧高度 + 近乎全透明"。
        两者一对比，用户看到的就是"条子先慢慢消失，然后又冒出来一截"
        （反馈原话）。所以收尾必须**显式把 fade 推到 0**
        （scale=0.25 时各条正好等于 bar_lo），让终点连续。
        """
        start = getattr(self, "_pause_fade_start", 0.0)
        rise_start = getattr(self, "_resume_rise_start", 0.0)
        # 渐强期间也由这个定时器驱动重绘，直到它自己收尾
        if rise_start and not getattr(self, "_resume_rise_done", True):
            self._resume_rise_frames = getattr(self, "_resume_rise_frames", 0) + 1
            k = self._resume_rise_k()
            self.update()
            if k >= 1.0:
                self._resume_rise_start = 0.0
                if self._pause_fade_timer is not None:
                    self._pause_fade_timer.stop()
                el = time.monotonic() - rise_start
                n = self._resume_rise_frames
                log.info("[计时 rise] 结束：共 %d 帧，历时 %.2fs => %.0f fps",
                         n, el, (n / el) if el > 0 else 0.0)
            return
        if not start:
            if self._pause_fade_timer is not None:
                self._pause_fade_timer.stop()
            return
        self._pause_fade_frames = getattr(self, "_pause_fade_frames", 0) + 1
        elapsed = time.monotonic() - start
        total = self._pause_fade_seconds()
        if elapsed >= total:
            if self._pause_fade_timer is not None:
                self._pause_fade_timer.stop()
            # **置"已完成"标志，而不是清 _pause_fade_start**。
            # 清 start 会让绘制端算出 fade=1.0（等于"满高"），
            # 于是终点帧反而画成"暂停前的样式" —— 用户反馈的
            # "慢慢消失然后又显示了暂停前一帧" 就是这个机制。
            # 置 done 后绘制端会把 fade 当成 0（各条落到 bar_lo），
            # 终点与"暂停静态"完全一致，不会有跳变。
            self._pause_fade_done = True
            self.update()
            log.info("[计时 fade] 结束：共 %d 帧，历时 %.2fs（终点=最低高度）",
                     self._pause_fade_frames, elapsed)
            from ..diag import diag_log
            diag_log("渐弱结束", "共 %d 帧 历时 %.2fs", self._pause_fade_frames,
                     elapsed)
            # 终点帧已经排进事件队列，稍后再清掉起点高度
            self._pause_fade_heights = []
            return
        self.update()
        from ..diag import diag_log
        # 每 0.1 秒记一行，能看出条子是否真的在逐帧下降
        diag_log("渐弱中", "第 %d 帧  elapsed=%.0fms  条高=%s",
                 self._pause_fade_frames, elapsed * 1000,
                 [round(h, 1) for h in (getattr(self, "_pause_fade_heights_dbg",
                                                []) or [])],
                 min_gap=0.1)

    # ------------------------------------------------------------------
    # 恢复播放时的**渐强**（渐弱的镜像）
    #
    # 用户反馈："从暂停到播放的动画不够流畅，中间有卡顿"。
    # 实测抓到确凿证据：恢复那一刻条子**从最低直接跳到当前高度**
    #     +265ms  跳变 10px（条高 9 -> 19）
    # 因为暂停侧有"降下去"的动画，而恢复侧**没有对应的动画** ——
    # 一恢复就直接按真实频谱画，于是"啪"地弹起来，看着就是顿一下。
    #
    # 这里补上镜像动画：从 bar_lo 平滑涨到当前真实高度，
    # 时长用同一个 `window.pause_fade_ms`（用户只调一个值就够）。
    # ------------------------------------------------------------------
    def _start_resume_rise(self) -> None:
        """恢复播放：条子从最低高度平滑涨回真实高度。"""
        self._resume_rise_start = time.monotonic()
        self._resume_rise_done = False
        # 帧计数：用户报"从暂停到正常掉帧"，而渐弱那边一直有
        # `[计时 fade] 共 N 帧` 的日志、渐强没有 —— 所以一直没测到它。
        # 补上之后，日志里直接能看到渐强的真实帧率。
        self._resume_rise_frames = 0
        if self._pause_fade_timer is None:
            self._pause_fade_timer = QTimer(self)
            self._pause_fade_timer.timeout.connect(self._pause_fade_step)
        want = int(getattr(self, "_island_fps_want", 120) or 120)
        self._pause_fade_timer.start(max(4, int(round(1000.0 / want))))
        log.info("[计时 rise] 启动：时长 %.2fs  目标帧率 %d",
                 self._pause_fade_seconds(), want)
        self.update()

    def _resume_rise_k(self) -> float:
        """渐强系数：0 = 还贴在最低高度，1 = 完全按真实高度。"""
        if getattr(self, "_resume_rise_done", True):
            return 1.0
        st = getattr(self, "_resume_rise_start", 0.0)
        if not st:
            return 1.0
        span = max(0.05, self._pause_fade_seconds())
        k = min(1.0, (time.monotonic() - st) / span)
        if k >= 1.0:
            self._resume_rise_done = True
            return 1.0
        # 与渐弱用**同一条曲线**（motion.soft_release）：条子高度的变化
        # 必须严格单调 —— 用户对渐弱有硬要求"不要先涨一点再降"，
        # 渐强作为它的镜像也不该回弹（否则涨过头再落，看着像抖了一下）。
        return motion.soft_release(k)

    def refresh_from_engine(self) -> None:
        """在界面线程处理引擎后台发来的状态更新。"""
        try:
            self._refresh_snapshot()
        except Exception as exc:
            log.debug("刷新快照失败: %r", exc)

    def _hug_capsule_width(self, pad_l: int | None = None,
                           cover_sz: int | None = None,
                           bars_w: int | None = None,
                           bars_r: int | None = None,
                           *, height: int | None = None) -> int:
        """关掉文字时"刚好包住封面 + 条子 + 间隙"的紧凑胶囊宽度。

        **不依赖布局缓存**：早先这里读 _island_cache()["cap_w"]，而缓存
        是按旧窗口宽度算的，动画中新旧混用会得到 147 这种错值
        （实际应为 125），胶囊宽度就跳。这里自己按当前尺寸重算。
        """
        target = getattr(self, "_collapse_host_target", None)
        h = height if height is not None else (
            target.height() if target is not None else self.height())
        fit = h / float(island.ISLAND_H) if island.ISLAND_H else 1.0
        if cover_sz is None:
            try:
                cr = float(CONFIG.get("window.cover_ratio", 0.72))
            except (TypeError, ValueError):
                cr = 0.72
            cover_sz = max(8, int(round(h * max(0.35, min(0.95, cr)))))
        if pad_l is None:
            pad_l = island.cover_left_inset(h, cover_sz)
        if bars_w is None:
            # 条子区域宽度按**配置的条数与宽度**算，
            # 否则调多 / 调宽会把条子顶出胶囊
            _bn = self._bar_count()
            _bw = self._bar_width()
            bars_w = (_bn * _bw + (_bn - 1) * island.ISLAND_BAR_GAP) * fit
        if bars_r is None:
            bars_r = pad_l
        try:
            ratio = float(CONFIG.get("window.text_hidden_gap", 1.35))
        except (TypeError, ValueError):
            ratio = 1.35
        ratio = max(0.0, min(8.0, ratio))
        hair = int(round(cover_sz * ratio))
        return max(40, pad_l + cover_sz + hair + bars_w + bars_r)

    def _want_window_width(self, *, height: int | None = None) -> int:
        """这一帧**窗口应该有多宽**。

        用户要求（原话）："没有歌词时这个岛的长度还要能调的更长"。

        规则：
          · 有歌词（或关掉了文字但仍有内容）-> 用 `window.width`（用户设的宽度）
          · 没有歌词可显示               -> 用 `window.no_text_width`
            （0 = 不单独设置，也跟着 `window.width`）

        **为什么要动窗口宽度而不只是画得短一点**：
        胶囊最宽只能等于窗口宽度。若只在窗口内部画短，用户把
        `no_text_width` 填得比 `window.width` 大也不会有任何变化 ——
        "调得更长"就成了空话。所以歌词消失时把**窗口**也收/放到那个宽度，
        并且**保持中心不动**（用户之前明确要求过形变要"从中间展开"）。
        """
        w = int(self.width())
        try:
            want = int(round(float(CONFIG.get("window.no_text_width", 0) or 0)))
        except (TypeError, ValueError):
            want = 0
        # 用户设的目标宽度（**不是当前窗口宽度**！）
        #
        # ⚠️ 踩过的坑：这里一开始写的是 `w`（当前宽度）。歌词消失时窗口被缩到
        # 300，等歌词回来，"有歌词"分支返回的就是 300 —— 于是窗口**再也涨不
        # 回去**，永远卡在窄态。目标宽度必须始终来自配置。
        try:
            base = int(round(float(CONFIG.get("window.width", w) or w)))
        except (TypeError, ValueError):
            base = w
        if want <= 0:
            # 没设"无歌词宽度" -> 目标宽度取 `window.width`，
            # **但不能比"紧凑胶囊"还窄**。
            #
            # ⚠️ 为什么加这个 max：用户把「隐藏文字时的间距」调大之后
            # 胶囊会变宽，而胶囊最宽只能等于窗口宽度 —— 于是拖到头
            # （800%）也看不出变化，用户会当成"还是调不上去"
            # （他反馈了三次）。现在窗口会跟着一起长，让这个设置真的生效。
            # 用 `_hug_capsule_width()`（纯计算，不读 self.width()），
            # 所以不会引入"读宽度又写宽度"的反馈循环。
            return max(base, self._hug_capsule_width(height=height))
# 有没有歌词可显示（关掉文字开关时也算"没有"）
        if bool(_text_cfg(self)["show_text"]):
            try:
                l1, l2 = self._lyric_pair_now()
            except Exception:
                l1 = l2 = ""
            if (l1 or "").strip() or (l2 or "").strip():
                return base
        # 夹在合理范围内：至少能包住封面 + 条子
        hug = self._hug_capsule_width(height=height)
        return max(hug, min(max(base, hug), want))

    def _update_no_text_state(self, snap) -> None:
        """维护"当前有没有歌词可显示"这个**稳定状态**（带滞回）。

        ⚠️ 为什么必须缓存、不能每帧现算（用户反馈"关掉歌词后它现在又会闪烁了"）：

        我上一轮把窗口宽度做成"有歌词 -> `window.width`，没歌词 ->
        `window.no_text_width`"。但**判断有没有歌词的那句
        `_lyric_pair_now()` 会读 `self.width()`** —— 于是形成反馈循环：

            窗口 320（窄态）-> 算出"没有歌词" -> 保持 320   ← 自洽
            窗口 510（宽态）-> 算出"有歌词"   -> 要 510     ← 也自洽

        两个状态**互相推翻**，每隔一帧翻转一次。实测窗口宽度在
        **320 ↔ 510 之间每帧震荡**（12 秒内来回 556 次），
        屏幕上就是剧烈闪烁。

        修法：把"有没有歌词"做成**带滞回的状态位**，只在真实歌词内容
        变化时更新（由 `_island_tick` 在换歌/换句时调用），
        绝不在"算宽度"的过程中重新判断。这样宽度对状态是单调函数，
        不存在互相推翻的可能。
        """
        try:
            show_text = bool(_text_cfg(self)["show_text"])
        except Exception:
            show_text = True
        self._no_text_state = not (show_text and getattr(snap, "lines", ()))

    def _sync_capsule_window(self) -> None:
        compact = getattr(self, "_collapse_host_target", None)
        width = compact.width() if compact is not None else self.width()
        if getattr(self, "_expanded", False) or getattr(self, "_expand_anim", False):
            return
        reserve = self._blank_width_px() if (
            CONFIG.get('window.blank_when_idle', False) or self._should_blank()) else 0
        if reserve > width:
            self._set_window_width(reserve)
        """把窗口宽度对齐到 `_want_window_width()`。

        ⚠️ **只在用户真的启用了"没歌词时缩短"时才动窗口。**
        踩过的坑（用户反馈："岛调整不了大小了"）：
        这个方法原来无条件把窗口设成 `_want_window_width()`，而后者在
        `no_text_width <= 0` 时返回 `window.width` —— 于是**每帧都把窗口
        拉回配置值**，用户在设置里改宽度、或手动拖窗口，下一帧就被覆盖。
        完整版没有这个问题，因为它的宽度只在"纯黑形变"时被改。

        现在：`no_text_width <= 0`（默认，= 不启用自动缩短）时**直接返回**，
        窗口宽度完全交给用户/设置；只有用户显式填了"没有歌词时的长度"，
        才由这里按歌词有无自动伸缩。
        """
        try:
            want_cfg = int(round(float(
                CONFIG.get("window.no_text_width", 0) or 0)))
        except (TypeError, ValueError):
            want_cfg = 0
        if want_cfg <= 0:
            # ⚠️ **未设「没有歌词时的长度」时也不是什么都不做。**
            #
            # 还要保证"当前没有文字可显示"时窗口**不小于紧凑胶囊** ——
            # 否则用户把「隐藏文字时的间距」调大（最高 800%）后，
            # 胶囊会被窗口宽度截断，看着还是"调不上去"（他反馈了三次）。
            # 只在 `_no_text_state`（缓存的状态位）为真时才动，
            # 且只放大、不缩小，所以不影响"岛可以自由调大小"的行为。
            if not self.isVisible():
                return
            if bool(getattr(self, "_no_text_state", False)):
                want2 = int(self._hug_capsule_width())
                if want2 > width + 1:
                    self._set_window_width(want2)
            return
        if not self.isVisible():
            return
        try:
            want = max(reserve, int(self._want_window_width()))
        except Exception:
            return
        if abs(want - width) < 2:
            return                       # 已经对了，一个字都不动
        self._set_window_width(want)

    def _normal_capsule_width(self) -> int:
        """正常（非纯色）状态下的胶囊宽度。

        显示文字时胶囊铺满窗口；关掉文字时是紧凑胶囊（见上）。
        **不走布局缓存**，避免动画中拿到按旧宽度算出来的值。
        """
        host_target = getattr(self, "_collapse_host_target", None)
        w = host_target.width() if host_target is not None else self.width()
        # Read just this flag on the paint path, including its legacy fallback.
        show_text = CONFIG.get('window.island_show_text', None)
        if show_text is None:
            show_text = CONFIG.get('window.show_text', True)
        if show_text:
            return min(w, int(CONFIG.get('window.width', w)))
        return min(w, self._hug_capsule_width())

    def _morph_to_blank(self) -> bool:
        """当前是否要朝"纯色态"形变（决定动画方向）。"""
        return self._should_blank()

    def _update_blank_morph(self, blank=None, now=None) -> bool:
        """Advance the compact pause transition on its existing paint cadence."""
        if self._expanded or self._expand_anim:
            return False
        if blank is None:
            blank = self._morph_to_blank()
        if now is None:
            now = motion.now()
        self._sync_blank_clock(blank, now)
        want = float(blank)
        if want != self._blank_morph_want:
            self._blank_morph_want = want
            self._blank_morph_at = now
            self._blank_morph_from = self._blank_morph
            self._blank_morph_anim = True
            try:
                ms = int(CONFIG.get("window.blank_width_anim_ms", 260))
            except (TypeError, ValueError):
                ms = 260
            ms = round(max(0, min(1500, ms)) * motion.scale() * .90)
            distance = abs(want - self._blank_morph_from)
            self._blank_morph_span = (max(40.0, ms * max(.0625, distance) ** .5
                                          * motion.burst_factor(self, 'blank', now))
                                      if ms > 0 and distance > 0.0 else 0.0)

        if not self._blank_morph_anim:
            return False

        span = getattr(self, '_blank_morph_span', 234.0) / 1000.0
        elapsed = now - self._blank_morph_at
        if span <= 0 or elapsed >= span or motion.animations_off():
            self._blank_morph = want
            self._blank_morph_anim = False
        else:
            start = self._blank_morph_from
            self._blank_morph = start + (want - start) * motion.flow(elapsed / span)
        return True

    def _sync_blank_width(self) -> None:
        """纯色形变期间的窗口宽度对齐。

        历史上这里有一份独立实现，和 `_sync_capsule_window()` 每帧互相打架
        （两边各自 resize，窗口在两个宽度之间抖）。现在**只保留一个实现**，
        这里纯粹委托，避免再出现"两个方法抢着改窗口尺寸"。
        """
        return self._sync_capsule_window()

    def _update_window_mask(self) -> None:
        # Qt 的 offscreen 插件没有原生窗口区域，反复设置位图掩码再销毁
        # 窗口会在 C++ 对象回收时崩溃；无屏测试只验证绘制，跳过热区。
        if QGuiApplication.platformName() == "offscreen":
            return
        # 动画期间**完全不碰 mask**：每帧 clearMask()/setMask() 都要重算窗口区域，
        # 是"果冻动画卡顿"的主要来源，而且会引起闪烁。
        if getattr(self, "_expanded", False) or getattr(self, "_expand_anim", False):
            return
        """让窗口的可点击区域**贴合胶囊形状**（含真正的圆角）。

        ⚠️ 这里踩过两个把外观搞坏的坑，必须记下来：

        ① 第一版用 QRegion 拼"两个矩形"来近似圆角：
               QRegion(cap_x+r, 0, w-2r, h) | QRegion(cap_x, r, w, h-2r)
           QRegion 只能表示矩形并集，得到的是**直角矩形**（四角是方的），
           用户一眼看出来："不是大哥你要不看看这是啥"（截图里胶囊成了方角）。

        ② 第二版改成画一张黑色不透明、其余透明的 QPixmap，
           再用 `setMask(pm.mask())`。**这个也不能用**：
           `setMask(QBitmap)` 的转换是 **MaskInColor** —— 颜色匹配，
           黑色会被当成"透明"（默认掩码色就是黑），结果是**整个窗口
           什么都不显示**（实测掩码形状是对的、但窗口一片空白）。

        可靠做法：**自己构造 1-bit 掩码位图**（Format_Mono）。
        位图里"置位"的点会被保留，完全绕开颜色匹配。
        """
        try:
            # **掩码必须覆盖整块窗口内容**：原来按 _capsule_width() 算，
            # 而拖动/纯黑态时窗口宽度与胶囊宽度会不一致 —— 结果掩码比内容窄，
            # 文字被裁进一个小圆里（用户截图：只剩下半个时钟数字）。
            target = getattr(self, "_collapse_host_target", None)
            # Keep the whole logical island available while pause/play morphs.
            # A mask frozen at the short clock shape clips resumed content.
            cap_w = target.width() if target is not None else self.width()
            cap_x = float(self._capsule_x(cap_w))
            w, h = self.width(), (getattr(self, "_collapse_host_target", None).height()
                                   if getattr(self, "_collapse_host_target", None) is not None
                                   else self.height())
            if w <= 0 or h <= 0:
                return
            ratio = self._island_corner_ratio()

            # Qt 在本机把灰度黑色转成掩码置位；白色是裁掉区域。
            # 极性反了会只保留四角，甚至看起来像整窗直角/闪烁。
            shape = QImage(w, h, QImage.Format_Grayscale8)
            shape.fill(255)
            sp = QPainter(shape)
            sp.setRenderHint(QPainter.Antialiasing, True)
            sp.setPen(Qt.NoPen)
            sp.setBrush(QColor(0, 0, 0))
            # 与绘制用**同一个**路径，保证点击热区与外观完全一致
            mask_path = island.island_capsule_path(float(cap_w), float(h), ratio)
            mask_path.translate(float(cap_x), 0.0)
            sp.drawPath(mask_path)
            # 原生位图掩码只有一位精度，向外留出抗锯齿余量。
            # 透明窗口仍由真实路径绘制外形，不让掩码锯齿裁掉白边。
            from PySide6.QtGui import QPen
            sp.strokePath(mask_path, QPen(QColor(0, 0, 0), 6.0))
            sp.end()
            region = QRegion(QBitmap.fromImage(shape))
            if target is not None:
                region.translate(0, target.y() - self.y())
            self.setMask(region)
        except Exception as exc:
            log.debug("设置窗口掩码失败: %r", exc)

    def _capsule_width(self) -> float:
        """当前帧胶囊的宽度。

        正常态 = 内容需要的宽度（关掉文字时是紧凑胶囊）。
        暂停形变时，按 `_blank_morph` 插值到 `window.blank_width`。
        """
        normal = float(self._normal_capsule_width())
        morph = float(getattr(self, "_blank_morph", 0.0) or 0.0)
        if morph > 0.0:
            blank = float(self._blank_width_px())
            if blank == 0:
                # 隐藏态收成较小胶囊再渐隐，不压成一根竖线。
                target = getattr(self, '_collapse_host_target', None)
                height = target.height() if target is not None else self.height()
                blank = min(normal, max(float(height), normal * 0.6))
            normal = normal + (blank - normal) * min(1.0, morph)
        return float(max(1.0, normal))

    def _capsule_x(self, cap_w: float | None = None) -> float:
        """胶囊在窗口内的左偏移 —— **始终让胶囊中心保持不动**。

        用户反馈（原话）："从暂停到正常为什么改成了从一边展开而不是保持
        从中间展开，不要这样"。

        踩过的坑：这里原来按"窗口靠屏幕哪一侧"贴边对齐
            · 靠左 -> 返回 0（左对齐）
            · 靠右 -> 返回 w - cw（右对齐）
        想法是"窗口变窄时胶囊别往一边跑"，但实际观感正好相反 ——
        胶囊是**贴着一侧长出来**的，看着像"从一边展开"。
        而且它用的是 `self.width()`，形变期间那个值**已经收窄了**，
        于是算出来的偏移还会随动画一起漂。

        正确做法：让胶囊在**当前窗口**里水平居中；
        但**纯黑形变期间**要用"冻结的窗口宽度"，否则中心会随动画漂。

        ⚠️ 这里踩过两次，两个坑都要避开：

          ① 只用 `_hold_window_width`：它只在 `_sync_blank_width()` 里被写。
             如果那条链没跑（比如**没开纯黑**），它就一直停在**旧值**
             （实测：窗口已缩到 320，它还记着 510），算出来的偏移把胶囊
             推到右边 —— 胶囊着墨列 (95, 319)，窗口 320 宽，左边空出 95px。
             用户反馈："我关闭窗内显示歌词后它的显示有 bug"。
          ② 只用 `self.width()`：纯黑形变期间窗口会收窄到纯色宽度，
             拿当时的 `self.width()` 算中心，胶囊会随动画一起漂，
             看着像"从一边展开"而不是从中间 —— 用户明确要求过
             "不要从一边展开，要从中间"。

        所以：**形变中（`_blank_morph` 在 0~1 之间）用冻结宽度，
        其他时候用当前宽度。** 两个坑同时避开。
        """
        host_target = getattr(self, "_collapse_host_target", None)
        if host_target is not None:
            cw = float(self._capsule_width() if cap_w is None else cap_w)
            return max(0.0, host_target.x() - self.x()
                       + (host_target.width() - cw) / 2.0)
        elif 0.0 < float(self._blank_morph) < 1.0:
            w = float(getattr(self, "_hold_window_width", 0.0)
                      or self.width())
        else:
            w = float(self.width())
        cw = float(self._capsule_width() if cap_w is None else cap_w)
        return max(0.0, (w - cw) / 2.0)

    def _maintain_component_stack(self, force=False) -> None:
        if not CONFIG.get('window.always_on_top', True) or not self.isVisible():
            return
        now = time.monotonic()
        if not force and now - getattr(self, '_stack_checked_at', 0.0) < .4:
            return
        self._stack_checked_at = now
        from .window_stack import raise_group
        raise_group(self)

    def _tick(self) -> None:
        self._fullscreen_guard()
        self._maintain_component_stack()
        # 后台取色算完了就换上去（线程安全：只读一个元组引用）
        self._apply_palette_result()
        # 播放态 <-> 纯色态 的宽度过渡（用户要求"缩小或放大的过程"）。
        # 放在最前面：尺寸先对，下面的布局/绘制才按正确宽度算。
        self._sync_blank_width()
        # Wake from a stable or hidden state. Once visible, the island timer
        # owns the full transition, including the last paint and hide.
        if not (self._blank_morph_anim or self._blank_clock_anim) or not self.isVisible():
            changed = self._update_blank_morph()
            self._sync_pause_visibility()
            if self._blank_morph_anim or self._blank_clock_anim:
                self._sync_island_timer(playing=False, busy=True)
            elif changed:
                lyric = self._lyric_win
                if lyric is not None and lyric.isVisible():
                    lyric.update()
                self.update()

        snap = self.engine.snapshot()
        self._schedule_lyric_boundary(snap)
        self._stabilize_paused_lyric(snap)
        settled_clock = self._settle_lyric_clock(snap)
        position_ready = getattr(snap, "cue_ready", getattr(snap, "position_ready", True))
        clock_changed = position_ready != getattr(self._snap, "cue_ready", getattr(self._snap, "position_ready", True))
        # 更新"有没有歌词"这个**状态位**（带滞回），供 `_want_window_width()`
        # 决定窗口宽度。必须在这一行之后（`snap` 才有值），也必须**先于**
        # 下面任何可能触发 `_sync_capsule_window()` 的分支。
        self._update_no_text_state(snap)
        state_changed = snap.state != self._snap.state
        song_changed = snap.song_id != self._snap.song_id
        idx_changed = snap.index != self._snap.index
        if idx_changed and self._expanded and self._quick_panel is not None and not self._expand_anim:
            self._quick_panel.refresh()
        # **播放状态的变化也要算"变了"**。
        # 早期只比 state/song/index，而播放/暂停这三者都不变，
        # 于是界面层的 _snap 一直停在旧值上（上面 refresh_from_engine
        # 的注释里记了完整的排查过程）。
        playing_changed = bool(snap.is_playing) != bool(self._snap.is_playing)

        # 长歌词滚动：独立于歌词切换动画、由本轮的轮询定时器驱动。
        # 放在最前面，这样即使下面某个分支提前 return，滚动也不会停
        # （早先把滚动挂在动画定时器上，一旦动画结束滚动就卡住）。
        if position_ready and not settled_clock and self._scroll_tick(snap):
            self.update()

        if song_changed:
            # 换歌：旧句跨歌没有意义，动画从"无旧句"开始；
            # 但**歌名要做过渡**（旧歌名 -> 新歌名），否则会硬切。
            old_title = self._snap.name or ""
            self._anim_old_title = old_title
            # **歌名过渡要自己记一个"待过渡"标志**。
            #
            # ⚠️ 踩过的坑（用户原话："每次切歌时标题会在上一首的和现在的
            # 歌名来回闪烁"）：
            # 原来判定条件是 `_anim_t < 1.0 and _anim_old_title != name`。
            # 问题是 `_anim_t` 是**歌词动画**的进度，而歌词每换一句就
            # 把它归零一次 —— 于是歌名的交叉淡化被反复重新触发：
            # 旧名淡出 -> 新名淡入 ->（歌词又动了一下）-> 旧名又淡出 …
            # 屏幕上就是两个歌名来回闪。
            #
            # 现在用一个专属标志：只有**换歌**才置位，过渡走完就清掉；
            # 歌词动画再怎么动都不会重新触发歌名过渡。
            self._title_anim_pending = bool(old_title) and old_title != snap.name
            # 过渡起点（绘制端按它算新旧歌名的透明度）
            if self._title_anim_pending:
                self._title_anim_at = motion.now()
                self._title_anim_span = 0.32 * motion.scale() * motion.burst_factor(self, 'title')
                # 切歌脉冲：封面在 300ms 内轻微放大再回位
                self._pulse_at = motion.now()
            # 旧句属于上一首歌，不是"本歌的上一句"：禁止交叉动画
            self._anim_old_is_lyric = False
            # 条子短暂压平，加载完再起来（用户选择的行为）。
            # 注意这里必须自己取时间：早先写成 now（那是 _island_tick 里的
            # 局部变量），导致换歌分支直接抛 NameError —— 换歌时整个 tick
            # 挂掉，界面就表现为"闪一下/卡一下"。
            self._loading_until = time.monotonic() + self.LOADING_FLAT_SEC
            # **丢掉采集缓冲里的旧样点**。
            # 用户反馈："每次切歌的时候音频条都会跳得非常高，过几秒后才正常"。
            # 原因是滚动缓冲里还留着**上一首歌**的样点（分析取的是"最近
            # 1024 点"），旧歌副歌能量高，于是新歌刚起时条子先按旧数据
            # 弹到很高；同时包络快起慢落，要好几秒才落回真实水平。
            # 清掉缓冲 + 归零包络，换歌瞬间就从干净状态重新开始。
            self._flush_spectrum()
            if self._band_env is not None:
                try:
                    self._band_env.values = [0.0] * len(self._band_env.values)
                    self._bar_fall_at = None
                    self._band_target = None
                except Exception as exc:
                    # 记日志而不是 pass：静默失败会让"切歌时条子弹一下"
                    # 这个已经修好的问题看起来又复发了，却查不到原因。
                    log.debug("换歌时清空包络失败: %r", exc)
            self._snap = snap
            if playing_changed:
                self._sync_playback_demand()
            self._maybe_rebuild_cover()
            self._update_play_button()
            self._reset_scroll(snap.index)
            self._sync_island_scroll(self._island_lyric_text(snap),
                                     animate=False)
            if position_ready and not settled_clock:
                self._start_lyric_anim(from_idx=-1, to_idx=snap.index)
            self._sync_lyric_window()
            self.update()
            return

        if state_changed or playing_changed or clock_changed or settled_clock:
            self._snap = snap
            if playing_changed:
                self._sync_playback_demand()
            self._update_play_button()
            self._sync_lyric_window()
            # ⚠️ **绝对不要在这里改 `_island_was_playing`。**
            #
            # 这是"暂停渐弱"失效的**真正原因**，踩了很多次才定位到：
            # 原来这里写的是
            #     self._island_was_playing = bool(snap.is_playing)
            # 而真实暂停的调用顺序是
            #     ① _tick() -> 发现 playing_changed -> 把标志置成 False
            #     ② 下一帧 _island_tick() 里 `if was_playing` 不成立
            # 于是渐弱**从来没启动过**，_island_tick 直接画静止帧，
            # 屏幕上条子一帧就落到最低高度（用户反复反馈
            # "条子的减弱动画还是看不多"、"按了暂停之后就直接变成0了"）。
            #
            # 让 _island_tick 发现暂停并启动渐落。恢复时由刷新快照入口对齐标志。
            self.update()
            return

        if idx_changed and position_ready:
            # **先取出旧句文本，再替换快照**。
            # 早先是先 self._snap = snap 再由 _start_lyric_anim 从
            # self._snap.lines[prev] 里读旧句 —— 那时 _snap 已经是新的
            # 歌词表，索引可能对不上（换歌/歌词长度变化时会取到错的句子）。
            lines = self._snap.lines
            prev = self._snap.index
            # 必须在这里取（_snap 还是旧的），而且要用 _display_line ——
            # 动画退场的应该是**用户正在看的那段文字**（可能是译文），
            # 不能固定取原文，否则选了翻译时退场会闪出原文。
            old_text = (self._display_line(prev)
                        if 0 <= prev < len(lines) else None)

            self._snap = snap
            self._reset_scroll(snap.index)
            self._sync_island_scroll(self._island_lyric_text(snap),
                                     animate=True)
            # 是否允许交叉动画由 _start_lyric_anim 依据 old_text 决定
            self._start_lyric_anim(from_idx=prev, to_idx=snap.index,
                                   old_text=old_text)
            self._sync_lyric_window()
            self.update()
            return

        # 进度标签只有**卡片样式**才画。
        #
        # 灵动岛没有进度显示，但这里原来无条件每 60ms 算一次并
        # self.update()，于是岛样式下**每秒空转重绘约 63 次**。
        # 用户暂停后看到"条子还在动/还在监听"，就是这个空转造成的观感
        # （实测：暂停后频谱读取确实是 0，但重绘仍在继续）。
        # 所以先判样式，岛样式直接跳过 —— 暂停时界面才真正完全静止。
        if str(CONFIG.get("window.style", "card")) != "island":
            txt = self._progress_label(snap)
            if txt != self._progress_text:
                self._progress_text = txt
                self._snap.raw_position = snap.raw_position
                self.update()

    # ------------------------------------------------------------ 滚动
    # 岛歌词开始滚动前的"抢跑"像素（负偏移 = 略微超出起点一点）
    ISLAND_SCROLL_START = 16.0
    # 默认滚动速度；实际值取设置里的 window.bar_scroll_speed
    SCROLL_SPEED = 26.0      # 每秒左移像素
    SCROLL_HOLD = 2.2        # 滚到末尾后停留几秒再回到开头
    SCROLL_DELAY = 0.7       # 行首先停一下再开始滚

    def _reset_scroll(self, index: int) -> None:
        """换行时把滚动状态归零。"""
        if index != self._index_for_scroll:
            self._index_for_scroll = index
            self._scroll_offset = 0.0
            self._scroll_hold = 0.0
            self._scroll_at = time.monotonic()

    def _scroll_tick(self, snap: Snapshot) -> bool:
        """推进长歌词的横向滚动。返回是否需要重绘。

        只在"当前行确实放不下"时才工作；短歌词一行都不动，
        所以不会平白增加重绘次数。
        """
        import time as _t

        idx = snap.index
        if idx < 0 or not snap.lines or idx >= len(snap.lines):
            if self._index_for_scroll != -1:
                self._reset_scroll(-1)
            return False
        if idx != self._index_for_scroll:
            self._reset_scroll(idx)
            return True

        # 只有播放中才滚动（暂停时文字应当在原地不动）
        if not snap.is_playing:
            self._scroll_at = _t.monotonic()
            return False

        now = _t.monotonic()
        dt = now - self._scroll_at
        self._scroll_at = now
        if dt <= 0 or dt > 1.0:
            return False

        text = snap.lines[idx][1]
        rect = self._lyric_rect()
        font = self._cached_font(self._s(CONFIG.get("window.lyric_size", 15)), True)
        over = QFontMetrics(font).horizontalAdvance(text) - rect.width()
        if over <= 1.0:
            # 放得下，不需要滚动
            if self._scroll_offset != 0.0:
                self._scroll_offset = 0.0
                return True
            return False

        if self._scroll_offset < 0.0:
            # 行首停顿
            self._scroll_offset += self.SCROLL_SPEED * dt
            if self._scroll_offset > 0.0:
                self._scroll_offset = 0.0
            return True

        if self._scroll_offset < over:
            self._scroll_offset = min(over,
                                      self._scroll_offset + self.SCROLL_SPEED * dt)
            self._scroll_hold = 0.0
            return True

        # 已滚到末尾：停留一会儿再回到行首重来
        self._scroll_hold += dt
        if self._scroll_hold >= self.SCROLL_HOLD:
            self._scroll_hold = 0.0
            self._scroll_offset = -self.SCROLL_DELAY
        return True

    def _fullscreen_guard(self) -> None:
        if not CONFIG.get("behavior.hide_when_fullscreen", True):
            if self._hidden_by_fullscreen:
                self._hidden_by_fullscreen = False
                if not self._user_hidden and not self._pause_fully_hidden():
                    self.show()
            return
        try:
            full = win32_api.is_fullscreen_foreground()
        except Exception:
            full = False
        if full:
            # Remember fullscreen suppression even while a paused zero-width
            # island is already hidden, so resuming cannot show over it.
            self._hidden_by_fullscreen = True
            if self.isVisible():
                self.hide()
        elif not full and self._hidden_by_fullscreen:
            self._hidden_by_fullscreen = False
            if not self._user_hidden and not self._pause_fully_hidden():
                self.show()

    def _update_play_button(self) -> None:
        playing = self._snap.is_playing
        self.btn_play.set_svg(icons.PAUSE_ICON if playing else icons.PLAY_ICON)
        self.btn_play.setToolTip("暂停" if playing else "播放")

    def _stabilize_paused_lyric(self, snap) -> None:
        """Freeze the visible cue at confirmed pause and release on resume or seek."""
        if (snap.is_playing or self._expanded or self._expand_anim
                or not getattr(snap, "cue_ready", getattr(snap, "position_ready", True))
                or getattr(snap, "lyric_offset_ms", 0) != getattr(self._snap, "lyric_offset_ms", 0)
                or getattr(snap, "position_revision", 0) != getattr(self._snap, "position_revision", 0)):
            self._pause_lyric_hold = None
            return
        if self._snap.is_playing:
            lyric = self._lyric_win
            if lyric is not None:
                lyric.freeze_for_pause()
            if snap.song_id == self._snap.song_id:
                index = self._snap.index
                if lyric is not None and lyric._cue is not None and lyric._cue[0] == snap.song_id:
                    index = lyric._cue[1]
                # Allow a seek that came with the pause to reach its destination.
                # A cue can be several lines ahead of the visible animation when
                # dense lyric updates were already queued before the pause.
                if snap.index == self._snap.index or abs(snap.position - self._snap.position) <= 0.8:
                    self._pause_lyric_hold = (snap.song_id, index, snap.position)
        hold = self._pause_lyric_hold
        if hold is None:
            return
        song, idx, pos = hold
        if snap.song_id != song or abs(snap.position - pos) > 0.8:
            self._pause_lyric_hold = None
        elif 0 <= idx < len(snap.lines):
            snap.index = idx

    def _fast_toggle_play(self) -> None:
        self._pulse_at = motion.now()
        self.engine.toggle_play(origin="island")
        self.update()

    def _on_toggle_play(self) -> None:
        self._fast_toggle_play()

    # ------------------------------------------------------------ 动画
    # ------------------------------------------------------------ 歌词文字
    #
    # 「中日英分别选择原文/翻译」的核心：先逐行判定语言，再按该语言的
    # 设置决定显示原文还是译文。译文按**时间戳**对齐（tlyric 是稀疏的，
    # 不能按下标取），缺失时回退到原文。
    def _trans_map(self) -> dict:
        """当前歌曲的 时间(毫秒) -> 译文 映射。

        歌曲和翻译内容共同决定缓存；相同行数不代表同一首歌或同一份译文。
        """
        trans = self._snap.trans
        key = (self._snap.song_id, tuple(trans))
        if self._trans_map_key == key and self._trans_map_val is not None:
            return self._trans_map_val
        from .. import lang as _lang
        self._trans_map_key = key
        self._trans_map_val = _lang.translation_map(trans)
        return self._trans_map_val

    def _display_line(self, idx: int) -> str:
        """取第 idx 行**该显示的文字**（可能是原文，也可能是译文）。"""
        lines = self._snap.lines
        if not (0 <= idx < len(lines)):
            return ""
        ts, original = lines[idx]
        from .. import lang as _lang
        which = _lang.classify(original)
        mode = CONFIG.get(f"window.lyric_{which}_mode", "original")
        if str(mode) != "translation":
            return original
        trans = _lang.lookup_translation(self._trans_map(), ts)
        return _lang.pick_text(original, trans, "translation", which)

    def _start_lyric_anim(self, from_idx: int, to_idx: int,
                          old_text: str | None = None) -> None:
        """启动歌词切换动画。

        参数 old_text 是**旧句文本**，由调用方在替换快照之前取好再传入。
        不要在函数里从 self._snap 读 —— 那时快照可能已经被换掉了。

        两个容易让"动画有时候不出现"的坑，都在这里：
          1. 索引**跳跃**时（一次跳过好几行，比如拖动进度条或在别处切歌），
             每一帧都会重新触发动画，画面看起来就一直是静止的。
             所以规定：动画进行中不打断，等它走完。
          2. from == to 时直接返回，但如果上一次动画刚结束、_anim_t 已经是 1，
             就会停在"没有动画的静止态"。这里改成显式落到静止态，
             保证 _anim_t 与 _anim_from/_to 三者始终自洽。

        是否允许交叉动画由 old_text 决定（内部会设 _anim_old_is_lyric）：
        传了 old_text 说明"这是本歌的上一句歌词"，可以做动画；
        没传（换歌、跳转）就只能硬切，否则会把上一首歌的句子也画出来。
        """
        # 换歌时传 None：明确禁止交叉动画（避免显示上一首歌的歌词）
        self._anim_old_is_lyric = old_text is not None

        if not CONFIG.get("behavior.lyric_animation", True):
            self._anim_t = 1.0
            self._anim_from = self._anim_to = -1
            self.update()
            return

        if from_idx == to_idx:
            # 没有行变化：确保处于"动画已结束"状态，而不是半途
            self._anim_t = 1.0
            self._anim_from = self._anim_to = -1
            self.update()
            return

        # 记下"上一句"的文本。
        # 岛样式只显示一行，绘制时拿不到旧行（snapshot 里只有当前行），
        # 所以必须在切换的瞬间把旧文本留一份给动画用。
        #
        # **优先用调用方传入的 old_text**：调用方是在替换快照之前取的，
        # 一定是真正的上一句。从 self._snap.lines[from_idx] 读是兜底
        # （旧路径），在换歌/歌词表变化时可能取到错的句子。
        if old_text is not None:
            self._anim_old_island = old_text
        else:
            lines = self._snap.lines
            if 0 <= from_idx < len(lines):
                # 同样按"用户在看的那段文字"取（可能是译文）
                self._anim_old_island = self._display_line(from_idx)
                # 兜底路径读到的确实是一句歌词，允许动画
                self._anim_old_is_lyric = True
            else:
                # 取不到旧句（换歌、跳转）：宁可硬切，也不要拿
                # 上一首歌的句子来做交叉 —— 那会两首歌的词同时可见。
                self._anim_old_is_lyric = False
                self._anim_old_island = None
                self._anim_t = 1.0
                self._anim_from = self._anim_to = -1
                self.update()
                return

        # 正在动画中就让它走完，避免索引连续变化时反复重启（看起来像没动画）。
        # 注意用 state() 而不是 isActive() —— PySide6 的 QVariantAnimation
        # 上没有暴露 isActive()（那是 QAbstractAnimation 的方法），
        # 直接调会抛 AttributeError 让整帧绘制挂掉。
        try:
            running = self._anim.state() == QAbstractAnimation.State.Running
        except Exception:
            running = False
        if running and self._anim_t < 0.9:
            return

        self._anim_from = from_idx
        self._anim_to = to_idx
        self._anim_t = 0.0
        self._anim.stop()
        self._anim.start()
        self.update()

    def _on_anim(self, value) -> None:
        try:
            self._anim_t = float(value)
        except (TypeError, ValueError):
            self._anim_t = 1.0
        self.update()

    # ------------------------------------------------------------ 资源
    def _kick_palette_job(self, token, data) -> None:
        """后台算封面配色（避免在绘制线程里跑 9.8ms 的取色）。"""
        if getattr(self, "_palette_busy", None) == token:
            return
        self._palette_busy = token

        def work():
            palette = None
            gradient = None
            try:
                from . import colors as _colors_mod
                palette = _colors_mod.cover_colors(bytes(data))
                if palette is None:
                    palette = _colors_mod.neutral_cover_palette(data)
                gradient = _colors_mod.gradient_pair_from_cover(bytes(data))
            except Exception as exc:
                log.debug("后台取色失败: %r", exc)
            # 队列保留所有完成结果。单个槽会被迟到的旧任务覆盖，
            # A→B→A 快速切歌时就可能永久漏掉当前封面的颜色。
            if not getattr(self, '_resources_released', False):
                self._palette_results.put((token, palette, gradient))

        try:
            self._palette_work.submit('palette', work)
        except Exception as exc:
            log.debug("启动取色线程失败: %r", exc)
            self._palette_busy = None

    def _apply_palette_result(self) -> None:
        """把后台算好的配色换上去（由 _tick 每帧调用）。"""
        found = False
        palette = None
        gradient = None
        while True:
            try:
                token, candidate, candidate_gradient = self._palette_results.get_nowait()
            except Empty:
                break
            if token == self._cover_palette_token:
                palette = candidate
                gradient = candidate_gradient
                found = True
        if not found:
            return
        self._palette_busy = None
        self._cover_palette = palette
        if palette is not None:
            self._palette_hold.stop()
        # Publish both colour sources in the same GUI turn, so bars and lyrics
        # cannot use different songs during an asynchronous cover handover.
        self._grad_pair_cache = (self._cover_palette_token[2], gradient)
        if palette is not None:
            self._cover_palette_last = palette
            log.info("封面配色已应用：歌曲=%s，强调色=%s",
                     getattr(self._snap, "song_id", 0), palette[1].name())
        # 配色变了 -> 岛的字体/颜色缓存必须失效，并立刻重绘
        self._island_cache_key = None
        lw = getattr(self, "_lyric_win", None)
        if lw is not None:
            lw._strip_key = None
            lw._old_strip_key = None
            lw.update()
        panel = getattr(self, "_quick_panel", None)
        if panel is not None and panel.isVisible():
            panel.update()
        self.update()

    def _maybe_rebuild_cover(self) -> None:
        """封面变了就重建封面图（以及依赖它的取色）。

        ⚠️ **判据用"封面字节变了"，不是只看引擎给的版本号。**
        #
        # 用户反馈："从有歌词的歌切到纯音乐时会变色，
        #           但两首纯音乐直接切换时却没变色"。
        #
        # 原因有两层：
        #   ① 引擎换歌时把 `cover_rev` 归零、取不到封面就**停在同一个值**，
        #      于是这里 `rev == self._cover_rev` 判定"封面没变"，直接返回
        #   ② 而 cover_rev 正是所有下游缓存的键（封面图、取色、岛布局），
        #      它不变 -> 一处都不失效 -> 颜色一直是上一首的
        #
        # 引擎那边已经改成单调递增（见 `_load_track`），但**界面不能只
        # 依赖上游的版本号是否可靠** —— 封面数据本身变了就必须重建。
        # 所以这里两个条件取"或"：版本号变了，**或者**封面字节变了。
        """
        data = self.engine.cover
        token = hash(bytes(data)) if data else None
        rev = self._snap.cover_rev
        if rev == self._cover_rev and token == self._cover_token_cached:
            return
        self._cover_rev = rev
        self._cover_token_cached = token

        img = widgets.qimage_from_bytes(data) if data else QImage()
        if img.isNull():
            # 给新图一次短暂的交接时间。连续切到缺图的歌曲时不延长它。
            if self._cover_pm is not None and not self._cover_hold.isActive():
                self._cover_hold.start()
            return
        self._cover_hold.stop()
        old_pm = self._cover_pm
        self._cover_pm = widgets.rounded_pixmap(
            QPixmap.fromImage(img),
            self._s(BASE_COVER),
            max(2, self._s(BASE_COVER_RADIUS)),
            border=bool(CONFIG.get("window.cover_border", True)),
        )
        self._island_cover_key = None
        self._bg_key = ()
        # 切歌时触发封面翻转：把"上一张岛封面"和"这一张"交给翻转动画。
        # 岛的封面尺寸与卡片不同，所以只在岛样式下准备岛用的版本。
        # **只有换歌才翻转**：缩放重排/几何变化也会重建封面，
        # 那时新旧图是同一张，翻转动画看起来就是"封面自己转了一圈"。
        _sid = getattr(self._snap, "song_id", None)
        _changed_song = _sid != getattr(self, "_flip_song_seen", None)
        if _changed_song:
            self._flip_song_seen = _sid
        if (old_pm is not None and not old_pm.isNull() and _changed_song
                and str(CONFIG.get("window.style", "card")) == "island"):
            if (self.isVisible() and not self._expanded and not self._expand_anim
                    and not self._should_blank()
                    and not getattr(self, '_skip_flip_once', False)):
                self._prepare_flip(old_pm, QPixmap.fromImage(img))
            else:
                # Changes while the cover is hidden belong to the next static
                # frame, not to an animation replayed when the island reappears.
                self._flip_active = False
                self._flip_t = 1.0
                self._flip_old = self._flip_new = None

    def _expire_cover_handover(self) -> None:
        self._cover_pm = None
        self._flip_active = False
        self._flip_t = 1.0
        self._flip_old = self._flip_new = None
        self._bg_key = ()
        self._island_cache_key = None
        self._island_cover_key = None
        self.update()

    def _prepare_flip(self, old_card_pm: QPixmap, new_img: QPixmap) -> None:
        # The painter already prepares rounded 2x faces. Downsampling both
        # here first makes the flip softer than the two stationary covers.
        self._begin_cover_flip(old_card_pm, new_img)

    def _build_background(self) -> QPixmap:
        mode = CONFIG.get("window.bg_mode", "glass")
        radius = int(CONFIG.get("window.corner_radius", 12))
        bg_opacity = float(CONFIG.get("window.bg_opacity", 0.92))
        w, h = self.width(), self.height()
        key = (mode, w, h, radius, self._cover_rev, bg_opacity,
               CONFIG.get("window.bg_color", "#12141A"),
               CONFIG.get("window.bg_image", ""))
        if self._bg is not None and key == self._bg_key:
            return self._bg

        if mode == "solid":
            pm = widgets.make_glass_background(
                w, h, CONFIG.get("window.bg_color", "#12141A"), radius)
        elif mode == "image":
            path = CONFIG.get("window.bg_image", "")
            pm = widgets.make_image_background(path, w, h, radius) if path else QPixmap()
            if pm.isNull() or pm.width() == 0:
                pm = widgets.make_glass_background(
                    w, h, CONFIG.get("window.bg_color", "#12141A"), radius)
        elif mode == "cover" and self._cover_pm is not None:
            data = self.engine.cover
            img = widgets.qimage_from_bytes(data) if data else QImage()
            pm = widgets.make_cover_background(img, w, h, radius, dim=110)
            if pm.isNull():
                pm = widgets.make_glass_background(w, h, "#12141A", radius)
        else:
            pm = widgets.make_glass_background(
                w, h, CONFIG.get("window.bg_color", "#12141A"), radius)

        if bg_opacity < 0.999:
            pm = widgets.scale_alpha(pm, bg_opacity)

        self._bg = pm
        self._bg_key = key
        return pm

    # ------------------------------------------------------------ 布局
    def _layout_buttons(self) -> None:
        if not self._buttons:            # 还没建按钮（或已释放）时什么也不做
            return
        gap = 1
        sizes = [b.width() for b in self._buttons]
        total = sum(sizes) + gap * (len(sizes) - 1)
        pad = self._s(BASE_PAD)
        x = self.width() - pad - total
        y = self.height() - pad + max(2, self._s(3)) - max(sizes)
        for b, s in zip(self._buttons, sizes):
            b.move(x, y)
            b.resize(s, s)
            x += s + gap

    def _text_left(self) -> float:
        return self._s(BASE_PAD) + self._s(BASE_COVER) + self._s(BASE_GAP)

    def _title_rect(self) -> QRectF:
        left = self._text_left()
        return QRectF(left, self._fs(2),
                      max(20.0, self.width() - self._s(BASE_PAD) - left),
                      self._fs(17))

    def _lyric_rect(self) -> QRectF:
        """歌词区域：歌名下方到底部，两行平分、间距收紧。"""
        left = self._text_left()
        top = self._fs(19)
        bottom = self.height() - self._fs(3)
        min_h = self._fs(20)
        if bottom - top < min_h:
            bottom = top + min_h
        return QRectF(left, top,
                      max(20.0, self.width() - self._s(BASE_PAD) - left),
                      max(self._fs(18), bottom - top))

    def _progress_label(self, snap: Snapshot) -> str:
        if snap.song_id <= 0 or snap.duration <= 0:
            return ""
        elapsed = _fmt_time(snap.raw_position) if getattr(snap, "position_ready", True) else "–:––"
        return f"{elapsed} / {_fmt_time(snap.duration)}"

    # ------------------------------------------------------------ 绘制
    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        painted_island = False
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.TextAntialiasing, True)
        p.setRenderHint(QPainter.SmoothPixmapTransform, True)

        # 用 try/finally 保证 p.end() 一定被调用。
        # 绘制里一旦抛异常而不结束 painter，Qt 会留下一个"仍在绘制"的设备，
        # 之后每一次重绘都会报 QPainter::begin: a paint device can only be
        # painted by one painter at a time —— 整个界面就废了。
        # 宁可这一帧画不出来，也不能把后续所有帧一起拖垮。
        try:
            # 灵动岛是**独立绘制分支**，不与卡片样式共用布局代码。
            # 两者的几何完全不同（胶囊 vs 圆角矩形、封面在左端 vs 留白），
            # 硬塞进一套布局只会让两边都难改。
            #
            # 「未检测到音乐软件时保持纯色」的处理放在两个分支**内部**：
            # 各自把背景画完之后就直接 return，封面/文字/条子一概不画。
            animating_snapshot = (
                (self._expand_dir > 0 and self._expand_pm is not None
                 and not self._expand_pm.isNull())
                or (self._expand_dir < 0 and self._collapse_pm is not None
                    and not self._collapse_pm.isNull())
            )
            if not animating_snapshot:
                if str(CONFIG.get("window.style", "card")) == "island":
                    compact = getattr(self, '_collapse_host_target', None)
                    if compact is not None:
                        p.translate(0, compact.y() - self.y())
                    self._paint_island(p)
                    painted_island = True
                    self._paint_glow(p)
                else:
                    self._paint_card(p)
            else:
                self._paint_panel_transition(p)
        except Exception as exc:
            log.info("绘制失败（已跳过本帧，不影响后续）: %r", exc)
        finally:
            if p.isActive():
                p.end()
            if painted_island:
                self._note_frame_painted()

    def _paint_panel_transition(self, p: QPainter) -> None:
        from .quick_panel import panel_corner_radius

        opening = self._expand_dir > 0
        pm = self._expand_pm if opening else self._collapse_pm
        host = (self._island_rect_before if opening else
                getattr(self, "_collapse_target", None) or self._island_rect_before)
        bounds = (getattr(self, "_island_painted_rect_before", None) if opening else
                  getattr(self, "_collapse_capsule", None)) or host or self.geometry()
        isl = QRectF(bounds).translated(-self.x(), -self.y())
        viewport = getattr(self, "_panel_viewport", self.rect())
        scale = min(max(.03, (viewport.width() - 2 * PANEL_PAD) / PANEL_DW),
                    max(.03, viewport.height() / PANEL_DH))
        width, height = PANEL_DW * scale, PANEL_DH * scale
        card = QRectF(viewport.x() + (viewport.width() - width) / 2,
                      viewport.y() + (viewport.height() - height) / 2, width, height)
        # Use the same spatial curve for both directions so the silhouette and
        # content traverse the same path in reverse. The top edge stays anchored.
        reveal = motion.flow(self._expand_k if opening else 1.0 - self._expand_k)
        compact = 1.0 - reveal
        rect = QRectF(isl.x() * compact + card.x() * reveal,
                      isl.y() * compact + card.y() * reveal,
                      isl.width() * compact + width * reveal,
                      isl.height() * compact + height * reveal)
        radius = min(isl.width(), isl.height()) / 2 * compact + panel_corner_radius(scale) * reveal
        path = island.transition_path(rect, radius, self._island_corner_ratio(), compact)
        glass = self._liquid_glass_active()
        island_alpha = 1.0 - self._blank_morph if self._blank_width_px() == 0 else 1.0
        alpha = island_alpha * compact + reveal
        p.save()
        try:
            if glass:
                p.setOpacity(alpha)
                self._paint_liquid_glass(p, path, sample_rect=card.united(isl))
            else:
                compact_alpha = self._island_background_alpha()
                fill = compact_alpha * island_alpha * compact + reveal
                p.fillPath(path, QColor(0, 0, 0, round(255 * fill)))
            p.setOpacity(1.0)
            # New controls trail the header's fade on the same progress curve.
            top = motion.flow(reveal / .56)
            bottom = motion.flow((reveal - .035) / .72)
            p.save()
            try:
                p.setClipPath(path)
                source = card.translated(-viewport.topLeft())
                shared = self._shared_header is not None and self._island_pm is not None
                # The pre-handoff snapshot can already be several audio frames
                # old. The same live bars must also draw the terminal frame.
                moving_header = shared and (reveal > 0. or not opening)
                if moving_header:
                    # A square cover occupies more of the compact height than
                    # the expanded height. Fit the controls to the free space
                    # below it, keeping their bottom anchor and the final grid.
                    from .quick_panel import TIME_TOP
                    c = self._shared_header[0]
                    row = TIME_TOP / PANEL_DH
                    excess = c["cover_y"] + c["cover_sz"] - isl.height()*row
                    inset = max(0., excess) * compact / (1. - row)
                    controls = rect.adjusted(0., min(inset, rect.height() - 1.), 0., 0.)
                    self._paint_panel_snapshot(p, pm, controls, source, 0., bottom)
                    self._paint_header_motion(p, pm, rect, source, isl, reveal, top)
                else:
                    self._paint_panel_snapshot(p, pm, rect, source, top, bottom)
            finally:
                p.restore()
            ipm = getattr(self, "_island_pm", None)
            if top < 1.0 and island_alpha > 0.0 and not moving_header:
                p.setOpacity(1.0 - top)
                if self._blank_morph >= .999:
                    # Draw the clock on the real surface so subpixel text and
                    # the running seconds carry straight across the last frame.
                    p.save()
                    p.translate(0.0, isl.y())
                    self._paint_blank_clock(p, isl.x(), isl.width(), isl.height())
                    p.restore()
                elif host is not None and ipm is not None and not ipm.isNull():
                    shift = getattr(self, "_compact_snapshot_shift", QPointF())
                    p.drawPixmap(QPointF(host.x() - self.x(), host.y() - self.y()) - shift, ipm)
            if not glass:
                from .background_contrast import stroke
                p.setOpacity(alpha)
                stroke(p, path, self, 1.0)
        finally:
            p.restore()

    def _capture_header(self):
        """Keep the compact metrics before the host switches to panel geometry."""
        self._shared_header = None
        if self._blank_morph > 0.:
            return
        c = self._island_cache()
        cover = self._island_cover if CONFIG.get('window.cover_enabled', True) else None
        bar_fit = self._bar_fit(c, self._capsule_width())
        if self._flip_active and cover is not None:
            # Preserve the currently visible face when a track change and
            # right-click coincide. This copy is made only on interruption.
            dpr = self._island_pm.devicePixelRatioF()
            shift = self._compact_snapshot_shift
            x = (c['w'] - self._capsule_width())*.5 + c['pad_l'] + shift.x()
            y = c['cover_y'] + shift.y()
            side = round(c['cover_sz']*dpr)
            cover = self._island_pm.copy(round(x*dpr), round(y*dpr), side, side)
        self._shared_header = (c, cover, bar_fit,
                               bool(CONFIG.get('window.bars_enabled', True)),
                               bool(CONFIG.get('window.panel_bars', True)))

    def _paint_header_motion(self, p, pm, rect, card, isl, reveal, alpha):
        """One moving square and one live spectrum, never two ghost headers."""
        from . import quick_panel as q
        c, cover, bar_fit, compact_bars, panel_bars = self._shared_header
        scale = card.width() / PANEL_DW
        rest = 1. - reveal
        def mix(a, b):
            return a * rest + b * scale * reveal

        # Move both edges on the outline's curve. Anisotropically scaling the
        # whole header would flatten the square art and the rounded bar ends.
        side = mix(c["cover_sz"], q.COVER_S)
        art = QRectF(rect.x() + mix(c["pad_l"], q.COVER_X),
                     rect.y() + mix(c["cover_y"], q.COVER_Y), side, side)
        right = rect.right() - mix(c["bars_r"], PANEL_DW - q.SPEC_RIGHT)
        cy = rect.y() + mix(c["bar_center_y"], q.SPEC_CENTER_Y)
        count = self._bar_count()
        end_width = q.SPEC_W / (count + (count-1)*q.SPEC_GAP_RATIO)
        width = mix(self._bar_width() * bar_fit, end_width)
        gap = mix(island.ISLAND_BAR_GAP * bar_fit, end_width * q.SPEC_GAP_RATIO)
        left = right - width * count - gap * (count - 1)
        if alpha < 1. and c["show_text"] and c["avail"] >= 24:
            # Keep only the compact text; the square and meter have moved.
            host = self._island_rect_before if self._expand_dir > 0 else self._collapse_target
            x = isl.x() + c["pad_l"] + c["cover_sz"] + 1.
            text_space = isl.right() - c["bars_r"] - c["bars_w"] - x - 1.
            p.save()
            p.setClipRect(QRectF(x, isl.y(), text_space, isl.height()), Qt.IntersectClip)
            p.setOpacity(1.-alpha)
            p.drawPixmap(QPointF(host.x()-self.x(), host.y()-self.y()) - self._compact_snapshot_shift,
                         self._island_pm)
            p.restore()
        if alpha > 0.:
            # Reveal text only in space already freed by the cover and bars.
            x = art.right() + mix(3, q.SONG_X - q.COVER_X - q.COVER_S)
            room = left - x - mix(3, q.SPEC_RIGHT - q.SPEC_W - q.SONG_X - q.SONG_W)
            # Wide compact islands can have *more* free room than the source
            # text column. Never copy the snapshot's own spectrum into it.
            room = min(room, q.SONG_W * rect.width() / PANEL_DW)
            if room > 0:
                p.save()
                p.setOpacity(alpha)
                p.setClipRect(QRectF(x-1., rect.y(), room+2., rect.height()*.46), Qt.IntersectClip)
                p.translate(x, rect.y())
                p.scale(rect.width()/card.width(), rect.height()/card.height())
                p.drawPixmap(QPointF(-card.x()-q.SONG_X*scale, -card.y()), pm)
                p.restore()
        if alpha < 1. and cover is not None:
            p.drawPixmap(art, cover, QRectF(cover.rect()))
        if alpha > 0.:
            p.save()
            p.setOpacity(alpha)
            # Keep the source pixel grid intact at handoff. Cropping the
            # pixmap rounds away partial edge pixels at fractional DPI.
            factor = art.width() / (q.COVER_S * scale)
            p.setClipRect(art.adjusted(-1.5, -1.5, 1.5, 1.5), Qt.IntersectClip)
            p.translate(art.x(), art.y())
            p.scale(factor, factor)
            p.drawPixmap(QPointF(-card.x()-q.COVER_X*scale, -card.y()-q.COVER_Y*scale), pm)
            p.restore()

        opacity = (1.-alpha if compact_bars else 0.) + (alpha if panel_bars else 0.)
        if opacity <= 0. or width <= 0.:
            return
        hi = max(width, mix(self._compact_bar_height(c, isl.height()), q.SPEC_MAX_H))
        vals = self._band_env.values if self._band_env is not None else ()
        levels = vals if len(vals) == count else [0.] * count
        colors = self._bar_colors_for(c["bar_color"], c["bar_color2"], QRectF(), snapshot=True)
        p.setOpacity(opacity)
        island.paint_bars(p, right, cy, [width + (hi-width)*v for v in levels],
                          colors[0], bar_w=width, gap=gap, color2=colors[1], corner_ratio=.5)

    def _liquid_glass_active(self) -> bool:
        from .liquid_glass import glass_enabled
        if getattr(self, '_expand_anim', False):
            return getattr(self, '_glass_transition', glass_enabled())
        return glass_enabled()

    def _glass_dark_ink(self) -> bool:
        if not self._liquid_glass_active() or CONFIG.get('window.liquid_glass_opacity', 1.0) <= 0.0:
            return False
        if getattr(self, '_expand_anim', False):
            return getattr(self, '_glass_transition_dark', False)
        return bool(getattr(getattr(self, '_glass_backdrop', None), 'dark_ink', False))

    @staticmethod
    def _glass_ink(color: QColor) -> QColor:
        r, g, b, alpha = color.getRgbF()
        lightness = .2126 * r + .7152 * g + .0722 * b
        if lightness <= .19:
            return color
        scale = .19 / lightness
        return QColor.fromRgbF(r * scale, g * scale, b * scale, alpha)

    def _paint_liquid_glass(self, painter, path, offset_x=0.0, offset_y=0.0,
                            sample_rect=None) -> None:
        if getattr(self, '_suppress_contrast', False) or painter.opacity() <= 0:
            return
        opacity = CONFIG.get('window.liquid_glass_opacity', 1.0)
        if opacity <= 0.0:
            return
        if self._glass_backdrop is None:
            from .glass_backdrop import GlassBackdrop
            from .liquid_glass import LiquidGlass
            self._glass_backdrop = GlassBackdrop(self)
            self._glass_material = LiquidGlass()
        try:
            strength = max(0.0, min(1.0, float(CONFIG.get('window.liquid_glass_strength', .55))))
        except (TypeError, ValueError):
            strength = .55
        rect = path.boundingRect().translated(offset_x, offset_y)
        frame = self._glass_backdrop.image_for(rect, sample_rect, path)
        if not self._expand_anim:
            self._bar_backdrop = frame
            self._bar_glass_rect = rect
        blur = CONFIG.get('window.liquid_glass_blur', .55)
        tint = CONFIG.get('window.liquid_glass_tint', .08)
        painter.save()
        try:
            painter.setOpacity(painter.opacity() * opacity)
            self._glass_material.paint(painter, path, frame, strength, offset_x, offset_y,
                                       blur=blur, tint=tint)
        finally:
            painter.restore()

    def _bar_colors_for(self, first, second, area, *, snapshot=False):
        """Adjust only the bars, leaving the shared cover palette untouched."""
        glass_opacity = CONFIG.get('window.liquid_glass_opacity', 1.0)
        if not self._liquid_glass_active() or glass_opacity <= 0.0:
            self._cancel_bar_confirmation()
            self._bar_bright_backdrop = False
            self._bar_backdrop = None
            if self._bar_contrast_fade is not None:
                self._bar_contrast_fade.stop()
            self._bar_dim = 0.0
            return first, second

        if not snapshot and not self._expand_anim:
            from .colors import bar_dimming
            from .glass_backdrop import local_glass_luminance
            tint = CONFIG.get('window.liquid_glass_tint', .08) * glass_opacity
            lightness = local_glass_luminance(self._bar_backdrop, area, tint, self._bar_glass_rect)
            self._confirm_bar_backdrop(lightness)
            if lightness is not None:
                target = (bar_dimming(first.rgba(), second.rgba(), round(self._bar_backdrop_lightness * 20) / 20)
                          if self._bar_bright_backdrop else 0.0)
                self._animate_bar_dim(target)

        if self._bar_dim <= .001:
            return first, second
        from .colors import bar_gradient_weights
        colors = (first, second)
        scales = (1.0 - self._bar_dim * weight
                  for weight in bar_gradient_weights(first.rgba(), second.rgba()))
        return tuple(QColor.fromRgbF(color.redF() * scale, color.greenF() * scale,
                                     color.blueF() * scale, color.alphaF())
                     for color, scale in zip(colors, scales))

    def _cancel_bar_confirmation(self):
        if self._bar_pending_since is None:
            return
        self._bar_pending_since = None
        self._bar_confirm_timer.stop()

    def _recheck_bar_backdrop(self):
        if self.isVisible() and not self._expand_anim:
            self._repaint_bars()
        else:
            self._cancel_bar_confirmation()

    def _confirm_bar_backdrop(self, lightness):
        if lightness is None:
            self._cancel_bar_confirmation()
            return
        bright = lightness >= (.42 if self._bar_bright_backdrop else .53)
        if bright != self._bar_bright_backdrop:
            now = time.monotonic()
            if self._bar_pending_since is None:
                self._bar_pending_since = now
            remaining = self.BAR_CONTRAST_DWELL_S - (now - self._bar_pending_since)
            if remaining > 0:
                # Unchanged desktop frames may not trigger a paint on their own.
                if not self._bar_confirm_timer.isActive():
                    self._bar_confirm_timer.start(math.ceil(remaining * 1000))
                return
            self._bar_bright_backdrop = bright
        self._cancel_bar_confirmation()
        self._bar_backdrop_lightness = lightness

    def _animate_bar_dim(self, target):
        fade = self._bar_contrast_fade
        if motion.animations_off():
            if fade is not None:
                fade.stop()
            self._bar_dim = target
            return
        if fade is not None and fade.state() == QAbstractAnimation.State.Running:
            if abs(float(fade.endValue()) - target) < .025:
                return
            fade.stop()
        if abs(self._bar_dim - target) < .015:
            return
        if fade is None:
            fade = self._bar_contrast_fade = QVariantAnimation(self)
            fade.setDuration(180)
            fade.setEasingCurve(QEasingCurve.OutCubic)
            fade.valueChanged.connect(self._advance_bar_dim)
        fade.setStartValue(self._bar_dim)
        fade.setEndValue(target)
        fade.start()

    def _advance_bar_dim(self, value):
        self._bar_dim = float(value)
        self._repaint_bars()

    def _repaint_bars(self):
        panel = self._quick_panel
        if panel is not None and panel.isVisible():
            panel.update()
        else:
            self.update()

    # ------------------------------------------------------------ 卡片样式
    def _paint_card(self, p: QPainter) -> None:
        # **组件开关必须真的生效**（用户要求"每张卡片都给一个真开关"）。
        # 早先这些键加了却没被绘制读取，等于假开关 ——
        # 用户反馈"设置里很多开关点了没反应"就是这个原因。
        if _on("window.bg_enabled", True) and not getattr(self, '_island_content_snapshot', False):
            if self._liquid_glass_active():
                radius = max(0, int(CONFIG.get('window.corner_radius', 12)))
                self._paint_liquid_glass(p, island.panel_path(QRectF(self.rect()), radius))
            else:
                bg = self._build_background()
                if not bg.isNull():
                    p.drawPixmap(0, 0, bg)

        # 未检测到音乐软件且用户开了「纯色背景」：背景画完就停
        # （封面、标题、歌词、进度一概不画）。
        if self._should_blank():
            return

        text_color, accent = self._colors()
        snap = self._snap

        # 关掉封面时，标题与歌词要**从左边重新排**，否则会留下一个空位。
        # 用一个统一的左移量，标题与歌词各自 save/restore，互不串状态。
        shift = 0
        if _on("window.cover_enabled", True):
            cover = self._s(BASE_COVER)
            cover_y = (self.height() - cover) // 2
            cover_x = self._s(BASE_PAD)
            if self._cover_pm is not None:
                p.drawPixmap(cover_x, cover_y, self._cover_pm)
            else:
                p.drawPixmap(cover_x, cover_y,
                             widgets.placeholder_cover(cover))
        else:
            shift = self._s(BASE_COVER) + self._s(BASE_PAD)

        p.save()
        try:
            if shift:
                p.translate(-shift, 0)
            self._paint_title_row(p, text_color, snap)
        finally:
            p.restore()

        # 歌词画在独立透明层上，保证不受背景层不透明度影响。
        # **复用这张画布**：原来每一帧都新建 QPixmap(self.size())，
        # 尺寸没变时纯属浪费（分配 + 清零）。
        layer = getattr(self, "_lyric_layer", None)
        if layer is None or layer.size() != self.size():
            layer = QPixmap(self.size())
            self._lyric_layer = layer
        layer.fill(Qt.transparent)
        lp = QPainter(layer)
        lp.setRenderHint(QPainter.Antialiasing, True)
        lp.setRenderHint(QPainter.TextAntialiasing, True)
        try:
            if shift:
                lp.translate(-shift, 0)
            self._paint_lyrics(lp, text_color, accent, snap)
        finally:
            lp.end()
        p.drawPixmap(0, 0, layer)

    # ------------------------------------------------------------ 灵动岛样式
    def _should_blank(self) -> bool:
        """是否处于"只留纯色背景"的状态（暂停 / 无音频时收成纯黑）。

        判断两件事，都要 `window.blank_when_idle` 打开：

          ① 未检测到音乐软件（NO_CLIENT）—— 用户要求"未打开音乐软件时
             也是纯黑"，所以这条不看时长，直接成立
          ② 开着软件但**持续没播放**超过 `window.blank_after_idle_ms`

        注意这个函数是整条链的**入口**：它决定形变方向
        （`_morph_to_blank`）、纯黑时钟要不要出现、胶囊宽度取哪一档。
        返回 False 时上述行为全部关闭，等价于"没有这个功能"。
        """
        if not bool(CONFIG.get("window.blank_when_idle", False)):
            return False
        if self._snap.state is State.NO_CLIENT:
            return True
        limit = self._idle_blank_seconds()
        if limit <= 0:
            return False
        idle = self._idle_seconds()
        # Keep the pause animation visible even with a short idle timeout.
        if (not self._snap.is_playing and CONFIG.get("window.bars_enabled", True)
                and self._band_env is not None and any(self._band_env.values)):
            return False
        return idle >= limit

    def _idle_blank_seconds(self) -> float:
        """多久没播放就变纯色（秒）。0 = 不启用这条规则。"""
        try:
            ms = int(CONFIG.get("window.blank_after_idle_ms", 60000))
        except (TypeError, ValueError):
            ms = 60000
        if ms <= 0:
            return 0.0
        # 下限放到 0.2 秒：用户要求"暂停后可以设置**立即**变纯黑"，
        # 原来钳到 5 秒会让这个选项完全失效（怎么调都得等 5 秒）。
        return max(0.2, min(3600.0, ms / 1000.0))

    def _idle_seconds(self) -> float:
        """"持续没在播放"已经过去的秒数（播放中恒为 0）。

        时间基准用单调时钟，不依赖 tick 是否被调用 —— 这样即使界面
        因为别的原因少跑了几帧，计时也不会漂。
        """
        now = time.monotonic()
        if self._snap.is_playing:
            # 播放中：清零计时（下一帧 resumed 时不需要额外处理）
            self._idle_since = 0.0
            return 0.0
        if not self._idle_since:
            self._idle_since = now
            return 0.0
        return max(0.0, now - self._idle_since)

    def _blank_clock_text(self) -> str:
        """要显示的时间串。支持自定义是否显示秒。"""
        if bool(CONFIG.get("window.blank_clock_seconds", False)):
            return time.strftime("%H:%M:%S")
        return time.strftime("%H:%M")

    def _blank_clock_fade(self) -> float:
        """Zero duration follows the silhouette exactly, including reversals."""
        if not CONFIG.get("window.blank_clock", False):
            return 0.
        if self._blank_clock_span:
            return self._blank_clock_level
        return max(0., min(1., self._blank_morph))

    def _blank_clock_scale_now(self) -> float:
        """兼容保留：现在**恒为 1.0**（不再做缩放）。

        ⚠️ 曾经这里返回 `0.86 + 0.14 * fade`，想在淡入时叠一点"弹出来"的
        放大感。用户反馈："动画里的时间字体与最后的字体大小不一致" ——
        确实如此：动画期间字号是最终值的 86%，最后才跳回 100%。
        **字号必须全程一致**，过渡只靠透明度。所以这里恒返回 1.0，
        函数保留是为了不改调用点、也方便以后真要调时有个入口。
        """
        return 1.0

    def _sync_blank_clock(self, blank: bool, now: float) -> None:
        """Start both timelines together, reversing from the last painted opacity."""
        enabled = bool(CONFIG.get("window.blank_clock", False))
        want = bool(blank and enabled)
        if want != self._blank_clock_want:
            try:
                ms = int(CONFIG.get("window.blank_clock_fade_ms", 0))
            except (TypeError, ValueError, OverflowError):
                ms = 0
            self._blank_clock_from = self._blank_clock_fade()
            self._blank_clock_at = now
            self._blank_clock_want = want
            self._blank_clock_span = (min(2000, ms) * motion.scale() / 1000.
                                      if enabled and ms > 0 and self._blank_width_px() else 0.)
            self._blank_clock_anim = self._blank_clock_span > 0.
        if not self._blank_clock_anim:
            return
        elapsed = now - self._blank_clock_at
        target = float(want)
        if (elapsed >= self._blank_clock_span or motion.animations_off()
                or self._blank_clock_from == target or not self._blank_width_px()):
            self._blank_clock_level = target
            self._blank_clock_anim = False
        else:
            amount = motion.flow(elapsed / self._blank_clock_span)
            self._blank_clock_level = self._blank_clock_from + (target - self._blank_clock_from) * amount

    def _paint_blank_clock(self, p: QPainter, cap_x: int, cap_w: int,
                           h: int) -> None:
        """纯色状态下在胶囊正中显示当前时间。

        用户要求："加个选项，在全黑后可以选择在岛上显示当前时间"，
        后续追加："时间的显示与消失也要加上过渡动画啊，
        然后时间要可以自定义是否要显示秒以及可以自定义大小"。

        三个可调项：
          · window.blank_clock          是否显示
          · window.blank_clock_seconds  是否带秒（HH:MM:SS）
          · window.blank_clock_scale    字号（占胶囊高度的比例）
          · window.blank_clock_follow_accent / blank_clock_color  颜色
        """
        if not bool(CONFIG.get("window.blank_clock", False)):
            return
        fade = self._blank_clock_fade()
        # 收起/展开刚结束时，时间做一个 180ms 的淡入（避免"突然出现"）
        try:
            at = float(getattr(self, "_clock_ramp_at", 0.0) or 0.0)
            if at:
                r = (time.monotonic() - at) / 0.18
                if r >= 1.0:
                    self._clock_ramp_at = 0.0
                else:
                    fade *= max(0.0, min(1.0, r))
                    self.update()
        except Exception as exc:
            log.debug("忽略异常（overlay）: %r", exc)
        if fade <= 0.004:
            return

        try:
            ratio = float(CONFIG.get("window.blank_clock_scale", 0.34))
        except (TypeError, ValueError):
            ratio = 0.34
        # **字号全程一致**：不再乘缩放系数。
        # 用户反馈"动画里的时间字体与最后的字体大小不一致" ——
        # 之前这里乘了 `_blank_clock_scale_now()`（动画期间 0.86），
        # 于是淡入过程中字比最终小一号、结束时又跳大。
        # 过渡只由透明度承担，字号从第一帧到最后一帧都是同一个 px 值。
        px = max(8, int(round(h * max(0.10, min(0.90, ratio)))))
        # 时间字号同时受暂停胶囊宽度约束，开启秒/加大字号不能裁掉首尾数字。
        # 使用终态宽度和固定数字样本，避免形变或秒数变化时字号跳动。
        available = self._blank_width_px() - max(4, int(h * .36))
        if available < 12:
            return
        sample = '88:88:88' if CONFIG.get('window.blank_clock_seconds', False) else '88:88'
        while px > 4 and QFontMetrics(self._cached_font(px, True)).horizontalAdvance(sample) > available:
            px -= 1
        font = self._cached_font(px, True)
        p.setFont(font)

        if bool(CONFIG.get("window.blank_clock_follow_accent", True)):
            # **取渐变的中间色**（用户要求）：上深下浅两端的平均，
            # 这样时间颜色和条子/歌词是同一套配色的中间调。
            try:
                _text, accent = self._colors()
                _dark, _light = self.gradient_pair(QColor(accent))
                col = QColor(
                    int(round((_dark.red() + _light.red()) / 2.0)),
                    int(round((_dark.green() + _light.green()) / 2.0)),
                    int(round((_dark.blue() + _light.blue()) / 2.0)))
            except Exception:
                col = QColor("#FFFFFF")
        else:
            col = QColor(str(CONFIG.get("window.blank_clock_color",
                                        "#FFFFFF")))
        if self._glass_dark_ink():
            col = self._glass_ink(col)
        col.setAlpha(int(round(235 * fade)))
        text = self._blank_clock_text()
        rect = QRectF(float(cap_x), 0.0, float(cap_w), float(h))
        if self._liquid_glass_active():
            key = (font.key(), text)
            if key != getattr(self, '_glass_clock_key', None):
                glyphs = QPainterPath()
                glyphs.setFillRule(Qt.WindingFill)
                glyphs.addText(QPointF(), font, text)
                self._glass_clock_key = key
                self._glass_clock_path = glyphs
            glyphs = self._glass_clock_path
            delta = rect.center() - glyphs.boundingRect().center()
            p.fillPath(glyphs.translated(delta), col)
        else:
            p.setPen(col)
            p.drawText(rect, Qt.AlignCenter, text)

    # ------------------------------------------------------------ 灵动岛布局
    @staticmethod
    def _gradient_end(c: QColor, amount: float = 0.34) -> QColor:
        """由主色算出"渐变末端色"：压暗 + 略微提高饱和度。

        为什么不用 `lighter()`：Qt 的 lighter 会同时抬亮度和饱和度，
        深色封面上会变成"荧光条"，与"渐变"的观感相反。
        实测用户能接受的是"越往下越深"，所以这里压 V、稍抬 S。

        `amount` 是**压暗比例**（0.34 = 压暗 34%），不是亮度乘数 ——
        早先写成 `amount * 0.55`，0.6 实际只压暗 16.5%，
        在 26px 高的细条上完全看不出渐变（用户反馈过"音频条的渐变色呢"）。
        """
        if amount <= 0.0:
            return QColor(c)
        h, s, v, a = c.getHsvF()
        if h < 0:                     # 灰色（无彩色）没有 HSV 色相，直接返回
            return QColor(c)
        v2 = max(0.12, v * (1.0 - min(0.9, float(amount))))
        s2 = min(1.0, s * 1.12)
        out = QColor.fromHsvF(h, s2, v2)
        out.setAlpha(c.alpha())
        return out

    def gradient_pair(self, base: QColor, amount: float | None = None) -> tuple:
        """条子与歌词共用的渐变：上深（封面主色压暗）→ 下浅（混入封面第二色提亮）。"""
        from .colors import uniform_gradient_pair
        try:
            amount = float(amount if amount is not None else
                           CONFIG.get("window.gradient_strength",
                                      CONFIG.get("window.bar_gradient", 0.62)))
        except (TypeError, ValueError):
            amount = 0.62
        amount = max(0.0, min(0.85, amount))
        if amount == 0:
            return QColor(base), QColor(base)
        # Prefer the sampled cover pair; a single-colour cover uses its accent.
        try:
            token = self._cover_token()
            # Kick lazy extraction when this is called before _island_cache.
            # All image decoding/quantization now stays off the GUI thread.
            if bool(CONFIG.get('window.color_from_cover', False)):
                self._colors()
            cache = getattr(self, "_grad_pair_cache", None)
            if (bool(CONFIG.get('window.color_from_cover', False))
                    and cache is not None and cache[0] == token
                    and self._cover_palette is not None):
                # A single-colour cover uses its own accent for both stops.
                dark, light = cache[1] or (base, base)
                return uniform_gradient_pair(dark, light, amount, from_cover=True, anchor=base)
        except Exception as exc:  # noqa: BLE001
            log.debug("封面双色渐变不可用: %r", exc)
        c = QColor(base)
        dark = self._gradient_end(c, max(0.30, amount))
        try:
            text_color, _accent = self._colors()
        except Exception:
            text_color = c
        br, bg, bb, ba = c.getRgbF()
        tr, tg, tb, _ta = QColor(text_color).getRgbF()
        mx = 0.45
        lr = br * (1 - mx) + tr * mx
        lg = bg * (1 - mx) + tg * mx
        lb = bb * (1 - mx) + tb * mx
        lift = 1.0 + 0.35 * min(1.0, amount / 0.62)
        light = QColor.fromRgbF(min(1.0, lr * lift), min(1.0, lg * lift),
                                min(1.0, lb * lift), ba)
        # 兜底路径也不能发灰发暗：上端 V>=0.52 S>=0.42，下端 V>=0.88
        try:
            dh, ds, dv, da = dark.getHsvF()
            if dh >= 0:
                dark = QColor.fromHsvF(dh, min(1.0, max(0.42, ds)),
                                       min(1.0, max(0.52, dv)), da)
            lh, ls, lv, la = light.getHsvF()
            if lh >= 0:
                light = QColor.fromHsvF(lh, min(1.0, max(0.38, ls)),
                                        min(1.0, max(0.88, lv)), la)
        except Exception as exc:  # noqa: BLE001
            log.debug("渐变保底失败: %r", exc)
        return uniform_gradient_pair(dark, light, amount)

    @staticmethod
    def _island_corner_ratio() -> float:
        try:
            ratio = float(CONFIG.get("window.corner_ratio", island.ISLAND_CORNER_RATIO))
        except (TypeError, ValueError):
            ratio = island.ISLAND_CORNER_RATIO
        return max(0.0, min(0.5, ratio))

    def _island_cache(self) -> dict:
        """灵动岛每帧要用的字体 / 颜色 / 尺寸（按需重算并缓存）。

        为什么要缓存：岛每秒重绘 30~120 次，而 QFont / QFontMetrics /
        QColor 的构造与字号换算每帧都做的话占了整帧约一半时间。
        这些值只在"尺寸 / 缩放 / 字体 / 颜色 / 封面"变化时才需要重算。

        内容按胶囊的实际高度缩放，与紧凑宽度的计算保持一致。
        宽度决定可用文字空间，不再改变封面与两端内容的内距。
        """
        host_target = getattr(self, "_collapse_host_target", None)
        w = host_target.width() if host_target is not None else self.width()
        h = host_target.height() if host_target is not None else self.height()
        base_h = max(1, island.ISLAND_H)
        fit = h / base_h
        corner = self._island_corner_ratio()
        text_color, accent = self._colors()
        dark_ink = self._glass_dark_ink()
        if dark_ink:
            text_color = self._glass_ink(text_color)
        cfg = _text_cfg(self)
        try:
            amount = float(CONFIG.get('window.gradient_strength', CONFIG.get("window.bar_gradient", 0.62)))
        except (TypeError, ValueError):
            amount = 0.34

        try:
            cr = float(CONFIG.get("window.cover_ratio", 0.72))
        except (TypeError, ValueError):
            cr = 0.72
        cr = max(0.35, min(0.95, cr))
        bar_count, bar_width = self._bar_count(), self._bar_width()
        key = (w, h, round(fit, 3), round(corner, 3), round(cr, 6), bar_count, bar_width,
               bool(cfg["show_text"]), text_color.rgb(), accent.rgb(),
               self._cover_rev, cfg["lyric_size"], cfg["title_size"],
               round(amount, 3), dark_ink)
        if self._island_cache_key == key and self._island_cache_val:
            return self._island_cache_val

        cover_sz = max(8, int(round(h * cr)))
        pad_l = island.cover_left_inset(h, cover_sz)
        # 条子区域宽度按**配置的条数与宽度**算，
        # 否则调多 / 调宽会把条子顶出胶囊
        bars_w = (bar_count * bar_width + (bar_count - 1) * island.ISLAND_BAR_GAP) * fit
        bars_r = pad_l
        gap_l = max(4, int(round(island.ISLAND_TEXT_GAP_L * fit)))
        gap_r = max(4, int(round(island.ISLAND_TEXT_GAP_R * fit)))

        lyric_size = self._s(cfg["lyric_size"])
        title_size = self._s(cfg["title_size"])
        lyric_font = self._cached_font(lyric_size, True)
        title_font = self._cached_font(title_size, True)

        # 条子与歌词共用同一套渐变（上深下浅、封面双色）
        bar_color, bar_color2 = self.gradient_pair(QColor(accent))
        title_color = QColor(text_color)
        title_color.setAlpha(235 if dark_ink else 165)

        left = pad_l + cover_sz + gap_l
        avail = max(0, w - left - (bars_w + bars_r) - gap_r)
        val = {
            "w": w, "h": h, "fit": fit, "corner": corner,
            "pad_l": pad_l,
            "cover_sz": cover_sz, "cover_y": (h - cover_sz) / 2.0,
            "bars_w": bars_w, "bars_r": bars_r,
            "bar_lo": max(2, int(round(island.ISLAND_BAR_MIN * fit))),
            "bar_hi": max(6, int(round(island.ISLAND_BAR_MAX * fit))),
            "bar_center_y": h / 2.0,
            "left": float(left), "avail": float(avail),
            "text_color": text_color, "accent": accent,
            "title_color": title_color,
            "bar_color": bar_color, "bar_color2": bar_color2,
            "show_text": bool(cfg["show_text"]),
            "lyric_font": lyric_font, "lyric_fm": QFontMetrics(lyric_font),
            "title_font": title_font, "title_fm": QFontMetrics(title_font),
            "lyric_size": lyric_size, "title_size": title_size,
        }
        self._island_cache_key = key
        self._island_cache_val = val
        return val

    def _cover_token(self):
        """封面字节指纹。用于让"封面换了"能顶掉取色缓存（便宜、可哈希）。"""
        data = getattr(self.engine, "cover", None)
        if not data:
            return None
        try:
            return hash(bytes(data))
        except Exception:
            return None

    # ------------------------------------------------------------ 封面翻转
    def _begin_cover_flip(self, old_pm: QPixmap, new_pm: QPixmap, direction=None) -> None:
        """开始一次封面翻转（旧的翻出、新的翻入）。

        用户要求过"切歌时封面要有过渡"。这里用**横向压扁 + 交叉淡入**
        实现：`|cos(pi*k)|` 在两端都是 1、中间为 0 —— 看起来像卡片绕竖轴翻转。
        （早先试过 `sin`，两端会归零、封面最后消失，明显不对。）
        """
        if bool(CONFIG.get("window.animations_off", False)):
            return
        if old_pm is None or old_pm.isNull() or new_pm is None or new_pm.isNull():
            return
        from .cover_flip import flip_pose
        start_scale, start_depth = 1.0, 0.0
        if self._flip_active:
            start_scale, start_depth = flip_pose(
                self._flip_t, getattr(self, '_flip_direction', 1),
                getattr(self, '_flip_start_scale', 1.),
                getattr(self, '_flip_start_depth', 0.))
            visible = self._flip_old if self._flip_t < 0.5 else self._flip_new
            if visible is not None and not visible.isNull():
                old_pm = visible
        self._flip_start_scale = max(0.015, start_scale)
        self._flip_start_depth = start_depth
        if direction is None:
            direction = getattr(self._snap, 'transition_direction', 1)
        self._flip_direction = -1 if direction < 0 else 1
        self._flip_old = old_pm
        self._flip_new = new_pm
        self._flip_t = 0.0
        self._flip_at = motion.now()
        try:
            # 设置页里的键名是 cover_flip_ms（原来代码读的是 flip_ms，
            # 键名对不上 -> 那个设置从来不起作用）
            self._flip_ms = int(CONFIG.get("window.cover_flip_ms",
                                           CONFIG.get("window.flip_ms", 520)))
        except (TypeError, ValueError):
            self._flip_ms = 520
        self._flip_ms = max(80, int(self._flip_ms * motion.scale() * motion.burst_factor(self, 'cover')))
        self._flip_active = True

    def _tick_flip(self) -> None:
        """按时间推进翻转进度（由岛帧率定时器驱动，掉帧也不会拖慢）。"""
        if not self._flip_active:
            return
        try:
            span = max(1.0, float(self._flip_ms)) / 1000.0
        except (TypeError, ValueError):
            span = 0.52
        k = (motion.now() - self._flip_at) / span
        if k >= 1.0 or motion.animations_off():
            self._flip_t = 1.0
            self._flip_active = False
            self._flip_old = None
            self._flip_new = None
            return
        self._flip_t = max(0.0, k)

    # ------------------------------------------------------------ 频谱
    def _flush_spectrum(self) -> None:
        """Consume the newest sample and update the playback target."""
        levels = self._take_spectrum_levels()
        if not levels:
            return
        # 只在**播放中**记录目标电平。
        # 暂停的一瞬间源里还留着最后一个非零值（实测 0.28），
        # 若把它当目标，插值会把条子又拉高一次 —— 就是"暂停时飙一下"。
        try:
            playing = bool(self._snap.is_playing)
        except Exception:
            playing = False
        if playing:
            self._band_target = [float(x) for x in levels]

    def on_audio_device_changed(self, reason: str = "") -> None:
        """系统音频设备变化时的回调（app.py 收到 WM_DEVICECHANGE 后调用）。

        环回采集绑定在**启动时**的输出设备上：用户拔耳机 / 切声卡之后，
        采集会一直读到静音 —— 表现就是"音频条不动了"。
        这里交给 `_reopen_spectrum_if_device_changed()` 判断并重开。
        """
        try:
            log.info("音频设备发生变化（%s），检查频谱采集", reason or "未知")
        except Exception as exc:
            log.debug("忽略异常（overlay）: %r", exc)
        self._reopen_spectrum_if_device_changed()

    def _reopen_spectrum_if_device_changed(self) -> None:
        """默认输出设备变了就重开采集。

        环回采集绑定在启动时的输出设备上：用户拔耳机、切到别的声卡之后，
        采集会一直读到静音 —— 表现就是"音频条不动了"。
        `SpectrumCapture` 自己会检测并重开，这里只负责调用。
        """
        spec = self._spectrum
        if not spec or spec is False:
            return
        self._spec_recheck = True

    # ------------------------------------------------------------ 绘制
    def _pause_fully_hidden(self) -> bool:
        return (_style_is_island(self) and self._blank_width_px() == 0
                and self._blank_morph >= 1.0
                and not self._blank_morph_anim
                and not self._expanded and not self._expand_anim)

    def _sync_pause_visibility(self, *, refresh_lyrics: bool = True) -> None:
        # 隐藏绘制并不等于隐藏原生窗口：动画结束后真正撤掉窗口与点击区域。
        if self._pause_fully_hidden():
            if self.isVisible():
                self._pause_auto_hidden = True
                self._hover_k = self._hover_target = 0.0
                self._press_k = self._press_target = 0.0
                self._pulse_at = 0.0
                self.hide()
                if self._lyric_win is not None:
                    self._lyric_win.hide()
            return
        if getattr(self, '_pause_auto_hidden', False):
            self._pause_auto_hidden = False
            if not self._user_hidden and not self._hidden_by_fullscreen:
                self._config_show = True
                try:
                    self.show()
                finally:
                    self._config_show = False
                # Resume can occur before the next lyric cue (even minutes
                # later). Restore the auxiliary window in this same turn.
                if refresh_lyrics:
                    self._snap = self.engine.snapshot()
                    self._settle_lyric_clock(self._snap)
                    self._sync_lyric_window()
                self.update()

    def _paint_glow(self, p: QPainter) -> None:
        """在胶囊内部叠一层亮度：悬停提亮 / 按下压暗 / 控制时脉冲。

        只改颜色不改尺寸 —— 边框不会动，不会出现"果冻抖动"。
        """
        try:
            # During expansion the child panel owns the material. Painting
            # the compact hover shape on its parent creates an inner capsule.
            if self._expanded or self._expand_anim:
                return
            if self._pause_fully_hidden() or getattr(self, '_island_content_snapshot', False):
                return
            if getattr(self, '_suppress_contrast', False) and self._liquid_glass_active():
                return
            boost = 0.7 * float(getattr(self, "_hover_k", 0.0))
            at = float(getattr(self, "_pulse_at", 0.0))
            if at:
                r = 1.0 - (motion.now() - at) / 0.20
                if r > 0.0:
                    boost += 1.0 * r
                else:
                    self._pulse_at = 0.0
            boost -= 0.8 * float(getattr(self, "_press_k", 0.0))
            if abs(boost) < 0.02:
                return
            cw = float(self._capsule_width())
            cx = self._capsule_x(cw)
            target = getattr(self, "_collapse_host_target", None)
            hh = target.height() if target is not None else self.height()
            path = island.island_capsule_path(cw, hh, self._island_corner_ratio())
            path.translate(cx, 0.0)
            p.save()
            if self._blank_width_px() == 0:
                p.setOpacity(p.opacity() * max(0.0, 1.0 - self._blank_morph))
            p.setPen(Qt.NoPen)
            if boost > 0:
                p.setBrush(QColor(255, 255, 255,
                                  int(round(10 * min(1.0, boost)))))
            else:
                p.setBrush(QColor(0, 0, 0,
                                  int(round(40 * min(1.0, -boost)))))
            p.drawPath(path)
            p.restore()
        except Exception as exc:
            log.debug("亮度层绘制失败: %r", exc)

    @staticmethod
    def _island_background_alpha() -> float:
        if not CONFIG.get("window.bg_enabled", True):
            return 0.0
        try:
            return max(0.0, min(1.0, float(CONFIG.get("window.bg_opacity", .92))))
        except (TypeError, ValueError):
            return .92

    def _paint_island(self, p: QPainter) -> None:
        hide_progress = (max(0.0, min(1.0, self._blank_morph))
                         if self._blank_width_px() == 0 else 0.0)
        if hide_progress >= 1.0:
            return
        p.save()
        try:
            p.setOpacity(p.opacity() * (1.0 - hide_progress))
            self._paint_island_body(p)
        finally:
            p.restore()

    def _paint_island_body(self, p: QPainter) -> None:
        # 展开态：完全跳过岛绘制（面板子控件在画）。
        if not getattr(self, "_force_island_paint", False):
            if getattr(self, "_expanded", False):
                return
            if getattr(self, "_expand_anim", False):
                return
        # 收起动画：**最后 15% 才显示岛**。
        # 前面就画的话，卡片还是半透明，两层文字会互相透出来（重叠发虚）。
        if not getattr(self, "_force_island_paint", False) and getattr(self, "_expand_anim", False) and \
                getattr(self, "_expand_dir", 1) < 0:
            return
        """画灵动岛：胶囊底 + 封面 + 音频条 + 歌名/歌词（纯黑时只剩时间）。"""
        snap = self._snap
        c = self._island_cache()
        h = c["h"]

        if self._blank_width_px() == 0 and self._blank_morph >= 0.999:
            return

        # 胶囊宽度/位置由 blank 形变与"没歌词时收窄"共同决定
        cap_w = max(1.0, float(self._capsule_width()))
        cap_x = self._capsule_x(cap_w)

        # 背景**现画路径**而不是贴缓存位图：
        # 端帽是超椭圆曲线，纯黑形变时宽度每帧都在变，
        # 用位图缓存等于每帧重建一张 400x57 的图（实测是掉帧主因之一）。
        # 直接 fillPath 一次只要约 0.15ms。
        bg_path = island.island_capsule_path(cap_w, h, c["corner"])
        bg_path.translate(cap_x, 0.0)
        glass = self._liquid_glass_active()
        if not getattr(self, '_island_content_snapshot', False):
            if glass:
                compact = getattr(self, "_collapse_host_target", None)
                self._paint_liquid_glass(p, bg_path, offset_y=(compact.y() - self.y()) if compact is not None else 0.)
            else:
                p.fillPath(bg_path, QColor(0, 0, 0, round(255 * self._island_background_alpha())))
                from .background_contrast import stroke
                stroke(p, bg_path, self, 1.0)
                compact = getattr(self, "_collapse_host_target", None)
                if compact is not None:
                    self._contrast_sample_rect = bg_path.boundingRect().translated(0., compact.y() - self.y())

        # 纯黑态：内容全部隐去，只留时间
        if self._blank_morph >= 0.999:
            if not getattr(self, '_island_content_snapshot', False):
                self._paint_blank_clock(p, cap_x, cap_w, h)
            return
        if self._blank_width_px() > 0 and (getattr(self, "_blank_clock_want", False) or
                getattr(self, "_blank_clock_at", 0.0)):
            self._paint_blank_clock(p, cap_x, cap_w, h)

        # 内容随形变进度一起淡出（与胶囊收缩同一个进度值，同时收尾）
        opacity = max(0.0, min(1.0, 1.0 - self._blank_morph))
        if opacity <= 0.004:
            return
        p.save()
        try:
            if self._blank_morph_anim:
                p.setClipPath(bg_path, Qt.IntersectClip)
            p.setOpacity(opacity)
            self._paint_island_content(p, snap, c, cap_x, cap_w, h)
        finally:
            p.restore()

    def _paint_island_content(self, p: QPainter, snap, c: dict,
                              cap_x: int, cap_w: int, h: int) -> None:
        """胶囊里的内容（封面 / 音频条 / 歌名 / 歌词）。"""
        import math

        cover_x = cap_x + c["pad_l"]
        cover_y = c["cover_y"]
        cover_sz = c["cover_sz"]

        # ---- 左：圆角封面（带切歌翻转）----
        if not bool(CONFIG.get("window.cover_enabled", True)):
            src = None
            # 关掉封面时直接跳过这一整块（但保留音频条与文字）
            self._paint_island_bars(p, snap, c, cap_x, cap_w, h)
            self._paint_island_text(p, snap, c, cap_x, cap_w, h)
            return
        src = self._cover_pm
        if src is None or src.isNull():
            src = widgets.placeholder_cover(cover_sz)
        radius = max(2, int(round(cover_sz * 0.22)))
        key = (self._cover_rev, cover_sz, radius)
        if self._island_cover is None or self._island_cover_key != key:
            # A 2× cache keeps Qt from snapping a half-pixel origin at 100% DPI.
            self._island_cover = island.rounded_cover_pixmap(src, cover_sz, radius, dpr=2)
            self._island_cover_key = key
        pm = self._island_cover

        # **切歌时不缩放封面**（用户要求：封面只做翻转/旋转，别上下抖）。
        # 原来的 300ms 6% 脉冲是从中心放大 —— 上下边缘都在动，看起来就是"抖动"。

        def draw_squashed(pix: QPixmap, pose) -> None:
            # **用变换做横向压缩，而不是每帧重算目标矩形**：
            # 矩形版每帧 w2 取整 + 重新裁剪圆角，边缘亚像素位置一直在变，
            # 上下边缘的亮暗跟着跳，看起来就是"封面上下浮"。
            # 变换版：源图固定、围绕中心缩放 x，y 绝对不动。
            from .cover_flip import apply_flip_pose
            p.save()
            apply_flip_pose(p, QRectF(cover_x, cover_y, cover_sz, cover_sz), pose)
            p.drawPixmap(QPointF(cover_x, cover_y), pix)
            p.restore()

        if self._flip_active and self._flip_old is not None \
                and self._flip_new is not None:
            k = max(0.0, min(1.0, float(self._flip_t)))
            from .cover_flip import flip_pose
            pose = flip_pose(k, getattr(self, '_flip_direction', 1),
                             getattr(self, '_flip_start_scale', 1.),
                             getattr(self, '_flip_start_depth', 0.))
            # 缓存的圆角图（尺寸不变就复用，避免每帧重建导致边缘抖动）
            # **key 必须包含这一对图本身**：只按尺寸做 key 的话，下一次切歌
            # 会命中上一次的缓存 -> 显示的仍是之前两张封面（看起来又不连贯）。
            key2 = (cover_sz, radius, self._flip_old.cacheKey(), self._flip_new.cacheKey())
            if getattr(self, "_flip_pm_key", None) != key2:
                self._flip_pm_key = key2
                self._flip_old_pm = island.rounded_cover_pixmap(
                    self._flip_old, cover_sz, radius, dpr=2)
                self._flip_new_pm = island.rounded_cover_pixmap(
                    self._flip_new, cover_sz, radius, dpr=2)
            # 前半圈只显示旧封面，过中轴后只显示新封面。
            # 同时叠画两张会产生半透明重影，看起来像闪烁而非翻面。
            draw_squashed(self._flip_old_pm if k < 0.5 else self._flip_new_pm,
                          pose)
        else:
            p.drawPixmap(QPointF(cover_x, cover_y), pm)

        # ---- 右：音频条 ----
        self._paint_island_bars(p, snap, c, cap_x, cap_w, h)

        # ---- 中：歌名（上）+ 歌词（下）----
        if not c["show_text"] or c["avail"] < 24:
            return
        left = cap_x + c["left"]
        avail = c["avail"]

        title_h = h * 0.36
        tf = c["title_font"]
        p.setFont(tf)
        p.setPen(c["title_color"])
        fm_t = c["title_fm"]
        name = snap.name or "等待播放"
        prog = ""
        try:
            prog = self._progress_label(snap) or ""
        except Exception:
            prog = ""
        prog_w = 0.0
        if prog:
            pf = self._cached_font(max(9, c["title_size"] - 2))
            prog_w = QFontMetrics(pf).horizontalAdvance(prog) + 8
            p.save()
            p.setFont(pf)
            p.setPen(c["text_color"])
            p.drawText(QRectF(left, h * 0.08, avail, title_h),
                       Qt.AlignVCenter | Qt.AlignRight, prog)
            p.restore()
        p.setFont(tf)
        p.setPen(c["title_color"])
        # 歌名交叉淡入：切歌时旧名淡出、新名淡入，各带一点位移。
        # 是否触发由 `_title_anim_pending` 控制（只有换歌才置位，
        # 歌词动画不会把它重新拉起来 —— 那会导致两个歌名来回闪）。
        k_title = 1.0
        if getattr(self, "_title_anim_pending", False):
            at = getattr(self, "_title_anim_at", 0.0)
            k_title = (motion.now() - at) / getattr(self, '_title_anim_span', 0.32) if at else 1.0
            if k_title >= 1.0:
                k_title = 1.0
                self._title_anim_pending = False
            else:
                k_title = max(0.0, motion.ease_out(k_title))
        name_avail = max(16.0, avail - prog_w)
        title_rect = QRectF(left, h * 0.08, name_avail, title_h)
        old_title = getattr(self, "_anim_old_title", None)
        if old_title and k_title < 1.0:
            p.save()
            p.setOpacity(p.opacity() * (1.0 - k_title))
            p.drawText(title_rect.translated(0, -2.0 * k_title),
                       Qt.AlignVCenter | Qt.AlignLeft,
                       fm_t.elidedText(old_title, Qt.ElideRight, int(name_avail)))
            p.restore()
            p.save()
            p.setOpacity(p.opacity() * k_title)
            p.drawText(title_rect.translated(0, 2.0 * (1.0 - k_title)),
                       Qt.AlignVCenter | Qt.AlignLeft,
                       fm_t.elidedText(name, Qt.ElideRight, int(name_avail)))
            p.restore()
        else:
            p.drawText(title_rect, Qt.AlignVCenter | Qt.AlignLeft,
                       fm_t.elidedText(name, Qt.ElideRight, int(name_avail)))

        # 歌词：一行，过长则横向滚动
        text = self._island_lyric_text(snap)
        if not text:
            return
        try:
            self._sync_island_scroll(text)
        except Exception as exc:
            log.debug("忽略异常（overlay）: %r", exc)
        lf = c["lyric_font"]
        fm_l = c["lyric_fm"]
        p.setFont(lf)
        p.setPen(c["accent"])
        over = fm_l.horizontalAdvance(text) - avail
        offset = 0.0
        if over > 1.0:
            offset = max(0.0, min(over, float(getattr(self, "_island_scroll", 0.0) or 0.0)))
        rect = QRectF(left - offset, h * 0.46, avail, h * 0.44)
        p.save()
        p.setClipRect(QRectF(left, h * 0.44, avail, h * 0.48))
        p.drawText(rect, Qt.AlignVCenter | Qt.AlignLeft, text)
        p.restore()

    def _bar_count(self) -> int:
        """音频条数量（配置，夹在 3~16）。"""
        try:
            n = int(CONFIG.get("window.bar_count", island.ISLAND_BARS))
        except (TypeError, ValueError):
            n = island.ISLAND_BARS
        return max(3, min(16, n))

    def _bar_width(self) -> float:
        """单根条子的宽度（像素基准值，夹在 0.8~10）。"""
        try:
            w = float(CONFIG.get("window.bar_width", island.ISLAND_BAR_W))
        except (TypeError, ValueError):
            w = island.ISLAND_BAR_W
        return max(0.8, min(10.0, w))

    @staticmethod
    def _compact_bar_height(c, h):
        try:
            bar_scale = max(0.4, min(2.0, float(CONFIG.get("window.bar_scale", 1.0))))
        except (TypeError, ValueError):
            bar_scale = 1.0
        return min(h * .84, c["bar_hi"] * bar_scale)

    @staticmethod
    def _bar_fit(c, cap_w):
        # A narrow configured host or a pause morph can leave less than the
        # nominal meter width. Preserve both margins without painting over art.
        space = cap_w - c["bars_r"] - c["pad_l"]
        if CONFIG.get("window.cover_enabled", True):
            space -= c["cover_sz"] + 1.
        return c["fit"] * max(0., min(1., space / max(.01, c["bars_w"])))

    def _paint_island_bars(self, p, snap, c: dict, cap_x: int, cap_w: int, h: int) -> None:
        """Draw the displayed envelope in logical pixels in both playback states."""
        if not bool(CONFIG.get("window.bars_enabled", True)):
            return
        fit = self._bar_fit(c, cap_w)
        if fit <= 0.:
            return
        bar_w = self._bar_width() * fit
        hi = max(bar_w, self._compact_bar_height(c, h))
        count = self._bar_count()
        levels = self._band_env.values if self._band_env is not None else ()
        if len(levels) != count:
            levels = [0.0] * count
        heights = [bar_w + (hi - bar_w) * v for v in levels]
        right = cap_x + cap_w - c["bars_r"]
        center = c["bar_center_y"]
        total = c["bars_w"] * fit / c["fit"]
        area = QRectF(right - total, center - hi / 2, total, hi)
        first, second = self._bar_colors_for(c["bar_color"], c["bar_color2"], area,
                                             snapshot=getattr(self, '_island_content_snapshot', False))
        island.paint_bars(
            p, right, center, heights, first, bar_w=bar_w, gap=island.ISLAND_BAR_GAP * fit,
            color2=second, corner_ratio=0.50)

    def _paint_island_text(self, p, snap, c: dict, cap_x: int, cap_w: int, h: int) -> None:
        """画中间的歌名与歌词（关掉封面时也能单独画）。"""
        if not c.get("show_text") or c.get("avail", 0) < 24:
            return
        left = cap_x + c["left"]
        avail = c["avail"]
        title_h = h * 0.36
        p.setFont(c["title_font"])
        p.setPen(c["title_color"])
        name = snap.name or "等待播放"
        p.drawText(QRectF(left, h * 0.08, avail, title_h),
                   Qt.AlignVCenter | Qt.AlignLeft,
                   c["title_fm"].elidedText(name, Qt.ElideRight, int(avail)))
        text = self._island_lyric_text(snap)
        if not text:
            return
        p.setFont(c["lyric_font"])
        p.setPen(c["accent"])
        p.drawText(QRectF(left, h * 0.46, avail, h * 0.44),
                   Qt.AlignVCenter | Qt.AlignLeft, text)

    def _sync_island_scroll(self, text: str, animate: bool = True) -> None:
        # 用设置里的滚动速度（像素/秒）；原来读的是常量，滑块不起作用
        try:
            speed = float(CONFIG.get("window.bar_scroll_speed", 78.0))
        except (TypeError, ValueError):
            speed = 78.0
        speed = max(1.0, min(200.0, speed))
        """换句时把滚动状态归零（回到行首）。

        **必须在每帧最开始调用，不能只在绘制里做。**
        早先只在绘制时检查"文本变了"才重置，于是切句那一帧里：
          * 滚动偏移还留着上一句的值（例如 8.3px）
          * 新句直接带着这个偏移被画出来 —— 视觉上"弹一下"
          * 下一帧才被拉回行首 —— 又"闪回去"
        用户看到的正是"歌词会来回闪一下"。

        animate=False 用于**第一次出现**：直接落在行首、不做任何过渡。
        早先第一次也走"行首停顿"（偏移 -0.35），于是文字先被右推一点
        再回位 —— 这就是用户反馈的"开头还是会闪"。
        """
        if text == self._island_scroll_text:
            return
        first = not self._island_scroll_text
        self._island_scroll_text = text
        self._island_scroll_hold = 0.0
        self._island_scroll_t = 0.0
        if first or not animate:
            self._island_scroll = 0.0
        else:
            self._island_scroll = -self.ISLAND_SCROLL_START

    def _island_lyric_text(self, snap: Snapshot) -> str:
        """岛上显示的文字：前奏显示歌名，否则显示当前歌词。"""
        if not getattr(snap, "cue_ready", getattr(snap, "position_ready", True)) and snap.state is not State.NO_LYRIC:
            return getattr(snap, "lyric_preview", "") or snap.name
        lines = snap.lines
        idx = snap.index
        if lines and 0 <= idx < len(lines):
            return lines[idx][1]
        if lines and idx < 0 and not self._seek_in_intro:
            return lines[0][1]
        return snap.name or snap.message or ""

    def _paint_title_row(self, p: QPainter, text_color: QColor, snap: Snapshot) -> None:
        size = self._s(CONFIG.get("window.title_size", 13))
        rect = self._title_rect()
        prog = self._progress_label(snap)

        tf = self._cached_font(size, True)
        p.setFont(tf)
        fm = QFontMetrics(tf)

        # 歌名与时间同行：歌名左对齐、时间右对齐，
        # 先分配好宽度再画，避免长歌名压到时间上。
        prog_w = 0.0
        pf = None
        if prog:
            pf = self._cached_font(max(9, size - 2))
            prog_w = QFontMetrics(pf).horizontalAdvance(prog) + self._fs(8)

        name_avail = max(24.0, rect.width() - prog_w)
        p.setPen(text_color)
        p.drawText(QRectF(rect.x(), rect.y(), name_avail, rect.height()),
                   Qt.AlignVCenter | Qt.AlignLeft,
                   fm.elidedText(snap.name or "等待播放", Qt.ElideRight, int(name_avail)))

        if prog:
            p.setFont(pf)
            p.setPen(QColor(text_color.red(), text_color.green(), text_color.blue(), 140))
            p.drawText(QRectF(self.width() - self._s(BASE_PAD) - prog_w, rect.y(),
                              prog_w, rect.height()),
                       Qt.AlignVCenter | Qt.AlignRight, prog)

    def _paint_lyrics(self, p: QPainter, text_color: QColor, accent: QColor,
                      snap: Snapshot) -> None:
        """绘制「当前歌词 + 下一句」，行切换时做动画。

        动画原理：旧行与新行各画一遍 ——
        旧行 dy 从 0 上滑到 -slide、alpha 从 1 淡到 0；
        新行 dy 从 +slide 上滑到 0、alpha 从 0 淡到 1。
        中间帧总亮度会略高于静止态（缓动曲线让两组都还较亮），
        这是有意的：看上去像"溶解"，而不是硬切。
        """
        rect = self._lyric_rect()

        if not getattr(snap, "cue_ready", getattr(snap, "position_ready", True)) and snap.state is not State.NO_LYRIC:
            preview = getattr(snap, "lyric_preview", "")
            if preview:
                self._draw_center_text(p, rect, preview, accent, 235)
            return
        if snap.state in (State.NO_CLIENT, State.NO_TRACK):
            self._draw_center_text(p, rect, snap.message or "等待播放…", text_color, 150)
            return
        if snap.state is State.RESOLVING:
            # ⚠️ **"匹配中"不要清掉歌词**（用户反馈："切歌的时候歌词还是再闪"）。
            #
            # 引擎 `_load_track()` 会先把 state 设成 RESOLVING、清空 lines，
            # 原来这里直接画"正在匹配歌曲…" —— 于是歌词消失、过一会儿
            # 又变回新歌第一句，"一进一出"就是闪。
            #
            # 引擎已经存了交接文本 `_lyric_handover`（旧歌最后显示的那一句，
            # 本来就是为了"上一首最后一句 -> 下一首第一句连续滚过去"）。
            # 有它就用它顶住这一小段解析时间；真的没有（第一首歌）
            # 才显示提示语。
            _ho = str(getattr(self.engine, "_lyric_handover", "") or "")
            # ⚠️ **纯音乐 / 暂无歌词时不沿用上一句。**
            #
            # 用户反馈："播放纯音乐的时候还在显示上一句的歌词，
            # 改成播放纯音乐的时候固定显示一句「纯音乐，请欣赏」"。
            # 交接文本本来是为"上一首最后一句 → 下一首第一句连续滚动"
            # 准备的，而纯音乐**不会有第一句**来接住它 ——
            # 那句旧歌词就一直挂在界面上，看着像"歌词没更新"。
            if bool(getattr(self.engine, "_no_lyric_resolved", False)):
                _ho = ""
            if _ho.strip():
                self._draw_center_text(p, rect, _ho, text_color, 255)
                # 打一行日志：这样"换歌时有没有真的接住旧句"可以直接在
                # app.log 里核对，不用靠肉眼盯着屏幕判断
                # （用户两次反馈"歌词还在闪"，而肉眼判断容易受其他因素干扰）。
                _k = ("ho", _ho)
                if getattr(self, "_ho_log_key", None) != _k:
                    self._ho_log_key = _k
                    log.info("换歌过渡：匹配期间沿用上一句 %r（不清空歌词）", _ho)
            else:
                self._draw_center_text(p, rect, "正在匹配歌曲…", text_color, 150)
            return
        if snap.state is State.NO_LYRIC or not snap.lines:
            msg = snap.message or ("纯音乐，请欣赏" if self.engine.lyrics.is_instrumental
                                   else "暂无歌词")
            # ⚠️ **用 `accent`（跟封面取色的那一支），不要用 `text_color`。**
            #
            # 用户反馈："这六个字也得跟着封面变色啊，和歌词一个逻辑"。
            #
            # 这句提示语原来走 `text_color`（悬浮窗的文字色，偏柔和/偏灰），
            # 而正常歌词走 `accent`（更饱和、跟封面）——
            # 于是同一块地方，有歌词时是封面色、变纯音乐后突然换了色系
            # （实测：封面 accent=#cc6a39 橙棕，而这里画出来是灰蓝色）。
            # 改成与歌词**同一支**，提示语和歌词的配色逻辑就一致了。
            self._draw_center_text(p, rect, msg, accent, 235)
            return

        cur_size = self._s(CONFIG.get("window.lyric_size", 15))
        next_size = max(10, int(round(cur_size * 0.85)))
        # 两行平分歌词区，间距收紧（只留 1px 呼吸空间）
        line_h = max(self._fs(15), (rect.height() - self._fs(1)) / 2.0)

        cur_font = self._cached_font(cur_size, True)
        nxt_font = self._cached_font(next_size)

        idx = snap.index
        if idx < 0 and self._seek_in_intro:
            return
        eff_idx = 0 if idx < 0 else idx

        slide = line_h * 0.40
        t = max(0.0, min(1.0, self._anim_t))
        animating = t < 1.0 and self._anim_from != self._anim_to

        # 长歌词横向滚动：只滚**当前行**（下一行是次要信息，截断即可）
        cur_text = (snap.lines[eff_idx][1]
                    if 0 <= eff_idx < len(snap.lines) else "")
        fm_cur = QFontMetrics(cur_font)
        over = fm_cur.horizontalAdvance(cur_text) - rect.width()
        offset = 0.0
        if over > 1.0 and self._index_for_scroll == eff_idx:
            offset = self._scroll_offset

        # 裁剪到歌词区，避免滚动/滑动时文字画到封面或窗口外
        p.save()
        p.setClipRect(rect)

        if animating:
            self._draw_pair(p, rect, line_h, cur_font, nxt_font, text_color, accent,
                            self._anim_from, -slide * t, 1.0 - t, is_old=True,
                            scroll=0.0)
            self._draw_pair(p, rect, line_h, cur_font, nxt_font, text_color, accent,
                            self._anim_to, slide * (1.0 - t), t, is_old=False,
                            scroll=(offset if self._anim_to == eff_idx else 0.0))
        else:
            self._draw_pair(p, rect, line_h, cur_font, nxt_font, text_color, accent,
                            eff_idx, 0.0, 1.0, is_old=False, scroll=offset)

        p.restore()

    def _draw_pair(self, p: QPainter, rect: QRectF, line_h: float,
                   cur_font: QFont, nxt_font: QFont,
                   text_color: QColor, accent: QColor,
                   idx: int, dy: float, alpha: float, is_old: bool,
                   scroll: float = 0.0) -> None:
        """画一组「当前歌词 + 下一句」。

        is_old 只决定用什么颜色（旧行用文字色、新行用强调色），
        不改变透明度 —— 两组都用 255*a，才是亮度一致的真交叉淡化。

        scroll > 0 时当前行左移该距离（长歌词滚动用）；被 elide 掉的部分
        由调用方的裁剪区负责截断，所以这里不再对当前行做省略号。
        """
        if idx < 0 or alpha <= 0.01:
            return
        lines = self._snap.lines
        if not lines:
            return

        a = max(0.0, min(1.0, alpha))

        if 0 <= idx < len(lines):
            p.setFont(cur_font)
            text = self._display_line(idx)
            color = QColor(text_color if is_old else accent)
            color.setAlpha(int(255 * a))
            p.setPen(color)
            if scroll > 0.0:
                # 滚动中：整行按偏移画，超出部分交给裁剪区
                p.drawText(QRectF(rect.x() - scroll, rect.y() + dy,
                                  rect.width() + scroll + 2000, line_h),
                           Qt.AlignVCenter | Qt.AlignLeft, text)
            else:
                fm = QFontMetrics(cur_font)
                shown = fm.elidedText(text, Qt.ElideRight, int(rect.width()))
                p.drawText(QRectF(rect.x(), rect.y() + dy, rect.width(), line_h),
                           Qt.AlignVCenter | Qt.AlignLeft, shown)

        nxt = idx + 1
        if 0 <= nxt < len(lines):
            p.setFont(nxt_font)
            fmn = QFontMetrics(nxt_font)
            shown = fmn.elidedText(lines[nxt][1], Qt.ElideRight, int(rect.width()))
            c = QColor(text_color)
            c.setAlpha(int(160 * a))     # 静止时 160：可读但不抢戏
            p.setPen(c)
            p.drawText(QRectF(rect.x(), rect.y() + dy + line_h, rect.width(), line_h),
                       Qt.AlignVCenter | Qt.AlignLeft, shown)

    def _draw_center_text(self, p: QPainter, rect: QRectF, text: str,
                          color: QColor, alpha: int) -> None:
        f = self._cached_font(self._s(CONFIG.get("window.lyric_size", 15)))
        p.setFont(f)
        c = QColor(color)
        c.setAlpha(alpha)
        p.setPen(c)
        p.drawText(QRectF(rect.x(), rect.y(), rect.width(), rect.height()),
                   Qt.AlignVCenter | Qt.AlignLeft,
                   QFontMetrics(f).elidedText(text, Qt.ElideRight, int(rect.width())))

    # ------------------------------------------------------------ 交互
    def enterEvent(self, event) -> None:  # noqa: N802
        self._hover = True
        if CONFIG.get("behavior.show_controls_on_hover", True) or \
                getattr(self, "_buttons_pinned", False):
            self._show_buttons(True)
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._hover = False
        # 被"固定显示"时不要因为鼠标移开就收起
        if not getattr(self, "_buttons_pinned", False):
            if CONFIG.get("behavior.show_controls_on_hover", True):
                self._show_buttons(False)
        super().leaveEvent(event)

    def _show_buttons(self, show: bool) -> None:
        if self._resources_closed():
            return
        self._layout_buttons()
        if self._btn_fade_want == float(show) and not motion.animations_off():
            if self._btn_fade_timer is not None and self._btn_fade_timer.isActive():
                return
            if all(b.isHidden() != show for b in self._buttons):
                return
        self._set_buttons_visible(show)

    # 控制按钮的渐显/渐隐时长（毫秒）。
    # 用户要求"自己找找有什么可以添加优化的过渡动画"。
    # 早先按钮是 setVisible(True/False) 硬切的 —— 鼠标移上去"啪"地蹦出来、
    # 移开又"啪"地消失，很生硬。这里改成先显示、再用透明度淡入淡出。
    BUTTON_FADE_MS = 160

    def _set_buttons_visible(self, show: bool) -> None:
        """带淡入淡出的按钮显隐。

        QWidget 没有 opacity 属性，`setWindowOpacity` 只对顶层窗口有效，
        所以用 QGraphicsOpacityEffect（对子控件有效，Qt 会自己重绘）。
        透明度由**一个显式计时器**推进 —— 比给每个按钮各挂一个
        QPropertyAnimation 简单，也不会出现几个按钮不同步。
        """
        self._btn_fade_want = 1.0 if show else 0.0
        for button in self._buttons:
            button.setAttribute(Qt.WA_TransparentForMouseEvents, not show)
        if show:
            for b in self._buttons:
                eff = b.graphicsEffect()
                if not isinstance(eff, QGraphicsOpacityEffect):
                    eff = QGraphicsOpacityEffect(b)
                    b.setGraphicsEffect(eff)
                eff.setOpacity(self._btn_fade_k)
                b.setVisible(True)
        if self._btn_fade_timer is None:
            self._btn_fade_timer = QTimer(self)
            self._btn_fade_timer.setTimerType(Qt.PreciseTimer)
            self._btn_fade_timer.timeout.connect(self._btn_fade_step)
        self._btn_fade_from = self._btn_fade_k
        self._btn_fade_at = motion.now()
        if motion.animations_off():
            self._btn_fade_step()
        else:
            self._btn_fade_timer.start(motion.frame_interval(self))

    def _btn_fade_step(self) -> None:
        """推进按钮透明度。到达目标后停表（静止时不留定时器）。"""
        t0 = getattr(self, "_btn_fade_at", 0.0)
        span = max(1, self.BUTTON_FADE_MS * motion.scale()) / 1000.0
        k = min(1.0, (motion.now() - t0) / span) if t0 and not motion.animations_off() else 1.0
        e = motion.ease_out(k)
        want = getattr(self, "_btn_fade_want", 1.0)
        start = getattr(self, "_btn_fade_from", 0.)
        self._btn_fade_k = (min(1.0, max(0.0, start + (want - start) * e))
                            if k < 1.0 else want)
        for b in self._buttons:
            eff = b.graphicsEffect()
            if isinstance(eff, QGraphicsOpacityEffect):
                eff.setOpacity(self._btn_fade_k)
        if k >= 1.0:
            self._btn_fade_timer.stop()
            if self._btn_fade_k <= 0.01:
                for b in self._buttons:
                    b.setVisible(False)

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if event.key() == Qt.Key_Escape and getattr(self, "_expanded", False):
            self._collapse_panel()
            return
        super().keyPressEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if self._pause_fully_hidden():
            event.ignore()
            return
        if getattr(self, "_expanded", False) or getattr(self, "_expand_anim", False):
            return
        if event.button() == Qt.LeftButton:
            self._press_target = 1.0     # 按下轻微压暗（松开回弹）
        if event.button() == Qt.LeftButton and not CONFIG.get("window.lock_position", False):
            self._drag_from = event.globalPosition().toPoint()
            self._drag_win = self.pos()
            event.accept()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if (not CONFIG.get("window.lock_position", False)
                and self._drag_from is not None and event.buttons() & Qt.LeftButton):
            delta = event.globalPosition().toPoint() - self._drag_from
            self.move(self._drag_win + delta)
            self._user_moved = True
            event.accept()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        self._press_target = 0.0        # 松开：压暗回弹
        if self._drag_from is not None:
            self._drag_from = None
            self._save_position()
            event.accept()

    # ---- 右键菜单的外观 ----
    #
    # 用户要求"优化右键悬浮窗时的窗口样式"。
    # 之前是完全没设样式表的系统默认菜单（浅灰、方角、跟深色悬浮窗
    # 格格不入）。这里统一成与悬浮窗一致的深色毛玻璃：
    #   * 背景 rgba(18,20,26,0.96) —— 与 window.bg_color 同色系
    #   * 圆角 10px、细边框、内边距
    #   * 悬停/选中用强调色半透明，而不是系统蓝
    #   * 禁用项（只读信息行）用灰色，明确区分"能点/不能点"
    def _menu_style(self, accent: str) -> str:
        return f"""
            QMenu {{
                background-color: rgba(18, 20, 26, 0.96);
                border: 1px solid rgba(255, 255, 255, 34);
                border-radius: 10px;
                padding: 6px 4px;
                color: #FFFFFF;
            }}
            QMenu::item {{
                background: transparent;
                padding: 7px 22px 7px 14px;
                border-radius: 6px;
                margin: 1px 4px;
            }}
            QMenu::item:selected {{
                background-color: {accent};
                color: #FFFFFF;
            }}
            QMenu::item:disabled {{
                color: rgba(255, 255, 255, 110);
            }}
            QMenu::separator {{
                height: 1px;
                background: rgba(255, 255, 255, 34);
                margin: 5px 12px;
            }}
            QMenu::icon {{
                padding-left: 8px;
            }}
        """

    # ------------------------------------------------------------ 展开/收起
    EXPAND_W = 600
    EXPAND_H = 274
    PANEL_LYRIC_FADE = .38

    def _resources_closed(self):
        return bool(getattr(self, "_resources_released", False))

    def _toggle_panel(self) -> None:
        if self._expand_anim:
            # Coalesce repeated input until the next display frame. An odd number
            # reverses the current transition without presenting an endpoint.
            self._pending_panel_toggle = not self._pending_panel_toggle
            return
        if self._expanded:
            self._collapse_panel()
        else:
            self._expand_panel()

    @staticmethod
    def _paint_panel_snapshot(p, pm, rect, card, top_alpha, bottom_alpha) -> None:
        """Map the card, retaining canvas padding and native fractional-DPI pixels."""
        if top_alpha <= 0 and bottom_alpha <= 0:
            return
        p.save()
        try:
            p.translate(rect.x(), rect.y())
            p.scale(rect.width() / card.width(), rect.height() / card.height())
            p.translate(-card.x(), -card.y())
            if abs(top_alpha - bottom_alpha) < 1e-9:
                p.setOpacity(top_alpha)
                p.drawPixmap(QPointF(), pm)
            else:
                size = pm.deviceIndependentSize()
                cut = size.height() * 0.46
                for clip, alpha in (
                    (QRectF(0, 0, size.width(), cut), top_alpha),
                    (QRectF(0, cut, size.width(), size.height() - cut), bottom_alpha),
                ):
                    if alpha <= 0.:
                        continue
                    p.save()
                    p.setClipRect(clip, Qt.IntersectClip)
                    p.setOpacity(alpha)
                    p.drawPixmap(QPointF(), pm)
                    p.restore()
        finally:
            p.restore()

    @staticmethod
    def _snapshot_panel(pnl) -> QPixmap:
        """Capture panel contents; the transition paints its shared outline once."""
        from PySide6.QtGui import QPixmap
        dpr = pnl.devicePixelRatioF()
        pm = QPixmap(max(1, math.ceil(pnl.width() * dpr)), max(1, math.ceil(pnl.height() * dpr)))
        pm.setDevicePixelRatio(dpr)
        pm.fill(Qt.transparent)
        old_contrast = getattr(pnl.overlay, '_suppress_contrast', False)
        old_snapshot = getattr(pnl, '_content_snapshot', False)
        pnl.overlay._suppress_contrast = True
        pnl._content_snapshot = True
        try:
            pnl.render(pm)
        finally:
            pnl.overlay._suppress_contrast = old_contrast
            pnl._content_snapshot = old_snapshot
        # **不再裁剪**：裁剪用的是四舍五入后的 ox/oy 与 k，
        # 而动画绘制用的是浮点矩形 —— 两者差 1~4px，交接那一帧就会横向错开
        # （实测重心跳 4px，即用户感觉到的抽动）。
        # 面板本身就铺满窗口（PAD=0），整张画布与动画目标矩形严格同源。
        return pm

    def _refresh_expand_snapshot(self) -> None:
        """接近末帧时更新一次离屏画面，让实时面板接手时文字不闪。"""
        if (self._resources_closed() or not self._expand_anim or self._expand_dir <= 0
                or self._expand_snapshot_fresh or self._expand_k < .90):
            return
        pnl = self._quick_panel
        if pnl is None:
            return
        try:
            pnl.refresh()
            pnl.reset_content_anim()
            self._expand_pm = self._snapshot_panel(pnl)
            self._expand_snapshot_fresh = True
            self.update()
        except Exception as exc:
            log.debug("展开末帧画面更新失败: %r", exc)

    def _compact_pixmap(self, logical):
        # Keep the same physical-pixel grid as the shared backing store. At
        # 150/225% a logical corner can fall between pixels, particularly
        # when the panel opens upwards at the screen edge. Starting its
        # snapshot at (0, 0) there resamples the cover and bars on handoff.
        dpr = self.devicePixelRatioF()
        x, y = logical.x() - self.x(), logical.y() - self.y()
        shift = QPointF(x - math.floor(x*dpr)/dpr, y - math.floor(y*dpr)/dpr)
        pm = QPixmap(max(1, math.ceil((logical.width() + shift.x())*dpr)),
                     max(1, math.ceil((logical.height() + shift.y())*dpr)))
        pm.setDevicePixelRatio(dpr)
        pm.fill(Qt.transparent)
        self._compact_snapshot_shift = shift
        return pm, shift

    def _expand_panel(self) -> None:
        """右键：岛展开成整块大卡片。"""
        if self._expand_anim or self._resources_closed():
            return
        self._cancel_bar_confirmation()
        if self._bar_contrast_fade is not None:
            self._bar_contrast_fade.stop()
        self._glass_transition = self._liquid_glass_active()
        self._glass_transition_dark = self._glass_dark_ink()
        if self._quick_panel is None:
            from .quick_panel import QuickPanel
            self._quick_panel = QuickPanel(self)

        host_target = getattr(self, "_collapse_host_target", None)
        self._island_rect_before = QRect(host_target) if host_target is not None else self.geometry()
        self._shared_header = None
        try:
            cap_w = max(1.0, float(self._capsule_width()))
            self._island_painted_rect_before = QRectF(
                self.x() + self._capsule_x(cap_w), self._island_rect_before.y(),
                cap_w, self._island_rect_before.height())
        except Exception:
            self._island_painted_rect_before = self._island_rect_before
        # 抓一张岛的画面：展开动画第一帧卡片是 0 不透明度，
        # 需要它垫在下面淡出，否则屏幕上会出现一帧"什么都没有"。
        try:
            logical = self._island_rect_before
            island_pm, shift = self._compact_pixmap(logical)
            # QWidget.render remaps a cropped source rectangle to the pixmap origin.
            # Paint in logical island coordinates so transparent margins survive even
            # when the native host is narrower, larger or against a screen edge.
            with QPainter(island_pm) as p:
                p.setRenderHint(QPainter.Antialiasing)
                p.setRenderHint(QPainter.TextAntialiasing)
                p.setRenderHint(QPainter.SmoothPixmapTransform)
                p.translate(self.x() - logical.x() + shift.x(), shift.y())
                self._island_content_snapshot = True
                try:
                    self._paint_island(p)
                finally:
                    self._island_content_snapshot = False
            self._island_pm = island_pm
            self._capture_header()
        except Exception:
            self._island_pm = None
        # 记住**展开前**胶囊的宽度：展开后 _capsule_width() 会按大窗口算，
        # 收回去就不能再用它了（会得到 600 而不是 224/150）。
        try:
            self._island_capsule_before = float(self._capsule_width())
        except Exception:
            self._island_capsule_before = float(self.width())
        compact = self._island_rect_before
        panel = self._expanded_geometry(compact)
        host = panel.united(compact) if getattr(self, '_panel_surface_enabled', False) else panel
        self._panel_viewport = panel.translated(-host.topLeft())
        self._expand_from, self._expand_to = QRect(compact), panel
        # Both snapshots must be ready before the live widget changes state.
        # A failed offscreen allocation leaves the visible island untouched.
        pnl = self._quick_panel
        try:
            pnl.hide()
            pnl.setGeometry(self._panel_viewport)
            pnl.refresh()
            pnl.reset_content_anim()
            snapshot = self._snapshot_panel(pnl)
            if snapshot.isNull():
                raise RuntimeError("empty quick-panel snapshot")
        except Exception as exc:
            self._island_pm = None
            log.warning("展开面板无法生成首帧: %r", exc)
            return
        self._expand_pm = snapshot
        self._collapse_host_target = None
        self._expand_dir = 1
        self._leg_start = self._expand_k = 0.0
        self._expand_anim = self._expanded = True
        self._expand_snapshot_requested = self._expand_snapshot_fresh = False
        # Production negotiates the host before showing it. The fallback also
        # supports direct embedders that instantiate an unprepared Overlay.
        if self.geometry() != host:
            self.setGeometry(host)
        if QGuiApplication.platformName() != "offscreen":
            self.clearMask()
        if self.isVisible():
            self.repaint()
        try:
            anim = getattr(self, "_anim", None)
            if anim is not None:
                anim.stop()
        except Exception as exc:
            log.debug("忽略异常（overlay）: %r", exc)
        # ⚠️ 这里**不能** begin()（=show）：那会让整张卡片立刻出现，
        # 动画就变成卡片背后再长一个卡片。面板在动画结束那一帧才显示。
        # 首帧已同步画出，现在才计时，下一次 tick 直接推进；避免连续
        # 两个 tick 都停在 k=0，形成“点开先顿一下”。
        self._expand_at = motion.now()
        self._start_panel_clock(1)
        self._drive_panel()

    def _expanded_geometry(self, compact: QRect) -> QRect:
        try:
            scale = max(.4, min(2., float(CONFIG.get("window.expand_scale", 1.0))))
        except (TypeError, ValueError):
            scale = 1.
        w = max(320, min(1600, round(self.EXPAND_W * scale)))
        h = max(120, min(900, round(self.EXPAND_H * scale)))
        factor = min((w - 2 * PANEL_PAD) / PANEL_DW, h / PANEL_DH)
        x = compact.x() + compact.width() // 2 - w // 2
        y = compact.top() - round((h - PANEL_DH * factor) / 2)
        screen = self.screen()
        if screen is not None:
            area = screen.availableGeometry()
            x = max(area.left() + 8, min(x, area.right() - w - 8))
            y = max(area.top(), y)
            if y + h > area.bottom() - 8:
                y = max(area.top() + 8, area.bottom() - h - 8)
        return QRect(x, y, w, h)

    def prepare_panel_surface(self) -> None:
        """Negotiate the native surface before the first presentation."""
        if not _style_is_island(self):
            return
        self._panel_surface_enabled = True
        self.apply_config()
        if getattr(self, "_collapse_host_target", None) is None:
            self._reserve_panel_surface()
        self.preload_panel()

    def _reserve_panel_surface(self) -> None:
        compact = QRect(getattr(self, '_collapse_host_target', None) or self.geometry())
        panel = self._expanded_geometry(compact)
        host = panel.united(compact)
        self._panel_viewport = panel.translated(-host.topLeft())
        self._collapse_host_target = None
        self.setGeometry(host)
        self._compact_surface_origin = QPoint(self.pos())
        self._collapse_host_target = compact
        self._update_window_mask()

    def preload_panel(self) -> None:
        """启动后预热展开面板：建控件、取快照、加载封面、暖字体缓存。

        这样第一次右键时面板已经有内容，不需要"先转圈再出现"。
        """
        try:
            # 已经展开/正在动画时不要预热（会改到正在显示的面板尺寸）
            if getattr(self, "_expanded", False) or getattr(self, "_expand_anim", False):
                return
            if self._quick_panel is None:
                from .quick_panel import QuickPanel
                self._quick_panel = QuickPanel(self)
                # **展开动画期间隐藏实时面板**：动画显示的是开始那一刻的截图，
                # 实时面板若同时在画，两层内容叠在一起就会闪。
                try:
                    self._quick_panel.hide()
                except Exception as exc:  # noqa: BLE001
                    log.debug("动画期间隐藏面板失败: %r", exc)
            pnl = self._quick_panel
            try:
                scale = float(CONFIG.get("window.expand_scale", 1.0))
            except (TypeError, ValueError):
                scale = 1.0
            w = int(round(self.EXPAND_W * max(0.4, min(2.0, scale))))
            h = int(round(self.EXPAND_H * max(0.4, min(2.0, scale))))
            pnl.setGeometry(getattr(self, "_panel_viewport", QRect(0, 0, max(1, w), max(1, h))))
            pnl.refresh()
            # 首次字体光栅化与封面圆角裁剪在启动后离屏完成，右键首帧不承担它们。
            pnl.reset_content_anim()
            self._snapshot_panel(pnl)
            log.info("展开面板已预热（%dx%d, 歌曲=%r）", w, h,
                     getattr(getattr(pnl, "_snap", None), "name", ""))
        except Exception as exc:
            log.debug("预热展开面板失败: %r", exc)

    def _collapse_panel(self) -> None:
        """再右键 / Esc：收回胶囊。"""
        if self._expand_anim and self._expand_dir > 0:
            self._pending_panel_toggle = True
            return
        if self._expand_anim and self._expand_dir < 0:
            return
        self._cancel_bar_confirmation()
        if self._bar_contrast_fade is not None:
            self._bar_contrast_fade.stop()
        self._glass_transition = self._liquid_glass_active()
        self._glass_transition_dark = self._glass_dark_ink()
        self._expanded = False
        if self._expand_to is None or self._island_rect_before is None:
            self._finish_collapse()
            return
        # **收起目标按"当前状态"算**：暂停/纯黑时岛是短胶囊，
        # 播放时是完整宽度。用展开前那一瞬间的几何会长度对不上。
        # 收起一开始就把歌词窗藏掉（不能等第一帧，否则会闪一帧）
        try:
            lw0 = self._lyric_win
            if lw0 is not None and lw0.isVisible():
                lw0.settle()
                lw0.hide()
        except Exception as exc:
            log.debug("忽略异常（overlay）: %r", exc)

        base = self._island_rect_before or self.geometry()
        try:
            hh = int(CONFIG.get("window.height", base.height()))
            # 画出来的胶囊宽（暂停纯黑时会比窗口窄）
            cap_w = int(round(getattr(self, "_island_capsule_before", 0)
                              or base.width()))
            # 窗口宽：直接用**展开前的窗口宽**。
            # 那才是用户在展开前看到的样子（胶囊更窄，居中在窗口里），
            # 收回去要和它完全一致；用当前窗口宽算会得到 600（错）。
            win_w = int(base.width())
        except Exception:
            hh = base.height()
            cap_w = win_w = base.width()
        cx = base.x() + base.width() // 2
        # 动画终点：**画出来的胶囊**（和收起后岛画的那一颗同宽同位置）
        self._collapse_capsule = QRect(cx - cap_w // 2, base.y(), cap_w, hh)
        # 窗口终点：更宽的那一个（左右对称）
        self._collapse_target = QRect(cx - win_w // 2, base.y(), win_w, hh)
        self._prepare_collapse_island()
        self._expand_anim = True
        self._arm_collapse_lyrics()

        self._leg_start = self._expand_k = 0.0
        # **先抓一张当前卡片的截图**，动画期间用变化的轮廓裁剪这张图。
        # 每帧重绘整张卡片（文字/图标/圆角全重画）会明显掉帧。
        try:
            if self._quick_panel is not None and self._quick_panel.isVisible():
                from PySide6.QtGui import QPixmap
                pnl = self._quick_panel
                pm = self._snapshot_panel(pnl)
                self._collapse_pm = pm
                pnl.hide()
        except Exception as exc:
            log.debug("收起时抓图失败: %r", exc)
            self._collapse_pm = None
        self._expand_from = self.geometry()
        self._expand_to = QRect(self._collapse_target)
        self._expand_at = motion.now()
        self._expand_dir = -1
        self._start_panel_clock(-1)
        self._collapse_lyric_revealed = False
        self._drive_panel()

    def _arm_collapse_lyrics(self) -> None:
        lyrics_enabled = (CONFIG.get("lyric.enabled", False) and self.isVisible()
                          and not self._user_hidden and not self._pause_fully_hidden())
        self._collapse_show_lyric = False
        if lyrics_enabled:
            # The first lyric may arrive while the panel is open. Use the
            # destination state, even if no lyric window was visible before.
            try:
                first, second = self._lyric_pair_now()
                if first.strip() or second.strip():
                    lw = self._ensure_lyric_window()
                    if lw is not None:
                        lw._snap_next = True
                        lw.set_pair(first, second, cue=(self._snap.song_id, self._snap.index))
                        # A layered-window resize during the fade can drop a frame.
                        lw.apply_geometry(snap_follow=True, compact_target=self._collapse_target)
                        self._collapse_show_lyric = True
            except Exception as exc:
                log.debug('收回前更新歌词失败: %r', exc)

    def _prepare_collapse_island(self) -> None:
        """Render the latest playback state as the destination, in island coordinates."""
        snap = self.engine.snapshot()
        self._stabilize_paused_lyric(snap)
        self._settle_lyric_clock(snap)
        self._snap = snap
        blank = 1.0 if self._should_blank() else 0.0
        self._blank_morph = self._blank_morph_from = self._blank_morph_want = blank
        self._blank_morph_anim = False
        self._blank_clock_want = bool(blank and CONFIG.get("window.blank_clock", False))
        self._blank_clock_at = 0.0
        self._blank_clock_span = 0.0
        self._blank_clock_anim = False
        self._clock_ramp_at = 0.0
        target = self._collapse_target
        previous = getattr(self, "_collapse_host_target", None)
        self._collapse_host_target = target
        self._force_island_paint = True
        try:
            cap_w = float(self._capsule_width())
            self._collapse_capsule = QRectF(target.x() + (target.width()-cap_w)/2.0,
                                           target.y(), cap_w, target.height())
            pm, shift = self._compact_pixmap(target)
            p = QPainter(pm)
            try:
                p.setRenderHint(QPainter.Antialiasing)
                p.setRenderHint(QPainter.TextAntialiasing)
                p.setRenderHint(QPainter.SmoothPixmapTransform)
                p.translate(self.x() - target.x() + shift.x(), shift.y())
                self._island_content_snapshot = True
                try:
                    self._paint_island(p)
                finally:
                    self._island_content_snapshot = False
            finally:
                p.end()
            self._island_pm = pm
            self._capture_header()
        finally:
            self._force_island_paint = False
            self._collapse_host_target = previous

    def _animate_collapse_lyric(self, k: float) -> None:
        """收回后段把独立歌词接回岛下方，整个过程只 show 一次。"""
        if self._blank_width_px() == 0 and self._blank_morph >= .999:
            return
        if not self._collapse_show_lyric or k < 1.0 - self.PANEL_LYRIC_FADE:
            return
        lw = self._lyric_win
        if lw is None:
            return
        if not getattr(self, "_collapse_lyric_revealed", False):
            if not lw.isVisible():
                lw.setWindowOpacity(0.0)
                lw.show()
            self._collapse_lyric_revealed = True
        progress = min(1.0, (k - (1.0 - self.PANEL_LYRIC_FADE)) / self.PANEL_LYRIC_FADE)
        lw.setWindowOpacity(motion.flow(progress))

    def _start_panel_clock(self, direction: int) -> None:
        # Scale an interrupted leg by the actual distance left on screen.
        # On a burst, cap acceleration so a full travel still gets ten frames.
        dur = self._panel_duration(direction)
        interval = motion.frame_interval(self) / 1000.
        distance = 1.0 - motion.flow(self._leg_start)
        full = max(10 * interval, dur * motion.burst_factor(self, 'panel'))
        actual = max(interval, full * math.sqrt(distance))
        self._expand_duration = dur
        self._expand_rate = dur / actual

    def _drive_panel(self) -> None:
        self._expand_clock_on = True
        if motion.animations_off():
            self._expand_step()
        else:
            self._expand_timer.start(motion.frame_interval(self))

    def _panel_duration(self, direction: int) -> float:
        try:
            base_ms = float(CONFIG.get("window.expand_ms" if direction > 0
                                       else "window.collapse_ms", 260))
        except (TypeError, ValueError):
            base_ms = 220.0
        # 保证低刷新率屏幕上有足够的可见帧数。用户的 150ms 设置在
        # 60Hz 屏上只有约 9 帧；整张卡片同步放大时每帧会跨一大段距离。
        # 高刷新率屏幕仍可使用较短的自定义时长。
        base_ms = max(80.0, min(1200.0, base_ms))
        dur = max(0.072, (base_ms / 1000.0) * motion.scale() * 0.90)
        try:
            hz = float(self.screen().refreshRate())
            if 30.0 <= hz <= 360.0:
                dur = max(dur, 12.0 / hz)
        except Exception:
            pass
        if motion.animations_off():
            dur = 0.001
        return dur

    def _reverse_panel(self) -> None:
        """Retarget the two existing images from their last presented position."""
        self._pending_panel_toggle = False
        self._expand_dir = -self._expand_dir
        self._expanded = self._expand_dir > 0
        if self._expanded:
            self._expand_pm, self._collapse_pm = self._collapse_pm, None
            self._island_rect_before = QRect(self._collapse_target)
            self._island_painted_rect_before = QRectF(self._collapse_capsule)
            self._expand_snapshot_fresh = self._expand_snapshot_requested = False
        else:
            self._collapse_pm, self._expand_pm = self._expand_pm, None
            self._collapse_target = QRect(self._island_rect_before)
            self._collapse_capsule = QRectF(self._island_painted_rect_before)
            self._arm_collapse_lyrics()
            self._collapse_lyric_revealed = False
        self._leg_start = self._expand_k = 1.0 - self._expand_k
        self._start_panel_clock(self._expand_dir)
        self._expand_at = motion.now()

    def _expand_step(self) -> None:
        if self._expand_from is None or self._expand_to is None:
            self._expand_timer.stop()
            self._expand_anim = False
            return
        if not getattr(self, "_expand_clock_on", False):
            self._expand_clock_on = True
            self._start_panel_clock(self._expand_dir)
            self._expand_at = motion.now()
            self._expand_k = 0.0
            self.update()
            return
        if self._pending_panel_toggle:
            self._reverse_panel()
        start = getattr(self, '_leg_start', 0.0)
        elapsed = (motion.now() - self._expand_at) * self._expand_rate / self._expand_duration
        k = motion.panel_phase(start, elapsed)
        if motion.animations_off():
            k = 1.0
        self._expand_k = k
        if self._shared_header is not None and 0. < k < 1.:
            self._advance_spectrum(motion.now())
        if self._expand_dir > 0 and not self._expand_snapshot_fresh:
            if k >= 1.0:
                # A delayed timer can skip the pre-handoff refresh or arrive
                # before its queued callback. Update the final frame before
                # showing the live panel so elapsed time and text cannot jump.
                self._refresh_expand_snapshot()
            elif k >= .90 and not self._expand_snapshot_requested:
                self._expand_snapshot_requested = True
                QTimer.singleShot(0, self._refresh_expand_snapshot)
        try:
            lw = self._lyric_win
            if lw is not None:
                if self._expand_dir > 0:
                    if lw.isVisible():
                        lw.setWindowOpacity(1.0 - motion.flow(k / self.PANEL_LYRIC_FADE))
                        if k >= self.PANEL_LYRIC_FADE:
                            lw.hide()
                            lw.settle()
                            lw.setWindowOpacity(1.0)
                elif self._collapse_show_lyric:
                    self._animate_collapse_lyric(k)
        except Exception as exc:
            log.debug("歌词窗淡入淡出失败: %r", exc)

        # 透明顶层窗的 update 可被事件队列合并。转场每次 tick 同步
        # 提交一帧，也保证 k=1 的完整画面先画出再交给实时子面板。
        self.repaint()
        if k >= 1.0:
            self._expand_timer.stop()
            self._expand_anim = False
            if self._expand_dir < 0:
                self._finish_collapse()
            else:
                # The panel now displays the current track. A compact flip
                # captured before opening must never resume on the way back.
                self._flip_active = False
                self._flip_t = 1.
                self._flip_old = self._flip_new = None
                # **先把实时面板画出来，再撤掉截图**：原来的顺序是
                # _expand_pm = None 后立刻 update()，而面板 show 后的首帧
                # 还没画好 —— 这一帧既没有截图也没有面板内容 = "短暂消失又恢复"。
                pnl = self._quick_panel
                if pnl is not None:
                    # **交接前把面板尺寸对齐到窗口**：动画期间面板是隐藏的，
                    # 尺寸可能还是上一次的（_expand_step 只在可见时 set_size），
                    # 内容按旧尺寸排版，接手瞬间就会横向错开几个像素（"抽动"）。
                    pnl.begin(pnl.width(), pnl.height(), prepared=self._expand_snapshot_fresh)
                    try:
                        pnl.repaint()          # 同步画好面板首帧
                    except Exception as exc:
                        log.debug("面板首帧绘制失败: %r", exc)
                self._expand_pm = None
                self._island_pm = None
                self._shared_header = None
                self.update()
            if self._settings_pending and not self._expanded:
                QTimer.singleShot(0, self.apply_config)

    def _finish_collapse(self) -> None:
        # Keep the native top-level window at its expanded size. Resizing or
        # swapping that native surface at k=1 creates the visible compositor
        # jump. Only its painted capsule and input mask become small.
        self.setUpdatesEnabled(False)
        self._expanded = False
        self._expand_anim = False
        self._collapse_pm = None
        self._island_pm = None
        # 暂停时钟形变从收回后的当前画面重新计时，不能沿用面板
        # 展开期间已经过期的时间戳，否则恢复小岛第一帧就跳到终点。
        self._blank_morph_from = float(self._blank_morph)
        self._blank_morph_at = motion.now()
        if self._flip_active:
            # Opening was reversed before handoff. Resume the interrupted
            # face from the displayed angle, excluding time in the panel.
            self._flip_at = self._blank_morph_at - self._flip_t * self._flip_ms / 1000.
        self._shared_header = None
        if self._quick_panel is not None:
            self._quick_panel.end()
        try:
            if self._should_blank():
                # Keep the clock opacity used on the final morph frame.
                self._clock_ramp_at = 0.0
        except Exception as exc:
            log.debug("忽略异常（overlay）: %r", exc)
        target = getattr(self, "_collapse_target", None) or self._island_rect_before
        if target is not None:
            self._anchor_cx = target.x() + target.width() // 2
            self._collapse_host_target = QRect(target)
            self._compact_surface_origin = QPoint(self.pos())
        self.setUpdatesEnabled(True)
        self._expand_k = 1.0
        self.repaint()
        self._update_window_mask()
        self._sync_pause_visibility()
        # ⚠️ **必须先换几何、再摆歌词窗**。
        # 之前是"先 show 歌词窗、后 setGeometry"：show 那一刻 overlay 还是大卡片，
        # `_place_under_overlay()` 按卡片算位置 → 歌词窗落在卡片下方；
        # 下一次时序不同又落在岛下方 —— 于是"一正一错"交替出现。
        show_lyric = self._collapse_show_lyric
        self._collapse_show_lyric = False
        if show_lyric and not self._pause_fully_hidden():
            try:
                lw = self._lyric_win
                if lw is not None:
                    lw.settle()
                    lw.apply_geometry()          # 按最终岛位置重算
                    self._lyric_ramp_at = 0.0
                    lw.setWindowOpacity(1.0)
                    if not lw.isVisible():
                        lw.show()
            except Exception as exc:
                log.debug("恢复歌词窗失败: %r", exc)
        self.update()

    def contextMenuEvent(self, event) -> None:  # noqa: N802
        if self._pause_fully_hidden():
            event.ignore()
            return
        """右键：岛展开成整块大卡片；再右键收起。"""
        self._toggle_panel()
        event.accept()


    def _menu_toggle_play(self) -> None:
        self._fast_toggle_play()
        self.update()

    def _toggle_buttons_pinned(self) -> None:
        """固定显示 / 取消固定控制按钮。

        默认按钮只在鼠标悬停时出现，很多用户找不到 ——
        这里给一个"一直显示"的开关。

        **状态存在配置里**（behavior.always_show_buttons），
        所以右键切换后重启仍然有效，设置面板里的同名勾选框也同步。
        早先只改内存变量 _buttons_pinned，重启就丢，且与设置面板
        的那个勾选框互不相干（两个状态各管各的）—— 已修。
        """
        want = not bool(CONFIG.get("behavior.always_show_buttons", False))
        CONFIG.set("behavior.always_show_buttons", want)
        self._buttons_pinned = want
        self._show_buttons(True if want else self._hover)
        self.update()

    def _nudge_offset(self, delta: int) -> None:
        cur = int(CONFIG.get("behavior.lyric_offset_ms", 0))
        self._set_offset(cur + delta)

    def _set_offset(self, value: int) -> None:
        value = max(-3000, min(3000, int(value)))
        CONFIG.set("behavior.lyric_offset_ms", value)
        log.info("歌词延后调整为 %dms", value)
        self._apply_lyric_offset()

    def wheelEvent(self, event) -> None:  # noqa: N802
        """滚轮调背景层透明度；Shift 调整窗；Ctrl 调整体缩放。"""
        delta = event.angleDelta().y()
        if not delta:
            return
        mods = event.modifiers()
        if mods & Qt.ControlModifier:
            self._nudge_scale(0.05 if delta > 0 else -0.05)
        elif mods & Qt.ShiftModifier:
            cur = float(CONFIG.get("window.opacity", 1.0))
            cur = min(1.0, max(0.15, cur + (0.05 if delta > 0 else -0.05)))
            CONFIG.set("window.opacity", round(cur, 2))
            self._apply_opacity()
        else:
            cur = float(CONFIG.get("window.bg_opacity", 0.92))
            cur = min(1.0, max(0.0, cur + (0.05 if delta > 0 else -0.05)))
            CONFIG.set("window.bg_opacity", round(cur, 2))
            self._bg_key = ()
            self.update()
        event.accept()

    def _nudge_scale(self, delta: float) -> None:
        cur = self.scale()
        new = max(0.5, min(3.0, round(cur + delta, 3)))
        if abs(new - cur) < 1e-4:
            return
        # 以窗口中心为基准缩放，视觉上更符合直觉
        g = getattr(self, "_collapse_host_target", None) or self.geometry()
        cx, cy = g.x() + g.width() // 2, g.y() + g.height() // 2
        CONFIG.set("window.scale", new, save=False)
        CONFIG.set("window.width", int(round(BASE_W * new)), save=False)
        CONFIG.set("window.height", int(round(BASE_H * new)))
        self.apply_scale_layout(cx, cy)

    def apply_scale_layout(self, cx: int | None = None, cy: int | None = None) -> None:
        """按当前 scale 重排：窗口尺寸、封面、按钮、字号（字号在绘制时按 scale 算）。"""
        s = self.scale()
        w = int(round(BASE_W * s))
        h = int(round(BASE_H * s))
        g = getattr(self, "_collapse_host_target", None) or self.geometry()
        if cx is None:
            cx = g.x() + g.width() // 2
        if cy is None:
            cy = g.y() + g.height() // 2
        if getattr(self, "_panel_surface_enabled", False):
            self._collapse_host_target = QRect(cx - w // 2, cy - h // 2, w, h)
            self._reserve_panel_surface()
        else:
            self._collapse_host_target = None
            self.setGeometry(cx - w // 2, cy - h // 2, w, h)
        for b in self._buttons:
            b.apply_scale(s)
        self._bg_key = ()
        self._cover_rev = -1          # 封面尺寸变了，强制重建
        # **缩放重排不是换歌**：不触发翻转动画，否则收回末尾封面会"转一圈"。
        self._skip_flip_once = True
        self._maybe_rebuild_cover()
        self._skip_flip_once = False
        self._layout_buttons()
        self.update()

    def _save_position(self) -> None:
        self._remember_center()
        CONFIG.save()
        compact = getattr(self, "_collapse_host_target", None)
        CONFIG.set("window.y", compact.y() if compact is not None else self.y())

    def resizeEvent(self, event) -> None:  # noqa: N802
        self._bg_key = ()
        self._layout_buttons()
        super().resizeEvent(event)

    def moveEvent(self, event) -> None:  # noqa: N802
        target = getattr(self, "_collapse_host_target", None)
        if target is not None:
            origin = getattr(self, "_compact_surface_origin", event.oldPos())
            target.translate(event.pos() - origin)
            self._compact_surface_origin = QPoint(event.pos())
        backdrop = getattr(self, '_glass_backdrop', None)
        if backdrop is not None:
            backdrop.geometry_changed()
        super().moveEvent(event)

    def hideEvent(self, event) -> None:  # noqa: N802
        self._set_spectrum_demand(False)
        super().hideEvent(event)

    def showEvent(self, event) -> None:  # noqa: N802
        if getattr(self, "_config_show", False):
            super().showEvent(event)
            return
        if getattr(self, "_handoff_show", False):
            super().showEvent(event)
            return
        # 展开准备期间的 hide/show 不是重新打开小岛。重新套用配置会
        # 把已准备的面板几何改回岛尺寸，并重建歌词窗，造成一帧回缩。
        if getattr(self, "_expanded", False) or getattr(self, "_expand_anim", False):
            super().showEvent(event)
            return
        # **显示时套用配置**：窗口尺寸/位置/缩放全都来自配置，
        # 而 QWidget 构造时还不知道自己该多大（x/y 甚至可能还是 -1 =
        # "首次启动自动放置"）。重建后的版本漏了这一步，结果窗口以
        # Qt 默认的 640x480 显示在屏幕中央。
        try:
            self.apply_config()
        except Exception as exc:
            log.info("显示时套用配置失败（用默认尺寸继续）: %r", exc)
        self._layout_buttons()
        super().showEvent(event)

    # ------------------------------------------------------------ 外部接口
    # ------------------------------------------------------------ 显示过渡
    SHOW_FADE_MS = 170.0

    def _fade_show(self) -> None:
        """带淡入地显示窗口。

        原来 toggle_visible 是瞬时 show()，灵动岛"啪"地出现。
        这里先把透明度置 0 再 show，然后按时间推进到配置的目标值 ——
        与其它动画同一套"记起点 + 每帧算进度"的做法。
        """
        self._show_fade_at = motion.now()
        self._show_fade_from = 0.0
        try:
            self._show_fade_to = float(CONFIG.get("window.opacity", 1.0))
        except (TypeError, ValueError):
            self._show_fade_to = 1.0
        self._show_fade_to = max(0.05, min(1.0, self._show_fade_to))
        if motion.animations_off():
            self._show_fade_at = 0.
            self.setWindowOpacity(self._show_fade_to)
        else:
            self.setWindowOpacity(0.)
            self._sync_island_timer(playing=False, busy=True)
        self.show()
        self._user_hidden = False
        self._show_fade_step()

    def _show_fade_step(self) -> None:
        """推进显示淡入（由岛定时器每帧调用）。"""
        at = getattr(self, "_show_fade_at", 0.0)
        if not at:
            return
        k = (motion.now() - at) / (self.SHOW_FADE_MS * motion.scale() / 1000.0)
        if k >= 1.0 or motion.animations_off():
            self._show_fade_at = 0.0
            try:
                self.setWindowOpacity(self._show_fade_to)
            except Exception as exc:
                log.debug("忽略异常（overlay）: %r", exc)
            return
        a = self._show_fade_from + (self._show_fade_to - self._show_fade_from) * motion.ease_out(k)
        try:
            self.setWindowOpacity(a)
        except Exception:
            self._show_fade_at = 0.0

    def toggle_visible(self) -> None:
        if self.isVisible():
            self.hide()
            self._user_hidden = True
            self._hidden_by_fullscreen = False
        else:
            # **先按真实状态同步，再显示。**
            # 用户反馈："每次打开悬浮窗的时候，不会识别是否是暂停中，
            # 而是默认播放中" —— 原因是这里只刷新了快照，没有重读
            # 播放状态；窗口隐藏期间的状态变化（或在网易云里点的暂停）
            # 就带不进来，界面以旧值出现。
            try:
                self.engine.resync_playing_now()
            except Exception as exc:
                log.debug("显示前同步播放状态失败: %r", exc)
            self._fade_show()   # 淡入，而不是瞬间出现
            self.raise_()
            self._user_hidden = False
            self._hidden_by_fullscreen = False
            self._refresh_snapshot()
            # 让 _island_tick 以"当前真实状态"为基准，避免它把这次
            # 显示误判成"刚刚恢复播放"而重新开始跳动。
            self._island_was_playing = bool(self._snap.is_playing)

    def force_show(self) -> None:
        self._user_hidden = False
        self._hidden_by_fullscreen = False
        # force_show 也是"重新显示"，同样要先同步真实状态
        try:
            self.engine.resync_playing_now()
        except Exception as exc:
            log.debug("force_show 同步播放状态失败: %r", exc)
        self._refresh_snapshot()
        if self._pause_fully_hidden() and self._should_blank():
            self._pause_auto_hidden = True
            return
        self.show()
        self.raise_()
        self._sync_lyric_window()
        self._island_was_playing = bool(self._snap.is_playing)
