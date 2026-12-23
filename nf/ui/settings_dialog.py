"""设置对话框：首页是组件格子，点进去是该组件的设置（返回回首页）。

对外接口与旧版**完全一致**（`reload()` / `_collect()` / `applied` 信号），
所以 `nf/app.py` 与测试不需要知道内部换了实现。

分层：
    settings_core.py    框架：Field 声明 + Page（建控件/读写/联动）
    settings_pages.py   各组件页的声明
    本文件              对话框外壳：首页格子、页面栈、返回、按钮
"""
from __future__ import annotations

from copy import deepcopy
import logging

from PySide6.QtCore import QEasingCurve, Qt, Signal, QVariantAnimation
from PySide6.QtGui import QBrush, QPainter
from PySide6.QtWidgets import (QCheckBox, QDialog, QDialogButtonBox,
                               QGridLayout, QGroupBox, QHBoxLayout, QLabel,
                               QPushButton, QScrollArea, QStackedWidget,
                               QVBoxLayout, QWidget)

from ..config import CONFIG
from . import motion, settings_pages as pages_mod
from .settings_core import Page, _scrolled, _tip
from .styles import STYLES, style_enabled, style_text_cfg

log = logging.getLogger(__name__)

# 首页每行几个格子
COLS = 3


class _PageFade(QWidget):
    """Fade the new page in place without retaining the old page's pixels."""

    START_OPACITY = .30

    def __init__(self, stack):
        super().__init__(stack)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self._brush = QBrush()
        self._opacity = 0.0
        self._animation = QVariantAnimation(self)
        self._animation.setStartValue(self.START_OPACITY)
        self._animation.setEndValue(0.0)
        self._animation.setEasingCurve(QEasingCurve.OutCubic)
        self._animation.valueChanged.connect(self._set_opacity)
        self._animation.finished.connect(self.clear)
        self.hide()

    def start(self, page, duration):
        self._brush = page.palette().brush(page.backgroundRole())
        self._opacity = self.START_OPACITY
        self.setGeometry(self.parentWidget().rect())
        self.show()
        self.raise_()
        self._animation.setDuration(duration)
        self._animation.start()

    def clear(self):
        self._animation.stop()
        self.hide()

    def _set_opacity(self, opacity):
        self._opacity = opacity
        self.update()

    def paintEvent(self, event):  # noqa: N802
        with QPainter(self) as painter:
            painter.setOpacity(self._opacity)
            painter.fillRect(self.rect(), self._brush)


class SettingsDialog(QDialog):
    """组件格子式设置面板。"""

    applied = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("NeteaseFloat 设置")
        self.setProperty('nf_above_components', True)
        self.setMinimumSize(760, 460)
        self.setWindowFlag(Qt.WindowStaysOnTopHint, True)
        from PySide6.QtWidgets import QApplication
        QApplication.instance().installEventFilter(self)
        self._raise_pending = False

        # 当前正在设置的形态（只影响「窗内文字与歌词」那一页）
        self._style = "card"
        try:
            self._style = str(CONFIG.get("window.style", "card"))
        except Exception:
            pass
        if self._style not in ("card", "island"):
            self._style = "card"

        self.pages: list[Page] = pages_mod._build_pages()
        self.stack = QStackedWidget(self)
        self._page_fade = _PageFade(self.stack)
        # 开关控件：`_cards` 是首页卡片上的，`_page_switches` 是组件页顶部的。
        # 同一个键可能有两处控件（首页 + 详情页），必须**双向同步**，
        # 否则会看到"页面上显示开着、首页显示关着"。
        self._cards: dict[str, QCheckBox] = {}
        self._page_switches: dict[str, QCheckBox] = {}

        self.stack.addWidget(self._build_home())
        self.page_widgets: list[QWidget] = []
        for p in self.pages:
            body = p.build()
            holder = self._wrap_page(p, body)
            self.page_widgets.append(holder)
            # ⚠️ **必须真的加进 stack**。
            # 这里踩过一次：循环里只 append 到 `page_widgets` 却没
            # `addWidget`，于是 stack 里只有首页 —— 点组件格子时
            # `setCurrentIndex(i+1)` 越界无效，表现就是
            # **"进入单独的设置点不开了"**（用户反馈）。
            self.stack.addWidget(_scrolled(holder, self))

        # ⚠️ **把"这一份真正建好控件的 Page"登记给 settings_pages。**
        #
        # 踩过的坑：`settings_pages._built_pages` 里存的是
        # `_build_pages()` 的产物，而**本对话框自己又调了一次**
        # `_build_pages()` 拿到**另一组 Page 对象**并 build 出控件。
        # 于是"重置位置后回填 X/Y 控件"那个逻辑遍历到的是
        # 那组 `widget is None` 的页，**一个控件都改不到** ——
        # 用户反馈的"点重置后回到默认位置、但点保存又回去了"就是这个。
        # 登记本对话框这一份，回填才作用到用户真正看到的控件上。
        try:
            pages_mod._built_pages.clear()
            pages_mod._built_pages.extend(self.pages)
        except Exception as exc:
            log.debug("登记设置页失败: %r", exc)

        # ---- 顶部固定条：返回 + 当前位置 ----
        #
        # **必须放在滚动区外面**。早先返回按钮在页面内容里，
        # 用户往下滚就看不到它了（截图里正是这样）——
        # 于是"返回键又去哪了"。这条横条**永远在最上面**、不随内容滚动。
        self.bar = QWidget(self)
        hb = QHBoxLayout(self.bar)
        hb.setContentsMargins(8, 6, 8, 6)
        self.btn_back = QPushButton("‹ 返回")
        self.btn_back.setToolTip("回到组件列表")
        self.btn_back.clicked.connect(self._back)
        hb.addWidget(self.btn_back)
        margins = hb.contentsMargins()
        self.bar.setMinimumHeight(self.btn_back.sizeHint().height() + margins.top() + margins.bottom())
        self.lb_where = QLabel()
        hb.addWidget(self.lb_where)
        hb.addStretch(1)

        buttons = QDialogButtonBox(
            QDialogButtonBox.Ok | QDialogButtonBox.Cancel
            | QDialogButtonBox.Apply, self)
        buttons.accepted.connect(self._on_ok)
        buttons.rejected.connect(self.reject)
        buttons.button(QDialogButtonBox.Apply).clicked.connect(self._on_apply)

        root = QVBoxLayout(self)
        root.setContentsMargins(6, 6, 6, 6)
        root.addWidget(self.bar)
        root.addWidget(self.stack)
        root.addWidget(buttons)

        self.reload()
        self.goto_home()

    # ==================================================== 首页
    def _build_home(self) -> QWidget:
        page = QWidget()
        outer = QVBoxLayout(page)
        outer.setContentsMargins(14, 12, 14, 12)
        outer.setSpacing(6)
        head = _tip("每个格子是一个功能组件。**点格子进入设置**；"
                    "格子里的「启用」开关直接开/关这个功能。")
        head.setWordWrap(True)
        outer.addWidget(head)

        grid = QGridLayout()
        grid.setSpacing(10)
        for i, comp in enumerate(self.pages):
            box = QGroupBox(comp.title)
            box.setMinimumHeight(104)
            v = QVBoxLayout(box)
            v.setContentsMargins(10, 8, 10, 8)
            desc = _tip(comp.desc)
            desc.setWordWrap(True)
            v.addWidget(desc)
            v.addStretch(1)
            # 每张卡片一个**真开关**（键由页面**显式声明**，不靠猜）
            sw = comp.switch_key
            if sw is not None:
                chk = QCheckBox("启用")
                tip = ""
                for f in comp.fields:
                    if f.key == sw:
                        tip = f.tip or f.label
                        break
                chk.setToolTip(tip or "直接开/关这个组件")
                chk.toggled.connect(
                    lambda on, k=sw: self._on_card_switch(k, on))
                v.addWidget(chk)
                self._cards[sw] = chk
            btn = QPushButton("进入设置 ›")
            btn.clicked.connect(lambda _c=False, idx=i: self.goto_page(idx))
            v.addWidget(btn)
            box.mouseReleaseEvent = (
                lambda _ev, idx=i: self.goto_page(idx))
            grid.addWidget(box, i // COLS, i % COLS)
        outer.addLayout(grid)
        outer.addStretch(1)
        return _scrolled(page, self)

    def _on_card_switch(self, key: str, on: bool) -> None:
        """首页开关：立刻落配置（不必按"确定"），并让主程序重算窗口。

        ⚠️ **分形态键要先展开**：`per_style:show_text` 是"该形态自己的
        show_text"，直接把这个字符串当配置键写进去等于什么都没改
        （实测踩到：卡片上的「窗内文字与歌词」开关点了没反应）。
        """
        real = self._expand_key(key)
        previous = CONFIG.as_dict().get(real.partition(".")[0], {}).copy()
        CONFIG.set(real, bool(on), save=False)
        if not CONFIG.save():
            CONFIG.as_dict()[real.partition(".")[0]] = previous
            self._sync_switches()
            self._flash_button("保存失败，请重试")
            return
        # 形态开关会改变"谁是主窗口"，必须让 app 重新分配
        pages_mod._restat()
        # 两处控件（首页 + 详情页）同步，避免自相矛盾
        self._sync_switches()

    def _expand_key(self, key: str) -> str:
        """把 `per_style:xxx` 展开成当前形态的真实键。"""
        if key.startswith("per_style:"):
            return f"window.{self._style}_{key.split(':', 1)[1]}"
        return key

    # ==================================================== 页面外壳
    def _wrap_page(self, page: Page, body: QWidget) -> QWidget:
        """把组件内容包进滚动区（返回按钮在**外面**的固定条上，见 `__init__`）。

        早先把返回按钮放在页面内容里，用户往下滚就看不到它了
        （用户反馈"我的返回键又去哪了"）。现在返回永远在窗口顶部。
        """
        holder = QWidget()
        v = QVBoxLayout(holder)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(8)

        desc = _tip(page.desc)
        desc.setWordWrap(True)
        v.addWidget(desc)

        # ---- 本组件自己的开关**就在这一页上** ----
        #
        # 用户反馈："你的歌词开关又加哪去了" —— 开关虽然在首页卡片上有，
        # 但进了这一页反而看不到、也没有可点的地方。这里在页顶再放一个
        # 同一个键的开关，两处**双向同步**（见 `_sync_switches`）。
        if page.switch_key:
            chk = QCheckBox(self._switch_title(page))
            chk.setToolTip(self._switch_tip(page))
            chk.toggled.connect(
                lambda on, k=page.switch_key: self._on_card_switch(k, on))
            v.addWidget(chk)
            self._page_switches[page.switch_key] = chk

        # ---- 「窗内文字与歌词」页需要形态选择器 ----
        if page.per_style:
            box = QGroupBox("正在设置的形态")
            hb = QVBoxLayout(box)
            hb.addWidget(_tip("卡片与灵动岛的文字、歌词是**分开设置**的。"
                             "这里选一个形态，下面改动只作用于它。"))
            from PySide6.QtWidgets import QComboBox
            self.cmb_style = QComboBox()
            for sid, label in STYLES:
                self.cmb_style.addItem(label, sid)
            idx = self.cmb_style.findData(self._style)
            self.cmb_style.setCurrentIndex(max(0, idx))
            self.cmb_style.currentIndexChanged.connect(self._on_style_changed)
            hb.addWidget(self.cmb_style)
            v.addWidget(box)

        v.addWidget(body)
        # 这里**只返回 holder**，不要再套 `_scrolled`：
        # 调用方会套一层；套两层就是"滚动区里嵌滚动区"，
        # 页面表面能显示、但尺寸策略会打架（滚不动、内容被压扁）。
        return holder

    def _switch_title(self, page: Page) -> str:
        """本页开关的显示名（取该字段的标签，读起来最自然）。"""
        for f in page.fields:
            if f.key == page.switch_key:
                return f.label
        return "启用「%s」" % page.title

    def _switch_tip(self, page: Page) -> str:
        for f in page.fields:
            if f.key == page.switch_key:
                return f.tip or "开/关这个功能"
        return "开/关这个功能"

    def _on_style_changed(self) -> None:
        self._style = self.cmb_style.currentData() or "card"
        # 只重读这一页（其它页与形态无关）
        for p in self.pages:
            if p.per_style:
                p.reload(self._style)
        self._sync_switches()

    # ==================================================== 导航
    def goto_home(self) -> None:
        self._refresh_cards()
        self._change_page(0, None)

    def showEvent(self, event) -> None:  # noqa: N802
        """打开设置时淡入（120ms），不再"啪"地出现。"""
        super().showEvent(event)
        try:
            from PySide6.QtCore import QPropertyAnimation
            old = getattr(self, '_nf_show_anim', None)
            if old is not None:
                old.stop()
                old.deleteLater()
                self._nf_show_anim = None
            if motion.animations_off():
                self.setWindowOpacity(1.0)
                return
            self.setWindowOpacity(0.0)
            anim = QPropertyAnimation(self, b"windowOpacity", self)
            anim.setDuration(round(130 * motion.scale()))
            anim.setStartValue(0.0)
            anim.setEndValue(1.0)
            anim.setEasingCurve(QEasingCurve.OutCubic)
            anim.start()
            self._nf_show_anim = anim
        except Exception as exc:
            log.debug("设置窗口淡入失败: %r", exc)

    def hideEvent(self, event) -> None:  # noqa: N802
        self._page_fade.clear()
        super().hideEvent(event)

    def _change_page(self, index, page) -> None:
        changed = self.stack.currentIndex() != index
        if changed:
            self._page_fade.clear()
            self.stack.setCurrentIndex(index)
        self._update_bar(page)
        if changed and self.stack.isVisible() and not motion.animations_off():
            self._page_fade.start(self.stack.currentWidget(), min(160, round(120 * motion.scale())))

    def goto_page(self, idx: int) -> None:
        if 0 <= idx < len(self.pages):
            # 页面导航不丢弃草稿；只在重新打开或应用成功后 reload。
            self._change_page(idx + 1, self.pages[idx])

    def _back(self) -> None:
        self.goto_home()

    def _update_bar(self, page) -> None:
        """刷新顶部固定条：首页时藏起返回按钮，组件页时显示名字。"""
        try:
            home = page is None
            self.btn_back.setVisible(not home)
            if home:
                self.lb_where.setText("<b>所有组件</b>　点格子进入设置")
                self.setWindowTitle("NeteaseFloat 设置")
            else:
                self.lb_where.setText("<b>%s</b>" % page.title)
                self.setWindowTitle("NeteaseFloat 设置 — %s" % page.title)
        except Exception as exc:
            log.debug("刷新顶部条失败: %r", exc)

    # ==================================================== 读写
    def reload(self) -> None:
        """按配置刷新所有页面。"""
        cmb = getattr(self, "cmb_style", None)
        if cmb is not None:
            self._style = cmb.currentData() or self._style
        for p in self.pages:
            p.reload(self._style)
        self._loaded_position = {f.key: f.widget.value() for p in self.pages
                                 for f in p.fields if f.key in ('window.x', 'window.y')}
        self._refresh_cards()

    def eventFilter(self, obj, event):
        from PySide6.QtCore import QEvent, QTimer
        if obj is getattr(self, 'stack', None) and event.type() == QEvent.Resize:
            self._page_fade.clear()
        if (self.isVisible() and not self._raise_pending
                and type(obj).__name__ in ('Overlay', 'LyricWindow')
                and event.type() in (QEvent.Show, QEvent.WindowActivate)):
            self._raise_pending = True
            QTimer.singleShot(20, self._raise_above_components)
        return super().eventFilter(obj, event)

    def _raise_above_components(self):
        try:
            if self.isVisible():
                self.raise_()
        finally:
            self._raise_pending = False

    def _refresh_cards(self) -> None:
        """按配置刷新**所有**开关控件（首页卡片 + 组件页顶部）。"""
        self._sync_switches()

    def _sync_switches(self) -> None:
        """把配置里的开关状态同步到**所有**与它相关的控件。

        三处控件改的是同一个配置键，必须一起刷：
          ① 首页卡片上的「启用」
          ② 组件页顶部的同名开关
          ③ **组件页里那个复选框本身**（就是 Field 声明出来的那个）

        ⚠️ 第 ③ 处漏掉过一次，造成用户明确反馈的 bug：
            "我在设置里关了某个组件，但我点了保存后它又出来了"。
        链路是：关开关 -> 只改了配置和①②，③还勾着 ->
        点 Apply 时 `_collect()` 从③读回 True -> **把刚关掉的又打开**。
        """
        for key in list(self._cards) + list(self._page_switches):
            want = bool(CONFIG.get(self._expand_key(key), False))
            for chk in (self._cards.get(key), self._page_switches.get(key)):
                if chk is None or chk.isChecked() == want:
                    continue
                chk.blockSignals(True)
                chk.setChecked(want)
                chk.blockSignals(False)
            # ③ 页面里声明出来的那个复选框
            if self._sync_field_checkbox(key, want):
                continue

    def _sync_field_checkbox(self, key: str, want: bool) -> bool:
        """把这个键在**页面字段**里的复选框也刷成 `want`。找到返回 True。"""
        for p in self.pages:
            for f in p.fields:
                if f.key != key or f.kind != "bool" or f.widget is None:
                    continue
                w = f.widget
                if w.isChecked() == want:
                    return True
                w.blockSignals(True)
                w.setChecked(want)
                w.blockSignals(False)
                return True
        return False

    def _collect(self) -> None:
        """把所有页面写回配置（测试也会直接调它）。"""
        # 坐标未被用户编辑时保留运行时位置，避免锁定/改颜色时跳回旧坐标。
        for p in self.pages:
            p.collect(self._style)

    # ==================================================== 按钮
    def _on_apply(self) -> bool:
        before_boot = CONFIG.get('behavior.autostart', False)
        current = CONFIG.as_dict()
        previous = deepcopy(current)
        page_values = [page._loaded_values for page in self.pages]
        self._collect()
        saved = CONFIG.save()
        startup_failed = (saved and CONFIG.get('behavior.autostart', False) != before_boot
                          and not _fix_autostart())
        if not saved or startup_failed:
            current.clear()
            current.update(previous)
            for page, values in zip(self.pages, page_values):
                page._loaded_values = values
            if startup_failed:
                restored = CONFIG.save()
                self._flash_button("开机启动未生效，请重试" if restored else "开机启动失败，配置回滚未能写入")
            else:
                self._flash_button("保存失败，请重试")
            return False
        # **给一个看得见的反馈**。
        #
        # 用户反馈"按键没反应" —— 之前点 Apply 界面上什么都不变，
        # 没法判断到底存没存。现在按钮文字会短暂变成"已保存 ✓"。
        self._flash_button("已保存 ✓")
        self.applied.emit()
        return True

    def _flash_button(self, text: str) -> None:
        """把 Apply 按钮的文字临时改成 `text`，1.2 秒后恢复。"""
        try:
            box = self.findChild(QDialogButtonBox)
            btn = box.button(QDialogButtonBox.Apply) if box else None
            if btn is None:
                return
            if getattr(self, "_flash_orig", None) is None:
                self._flash_orig = btn.text()
            btn.setText(text)
            t = getattr(self, "_flash_timer", None)
            if t is None:
                from PySide6.QtCore import QTimer
                t = QTimer(self)
                t.setSingleShot(True)
                t.timeout.connect(self._unflash_button)
                self._flash_timer = t
            t.start(1200)
        except Exception as exc:
            log.debug("保存反馈失败: %r", exc)

    def _unflash_button(self) -> None:
        try:
            box = self.findChild(QDialogButtonBox)
            btn = box.button(QDialogButtonBox.Apply) if box else None
            if btn is not None and getattr(self, "_flash_orig", None):
                btn.setText(self._flash_orig)
        except Exception:
            pass

    def _on_ok(self) -> None:
        if self._on_apply():
            self.accept()

    # ==================================================== 测试辅助
    #
    # 这几个方法只被测试用（也方便手动在控制台里查值）。放在类里而不是
    # 测试里，是因为它们需要知道 Field 的内部结构（`widget` 字段），
    # 放在一处比在测试里到处 getattr 更不容易随实现改动而失效。
    def _switch_key_of(self, page: Page):
        """该页面在首页卡片上用的开关键（None = 这张卡片没有开关）。"""
        return page.switch_key

    @staticmethod
    def _page_value(page: Page, f) -> object:
        """读该字段控件当前显示的值 —— **语义与 `CONFIG.get(key)` 对齐**。

        ⚠️ 滑杆有两种换算方式，这里必须都照顾到：

          · 只靠 factor 的（如 `window.opacity`：配置 0.92、factor=100）
            控件显示的是"位置"，除以 factor 才等于配置值
          · 带 getter/setter 的（如 `window.scale`：配置是倍数 1.5、
            滑杆是百分数 150）—— 换算**由 setter 负责**，
            再除 factor 就是错的了

        踩过：原来对所有滑杆一律 `位置 / factor`，于是 scale 返回 1.65 vs
        配置 165.0，测试误报"读不出来"（其实是单位没对齐）。
        正确做法是**借用 setter 的换算能力**：把位置喂给一个临时 setter，
        看它算出什么配置值；没有 setter 时再退回 `位置 / factor`。
        """
        w = f.widget
        if w is None:
            return None
        if f.kind == "bool":
            return bool(w.isChecked())
        if f.kind in ("int", "float"):
            return w.value()
        if f.kind == "choice":
            return w.currentData()
        if f.kind == "color":
            return w.text().strip()
        if f.kind == "path":
            return w._edit.text().strip()
        if f.kind == "text":
            return w.text().strip()
        if f.kind == "slider":
            return f.slider_config_value(w._slide.value())
        return None

    @staticmethod
    def slider_config_value(f, position: float):
        """滑杆**位置** -> **配置值**。统一交给 `Field` 算，别在这儿重写一遍。

        ⚠️ 踩过：这里原来写 `位置 / factor`，而 `window.scale` 的换算是
        "位置 / 100 = 倍数"，于是断言拿到 1.65 而配置是 165.0，误报"读不出来"。
        现在换算规则只有一处（`Field.slider_config_value`），
        测试辅助方法直接转发，不会再各算各的。
        """
        return f.slider_config_value(position)

    @staticmethod
    def _set_page_value(page: Page, f, value) -> None:
        """直接把控件设成某个值（跳过用户操作）。"""
        w = f.widget
        if w is None:
            return
        w.blockSignals(True)
        try:
            if f.kind == "bool":
                w.setChecked(bool(value))
            elif f.kind in ("int", "float"):
                w.setValue(value)
            elif f.kind == "choice":
                w.setCurrentIndex(max(0, w.findData(value)))
            elif f.kind == "slider":
                # 统一走 Field 的换算（见 Field.slider_position 的说明）
                w._slide.setValue(f.slider_position(value))
        finally:
            w.blockSignals(False)

    @staticmethod
    def _nudge(page: Page, f) -> None:
        """把控件改到一个**与当前不同**的值（用于测"改后能写回"）。"""
        w = f.widget
        if w is None:
            return
        if f.kind == "bool":
            w.setChecked(not w.isChecked())
        elif f.kind == "int":
            w.setValue(int(f.lo) + 2 if w.value() == int(f.lo) else int(f.lo))
        elif f.kind == "float":
            w.setValue(round(float(f.lo) + 1.5, 2)
                       if abs(w.value() - float(f.lo)) < 0.01
                       else float(f.lo))
        elif f.kind == "choice":
            n = w.count()
            if n > 1:
                w.setCurrentIndex((w.currentIndex() + 1) % n)
        elif f.kind == "slider":
            sl = w._slide
            sl.setValue(sl.maximum() if sl.value() != sl.maximum()
                        else sl.minimum())
        elif f.kind == "text":
            w.setText("probe-%d" % (len(w.text()) + 1))


# ------------------------------------------------------------------ 小工具
def _fix_autostart() -> bool:
    """把配置里的开机启动真正落到注册表（与设置一致）。"""
    try:
        from .. import win32_api
        want = bool(CONFIG.get("behavior.autostart", False))
        return want == win32_api.autostart_enabled() or win32_api.set_autostart(want)
    except Exception as exc:
        log.debug("同步开机启动失败: %r", exc)
    return False
