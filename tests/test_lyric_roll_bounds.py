"""Measure actual lyric pixels throughout a change, beside the island."""
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
temporary = tempfile.TemporaryDirectory()
os.environ["NETEASEFLIGHT_HOME"] = temporary.name
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QApplication, QWidget
from nf.config import CONFIG
from nf.ui.lyric_window import LyricWindow


def render(lyric):
    dpr = lyric.devicePixelRatioF()
    image = QImage(round(lyric.width() * dpr), round(lyric.height() * dpr),
                   QImage.Format_RGBA8888_Premultiplied)
    image.setDevicePixelRatio(dpr)
    image.fill(Qt.transparent)
    lyric.render(image)
    return image


def measure(follow, direction):
    CONFIG.set("lyric.follow", follow, save=False)
    island = QWidget(None, Qt.FramelessWindowHint)
    island.setGeometry(188, 16, 84, 39)
    lyric = LyricWindow(island)
    # Distinguish old and new glyphs directly in premultiplied pixel channels.
    def colors():
        color = QColor(Qt.red if lyric._cue == (1, 0) else Qt.green)
        return color, color

    lyric._live_text_colors = colors
    lyric.set_pair("Old sentence", "上一句译文", cue=(1, 0))
    lyric.apply_geometry(snap_follow=True)
    baseline = render(lyric)
    first_color = bytes(baseline.constBits())[0::4]
    assert max(first_color) == 255
    clock = [10.]
    alphas = []
    top_ink = []
    protected = []
    frames = {}
    with patch("nf.ui.motion.now", side_effect=lambda: clock[0]):
        lyric.set_pair("New sentence", "下一句译文", cue=(2, 0), direction=direction)
        assert lyric._anim_active
        start, duration = lyric._anim_at, lyric._anim_ms / 1000
        for frame in range(41):
            clock[0] = start + duration * frame / 40
            lyric.tick()
            image = render(lyric)
            if frame in (0, 40):
                frames[frame] = image
            rgba = bytes(image.constBits())
            alpha = rgba[3::4]
            alphas.append(max(rgba[0::4]))
            width, dpr = image.width(), image.devicePixelRatio()
            highest = next(y for y in range(image.height())
                           if max(alpha[y*width:(y+1)*width]) > 8)
            top_ink.append(lyric.y() + highest / dpr)
            # Keep a three-logical-pixel breathing space below the island.
            rows = max(0, round((island.y() + island.height() + 3 - lyric.y()) * dpr))
            protected.append(max(alpha[:rows*width], default=0))
        clock[0] = start + duration + .01
        lyric.tick()
        assert not lyric._anim_active
        final = render(lyric)
    assert max(bytes(final.constBits())[1::4]) == 255
    lyric.close()
    island.close()
    print(f"follow={follow} direction={direction:+} min glyph y={min(top_ink):.1f} "
          f"protected alpha={max(protected)} outgoing peaks={alphas[::5]}")
    return max(protected), alphas, (baseline == frames[0] and frames[40] == final)


def check_outlines():
    CONFIG.set("lyric.follow", False, save=False)
    island = QWidget(None, Qt.FramelessWindowHint)
    island.setGeometry(188, 16, 84, 39)
    for white in (False, True):
        lyric = LyricWindow(island)
        color = QColor("#273054" if white else "#eaeef8")
        lyric._live_text_colors = lambda: (color, color)
        lyric.set_pair("Arpeggio", "第一句", cue=(1, 0))
        lyric.apply_geometry()
        plain = render(lyric)
        if white:
            lyric._contrast_alpha = 1.
        else:
            lyric._dark_contrast_alpha = 1.
        assert render(lyric) != plain, "The outline fixture must visibly affect glyph pixels"
        for direction in (1, -1):
            lyric.set_pair("À bientôt!" if direction == 1 else "Arpeggio",
                           "翻译" if direction == 1 else "第一句",
                           cue=(2 if direction == 1 else 3, 0), direction=direction)
            for frame in range(41):
                lyric._anim_from = lyric._anim_to * frame / 40
                image = render(lyric)
                rows = round((island.y() + island.height() + 3 - lyric.y())
                             * image.devicePixelRatio())
                alpha = bytes(image.constBits())[3::4]
                assert max(alpha[:rows * image.width()]) == 0, (white, direction, frame)
            lyric.settle()
        lyric.close()
    island.close()


def check_screen_bottom():
    island = QWidget(None, Qt.FramelessWindowHint)
    bottom = island.screen().availableGeometry().bottom()
    island.setGeometry(188, bottom - 44, 84, 39)
    # Both independent placement and the clamped follow position use the
    # resting height, even on a small screen with no space left underneath.
    CONFIG.set("lyric.y", bottom - 75, save=False)
    for follow in (True, False):
        CONFIG.set("lyric.follow", follow, save=False)
        lyric = LyricWindow(island)
        lyric._live_text_colors = lambda: (QColor(Qt.white), QColor(Qt.white))
        lyric.set_pair("First", "第一句", cue=(1, 0))
        lyric.apply_geometry(snap_follow=True)
        resting = lyric.geometry()
        lyric.set_pair("Second", "第二句", cue=(1, 1))
        lyric._follow_step()
        assert lyric._anim_active and lyric.geometry() == resting
        lyric.settle()
        lyric._follow_step()
        assert lyric.geometry() == resting
        lyric.close()
    island.close()


def main():
    app = QApplication([])
    for key, value in {
        "lyric.x": 10, "lyric.y": 45, "lyric.width": 440,
        "lyric.gap": 0, "lyric.pad_y": 14, "lyric.anim_ms": 400,
        "window.anim_scale": 1., "window.animations_off": False,
    }.items():
        CONFIG.set(key, value, save=False)
    results = [measure(follow, direction)
               for follow in (False, True) for direction in (1, -1)]
    for protected_alpha, alphas, stable_endpoints in results:
        assert protected_alpha == 0, "Scrolling lyrics entered the island's clearance"
        assert stable_endpoints, "Changing between moving and resting frames caused a jump"
        assert alphas[0] == 255 and alphas[-1] == 0
        assert len({a for a in alphas if 0 < a < 255}) >= 5, alphas
        assert all(b <= a + 2 for a, b in zip(alphas, alphas[1:])), alphas
    check_outlines()
    check_screen_bottom()
    print("White/dark outlined glyph clearance and bottom-edge geometry passed")
    app.quit()


if __name__ == "__main__":
    main()
