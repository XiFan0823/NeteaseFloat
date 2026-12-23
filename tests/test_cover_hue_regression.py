"""Keep cover hue through bright-color filtering, palette and gradient extraction."""
import sys
from pathlib import Path
from PySide6.QtCore import QBuffer, QIODevice
from PySide6.QtGui import QColor, QImage

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from nf.ui.colors import (cover_colors, gradient_pair_from_cover,
                          contrast_with_black, ACCENT_CONTRAST, TEXT_CONTRAST)


def stripes(*parts):
    image = QImage(100, 100, QImage.Format_ARGB32)
    x = 0
    for width, color in parts:
        for xx in range(x, x + width):
            for y in range(100):
                image.setPixelColor(xx, y, QColor(color))
        x += width
    assert x == 100
    buf = QBuffer()
    buf.open(QIODevice.WriteOnly)
    assert image.save(buf, "PNG")
    return bytes(buf.data())


def near_hue(color, degrees, tolerance=12):
    delta = abs(color.hsvHueF() * 360 - degrees) % 360
    assert min(delta, 360 - delta) <= tolerance, color.name()


def main():
    for name, dark, bright, hue in [
        ("red-white", "#b82020", "#ff3030", 0),
        ("blue-white", "#203cb8", "#3059ff", 228),
        ("magenta-white", "#b82098", "#ff30d8", 312),
        ("orange-white", "#b86c20", "#ff9830", 30),
    ]:
        data = stripes((35, dark), (35, bright), (28, "#ffffff"), (2, "#ffd060"))
        palette = cover_colors(data)
        pair = gradient_pair_from_cover(data)
        assert palette is not None and pair is not None, name
        for color in (*palette, *pair):
            near_hue(color, hue)
        assert contrast_with_black(palette[0]) >= TEXT_CONTRAST - .01
        assert contrast_with_black(palette[1]) >= ACCENT_CONTRAST - .01
        assert pair[1].valueF() > pair[0].valueF()
        assert contrast_with_black(pair[0]) >= ACCENT_CONTRAST - .01
        assert contrast_with_black(pair[1]) >= TEXT_CONTRAST - .01
        print(name, "palette", [c.name() for c in palette], "gradient", [c.name() for c in pair])

    # Maximum-channel brightness is not whiteness. A flat red must remain red.
    for color, hue in [("#ff0000", 0), ("#0000ff", 240), ("#ff00ff", 300)]:
        data = stripes((100, color))
        palette = cover_colors(data)
        assert palette is not None
        near_hue(palette[1], hue, 1)
        assert gradient_pair_from_cover(data) is None  # Keep single-color fallback.

    # White/gray must not become a second yellow-ish gradient endpoint.
    data = stripes((50, "#2040b0"), (50, "#ffffff"))
    assert gradient_pair_from_cover(data) is None
    for data in [b"invalid", b"", stripes((50, "#aaaaaa"), (50, "#eeeeee"))]:
        assert gradient_pair_from_cover(data) is None
    assert cover_colors(stripes((100, "#ffffff"))) is None

    # A visible purple area spans nearby hue bins; dark red is more uniform.
    # One-bin voting must not make the dark stage dominate the character.
    data = stripes((25, "#64221c"), (20, "#7850b0"), (15, "#6750a0"),
                   (15, "#9866c8"), (25, "#ffffff"))
    palette = cover_colors(data)
    assert palette is not None
    near_hue(palette[1], 267, 22)

    if len(sys.argv) > 1:
        data = Path(sys.argv[1]).read_bytes()
        pair = gradient_pair_from_cover(data)
        palette = cover_colors(data)
        assert pair is not None and palette is not None
        for color in (*pair, *palette):
            near_hue(color, 0, 18)
        print("real red cover", "palette", [c.name() for c in palette],
              "gradient", [c.name() for c in pair])
    print("cover hue regressions PASS")


if __name__ == "__main__":
    main()
