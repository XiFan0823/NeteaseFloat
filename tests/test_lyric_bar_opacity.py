"""During blanking, lyric and island content use the same opacity curve."""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ["NETEASEFLIGHT_HOME"] = str(ROOT / ".devdata")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication
from nf.ui.lyric_window import LyricWindow
from nf.ui.overlay import Overlay
from nf.ui.sync_engine import SyncEngine


def main():
    app = QApplication([])
    engine = SyncEngine()
    engine.poll = lambda: False
    win = Overlay(engine)
    lyric = LyricWindow(win)
    observed = []
    lyric._paint = lambda painter: observed.append(painter.opacity())
    for amount in (0.0, 0.15, 0.5, 1.0):
        win._blank_morph = amount
        image = QImage(max(1, lyric.width()), max(1, lyric.height()),
                       QImage.Format_ARGB32_Premultiplied)
        image.fill(Qt.transparent)
        lyric.render(image)
        assert abs(observed[-1] - (1.0 - amount)) < 0.001, \
            (amount, observed[-1])
    lyric.close()
    win.close()
    app.quit()
    print("lyric/bar opacity match OK")


if __name__ == "__main__":
    main()
