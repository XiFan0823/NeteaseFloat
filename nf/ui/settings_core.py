"""Build and persist the editors declared in settings_pages without committing drafts."""
from __future__ import annotations

import logging

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (QCheckBox, QColorDialog, QComboBox, QDialog,
                               QDialogButtonBox, QDoubleSpinBox, QFileDialog,
                               QFormLayout, QGridLayout, QGroupBox,
                               QHBoxLayout, QLabel, QLineEdit, QPushButton,
                               QScrollArea, QSlider, QSpinBox, QStackedWidget,
                               QVBoxLayout, QWidget)

from ..config import CONFIG
from .settings_appearance import ChoiceBox, NumberBox, Switch
from .styles import STYLES, set_style_text_cfg, style_text_cfg

log = logging.getLogger(__name__)

# 浮点到界面的换算比例：滑杆用整数，配置存小数。
# 例如整体缩放 1.0 <-> 滑杆 100。
PCT = 100


def _tip(text: str) -> QLabel:
    """统一样式的说明文字（灰、小、可换行）。"""
    lab = QLabel(text)
    lab.setWordWrap(True)
    lab.setObjectName("hint")
    lab.setTextFormat(Qt.PlainText)
    return lab


def _scrolled(page: QWidget, parent: QWidget | None = None) -> QScrollArea:
    """把一页放进滚动区域。

    **必需而不是锦上添花**：单个组件的设置也可能超过屏幕高度，
    没有滚动条时小屏用户够不到底部按钮。
    """
    area = QScrollArea(parent)
    area.setWidgetResizable(True)
    area.setFrameShape(QScrollArea.NoFrame)
    area.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
    page.setObjectName("surface")
    area.setWidget(page)
    return area


class Field:
    """一个设置项的声明（**唯一的真相来源**）。

    参数
    ----
    key    配置键（全路径）。分形态的键写 `per_style:xxx`。
    label  界面上显示的名字。
    kind   "bool" | "int" | "float" | "choice" | "color" | "path" | "text"
    lo/hi  int/float 的取值范围
    unit   数值后缀（"px" / "ms" / "%" / "x"）
    tip    说明文字（鼠标悬停 + 界面上灰字）
    items  choice 的选项：[(显示名, 值), ...]
    factor float 转滑杆整数的倍数（默认 PCT；1.0 表示不换算）
    """

    __slots__ = ("key", "label", "kind", "lo", "hi", "unit", "tip", "items",
                 "factor", "getter", "setter", "widget", "advanced", "on_set",
                 "scale_x100", "tip_row", "hidden", "group", "_debounce")

    def __init__(self, key: str, label: str, kind: str, lo=0, hi=0,
                 unit: str = "", tip: str = "", items=None, factor: float = PCT,
                 getter=None, setter=None, advanced: bool = False, on_set=None,
                 scale_x100: bool = False):
        self.key = key
        self.label = label
        self.kind = kind
        self.lo = lo
        self.hi = hi
        self.unit = unit
        self.tip = tip
        self.items = items or []
        self.factor = factor
        self.getter = getter
        self.setter = setter
        self.widget: QWidget | None = None
        self.advanced = advanced
        # 声明时所在的分组名（由 Page.field 填）。build 时按它归组，
        # 否则所有字段都会掉进最后一个分组。
        self.group = ""
        self.tip_row = False
        self.hidden = False
        self.on_set = on_set
        # 配置存的是倍数、滑杆显示的是百分数时，读写都要再 ×100
        # （`Page.field(..., scale_x100=True)` 会在第 191 行把它传进来）
        self.scale_x100 = scale_x100
        self._debounce = None

    # ---------------------------------------------------- 滑杆换算（唯一出口）
    #
    # 滑杆有两套单位，散落各处就容易对不上（实测踩过：`window.scale`
    # 配置是倍数 1.5、滑杆是百分数 150，界面显示成 58%、拖到 300 存成 3.0；
    # 后来 `_page_value` 又按另一套算，测试误报"读不出来"）。
    #
    # 所以把**两个方向**都收在这里，别处一律调它们：
    #   · `slider_config_value(pos)` 位置 -> 配置值   （测试、断言用）
    #   · `slider_position(value)`   配置值 -> 位置   （应用、断言用）
    #
    # `scale_x100=True` 表示"配置是倍数、滑杆是百分数"这种要额外 ×100 的项。
    def slider_config_value(self, position: float):
        """滑杆**位置** -> **配置值**（纯计算，不写配置）。"""
        v = float(position) / float(self.factor or 1.0)
        if self.scale_x100:
            v /= 100.0
        return round(v, 4)

    def slider_position(self, value) -> int:
        """**配置值** -> 滑杆位置（纯计算）。"""
        v = float(value or 0.0)
        if self.scale_x100:
            v *= 100.0
        return int(round(v * float(self.factor or 1.0)))


def _per_style_key(key: str, style: str) -> str:
    """把 `per_style:xxx` 展开成真实配置键 `window.<style>_xxx`。"""
    if key.startswith("per_style:"):
        return f"window.{style}_{key.split(':', 1)[1]}"
    return key


def _leaves(prefix: str = "window.card") -> dict:
    """把某形态自己的文字设置读出来（供给面板绑定时用）。"""
    return style_text_cfg(prefix.split(".")[-1])


class Page:
    """一个组件页。

    用法：
        p = Page("悬浮窗（经典卡片）", "方形圆角卡片…")
        p.field("window.card_enabled", "启用", "bool")
        p.field("window.width", "宽度", "int", 170, 1020, unit="px")
    框架负责：建控件、读配置、写配置、联动（见 `reload` / `collect`）。
    """

    def __init__(self, title: str, desc: str = ""):
        self.title = title
        self.desc = desc
        self.fields: list[Field] = []
        # 分组顺序与提示（`group()` 调用顺序 = 界面顺序）
        self._group_order: list[tuple[str, str]] = []
        self._current_group: str = ""
        self._built_page: QWidget | None = None
        # 是否需要在页面顶部放"形态选择器"（卡片 / 灵动岛）。
        # 只有「窗内文字与歌词」需要 —— 它的 `per_style:` 字段
        # 要绑定到用户选中的那个形态（用户要求两形态分开设置）。
        self.per_style = False
        # 首页卡片上那个"启用"开关对应的配置键（None = 这张卡片没有开关）。
        #
        # **必须显式声明**，不能靠"猜第一个 bool 字段"：
        # 早先用"第一个 bool"来自动挑，结果「音乐源与缓存」挑到了
        # "全屏时隐藏"、「其他设置」挑到了"开机启动" ——
        # 卡片上的"启用"开关控制了一个跟该组件无关的东西。
        self.switch_key: str | None = None
        # 动作按钮（不是配置项）。见 `button()`。
        self.actions: list[tuple] = []

    # ---------------------------------------------------------- 声明
    def group(self, name: str, tip: str = "") -> "Page":
        """开一个新分组（下面的 field 都归它）。返回 self 以便链式调用。"""
        if (name, tip) not in self._group_order:
            self._group_order.append((name, tip))
        self._current_group = name
        return self

    def field(self, key: str, label: str, kind: str, lo=0, hi=0,
              unit: str = "", tip: str = "", items=None, factor: float = PCT,
              getter=None, setter=None, advanced: bool = False,
              on_set=None, scale_x100: bool = False) -> Field:
        f = Field(key, label, kind, lo, hi, unit, tip, items, factor,
                  getter, setter, advanced, on_set, scale_x100)
        # 记住它属于哪个分组（build 时据此归组）
        f.group = self._current_group
        self.fields.append(f)
        return f

    def button(self, label: str, slot, tip: str = "") -> None:
        """加一个**动作按钮**（不是配置项）。

        用于"重置位置"这类**一次性操作** —— 它没有对应的配置键，
        只是一个点击动作，所以不能走 `field()`。

        实现：记进 `self.actions`，由 `build()` 建成 `QPushButton`。
        `collect()` / `reload()` 完全无视它（不碰配置）。
        """
        self.actions.append((label, slot, tip))
        return None

    # ---------------------------------------------------------- 建界面
    def build(self) -> QWidget:
        """按**声明时的分组**把控件建出来（每组一个 QGroupBox）。"""
        if self._built_page is not None:
            return self._built_page
        page = QWidget()
        outer = QVBoxLayout(page)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(10)

        # 表单外的散字段（没声明分组时）归到"设置"
        order: list[tuple[str, str]] = list(self._group_order)
        for f in self.fields:
            g = f.group or ""
            if not any(name == g for name, _tip_ in order):
                order.append((g or "设置", ""))

        for name, gtip in order:
            members = [f for f in self.fields
                       if (f.group or "设置") == (name or "设置")
                       and not getattr(f, "hidden", False)]
            if not members:
                continue
            box = QGroupBox(name)
            form = QFormLayout(box)
            form.setLabelAlignment(Qt.AlignLeft | Qt.AlignVCenter)
            form.setContentsMargins(2, 5, 2, 2)
            form.setHorizontalSpacing(18)
            form.setVerticalSpacing(9)
            form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
            form.setRowWrapPolicy(QFormLayout.WrapLongRows)
            if gtip:
                form.addRow("", _tip(gtip))
            for f in members:
                w = f.widget if f.widget is not None else self._make(f)
                f.widget = w
                lab = QLabel(f.label)
                lab.setMinimumWidth(148)
                editor = getattr(w, "_slide", getattr(w, "_edit", w))
                lab.setBuddy(editor)
                editor.setAccessibleName(f.label)
                editor.setAccessibleDescription(f.tip)
                w.setAccessibleName(f.label)
                if f.kind in ("slider", "choice", "int", "float"):
                    editor.setFocusPolicy(Qt.StrongFocus)
                if f.kind in ("int", "float", "color"):
                    w.setMaximumWidth(165)
                if f.kind in ("text", "choice"):
                    w.setMaximumWidth(330)
                if f.tip:
                    lab.setToolTip(f.tip)
                    w.setToolTip(f.tip)
                form.addRow(lab, w)
                if f.tip and f.tip_row:
                    form.addRow(_tip(f.tip))
                if f.key == "lyric.transition":
                    self.motion_hint = _tip("")
                    self.motion_hint.setObjectName("motionHint")
                    form.addRow(self.motion_hint)
                    w.currentIndexChanged.connect(self._explain_motion)
            outer.addWidget(box)

        # 动作按钮（如"重置位置"）：放在所有分组之后
        for label, slot, tip in self.actions:
            btn = QPushButton(label)
            btn.setMinimumHeight(30)

            def _clicked(_c=False, _slot=slot):
                try:
                    _slot()
                except Exception as exc:
                    import logging
                    logging.getLogger(__name__).info("动作按钮执行失败: %r", exc)
            btn.clicked.connect(_clicked)
            outer.addWidget(btn)
            if tip:
                outer.addWidget(_tip(tip))
        outer.addStretch(1)
        self._page = page
        self._built_page = page
        return page

    def _explain_motion(self, *_):
        transition = next(f.widget for f in self.fields if f.key == "lyric.transition")
        self.motion_hint.setText(
            "下一句向上移动并放大，成为当前歌词。有译文时，原文和译文一起上移。"
            if transition.currentData() == "continuous"
            else "两行歌词一起向上淡出，新的一组同时淡入。"
        )

    def _make(self, f: Field) -> QWidget:
        if f.kind == "bool":
            w = Switch()
            w.toggled.connect(lambda _v, f=f: self._on_changed(f))
            return w
        if f.kind == "int":
            sp = NumberBox()
            sp.setRange(int(f.lo), int(f.hi))
            if f.key == "lyric.anim_ms":
                sp.setSingleStep(10)
            elif f.key in ("window.no_text_width", "lyric.width"):
                sp.setSpecialValueText("自动")
            elif f.key == "source.cache_days":
                sp.setSpecialValueText("不自动清理")
            elif f.key == "window.blank_clock_fade_ms":
                sp.setSpecialValueText("与收起动画同步")
            elif f.key == "window.blank_width":
                sp.setSpecialValueText("隐藏灵动岛")
            elif f.key == "window.cover_flip_ms":
                sp.setSpecialValueText("关闭翻转")
            if f.unit:
                sp.setSuffix(" " + f.unit)
            sp.valueChanged.connect(lambda _v, f=f: self._on_changed(f))
            return sp
        if f.kind == "float":
            sp = QDoubleSpinBox()
            sp.setDecimals(2)
            sp.setSingleStep(0.05)
            sp.setRange(float(f.lo), float(f.hi))
            if f.unit:
                sp.setSuffix(" " + f.unit)
            sp.valueChanged.connect(lambda _v, f=f: self._on_changed(f))
            return sp
        if f.kind == "choice":
            cb = ChoiceBox()
            for name, val in f.items:
                cb.addItem(name, val)
            cb.currentIndexChanged.connect(lambda _i, f=f: self._on_changed(f))
            return cb
        if f.kind == "color":
            btn = QPushButton()
            btn.clicked.connect(lambda _c=False, f=f: self._pick_color(f))
            return btn
        if f.kind == "path":
            holder = QWidget()
            h = QHBoxLayout(holder)
            h.setContentsMargins(0, 0, 0, 0)
            ed = QLineEdit()
            ed.setPlaceholderText("留空时自动查找" if f.key == "source.client_dir" else "选择图片文件")
            ed.editingFinished.connect(lambda f=f: self._on_changed(f))
            btn = QPushButton("浏览…")
            btn.clicked.connect(lambda _c=False, f=f: self._pick_path(f))
            h.addWidget(ed, 1)
            h.addWidget(btn)
            holder._edit = ed          # type: ignore[attr-defined]
            return holder
        if f.kind == "text":
            ed = QLineEdit()
            ed.setPlaceholderText("自动选择字体" if f.key == "window.font_family" else "留空停用")
            ed.editingFinished.connect(lambda f=f: self._on_changed(f))
            return ed
        if f.kind == "slider":
            holder = QWidget()
            h = QHBoxLayout(holder)
            h.setContentsMargins(0, 0, 0, 0)
            sl = QSlider(Qt.Horizontal)
            sl.setRange(int(f.lo), int(f.hi))
            lb = QLabel()
            sl.setMinimumHeight(30)
            lb.setMinimumWidth(72)
            lb.setObjectName("readout")
            lb.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            sl.valueChanged.connect(lambda _v, f=f: self._on_changed(f))
            h.addWidget(sl, 1)
            h.addWidget(lb)
            holder._slide = sl         # type: ignore[attr-defined]
            holder._label = lb         # type: ignore[attr-defined]
            return holder
        raise ValueError("未知的字段类型: %r" % f.kind)

    # ---------------------------------------------------------- 读写
    def reload(self, style: str) -> None:
        """按配置刷新**本页**控件。"""
        for f in self.fields:
            if f._debounce is not None:
                f._debounce.stop()
            key = _per_style_key(f.key, style)
            val = CONFIG.get(key, None)
            if val is None and f.key.startswith("per_style:"):
                # 分形态键没设过 -> 用共享值兜底
                val = CONFIG.get("window." + f.key.split(":", 1)[1], None)
            if f.getter is not None:
                val = f.getter()
            self._apply(f, val)
        if hasattr(self, "motion_hint"):
            self._explain_motion()
        self._loaded_values = self.values()
        if 'window.scale' in self._loaded_values:
            self._scale_last = self._loaded_values['window.scale']
            self._scale_dimensions = None

    def _apply(self, f: Field, val) -> None:
        w = f.widget
        if w is None:
            return
        targets = [w]
        if f.kind == 'slider':
            targets.append(w._slide)
        elif f.kind == 'path':
            targets.append(w._edit)
        blocked = [(target, target.blockSignals(True)) for target in targets]
        try:
            if f.kind == "bool":
                w.setChecked(bool(val))
            elif f.kind == "int":
                w.setValue(int(val if val is not None else 0))
            elif f.kind == "float":
                w.setValue(float(val if val is not None else 0.0))
            elif f.kind == "choice":
                idx = w.findData(val)
                w.setCurrentIndex(max(0, idx))
            elif f.kind == "color":
                c = str(val or "#000000")
                w.setText(c)
                w.setStyleSheet("QPushButton { background: %s; color: %s; }" % (
                    c, "#000" if _is_light(c) else "#fff"))
            elif f.kind == "path":
                w._edit.setText(str(val or ""))          # type: ignore[attr-defined]
            elif f.kind == "text":
                w.setText(str(val or ""))
            elif f.kind == "slider":
                v = float(val if val is not None else 0.0)
                # 统一走 Field 的换算（见 Field.slider_position 的说明）
                w._slide.setValue(f.slider_position(v))      # type: ignore[attr-defined]
                w._label.setText(self._slider_text(f, v))    # type: ignore[attr-defined]
        finally:
            for target, previous in blocked:
                target.blockSignals(previous)

    @staticmethod
    def _slider_text(f: Field, v: float) -> str:
        """滑杆右侧那个数值标签的文字。

        `v` 是**配置单位的数值**（由 `Field.slider_config_value` 算出来）。
        对 `%` 单位的项，配置存的是"分数"（opacity 0.92）或"倍数"
        （scale 1.5），显示都要 ×100 才是百分数 —— 一律这样处理。
        """
        if f.unit == "%":
            return "%.0f%%" % (v * 100)
        if f.unit:
            return ("%.2f" % v).rstrip("0").rstrip(".") + " " + f.unit
        return ("%.2f" % v).rstrip("0").rstrip(".")

    def collect(self, style: str) -> None:
        """只提交用户编辑的字段；不能把旧页面/显示精度覆盖到运行时配置。"""
        self.flush_pending()
        values = self.values()
        for f in self.fields:
            w = f.widget
            if w is None:
                continue
            if values.get(f.key) == getattr(self, '_loaded_values', {}).get(f.key):
                continue
            key = _per_style_key(f.key, style)
            if f.kind == "bool":
                val = bool(w.isChecked())
            elif f.kind == "int":
                val = int(w.value())
            elif f.kind == "float":
                val = round(float(w.value()), 3)
            elif f.kind == "choice":
                val = w.currentData()
            elif f.kind == "color":
                val = w.text().strip()
            elif f.kind == "path":
                val = w._edit.text().strip()             # type: ignore[attr-defined]
            elif f.kind == "text":
                val = w.text().strip()
            elif f.kind == "slider":
                val = f.slider_config_value(w._slide.value())  # type: ignore[attr-defined]
            else:
                continue
            if f.setter is not None:
                f.setter(val)
            elif f.key.startswith("per_style:"):
                set_style_text_cfg(style, f.key.split(":", 1)[1], val)
            else:
                CONFIG.set(key, val, save=False)
        self._loaded_values = self.values()

    def flush_pending(self) -> None:
        for f in self.fields:
            if f._debounce is not None and f._debounce.isActive():
                f._debounce.stop()
                f.on_set(f)

    # ---------------------------------------------------------- 联动
    def _on_changed(self, f: Field) -> None:
        # 滑杆的数值标签要跟着动
        if f.kind == "slider" and f.widget is not None:
            v = f.slider_config_value(f.widget._slide.value())  # type: ignore[attr-defined]
            f.widget._label.setText(self._slider_text(f, v))  # type: ignore[attr-defined]
        if f.on_set is None:
            return
        # **滑杆拖动防抖**：拖动时每个像素都回调一次 on_set（可能连带写配置、
        # 重算界面），拖快了就卡。停手 60ms 后才真正应用一次。
        if f.kind in ("slider", "int", "float") and f.key != 'window.scale':
            try:
                from PySide6.QtCore import QTimer
                t = getattr(f, "_debounce", None)
                if t is None:
                    t = QTimer(f.widget)
                    t.setSingleShot(True)
                    t.setInterval(60)
                    t.timeout.connect(lambda f=f: f.on_set(f))
                    f._debounce = t
                t.start()
                return
            except Exception as exc:  # noqa: BLE001
                log.debug("滑杆防抖失败，改为直接回调: %r", exc)
        f.on_set(f)

    def _pick_color(self, f: Field) -> None:
        w = f.widget
        cur = w.text().strip() or "#FFFFFF"             # type: ignore[attr-defined]
        from PySide6.QtGui import QColor
        c = QColorDialog.getColor(QColor(cur), w, "选择颜色")
        if c.isValid():
            self._apply(f, c.name().upper())

    def _pick_path(self, f: Field) -> None:
        w = f.widget
        if f.key == "source.client_dir":
            path = QFileDialog.getExistingDirectory(w, "选择网易云音乐安装目录", w._edit.text())
        else:
            path, _ = QFileDialog.getOpenFileName(
                w, "选择图片", w._edit.text(),
                "图片 (*.png *.jpg *.jpeg *.webp *.bmp);;所有文件 (*)")
        if path:
            w._edit.setText(path)                                # type: ignore[attr-defined]

    def values(self) -> dict:
        """当前界面上各字段的值（供测试与联动使用）。"""
        out = {}
        for f in self.fields:
            w = f.widget
            if w is None:
                continue
            if f.kind == "bool":
                out[f.key] = bool(w.isChecked())
            elif f.kind in ("int", "float"):
                out[f.key] = w.value()
            elif f.kind == "choice":
                out[f.key] = w.currentData()
            elif f.kind == "color":
                out[f.key] = w.text().strip()
            elif f.kind == "path":
                out[f.key] = w._edit.text().strip()          # type: ignore[attr-defined]
            elif f.kind == "text":
                out[f.key] = w.text().strip()
            elif f.kind == "slider":
                out[f.key] = f.slider_config_value(w._slide.value())  # type: ignore[attr-defined]
        return out


def _is_light(color: str) -> bool:
    """判断颜色是否偏亮（决定按钮上用黑字还是白字）。"""
    try:
        from PySide6.QtGui import QColor
        c = QColor(color)
        return (c.red() * 299 + c.green() * 587 + c.blue() * 114) / 1000 > 150
    except Exception:
        return False
