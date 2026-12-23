"""Regression checks for the expanded panel's text handoff."""
import math
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

home = tempfile.TemporaryDirectory(prefix="nf-panel-handoff-")
os.environ["NETEASEFLIGHT_HOME"] = home.name
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PySide6.QtCore import QPointF, QRect, Qt
from PySide6.QtGui import QCursor, QImage, QPainter
from PySide6.QtWidgets import QApplication, QWidget

from nf.ui.quick_panel import BTN_NAMES, QuickPanel


SIDE_INK = (174, 176, 180)
WHITE_INK = (255, 255, 255)
ARTIST_INK = (174, 178, 185)


class FakeOverlay(QWidget):
    def __init__(self):
        super().__init__()
        self.engine = SimpleNamespace(
            snapshot=lambda: SimpleNamespace(name="测试歌曲", artist="歌手", index=-1,
                                             lines=[], song_id=1, is_playing=True),
            cover=None)


def text_image(panel):
    image = QImage(1100, 500, QImage.Format_ARGB32_Premultiplied)
    image.fill(Qt.transparent)
    painter = QPainter(image)
    panel._paint_text(painter)
    painter.end()
    return image


def panel_contents(panel):
    image = QImage(1096, 500, QImage.Format_ARGB32_Premultiplied)
    image.fill(Qt.transparent)
    with QPainter(image) as painter:
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setRenderHint(QPainter.SmoothPixmapTransform)
        panel._paint_contents(painter)
    return image


def close_color(rgb, expected, tolerance=2):
    return max(abs(actual - target) for actual, target in zip(rgb, expected)) <= tolerance


def icon_ink(image, region, expected):
    points = []
    visible = opaque_core = halo = 0
    for y in range(region.top(), region.bottom() + 1):
        for x in range(region.left(), region.right() + 1):
            rgba = image.pixelColor(x, y).getRgb()
            rgb, alpha = rgba[:3], rgba[3]
            if alpha > 40:
                assert max(rgb) - min(rgb) <= 16, rgba
                visible += 1
                opaque_core += alpha == 255 and close_color(rgb, expected)
            halo += 6 <= alpha <= 20 and min(rgb) >= 235
            if alpha > 127:
                points.append((x, y))
    assert points, region
    xs, ys = zip(*points)
    bounds = QRect(min(xs), min(ys), max(xs) - min(xs) + 1, max(ys) - min(ys) + 1)
    return bounds, opaque_core / visible, halo


def panel_snapshot(panel, width, height, dpr=1.0):
    panel.resize(width, height)
    panel._content_snapshot = True
    image = QImage(math.ceil(width * dpr), math.ceil(height * dpr),
                   QImage.Format_ARGB32_Premultiplied)
    image.setDevicePixelRatio(dpr)
    image.fill(Qt.transparent)
    try:
        panel.render(image)
    finally:
        panel._content_snapshot = False
    return image


def check_long_text(panel):
    long_text = "Ray (Cosmic Princess Kaguya!) 雾中的超长曲名测试 " * 3
    panel._snap = SimpleNamespace(name=long_text, artist=long_text,
                                  song_id=1, is_playing=False, duration=100.0,
                                  position=25.0)
    text = text_image(panel)
    contents = panel_contents(panel)
    text_columns = [x for x in range(220, 1096)
                    if any(text.pixelColor(x, y).alpha() > 127 for y in range(66, 190))]
    bar_columns = [x for x in range(950, 1096)
                   if any(contents.pixelColor(x, y).alpha() > 127
                          for y in range(88, 133))]
    assert text_columns and text_columns[-1] >= 860, "fixture did not fill the title area"
    assert bar_columns and bar_columns[0] - text_columns[-1] >= 12, (text_columns[-1], bar_columns[:1])


def check_scaled_hit_targets(panel):
    for width, height in ((780, 261), (510, 277)):
        image = panel_snapshot(panel, width, height)

        # One window has horizontal padding; the other has vertical padding.
        # Locate each glyph in the raster and hit-test the same window point.
        k = min(width / 1096, height / 500)
        x0 = (width - 1096 * k) / 2
        y0 = (height - 500 * k) / 2
        icon_top, icon_bottom = (round(y0 + y * k) for y in (337, 447))
        for i, name in enumerate(BTN_NAMES):
            left, right = (round(x0 + x * k) for x in (i * 219.2, (i + 1) * 219.2))
            tone = SIDE_INK if name in ('netease', 'settings') else WHITE_INK
            icon, _, _ = icon_ink(image, QRect(left, icon_top, right - left, icon_bottom - icon_top), tone)
            assert panel._hit(QPointF(icon.center())) == name, (width, height, name, icon)

        # Sample the solid fill and the lighter unfilled track in their drawn row.
        track_y = round(y0 + 270.5 * k)
        for ratio in (.10, .75):
            track_x = round(x0 + (157 + 762 * ratio) * k)
            alpha = image.pixelColor(track_x, track_y).alpha()
            assert (alpha == 255 if ratio < .25 else 0 < alpha < 200), (width, height, ratio, alpha)
            assert panel._hit_bar(QPointF(track_x, track_y)), (width, height, ratio)
            assert not panel._hit_bar(QPointF(track_x, track_y + 28 * k)), (width, height, ratio)
            panel._seek_to(track_x)
            assert abs(panel._seek_ms - ratio * 100_000) <= 150, (width, height, ratio, panel._seek_ms)
            panel._seek_ms = None


def check_native_icons(panel):
    for dpr in (1.0, 1.25, 1.5):
        for playing in (False, True):
            panel._snap.is_playing = playing
            image = panel_snapshot(panel, 390, 178, dpr)
            bounds = {}
            for name, hitbox in panel._buttons.items():
                area = hitbox.translated(panel._ox, panel._oy).adjusted(-2, -2, 2, 2)
                left, top = math.floor(area.left() * dpr), math.floor(area.top() * dpr)
                right, bottom = math.ceil(area.right() * dpr), math.ceil(area.bottom() * dpr)
                side = name in ('netease', 'settings')
                tone = SIDE_INK if side else WHITE_INK
                bounds[name], solid, halo = icon_ink(image, QRect(left, top, right - left, bottom - top), tone)
                # Glow may spread beyond the controls, but the small raster
                # still needs plenty of fully opaque core pixels in each tint.
                min_solid = .39 if side else .68
                assert solid >= min_solid, (dpr, name, solid)
                assert (halo == 0 if side else halo >= 30), (dpr, name, halo)
            logo, gear = bounds['netease'], bounds['settings']
            assert abs(logo.width() - gear.width()) <= math.ceil(2 * dpr), (dpr, logo, gear)
            assert abs(logo.height() - gear.height()) <= 2, (dpr, logo, gear)

    idle = panel_snapshot(panel, 390, 178)
    panel._hover = ''
    panel._hover_p = 0.0
    panel._anim_timer.stop()
    gear = panel._buttons['settings'].translated(panel._ox, panel._oy)
    with patch.object(QCursor, 'pos', return_value=panel.mapToGlobal(gear.center().toPoint())):
        panel._poll_cursor()
    assert panel._hover == 'settings' and panel._anim_timer.isActive(), 'button hover did not schedule frames'
    # At the start of a hover the icon has not scaled yet. Its fill and
    # every antialiased edge must therefore be identical to the idle frame.
    assert panel_snapshot(panel, 390, 178) == idle, 'button dimmed at the start of hover'
    panel._anim_timer.stop()
    panel._hover = ''


def check_header_halo(panel):
    panel._k = 1.0
    panel._snap = SimpleNamespace(name='ECHO ECHO 75', artist='ECHO ECHO 75', index=-1)
    panel._text_glow_cache.clear()
    with patch.object(panel, '_paint_text_glow', return_value=None):
        glyph_only = text_image(panel)
    illuminated = text_image(panel)

    core = [[], []]
    halo = []
    for y in range(60, 220):
        for x in range(225, 970):
            rgba = glyph_only.pixelColor(x, y).getRgb()
            alpha = rgba[3]
            color = rgba[:3]
            if alpha == 255:
                for i, expected in enumerate((WHITE_INK, ARTIST_INK)):
                    if close_color(color, expected):
                        core[i].append((x, y))
                        assert illuminated.pixel(x, y) == glyph_only.pixel(x, y), (x, y)
            elif alpha == 0:
                glow_alpha = illuminated.pixelColor(x, y).alpha()
                if glow_alpha:
                    halo.append((y, glow_alpha))
    assert all(core), 'both lines need solid glyph interiors'
    ranges = [(min(y for _, y in line), max(y for _, y in line)) for line in core]
    (top, title_base), (sub_top, sub_base) = ranges
    assert title_base < sub_top and title_base - top > sub_base - sub_top + 3, ranges
    midpoint = (title_base + sub_top) / 2
    title_halo = [alpha for y, alpha in halo if y <= midpoint]
    sub_halo = [alpha for y, alpha in halo if y > midpoint]
    assert len(title_halo) > 50 and len(sub_halo) > 50, 'both rows need visible pixels beyond their glyphs'
    assert 0 < max(sub_halo) <= 26 and max(sub_halo) < max(title_halo) <= 51

    def mask_keys():
        return {key: pixmap.cacheKey() for key, (pixmap, _) in panel._text_glow_cache.items()}

    masks = mask_keys()
    assert len(masks) == 2
    assert text_image(panel) == illuminated and mask_keys() == masks, 'unchanged text rebuilt the halo'
    for index in range(20):
        panel._snap.name = f'{index} ECHO ECHO'
        text_image(panel)
        assert 0 < len(panel._text_glow_cache) <= 8


def main():
    app = QApplication([])
    overlay = FakeOverlay()
    panel = QuickPanel(overlay)
    panel._k = 1.0
    panel.refresh()
    before = text_image(panel)
    panel.begin(1100, 500)
    assert panel._open_fade == 1.0, "text must remain visible at snapshot handoff"
    after = text_image(panel)
    assert before == after, "opening the live panel must not dim its text"
    panel._snap = SimpleNamespace(name="测试歌曲", artist="另一位歌手",
                                  index=-1, lines=[], song_id=1, is_playing=True)
    changed = text_image(panel)
    assert before.copy(0, 0, 1100, 132) == changed.copy(0, 0, 1100, 132), \
        "changing the lyric/artist must not dim the title"

    panel._snap = SimpleNamespace(name="WHITE TITLE", artist="White Artist",
                                  song_id=1, is_playing=False, duration=100.0,
                                  position=25.0)
    overlay._liquid_glass_active = lambda: True
    overlay._glass_dark_ink = lambda: False
    light_ink = panel_contents(panel)
    overlay._glass_dark_ink = lambda: True
    assert panel_contents(panel) == light_ink, "background changed the panel foreground"
    fill = light_ink.pixelColor(240, 270)
    track = light_ink.pixelColor(780, 270)
    assert fill.getRgb() == (255, 255, 255, 255), fill.getRgb()
    assert track.red() == track.green() == track.blue() == 255 and 0 < track.alpha() < 200
    logo, _, _ = icon_ink(light_ink, QRect(58, 343, 96, 100), SIDE_INK)
    gear, _, _ = icon_ink(light_ink, QRect(940, 343, 100, 100), SIDE_INK)
    assert abs(logo.height() - gear.height()) <= 2 and abs(logo.width() - gear.width()) <= 7, (logo, gear)
    assert light_ink.pixelColor(logo.topLeft()).alpha() < 128, "logo retained its background"
    check_long_text(panel)
    check_scaled_hit_targets(panel)
    check_native_icons(panel)
    check_header_halo(panel)

    # The panel uses media time even if the lyrics have an offset. If a new
    # track is already published, the last frame keeps the old snapshot time.
    snap = SimpleNamespace(song_id=1, position=14.0, raw_position=13.0,
                           is_playing=False, duration=160.0)
    state = {"song": 1, "position": 12.0}
    overlay.engine.snapshot = lambda: snap
    overlay.engine.raw_position = lambda expected_song_id: (
        state["position"] if expected_song_id == state["song"] else None)
    overlay.engine.position = lambda: 14.0
    panel.refresh()
    assert panel._pos_ms() == 12_000

    pending = []
    def enqueue(callback, **kwargs):
        pending.append(callback)
        return True
    overlay.engine._commands = SimpleNamespace(submit=enqueue)
    overlay.engine.begin_panel_seek = lambda sid, title, artist: sid
    overlay.engine.panel_seek_current = lambda sid: sid == state["song"]
    panel._seek_ms = 11_400
    panel._commit_seek()
    assert panel._pos_ms() == 11_400, "unconfirmed seek preview was discarded"
    state["position"] = 11.4
    assert panel._pos_ms() == 11_400 and panel._seek_hold is None

    panel._seek_ms = 100_000
    panel._commit_seek()
    state.update(song=2, position=3.0)
    with patch('nf.ncm_console.console') as console:
        pending[-1]()
        console.assert_not_called()
    assert panel._pos_ms() == 13_000, "old seek leaked into another track or used its clock"
    snap = SimpleNamespace(song_id=2, position=9.0, raw_position=3.0,
                           is_playing=False, duration=160.0)
    panel.refresh()
    assert panel._pos_ms() == 3_000 and panel._seek_hold is None
    panel.end()
    panel.close()
    overlay.close()
    app.quit()
    print("panel text halos, gray/white icon cores, hover, long title, scaled hits and seek isolation OK")


if __name__ == "__main__":
    main()
