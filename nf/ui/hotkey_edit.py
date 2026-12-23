"""按键录入控件：点一下、按一个组合键，就自动填进去。

为什么需要它：
    早先快捷键是**纯文本框**，要用户自己敲 "Ctrl+Alt+P" 这种格式。
    问题是：
      · 打错字（"Ctr+Alt+P"）不会报错，只是静默失效，很难排查；
      · 不支持的键（如 MediaPlayPause）解析返回 None，同样静默失效；
      · 用户根本不知道能填什么格式。

    这个控件让用户**直接按键**录入，并即时校验：
      · 只按修饰键不算数，必须有主键；
      · 解析不出虚拟键时当场标红提示，而不是等运行时不响。
"""
from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QKeySequence
from PySide6.QtWidgets import QHBoxLayout, QLabel, QLineEdit, QPushButton, QWidget

# Qt 按键 -> 我们解析器认得的名字
_SPECIAL = {
    Qt.Key_Space: "Space",
    Qt.Key_Return: "Enter",
    Qt.Key_Enter: "Enter",
    Qt.Key_Tab: "Tab",
    Qt.Key_Backspace: "Backspace",
    Qt.Key_Delete: "Delete",
    Qt.Key_Insert: "Insert",
    Qt.Key_Home: "Home",
    Qt.Key_End: "End",
    Qt.Key_PageUp: "PageUp",
    Qt.Key_PageDown: "PageDown",
    Qt.Key_Up: "Up",
    Qt.Key_Down: "Down",
    Qt.Key_Left: "Left",
    Qt.Key_Right: "Right",
    Qt.Key_Escape: "Esc",
}

_MODS = [
    (Qt.ControlModifier, "Ctrl"),
    (Qt.AltModifier, "Alt"),
    (Qt.ShiftModifier, "Shift"),
    (Qt.MetaModifier, "Win"),
]


def combo_from_event(event) -> str:
    """把一次按键事件转成 "Ctrl+Alt+P" 这样的字符串；不认识则返回空串。"""
    key = event.key()
    if key in (Qt.Key_Control, Qt.Key_Alt, Qt.Key_Shift, Qt.Key_Meta,
               Qt.Key_unknown):
        return ""                      # 只按了修饰键，还没有主键

    parts = [name for mod, name in _MODS if event.modifiers() & mod]

    if key in _SPECIAL:
        main = _SPECIAL[key]
    elif Qt.Key_A <= key <= Qt.Key_Z:
        main = chr(key)                # 字母
    elif Qt.Key_0 <= key <= Qt.Key_9:
        main = chr(key)                # 数字
    elif Qt.Key_F1 <= key <= Qt.Key_F24:
        main = "F%d" % (key - Qt.Key_F1 + 1)
    else:
        # 标点等：用 QKeySequence 取一个可读名字
        seq = QKeySequence(key).toString()
        if not seq:
            return ""
        main = seq
    return "+".join(parts + [main])


class HotkeyEdit(QWidget):
    """带校验的按键录入框。"""

    changed = Signal(str)

    def __init__(self, parent=None, placeholder: str = "点这里后按组合键"):
        super().__init__(parent)
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)

        self.edit = QLineEdit()
        self.edit.setPlaceholderText(placeholder)
        self.edit.setMinimumWidth(140)
        self.edit.textChanged.connect(self._validate)
        row.addWidget(self.edit, 1)

        self.btn = QPushButton("录入")
        self.btn.setCheckable(True)
        self.btn.setToolTip("点一下开始录入，然后直接按下你想用的组合键")
        self.btn.toggled.connect(self._on_toggled)
        row.addWidget(self.btn)

        self.warn = QLabel("")
        self.warn.setStyleSheet("color: #e0603c;")
        row.addWidget(self.warn)

        self._capturing = False

    # ---------------------------------------------------------------- 录入
    def _on_toggled(self, on: bool) -> None:
        self._capturing = on
        self.btn.setText("按任意键…" if on else "录入")
        if on:
            self.edit.setFocus(Qt.OtherFocusReason)

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if not self._capturing:
            super().keyPressEvent(event)
            return
        if event.key() == Qt.Key_Escape:
            self.btn.setChecked(False)
            return
        combo = combo_from_event(event)
        if not combo:
            # 只按了修饰键：继续等主键，不退出录入状态
            event.accept()
            return
        self.setText(combo)
        self.btn.setChecked(False)
        event.accept()

    # ---------------------------------------------------------------- 取值
    def text(self) -> str:
        return self.edit.text().strip()

    def setText(self, value: str) -> None:
        self.edit.setText(str(value or ""))

    def _validate(self, _text: str) -> None:
        """即时校验：解析不出来的键当场标红，不等到运行时不响。"""
        value = self.edit.text().strip()
        if not value:
            self.edit.setStyleSheet("")
            self.warn.setText("")
            self.changed.emit("")
            return
        try:
            from ..control import parse_combo
            ok = parse_combo(value) is not None
        except Exception:
            ok = True                      # 无法校验时不误报
        if ok:
            self.edit.setStyleSheet("")
            self.warn.setText("")
        else:
            self.edit.setStyleSheet("border: 1px solid #e0603c;")
            self.warn.setText("这个键不认识")
        self.changed.emit(value)
