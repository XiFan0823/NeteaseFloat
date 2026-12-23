"""Shared appearance and keyboard-friendly switches for the settings dialog."""
from PySide6.QtCore import QRectF, QSize, Qt
from PySide6.QtGui import QColor, QPainter, QPen, QPalette
from PySide6.QtWidgets import QCheckBox, QComboBox, QSizePolicy, QSpinBox, QStyle, QStyleOptionSpinBox


class ChoiceBox(QComboBox):
    def paintEvent(self, event):
        super().paintEvent(event)
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.Antialiasing)
            painter.setPen(QPen(self.palette().color(QPalette.Text), 1.6, Qt.SolidLine, Qt.RoundCap))
            x, y = self.width()-17, self.height()//2
            painter.drawLine(x-4, y-2, x, y+2)
            painter.drawLine(x, y+2, x+4, y-2)


class NumberBox(QSpinBox):
    """Draw legible step controls even if the Windows style lacks dark arrows."""
    def __init__(self):
        super().__init__()
        self.lineEdit().setTextMargins(8, 0, 0, 0)

    def paintEvent(self, event):
        super().paintEvent(event)
        option = QStyleOptionSpinBox()
        self.initStyleOption(option)
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.Antialiasing)
            painter.setPen(QPen(self.palette().color(QPalette.Text), 1.4, Qt.SolidLine, Qt.RoundCap))
            for control, direction in ((QStyle.SC_SpinBoxUp, -1), (QStyle.SC_SpinBoxDown, 1)):
                rect = self.style().subControlRect(QStyle.CC_SpinBox, option, control, self)
                center = rect.center()
                x, y = center.x(), center.y()
                painter.drawLine(x-3, y-direction, x, y+direction)
                painter.drawLine(x+3, y-direction, x, y+direction)


class Switch(QCheckBox):
    """Keep QCheckBox keyboard and accessibility semantics."""
    def __init__(self, text=""):
        super().__init__(text)
        self.setCursor(Qt.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.setFocusPolicy(Qt.StrongFocus)

    def sizeHint(self):
        fm = self.fontMetrics()
        return QSize(50 + (fm.horizontalAdvance(self.text()) + 8 if self.text() else 0),
                     max(32, fm.height()+8))

    def minimumSizeHint(self):
        return self.sizeHint()

    def hitButton(self, point):
        return self.rect().contains(point)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.Antialiasing)
            palette = self.palette()
            accent = QColor("#7861e2" if palette.color(QPalette.WindowText).lightness() > 128 else "#614ace")
            on = self.isChecked()
            track = QRectF(4, self.height() / 2 - 10, 38, 20)
            painter.setPen(Qt.NoPen)
            painter.setBrush(accent if on else QColor("#858da2"))
            if not self.isEnabled():
                painter.setOpacity(.55)
            painter.drawRoundedRect(track, 10, 10)
            painter.setBrush(QColor("#ffffff"))
            painter.drawEllipse(QRectF(25 if on else 7, track.y()+3, 14, 14))
            if self.hasFocus():
                painter.setPen(QPen(accent, 1.5))
                painter.setBrush(Qt.NoBrush)
                painter.drawRoundedRect(track.adjusted(-3,-3,3,3), 13, 13)
            if self.text():
                painter.setPen(palette.color(QPalette.WindowText))
                painter.drawText(self.rect().adjusted(52,0,0,0), Qt.AlignLeft | Qt.AlignVCenter, self.text())


def apply_theme(dialog, dark):
    if dark:
        base, card, ink, muted = "#171920", "#21242e", "#f3f4fc", "#b5bbce"
        border, field, tint, accent, button = "#373b49", "#2b2e3b", "#353153", "#c8beff", "#6c54dc"
    else:
        base, card, ink, muted = "#f5f6fa", "#ffffff", "#202332", "#5c6479"
        border, field, tint, accent, button = "#dfe2ec", "#fafbfe", "#eeeaff", "#5943c3", "#5c47cc"
    pal = QPalette()
    for role, value in ((QPalette.Window, base), (QPalette.WindowText, ink),
                        (QPalette.Text, ink), (QPalette.ButtonText, ink), (QPalette.Base, field),
                        (QPalette.Button, card), (QPalette.Highlight, button),
                        (QPalette.HighlightedText, "#ffffff"), (QPalette.PlaceholderText, muted)):
        pal.setColor(role, QColor(value))
    dialog.setPalette(pal)
    dialog.setStyleSheet(f"""
        QDialog#settings {{ background: {base}; }}
        QWidget {{ color: {ink}; font-size: 14px; }}
        QLineEdit, QComboBox, QAbstractSpinBox {{ color: {ink}; }}
        QScrollArea, QWidget#surface {{ background: {base}; border: 0; }}
        QWidget#rail {{ background: {card}; border-right: 1px solid {border}; }}
        QWidget#footer {{ background: {card}; border-top: 1px solid {border}; }}
        QLabel#brand {{ color: {accent}; font-size: 18px; font-weight: 700; }}
        QLabel#heading {{ font-size: 21px; font-weight: 700; }}
        QLabel#hint, QLabel#feedback {{ color: {muted}; font-size: 13px; }}
        QLabel#motionHint {{ color: {accent}; font-size: 13px; }}
        QLabel#readout {{ color: {accent}; font-weight: 600; }}
        QGroupBox {{
            background: {card}; border: 1px solid {border}; border-radius: 12px;
            padding: 37px 15px 13px 15px; font-weight: 600; font-size: 15px;
        }}
        QGroupBox::title {{ subcontrol-origin: margin; subcontrol-position: top left;
                            left: 17px; top: 12px; color: {ink}; }}
        QLineEdit, QComboBox, QAbstractSpinBox, QPushButton {{
            background: {field}; border: 1px solid {border}; border-radius: 7px;
            min-height: 30px; padding: 1px 9px; selection-background-color: {button};
            selection-color: white;
        }}
        QComboBox::down-arrow {{ width: 0; height: 0; }}
        QComboBox::drop-down {{ border: none; width: 28px; }}
        QSpinBox {{ padding-left: 10px; padding-right: 26px; }}
        QSpinBox::up-button, QSpinBox::down-button {{
            border: none; background: transparent; width: 26px; right: 2px;
        }}
        QSpinBox::up-button:hover, QSpinBox::down-button:hover {{ background: {tint}; }}
        QSpinBox::up-arrow, QSpinBox::down-arrow {{ width: 0; height: 0; }}
        QAbstractSpinBox QLineEdit {{ padding: 0; min-height: 0; border: 0; }}
        QLineEdit:focus, QComboBox:focus, QAbstractSpinBox:focus,
        QPushButton:focus, QPushButton:hover {{ border-color: {accent}; }}
        QPushButton {{ background: {card}; padding: 1px 13px; }}
        QPushButton#primary {{ color: white; background: {button}; border-color: {button}; }}
        QPushButton#primary:hover, QPushButton#primary:focus {{ background: #4932b8; }}
        QPushButton#link {{ color: {accent}; padding: 0 8px; border: 1px solid transparent; }}
        QPushButton#link:hover, QPushButton#link:focus {{ background: {tint}; border-color: {accent}; }}
        QPushButton#nav {{ text-align: left; padding: 3px 12px; border-color: transparent; }}
        QPushButton#nav:hover, QPushButton#nav:checked {{ background: {tint}; color: {accent}; }}
        QPushButton#nav:checked {{ font-weight: 600; }}
        QPushButton#nav:focus {{ border-color: {accent}; }}
        QComboBox QAbstractItemView, QAbstractItemView#matches {{
            background: {card}; color: {ink}; border: 1px solid {border};
            outline: 0; selection-background-color: {tint}; selection-color: {accent};
        }}
        QAbstractItemView::item {{ padding: 6px; }}
        QSlider::groove:horizontal {{ background: {border}; height: 5px; border-radius: 2px; }}
        QSlider::sub-page:horizontal {{ background: {button}; border-radius: 2px; }}
        QSlider::handle:horizontal {{
            background: {card}; width: 11px; margin: -6px 0; border: 3px solid {button}; border-radius: 8px;
        }}
        QSlider:focus {{ border: 1px solid {accent}; border-radius: 5px; }}
        QScrollBar:vertical {{ background: transparent; width: 12px; }}
        QScrollBar::handle:vertical {{ background: #9299af; min-height: 36px; border-radius: 3px; margin: 0 3px; }}
        QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
        QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background: transparent; }}
    """)
