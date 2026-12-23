"""End-to-end Qt checks for independent lyrics and the settings that affect them."""
import os
import sys
import tempfile
import time
from pathlib import Path
from statistics import median
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
temporary = tempfile.TemporaryDirectory()
os.environ["NETEASEFLIGHT_HOME"] = temporary.name
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFontDatabase, QImage, QPainter
from PySide6.QtWidgets import QApplication
from nf.config import CONFIG
from nf.ui.lyric_window import LyricWindow
from nf.ui.overlay import Overlay
from nf.ui.sync_engine import Snapshot, State, SyncEngine


def frame(lyric, *, direct=False, background=Qt.transparent):
    dpr = lyric.devicePixelRatioF()
    image = QImage(round(lyric.width() * dpr), round(lyric.height() * dpr),
                   QImage.Format_RGBA8888_Premultiplied)
    image.setDevicePixelRatio(dpr)
    image.fill(background)
    with QPainter(image) as painter:
        painter.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform)
        (lyric._paint_uncached if direct else lyric._paint)(painter)
    return image


def ink(image, *, left_portion=1.):
    alpha = bytes(image.constBits())[3::4]
    width = image.width()
    limit = round(width * left_portion)
    rows = [alpha[start:start+limit] for start in range(0, len(alpha), width)]
    peaks = [max(row) for row in rows]
    visible = [i for i, peak in enumerate(peaks) if peak > 8]
    return (min(visible), max(visible)) if visible else None, max(peaks), sum(map(sum, rows))


def update_settings(win, **settings):
    for key, value in settings.items():
        CONFIG.set(key, value, save=False)
    win.apply_config()


def check_colors(win, lyric):
    update_settings(win, **{"lyric.color_mode": "custom", "lyric.color": "#22aa66",
                            "lyric.gradient": False})
    assert lyric.text_colors() == (QColor("#22aa66"), QColor("#22aa66"))
    base = frame(lyric)
    update_settings(win, **{"lyric.color": ""})
    assert lyric.text_colors() == (QColor("#ffffff"), QColor("#ffffff"))
    assert frame(lyric) != base
    previous = frame(lyric)
    update_settings(win, **{"window.text_color": "#1199cc"})
    assert lyric.text_colors() == (QColor("#1199cc"), QColor("#1199cc"))
    assert frame(lyric) != previous, "Applying a new fallback color left the current lyric stale"
    update_settings(win, **{"lyric.color": "#22aa66", "lyric.gradient": True})
    dark, light = lyric.text_colors()
    assert abs(dark.hue() - QColor("#22aa66").hue()) <= 2 and dark.lightness() < light.lightness()
    update_settings(win, **{"lyric.color_mode": "bar"})
    bright_ends = []
    for strength in (.2, .7):
        update_settings(win, **{"window.gradient_strength": strength})
        colors = lyric.text_colors()
        palette = win._island_cache()
        assert colors == (palette["bar_color"], palette["bar_color2"])
        bright_ends.append(colors[1].lightness())
    assert bright_ends[1] > bright_ends[0]


def check_scroll(win, lyric):
    lyric.clear()
    lyric.set_pair("Round trip across the entire old sentence", "这是上一句", cue=(1, 0))
    lyric.apply_geometry(snap_follow=True)
    original = frame(lyric)
    geometry = lyric.geometry()
    # A wide outgoing line is the only ink on the left of this fixed viewport.
    initial_ink = ink(original, left_portion=.32)
    assert initial_ink[0] is not None and initial_ink[1] == 255
    old_strip = lyric._text_strip().cacheKey()
    clock = [10.]
    samples = []
    paint_ms = []
    with patch("nf.ui.motion.now", side_effect=lambda: clock[0]):
        lyric.set_pair("New", "新句", cue=(1, 1))
        duration = lyric._anim_ms / 1000
        new_strip = lyric._text_strip().cacheKey()
        assert lyric._anim_active and frame(lyric) == original
        for i in range(41):
            clock[0] = 10. + duration * i / 40
            lyric.tick()
            start = time.perf_counter()
            image = frame(lyric)
            paint_ms.append((time.perf_counter() - start) * 1000)
            assert lyric.geometry() == geometry
            assert lyric._text_strip().cacheKey() == new_strip
            bounds, peak, _ = ink(image, left_portion=.32)
            samples.append((bounds, peak))
            full, _, total = ink(image)
            assert full is not None and lyric.y() + full[0] / image.devicePixelRatio() >= win.y() + win.height() + 3
            if i in (0, 12, 39):
                # Direct vector rendering and filtered bitmaps may differ on
                # antialiased edges, but must put the same mass on the same rows.
                direct, _, direct_total = ink(frame(lyric, direct=True))
                assert direct is not None
                assert max(abs(a-b) for a, b in zip(full, direct)) <= 2
                assert abs(total - direct_total) <= .12 * direct_total
        clock[0] += .01
        lyric.tick()
    assert not lyric._anim_active and not lyric._old1 and not lyric._old2
    assert new_strip != old_strip and frame(lyric) == image
    assert samples[0][1] == 255 and samples[-1][1] == 0
    assert len({peak for _, peak in samples if 0 < peak < 255}) >= 5
    assert all(b[1] <= a[1] + 2 for a, b in zip(samples, samples[1:]))
    assert min(bounds[0] for bounds, peak in samples if peak > 30) < initial_ink[0][0]
    assert median(paint_ms) < 8.33, paint_ms
    print(f"Stable viewport, fading upward motion, cached/direct match; median draw {median(paint_ms):.3f} ms")


def main():
    app = QApplication([])
    face = QFontDatabase.addApplicationFont(str(ROOT / "nf/assets/fonts/NotoSansSC.ttf"))
    assert face >= 0
    family = QFontDatabase.applicationFontFamilies(face)[0]
    assert not CONFIG.get("lyric.enabled", False)
    for key, value in {
        "window.style": "island", "window.blank_when_idle": False, "window.text_color": "#ffffff",
        "window.color_from_cover": False, "window.font_family": family, "window.anim_scale": 1.,
        "window.animations_off": False, "behavior.hide_when_fullscreen": False,
        "lyric.enabled": True, "lyric.follow": True, "lyric.width": 420, "lyric.gap": 6,
        "lyric.size": 26, "lyric.scale": 1., "lyric.pad_y": 14, "lyric.anim_ms": 400,
    }.items():
        CONFIG.set(key, value, save=False)

    snapshot = Snapshot()
    snapshot.state = State.READY
    snapshot.is_playing = True
    snapshot.song_id, snapshot.name = 1, "Test"
    snapshot.index, snapshot.position = 0, 1.
    snapshot.lines = [(0., "First line"), (5., "Next line")]
    snapshot.trans = [(0., "第一句")]
    engine = SyncEngine()
    engine.snapshot = lambda: snapshot
    engine.poll = lambda: False
    win = Overlay(engine)
    try:
        win._snap = snapshot
        win.show()
        win._sync_lyric_window()
        lyric = win._lyric_win
        assert isinstance(lyric, LyricWindow) and lyric.isWindow() and lyric.isVisible()
        assert lyric.current_pair() == ("First line", "第一句")
        snapshot.trans = []
        assert lyric.current_pair() == ("First line", "Next line")
        image = frame(lyric)
        alpha = bytes(image.constBits())[3::4]
        assert alpha.count(0) > len(alpha) * .65 and max(alpha) == 255
        check_colors(win, lyric)
        assert lyric._font(26).family() == family
        sizes = []
        for size in (16, 30, 48):
            update_settings(win, **{"lyric.size": size})
            assert lyric.line_px() == size
            lyric.settle()
            bounds, _, _ = ink(frame(lyric))
            sizes.append(bounds[1] - bounds[0])
        assert sizes[0] < sizes[1] < sizes[2], sizes

        update_settings(win, **{"lyric.size": 26})
        area = win.screen().availableGeometry()
        win.move(area.center().x() - win.width() // 2, area.y() + 24)
        lyric.apply_geometry(snap_follow=True)
        start = lyric.pos()
        win.move(win.x() + 16, win.y() + 12)
        lyric.apply_geometry()
        assert lyric._follow_timer.isActive()
        at = lyric._follow_at
        with patch("nf.ui.motion.now") as now:
            now.return_value = at + .016
            lyric._follow_step()
            assert lyric.pos() != start and lyric._follow_timer.isActive()
            for tick in range(2, 26):
                now.return_value = at + .016 * tick
                lyric._follow_step()
        assert not lyric._follow_timer.isActive()
        destination = win.frameGeometry()
        assert lyric.y() == destination.y() + destination.height() + 6
        assert abs(lyric.geometry().center().x() - destination.center().x()) <= 1
        check_scroll(win, lyric)

        # The inside edge darkens pale text against white while keeping the
        # background, the saved palette and the original foreground intact.
        update_settings(win, **{"lyric.color_mode": "custom", "lyric.color": "#7ac8e9",
                                "lyric.gradient": False})
        lyric.settle()
        plain = frame(lyric, background=Qt.white)
        strip = lyric._text_strip().cacheKey()
        lyric._background_contrast._changed(-1.)
        outlined = frame(lyric, background=Qt.white)
        assert plain != outlined and lyric._text_strip().cacheKey() == strip
        assert lyric.text_colors() == (QColor("#7ac8e9"), QColor("#7ac8e9"))
        a, b = bytes(plain.constBits()), bytes(outlined.constBits())
        white = bytes((255, 255, 255))
        assert all(b[i:i+3] == white for i in range(0, len(a), 4) if a[i:i+3] == white)
        assert any(a[i:i+3] != white and all(a[i+j] - b[i+j] > 8 for j in range(3))
                   for i in range(0, len(a), 4))

        x, y = area.left() + 32, area.top() + 96
        update_settings(win, **{"lyric.follow": False, "lyric.x": x, "lyric.y": y})
        win.move(win.x() + 20, win.y())
        lyric.check_follow_position()
        assert (lyric.x(), lyric.y()) == (x, y)
        update_settings(win, **{"lyric.enabled": False})
        assert not lyric.isVisible()
        print("PASS independent lyrics, translation, transparent background, gradient, font, outline, follow and visibility")
    finally:
        win.release_resources()
        win.close()
        app.quit()


if __name__ == "__main__":
    main()
