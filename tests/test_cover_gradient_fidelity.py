"""Exercise the colours actually passed to the compact bars and detached lyrics."""
import os
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
temporary = tempfile.TemporaryDirectory()
os.environ["NETEASEFLIGHT_HOME"] = temporary.name
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication
from nf.config import CONFIG
from nf.netease import SongInfo
from nf.ui.colors import contrast_with_black
from nf.ui.lyric_window import LyricWindow
from nf.ui.overlay import Overlay
from nf.ui.sync_engine import SyncEngine
from test_cover_hue_regression import stripes


def select_cover(overlay, song_id, *parts):
    overlay.engine.song = SongInfo(song_id=song_id, name=f"Cover {song_id}")
    overlay.engine.cover = stripes(*parts)
    overlay._snap = overlay.engine.snapshot()
    overlay._colors()
    deadline = time.monotonic() + 3
    while overlay._palette_busy is not None:
        assert time.monotonic() < deadline, "Palette worker did not finish"
        overlay._apply_palette_result()
        time.sleep(.005)


def displayed_pair(overlay, lyric, strength):
    CONFIG.set("window.gradient_strength", strength, save=False)
    island = overlay._island_cache()
    bars = island["bar_color"], island["bar_color2"]
    assert bars == lyric._live_text_colors(), "Bars and lyrics disagree for the same cover"
    return bars


def lightness(color):
    luminance = (contrast_with_black(color) - 1) * .05
    return 116 * luminance ** (1 / 3) - 16


def main():
    app = QApplication.instance() or QApplication([])
    CONFIG.set("window.style", "island", save=False)
    CONFIG.set("window.color_from_cover", True, save=False)
    CONFIG.set("lyric.color_mode", "bar", save=False)
    engine = SyncEngine()
    engine.poll = lambda: False
    engine._nstate = False
    with patch.object(Overlay, "_ensure_spectrum"):
        overlay = Overlay(engine)
    for timer in (overlay._poll_timer, overlay._ui_timer, overlay._island_timer):
        timer.stop()
    lyric = LyricWindow(overlay)
    try:
        select_cover(overlay, 1, (47, "#101013"), (17, "#6c6970"),
                     (22, "#850c27"), (14, "#e81a45"))
        accent = overlay._colors()[1]
        assert displayed_pair(overlay, lyric, 0) == (accent, accent)
        spans = []
        for strength in (.15, .62, .85):
            pair = displayed_pair(overlay, lyric, strength)
            for color in pair:
                hue_error = abs((color.hsvHueF() * 360 - 347 + 180) % 360 - 180)
                assert hue_error < 14, ("Lost the cover's crimson hue", color.name())
                assert color.hsvSaturationF() >= .45, (
                    "Crimson cover washed out to pale pink", strength, color.name())
            assert contrast_with_black(pair[0]) >= 4.45
            spans.append(lightness(pair[1]) - lightness(pair[0]))
        assert 0 < spans[0] < spans[1] and spans[1] <= spans[2] + .5, spans
        assert spans[1] > 7, ("Cover colour survived but gradient disappeared", spans)

        select_cover(overlay, 2, (60, "#ecd8de"), (40, "#d7a6b9"))
        pastel = displayed_pair(overlay, lyric, .62)
        assert max(c.hsvSaturationF() for c in pastel) < .55, "Pastel pink gained a vivid red"
        select_cover(overlay, 3, (69, "#d6d6d6"), (28, "#ededed"), (3, "#cc264d"))
        neutral = displayed_pair(overlay, lyric, .62)
        assert max(c.hsvSaturationF() for c in neutral) < .45, "A tiny red logo dominated"
        # A single vivid hue lacks a second usable colour bucket. The bars and
        # lyrics should still retain its hue when they use the accent fallback.
        select_cover(overlay, 4, (68, "#010101"), (32, "#ce0407"))
        solo = displayed_pair(overlay, lyric, .62)
        assert all(c.red() > c.green() and c.hsvSaturationF() >= .45 for c in solo)
        assert lightness(solo[1]) > lightness(solo[0]) + 3
        print("PASS cover-driven crimson, controllable span, pale/neutral covers and matching bars/lyrics")
    finally:
        lyric._background_contrast.close()
        lyric.close()
        overlay.release_resources()
        overlay.close()
        engine.close()
        app.processEvents()


if __name__ == "__main__":
    main()
