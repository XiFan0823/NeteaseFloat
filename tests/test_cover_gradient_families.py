"""Check cover fidelity in the compact audio bars and the detached lyric window."""
from unittest.mock import patch

from test_cover_gradient_fidelity import (
    QApplication, CONFIG, LyricWindow, Overlay, SyncEngine, displayed_pair, lightness, select_cover,
)
from PySide6.QtGui import QColor


def hue_distance(color, swatch):
    difference = abs(color.hsvHueF() - QColor(swatch).hsvHueF()) * 360
    return min(difference, 360 - difference)


def rgb_distance(a, b):
    return max(abs(x - y) for x, y in zip(a.getRgb()[:3], b.getRgb()[:3]))


def check_two_inks(overlay, lyric):
    covers = [
        ("blue/gold", "#2052bd", "#eac039"),
        ("purple/cyan", "#853bb8", "#27bcb7"),
        ("red/orange", "#bf2947", "#f88c19"),
    ]
    for i, (label, primary, secondary) in enumerate(covers):
        select_cover(overlay, i + 1, (60, primary), (36, secondary), (4, "#f3f3f3"))
        anchor, other = displayed_pair(overlay, lyric, 0)
        assert anchor == other == overlay._colors()[1]
        low = displayed_pair(overlay, lyric, .02)
        normal = displayed_pair(overlay, lyric, .65)
        names = [c.name() for c in normal]
        # The two ends may be reordered to keep a consistent lightness direction.
        error = min(max(hue_distance(a, primary), hue_distance(b, secondary))
                    for a, b in (normal, normal[::-1]))
        assert error < 22 and min(c.hsvSaturationF() for c in normal) > .27, (
            label, "large colour region missing from the gradient", names)
        assert max(rgb_distance(color, anchor) for color in low) < 35, (
            label, "switching on a near-zero gradient caused a jump", [c.name() for c in low])
        assert rgb_distance(*low) < rgb_distance(*normal) * .32
        print(label, names)


def check_single_inks(overlay, lyric):
    for i, swatch in enumerate(("#0c5b97", "#4a0977", "#16878b", "#51844a",
                                "#d82f48", "#de8128", "#caa635")):
        select_cover(overlay, 20 + i, (100, swatch))
        spans = []
        for strength in (.15, .65, .85):
            pair = displayed_pair(overlay, lyric, strength)
            assert all(hue_distance(c, swatch) < 14 for c in pair), (swatch, pair)
            assert min(c.hsvSaturationF() for c in pair) > .25
            spans.append(abs(lightness(pair[1]) - lightness(pair[0])))
        assert spans[0] < spans[1] and spans[1] <= spans[2] + .5, (swatch, spans)
        if swatch == "#d82f48":
            # Previous default at this exact swatch / slider position was 9.6 L*.
            # Honour the requested small increase without washing a red into pink.
            assert 9.7 < spans[1] < 15.0, ("red single-colour span", spans[1])


def check_secondary_area(overlay, lyric):
    for primary, secondary in (("#2052bd", "#eac039"), ("#853bb8", "#27bcb7"),
                               ("#bf2947", "#f88c19")):
        stops = []
        for percent in (4, 12, 18, 20, 22, 24, 26, 28, 32, 36):
            select_cover(overlay, 100 + percent, (100 - percent, primary), (percent, secondary))
            stops.append(displayed_pair(overlay, lyric, .65)[1])
        assert hue_distance(stops[0], primary) < 14, "Small decoration took over"
        assert hue_distance(stops[-1], secondary) < 22, "Large secondary area was lost"
        total = rgb_distance(stops[0], stops[-1])
        assert any(.15 * total < rgb_distance(stops[0], c) < .85 * total for c in stops[1:-1]), (
            "Secondary colour appeared at full strength", primary, secondary)
        # An extra 2% around the crossover should not flip almost the whole ramp.
        for a, b in zip(stops[2:7], stops[3:8]):
            assert rgb_distance(a, b) < .80 * total, (
                "Abrupt jump around secondary threshold", primary, a.name(), b.name(), total)


def check_quiet_covers(overlay, lyric):
    neutral_lightness = []
    for i, grey in enumerate(("#000000", "#454545", "#8a8a8a", "#ffffff")):
        select_cover(overlay, 40 + i, (100, grey))
        pair = displayed_pair(overlay, lyric, .65)
        assert max(c.hsvSaturationF() for c in pair) < .04, (grey, [c.name() for c in pair])
        assert lightness(pair[1]) > lightness(pair[0]) + 2
        neutral_lightness.append(tuple(map(lightness, pair)))
    for darker, lighter in zip(neutral_lightness, neutral_lightness[1:]):
        assert all(y - x > 1.0 for x, y in zip(darker, lighter)), (
            "Different grey covers received indistinguishable brightness", neutral_lightness)
    for i, (swatch, detail) in enumerate((("#6e9fa1", "#c2724c"), ("#c7b9d9", "#f25127"))):
        select_cover(overlay, 50 + i, (94, swatch), (3, detail), (3, "#6b6968"))
        pair = displayed_pair(overlay, lyric, .65)
        assert all(hue_distance(c, swatch) < 24 for c in pair), (
            "small accent displaced a major colour", swatch, [c.name() for c in pair])
        assert max(c.hsvSaturationF() for c in pair) < .58, (swatch, [c.name() for c in pair])


def check_cover_highlights(overlay, lyric):
    # Same blue ink and neutral backdrop. Vary only the last 12% of the image.
    blue = "#10b0f4"
    body = ((34, blue), (24, "#05060a"), (15, "#fafafa"),
            (10, "#9096a1"), (5, "#343b49"))
    details = {
        "flat": ((12, blue),),
        "paper": ((12, "#ffffff"),),
        "tiny mark": ((10, blue), (2, "#c1ebfc")),
        "ice-blue highlights": ((5, "#6ccef8"), (4, "#8dd9f9"), (3, "#c1ebfc")),
    }
    pairs = {}
    for i, (label, pixels) in enumerate(details.items()):
        select_cover(overlay, 200 + i, *body, *pixels)
        pairs[label] = displayed_pair(overlay, lyric, .65)
    dark, light = pairs["ice-blue highlights"]
    assert max(hue_distance(c, blue) for c in (dark, light)) < 15
    highlight_span = lightness(light) - lightness(dark)
    for label in ("flat", "paper", "tiny mark"):
        control_dark, control_light = pairs[label]
        summary = (label, control_light.name(), light.name())
        assert rgb_distance(pairs["flat"][1], control_light) < 16, summary
        assert control_light.hsvSaturationF() - light.hsvSaturationF() >= .12, summary
        assert lightness(light) - lightness(control_light) >= 2.0, summary
        assert highlight_span > lightness(control_light) - lightness(control_dark), summary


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
        check_two_inks(overlay, lyric)
        check_single_inks(overlay, lyric)
        check_secondary_area(overlay, lyric)
        check_quiet_covers(overlay, lyric)
        check_cover_highlights(overlay, lyric)
        print("PASS two major colours, seven hues, soft intensity, neutral/pastel, tonal highlights and both views")
    finally:
        lyric._background_contrast.close()
        lyric.close()
        overlay.release_resources()
        overlay.close()
        engine.close()
        app.processEvents()


if __name__ == "__main__":
    main()
