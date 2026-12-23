# Expanded panel fonts

The panel uses Inter for Latin text and numerals, and Noto Sans SC for Chinese
and Japanese glyphs. These are open font substitutes selected to approach the
reference's SF Pro / PingFang appearance, not a claim of exact font identity.
The user's separate lyric font is still selected through their existing setting.

Both files are unmodified variable fonts, registered only inside this application.
They are loaded before the overlay is shown and retained by Qt through system font
database rebuilds. Title weight is 600; subtitle and time weight is 400. Only the
time labels enable tabular numerals. Rendering size follows the panel's existing
scale and does not change the island or cover dimensions.

Downloaded 2026-11-15 from Google Fonts' official repository:

- Inter: https://github.com/google/fonts/tree/main/ofl/inter
  - Upstream: https://rsms.me/inter/
  - `Inter[opsz,wght].ttf`, stored as `Inter.ttf`
  - SHA-256: `29160A80FF49DDCAB2C97711247E08B1FAB27A484A329CE8B813D820DC559031`
  - License: `Inter-OFL.txt`
- Noto Sans SC: https://github.com/google/fonts/tree/main/ofl/notosanssc
  - `NotoSansSC[wght].ttf`, stored as `NotoSansSC.ttf`
  - SHA-256: `A3041811A78C361B1DE50F953C805E0244951C21C5BD412F7232EF0D899AF0DA`
  - License: `NotoSansSC-OFL.txt`
