# Windows window-capture bridge

`windows_capture.pyd` is the unmodified native module from the official
`windows-capture==2.0.1` CPython 3.9+ ABI3 Windows x64 wheel on PyPI.

- Upstream: https://github.com/NiiightmareXD/windows-capture
- Package: https://pypi.org/project/windows-capture/2.0.1/
- License: MIT, included as `windows_capture.LICENSE`
- SHA-256: `9464E5A6A05E980418EEAB6B3A774441B4C737BA6BD596FF0D1EEAD3E48BF7AA`

The app imports the native module directly and copies only the requested small
crop into an owned QImage during its frame callback. It does not depend on the
package's NumPy/OpenCV image-conversion layer. Window streams target only the
windows beneath the glass. No recording exclusion is set on the music overlay.
The existing GDI/PrintWindow helper remains the compatibility fallback.
