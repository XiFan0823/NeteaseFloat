"""Check the stroke pigment and composited lyric mask across a real cross-track push."""
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
temporary = tempfile.TemporaryDirectory()
os.environ["NETEASEFLIGHT_HOME"] = temporary.name
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtGui import QColor, QFontDatabase, QImage
from PySide6.QtWidgets import QApplication

from nf.config import CONFIG
from nf.ui.lyric_window import LyricWindow


def hue_distance(a, b):
    return abs((a - b + 180) % 360 - 180)


def check_layers(window, dark, palette, old=False):
    strip = window._old_text_strip() if old else window._text_strip()
    edge = window._outline_for_strip(strip, old, dark=dark)
    assert edge is not None
    ink = strip.toImage().convertToFormat(QImage.Format_RGBA8888)
    stroke = edge.toImage()
    edged = window._inner_edge_strip(strip, edge, .72, old).toImage().convertToFormat(
        QImage.Format_RGBA8888)
    base_pixels = bytes(ink.constBits())
    edged_pixels = bytes(edged.constBits())
    assert base_pixels[3::4] == edged_pixels[3::4], "A coloured edge grew beyond the lyric mask"
    assert base_pixels != edged_pixels, "Stroke pigment never reached the rendered lyric"

    # Locate the two rendered lines directly at the device's pixel density.
    lines = []
    for y in range(ink.height()):
        row = base_pixels[y * ink.width() * 4:(y + 1) * ink.width() * 4]
        if not any(row[3::4]):
            continue
        if not lines or lines[-1][-1] < y - 1:
            lines.append([])
        lines[-1].append(y)
    assert len(lines) == 2
    for row_indices in lines:
        hues = set()
        for portion in (.1, .3, .5, .7, .9):
            y = row_indices[round((len(row_indices) - 1) * portion)]
            # A crisp overlap avoids unstable RGB from nearly transparent pixels.
            x = max(range(ink.width()), key=lambda x: min(
                ink.pixelColor(x, y).alpha(), stroke.pixelColor(x, y).alpha()))
            fill, rim = ink.pixelColor(x, y), stroke.pixelColor(x, y)
            assert min(fill.alpha(), rim.alpha()) > 36
            hue_a, hue_b = fill.hsvHue(), rim.hsvHue()
            delta = hue_distance(hue_a, hue_b)
            if portion in (.1, .9):
                endpoint = QColor(palette[0 if portion == .1 else 1])
                assert hue_distance(hue_a, endpoint.hsvHue()) < 24, (
                    f"Wrong song palette at {portion:.0%}: {fill.name()} vs {endpoint.name()}")
            assert hue_b >= 0 and delta <= 14, (
                f"Gradient at {portion:.0%} uses {fill.name()}, but its edge is {rim.name()}"
                f" (hue difference {delta} degrees)")
            hues.add(hue_b)
            if dark:
                assert rim.value() + 6 < fill.value(), (fill.name(), rim.name())
            else:
                assert rim.value() > fill.value() + 6, (fill.name(), rim.name())
        assert len(hues) >= 4, "Both language lines need a continuous stroke gradient"
    return edged


def exercise(window, dark):
    palettes = (("#e81821", "#1a33ec"), ("#19d6dd", "#d6c91d")) if dark else (
        ("#75101a", "#0d1d72"), ("#0e666c", "#6c6310"))
    song = window.overlay.engine.song
    window._live_text_colors = lambda: tuple(QColor(v) for v in palettes[song.song_id - 1])
    window.set_pair("O O O", "日目回", cue=(1, 0))
    window.apply_geometry()
    old_frame = check_layers(window, dark, palettes[0])
    song.song_id = 2
    window.set_pair("O O 8", "回目日", cue=(2, 0))
    assert window._anim_active
    current_frame = check_layers(window, dark, palettes[1])
    window._old_strip_key = window._old_strip = None  # DPR/palette invalidation mid-push.
    assert check_layers(window, dark, palettes[0], old=True) == old_frame
    assert current_frame != old_frame


def main():
    app = QApplication([])
    font = QFontDatabase.addApplicationFont(str(ROOT / "nf/assets/fonts/NotoSansSC.ttf"))
    assert font >= 0
    for key, value in {"window.font_family": QFontDatabase.applicationFontFamilies(font)[0],
                       "lyric.size": 44, "lyric.scale": 1., "lyric.trans_scale": .8,
                       "lyric.width": 340, "lyric.follow": False, "window.animations_off": False}.items():
        CONFIG.set(key, value, save=False)
    for dark in (True, False):
        window = LyricWindow(SimpleNamespace(engine=SimpleNamespace(
            song=SimpleNamespace(song_id=1)), _expand_anim=False))
        try:
            exercise(window, dark)
        finally:
            window._background_contrast.close()
            window.close()
    print("PASS two language lines, five gradient positions, both contrast modes, old/new songs and alpha")
    app.quit()


if __name__ == "__main__":
    main()
