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
from .settings_appearance import Switch, apply_theme
from PySide6.QtCore import QEvent, QTimer, QStringListModel
from PySide6.QtGui import QGuiApplication, QShortcut
from PySide6.QtWidgets import (QAbstractSpinBox, QComboBox, QCompleter,
                               QLineEdit, QSlider, QSizePolicy)
from .styles import STYLES, style_enabled, style_text_cfg

log = logging.getLogger(__name__)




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
        self.setObjectName("settings")
        self.setMinimumSize(540, 340)
        from .quick_panel import _load_panel_fonts
        from PySide6.QtGui import QFont
        _load_panel_fonts()
        font = QFont(self.font())
        font.setFamilies(["Inter", "Noto Sans SC", "Microsoft YaHei UI", "Segoe UI"])
        self.setFont(font)
        screen = self.screen() or QGuiApplication.primaryScreen()
        available = screen.availableGeometry()
        self.resize(min(980, available.width() - 52), min(724, available.height() - 80))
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


        self.rail = QWidget()
        self.rail.setObjectName("rail")
        self.rail.setFixedWidth(176)
        menu = QVBoxLayout(self.rail)
        menu.setContentsMargins(12, 18, 12, 16)
        menu.setSpacing(5)
        brand = QLabel("  NeteaseFloat")
        brand.setObjectName("brand")
        menu.addWidget(brand)
        menu.addSpacing(14)
        self.nav = []
        for i, label in enumerate(["设置首页"] + [p.title for p in self.pages]):
            item = QPushButton(label)
            item.setObjectName("nav")
            item.setCheckable(True)
            item.setAutoExclusive(True)
            item.clicked.connect(lambda _checked, n=i: self.goto_page(n-1) if n else self.goto_home())
            self.nav.append(item)
            menu.addWidget(item)
        menu.addStretch(1)

        self.bar = QWidget()
        hb = QHBoxLayout(self.bar)
        hb.setContentsMargins(21, 0, 23, 0)
        hb.setSpacing(12)
        self.bar.setFixedHeight(66)
        self.btn_back = QPushButton("‹  返回")
        self.btn_back.setToolTip("返回设置首页")
        self.btn_back.clicked.connect(self._back)
        hb.addWidget(self.btn_back)
        self.lb_where = QLabel()
        self.lb_where.setObjectName("heading")
        hb.addWidget(self.lb_where)
        hb.addStretch(1)
        self._build_search()
        hb.addWidget(self.search)

        footer = QWidget()
        footer.setObjectName("footer")
        row = QHBoxLayout(footer)
        row.setContentsMargins(20, 12, 20, 12)
        self.feedback = _tip("")
        self.feedback.setObjectName("feedback")
        self.feedback.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        row.addWidget(self.feedback, 1)
        self._flash_timer = QTimer(self)
        self._flash_timer.setSingleShot(True)
        self._flash_timer.timeout.connect(self._restore_feedback)
        buttons = QDialogButtonBox(
            QDialogButtonBox.Ok | QDialogButtonBox.Cancel | QDialogButtonBox.Apply, self)
        for role, label in ((QDialogButtonBox.Ok, "确定"), (QDialogButtonBox.Cancel, "取消"),
                            (QDialogButtonBox.Apply, "应用")):
            buttons.button(role).setText(label)
            buttons.button(role).setMinimumWidth(54)
        buttons.button(QDialogButtonBox.Ok).setObjectName("primary")
        buttons.accepted.connect(self._on_ok)
        buttons.rejected.connect(self.reject)
        buttons.button(QDialogButtonBox.Apply).clicked.connect(self._on_apply)
        row.addWidget(buttons)
        for btn in self.findChildren(QPushButton):
            btn.setAutoDefault(False)
        content = QVBoxLayout()
        content.setSpacing(0)
        content.addWidget(self.bar)
        content.addWidget(self.stack, 1)
        content.addWidget(footer)
        root = QHBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        root.addWidget(self.rail)
        root.addLayout(content, 1)
        self.motion_hint = next(p.motion_hint for p in self.pages if hasattr(p, "motion_hint"))
        style = QGuiApplication.styleHints()
        apply_theme(self, style.colorScheme() == Qt.ColorScheme.Dark)
        style.colorSchemeChanged.connect(self._change_theme)
        self.reload()
        self.goto_home()

    def _change_theme(self, scheme):
        apply_theme(self, scheme == Qt.ColorScheme.Dark)

    def _build_home(self):
        page = QWidget()
        outer = QVBoxLayout(page)
        outer.setContentsMargins(21, 0, 20, 18)
        outer.setSpacing(12)
        outer.addWidget(_tip("选择分类查看详细设置。首页开关更改后立即生效。"))
        self.grid = QGridLayout()
        self.grid.setSpacing(10)
        self._home_boxes = []
        for i, comp in enumerate(self.pages):
            box = QGroupBox(comp.title)
            v = QVBoxLayout(box)
            v.setContentsMargins(0, 3, 0, 0)
            v.setSpacing(8)
            desc = _tip(comp.desc)
            desc.setMinimumHeight(34)
            desc.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
            v.addWidget(desc)
            v.addStretch(1)
            row = QHBoxLayout()
            if comp.switch_key:
                sw = comp.switch_key
                short = {"source.enabled":"联网获取", "window.blank_when_idle":"暂停收起",
                         "behavior.own_hotkeys_enabled":"播放快捷键", "lyric.enabled":"显示歌词窗",
                         "window.animations_off":"关闭所有动画"}[sw]
                chk = Switch(short)
                chk.setAccessibleName(self._switch_title(comp))
                chk.setToolTip(self._switch_tip(comp))
                chk.toggled.connect(lambda on, k=sw: self._on_card_switch(k, on))
                row.addWidget(chk)
                self._cards[sw] = chk
            row.addStretch(1)
            btn = QPushButton("设置  ›")
            btn.setObjectName("link")
            btn.setAccessibleName("设置" + comp.title)
            btn.clicked.connect(lambda _c=False, idx=i: self.goto_page(idx))
            row.addWidget(btn)
            v.addLayout(row)
            self._home_boxes.append(box)
            self.grid.addWidget(box, i // 2, i % 2, 1, 2 if i == len(self.pages)-1 else 1)
        outer.addLayout(self.grid)
        outer.addStretch(1)
        self._columns = 2
        return _scrolled(page, self)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if not hasattr(self, "rail"):
            return
        rail = self.width() >= 865 and self.height() >= 462
        self.rail.setVisible(rail)
        cols = 2 if self.width() - (176 if rail else 0) >= 680 else 1
        if cols != self._columns:
            self._columns = cols
            for i, box in enumerate(self._home_boxes):
                self.grid.removeWidget(box)
                self.grid.addWidget(box, i // cols, i % cols, 1, cols if i == len(self.pages)-1 else 1)
        self.search.setFixedWidth(238 if self.width() >= 720 else 166)

    def _build_search(self):
        self.search = QLineEdit()
        self.search.setClearButtonEnabled(True)
        self.search.setPlaceholderText("搜索设置    Ctrl+F")
        self.search.setAccessibleName("搜索设置")
        self._entries = {}
        for i, p in enumerate(self.pages):
            for f in p.fields:
                if f.hidden and f.key != p.switch_key:
                    continue
                label = "  ›  ".join((p.title, f.group, f.label))
                names = " ".join(str(k) for k, _ in f.items)
                alias = {"lyric.transition": "切换动效 换行动画 歌词动画 连续上推",
                         "lyric.anim_ms": "动画时长 换行动画 切换时长",
                         "behavior.autostart": "开机自启 自动启动",
                         "behavior.lyric_offset_ms": "歌词延后 歌词提前 不同步"}.get(f.key, "")
                self._entries[label] = (i, f, (label + " " + names + " " + alias).casefold())
        self.matches = QStringListModel(self)
        self.completer = QCompleter(self.matches, self)
        self.completer.setCompletionMode(QCompleter.UnfilteredPopupCompletion)
        self.completer.setMaxVisibleItems(8)
        self.completer.setWidget(self.search)
        self.completer.popup().setObjectName("matches")
        self.completer.popup().setMinimumWidth(388)
        self.completer.activated[str].connect(self._jump)
        self.search.textEdited.connect(self._suggest)
        self.search.returnPressed.connect(self._submit_search)
        self.find_shortcut = QShortcut("Ctrl+F", self)
        self.find_shortcut.activated.connect(self._focus_search)

    def _focus_search(self):
        self.search.setFocus()
        self.search.selectAll()

    def _results(self, text):
        query = text.casefold().split()
        if not query:
            return []
        return [label for label, (_, _, words) in self._entries.items()
                if all(word in words for word in query)]

    def _suggest(self, text):
        hits = self._results(text)
        self.matches.setStringList(hits)
        if hits:
            self.completer.complete()
        else:
            self.completer.popup().hide()

    def _submit_search(self):
        hits = self._results(self.search.text())
        if hits:
            self._jump(hits[0])
        elif self.search.text().strip():
            self._flash_button("未找到相关设置，请换个关键词")
            self.search.selectAll()

    def _jump(self, label):
        if label not in self._entries:
            return
        self.completer.popup().hide()
        self.search.clear()
        idx, f, _ = self._entries[label]
        self.goto_page(idx)
        w = f.widget or self._page_switches[f.key]
        editor = getattr(w, "_slide", getattr(w, "_edit", w))
        editor.setFocus(Qt.ShortcutFocusReason)
        scroll = self.stack.currentWidget()
        scroll.ensureWidgetVisible(w, 12, 80)
        QTimer.singleShot(0, self, lambda: scroll.ensureWidgetVisible(w, 12, 80))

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
        self._flash_button("开关已保存并生效")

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
        v.setContentsMargins(21, 0, 20, 16)
        v.setSpacing(10)
        v.addWidget(_tip(page.desc))
        if page.switch_key:
            chk = Switch(self._switch_title(page))
            chk.setToolTip(self._switch_tip(page))
            chk.toggled.connect(lambda on, k=page.switch_key: self._on_card_switch(k, on))
            v.addWidget(chk)
            self._page_switches[page.switch_key] = chk

        if page.per_style:
            box = QGroupBox("正在设置的形态")
            hb = QVBoxLayout(box)
            hb.addWidget(_tip("分别设置卡片和灵动岛的文字与歌词。"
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

    def _update_bar(self, page):
        self.btn_back.setVisible(page is not None)
        self.lb_where.setText(page.title if page else "设置首页")
        self.nav[self.stack.currentIndex()].setChecked(True)
        self.setWindowTitle("NeteaseFloat 设置" + (" — " + page.title if page else ""))
        self._flash_timer.stop()
        self._restore_feedback()

    def _restore_feedback(self):
        idx = self.stack.currentIndex()
        if idx and self.pages[idx-1].switch_key:
            self.feedback.setText("顶部开关立即生效，其他更改请点「应用」。")
        elif idx:
            self.feedback.setText("点击「应用」保存更改并留在此页。")
        else:
            self.feedback.setText("按 Ctrl+F 可搜索所有设置。")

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
        if (event.type() == QEvent.KeyPress and obj is getattr(self, "search", None)
                and event.key() in (Qt.Key_Return, Qt.Key_Enter)):
            popup = self.completer.popup()
            current = popup.currentIndex()
            if popup.isVisible() and current.isValid():
                self._jump(current.data())
            else:
                self._submit_search()
            return True
        if event.type() == QEvent.Wheel and isinstance(obj, (QAbstractSpinBox, QComboBox, QSlider)):
            if self.isAncestorOf(obj) and not obj.hasFocus():
                event.ignore()
                return True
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
        self._flash_button("更改已保存")
        self.applied.emit()
        return True

    def _flash_button(self, text: str) -> None:
        self.feedback.setText(text)
        self._flash_timer.start(5500 if "失败" in text else 2300)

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
