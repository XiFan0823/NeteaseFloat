"""Keep real neutral or pastel artwork distinct from unusable imagery."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from nf.ui.colors import cover_colors, neutral_cover_palette, contrast_with_black
from test_cover_hue_regression import stripes, near_hue


def palette(*parts):
    data = stripes(*parts)
    result = cover_colors(data) or neutral_cover_palette(data)
    assert result is not None
    assert all(contrast_with_black(c) >= 4.98 for c in result)
    return result


def main():
    levels = []
    for tone in ("#000000", "#777777", "#ffffff"):
        text, accent = palette((100, tone))
        assert text.hsvSaturation() == accent.hsvSaturation() == 0
        levels.append(accent.value())
    assert levels == sorted(set(levels)), levels
    for ink in ("#f02030", "#1090e0"):
        assert palette((97, "#ffffff"), (3, ink))[1].hsvSaturationF() < .03
        assert palette((97, "#555555"), (3, ink))[1].hsvSaturationF() < .03
    # A neutral bucket is never a representative of the red hue family.
    red = palette((75, "#777777"), (25, "#c62022"))[1]
    near_hue(red, 0, 4)
    assert red.hsvSaturationF() >= .65
    for parts, hue in [(((72, "#deeeeb"), (28, "#f4d3e6")), 169),
                       (((72, "#f4d3e6"), (28, "#deeeeb")), 325)]:
        pastel = palette(*parts)[1]
        near_hue(pastel, hue, 9)
        assert .035 < pastel.hsvSaturationF() < .19
    near_hue(palette((100, "#04051a"))[1], 237, 4)
    for bad in (b"", b"invalid", stripes((100, "#00000000"))):
        assert cover_colors(bad) is None
        assert neutral_cover_palette(bad) is None
    for color in ("#ffffff", "#080808"):
        assert cover_colors(stripes((100, color))) is None
    print("PASS greyscale, small accents, low-saturation hue families and deep navy")


if __name__ == "__main__":
    main()
