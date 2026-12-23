"""Saving size settings must settle the compact island before its next frame."""
import os
import sys
import tempfile
from pathlib import Path

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root))
os.environ["NETEASEFLIGHT_HOME"] = tempfile.mkdtemp(prefix='nf_clock_geometry_')
os.environ["QT_QPA_PLATFORM"] = "offscreen"
os.environ["QT_SCALE_FACTOR"] = "1.5"

from PySide6.QtWidgets import QApplication
from nf.config import CONFIG
from nf.ui.overlay import Overlay
from nf.ui.sync_engine import SyncEngine

app = QApplication([])
CONFIG.set("window.style", "island", save=False)
CONFIG.set("window.width", 340, save=False)
CONFIG.set("window.height", 46, save=False)
CONFIG.set("window.no_text_width", 190, save=False)
CONFIG.set("window.blank_clock", True, save=False)
CONFIG.set("window.blank_width", 150, save=False)
CONFIG.set("window.blank_clock_follow_accent", False, save=False)
CONFIG.set("window.blank_clock_color", "#FF0000", save=False)
win = Overlay(SyncEngine())
win.engine.poll = lambda: False
win.show()
app.processEvents()
win._no_text_state = True
CONFIG.set("window.width", 430, save=False)
CONFIG.set("window.height", 58, save=False)
CONFIG.set("window.no_text_width", 240, save=False)
CONFIG.set("window.blank_clock_scale", 0.44, save=False)
win.apply_config()
assert win.width() == win._want_window_width(), (win.width(), win._want_window_width())
assert win.height() == 58
cap_w = round(win._capsule_width())
cap_x = win._capsule_x(cap_w)
assert abs((cap_x + cap_w / 2) - win.width() / 2) <= 1
win._blank_morph = 1.0
win._blank_clock_want = True
win._blank_clock_text = lambda: "12:34"
win.repaint()
image = win.grab().toImage()
red = []
for y in range(image.height()):
    for x in range(image.width()):
        c = image.pixelColor(x, y)
        if c.red() > 150 and c.green() < 100 and c.blue() < 100:
            red.append((x, y))
assert red, "clock text was clipped after saving settings"
scale = image.width() / win.width()
assert min(x for x, _ in red) >= (cap_x - 2) * scale
assert max(x for x, _ in red) <= (cap_x + cap_w + 2) * scale
win.release_resources()
app.quit()
print("PASS settings settle clock geometry in the same frame")
