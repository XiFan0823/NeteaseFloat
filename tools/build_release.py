"""Build a deterministic Windows x64 bootstrap ZIP from a clean public checkout.

Usage: python tools/build_release.py [--out DIR]
The only dependencies are Python 3.11+ and its standard library.
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import zipfile

ROOT = Path(__file__).resolve().parents[1]
# Runtime allowlist: never walk the entire checkout or a populated node_modules.
REQUIRED = """
Start.cmd QUICKSTART.txt main.py
setup/bootstrap.py setup/install.cmd setup/python-lock.json
nf/__init__.py nf/app.py nf/ui/overlay.py nf/ui/lyric_window.py
nf/native/README.md nf/native/windows_capture.LICENSE
nf/ui/liquid_glass.LICENSE nf/ui/quick_panel_icons.LICENSE
nf/assets/fonts/Inter.ttf nf/assets/fonts/Inter-OFL.txt
nf/assets/fonts/NotoSansSC.ttf nf/assets/fonts/NotoSansSC-OFL.txt
nf/assets/netease_brand_reference.png nf/assets/netease_brand.png
release_assets/NeteaseFloat.ico
ncm_pkg/SOURCES.md ncm_pkg/audio.js ncm_pkg/audio-levels.js
ncm_pkg/audio-processes.wsf ncm_pkg/server.js ncm_pkg/index.html
ncm_pkg/API.md ncm_pkg/mcp-server.mjs
ncm_pkg/audio-bar.html ncm_pkg/config.json ncm_pkg/package.json ncm_pkg/package-lock.json
README.md THIRD_PARTY.md CHANGELOG.md docs/GUIDE.md tools/build_release.py
docs/media/glass.png docs/media/island.png docs/media/lyrics.webp
docs/media/panel.png docs/media/settings.png nf/assets/fonts/README.md
""".split()
OPTIONAL = ("LICENSE", "LICENSE.md", "LICENSE.txt", "NOTICE", "NOTICE.md", "release_assets/node-LICENSE.txt")


def entries(root: Path) -> dict[str, bytes]:
    names = set(REQUIRED)
    names.update(name for name in OPTIONAL if (root / name).is_file())
    for folder in (root / "nf", root / "nf/ui"):
        names.update(p.relative_to(root).as_posix() for p in folder.glob("*.py")
                     if not p.name.startswith(".") and p.stem.isidentifier())
    files = {}
    for name in sorted(names):
        path = root / name
        if path.resolve() != path or not path.is_file():
            raise ValueError(f"Missing file or link not allowed: {name}")
        body = path.read_bytes()
        if path.suffix not in {".png", ".webp", ".ico", ".ttf"}:
            body = body.replace(b"\r\n", b"\n")
            if name.endswith(".cmd"):
                body = body.replace(b"\n", b"\r\n")
        if name.endswith(".py"):
            compile(body, name, "exec", dont_inherit=True)
        if name == "ncm_pkg/config.json" and json.loads(body) != {"exePath": ""}:
            raise ValueError("Use only the empty public player path in ncm_pkg/config.json")
        files[name] = body
    return files


def version(source: bytes) -> str:
    for node in ast.parse(source).body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "__version__"
                                                for t in node.targets):
            value = ast.literal_eval(node.value)
            if isinstance(value, str) and re.fullmatch(r"[0-9]+(?:\.[0-9]+){2,3}", value):
                return value
    raise ValueError("Expected numeric __version__ in nf/__init__.py")


def build(root: Path, out: Path) -> Path:
    files = entries(root.resolve())
    tag = version(files["nf/__init__.py"])
    manifest = "".join(f"{hashlib.sha256(data).hexdigest()}  {name}\n" for name, data in files.items())
    files["SHA256SUMS.txt"] = manifest.encode("utf-8")
    out.mkdir(parents=True, exist_ok=True)
    target = out / f"NeteaseFloat-{tag}-windows-x64.zip"
    with TemporaryDirectory(dir=out) as work:
        archive = Path(work) / target.name
        with zipfile.ZipFile(archive, "w") as z:
            for name, data in files.items():
                item = zipfile.ZipInfo(f"NeteaseFloat/{name}", (2020, 1, 1, 0, 0, 0))
                item.create_system = 3
                item.external_attr = 0o100644 << 16
                z.writestr(item, data, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
        with zipfile.ZipFile(archive) as check:
            for name, data in files.items():
                if check.read(f"NeteaseFloat/{name}") != data:
                    raise RuntimeError(f"ZIP verification failed: {name}")
        with archive.open("rb") as f:
            digest = hashlib.file_digest(f, "sha256").hexdigest()
        sidecar = Path(work) / (target.name + ".sha256")
        sidecar.write_bytes(f"{digest}  {target.name}\n".encode("ascii"))
        archive.replace(target)
        sidecar.replace(out / sidecar.name)
    print(f"{target} ({len(files)} files)")
    print(f"SHA-256  {digest}")
    return target


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=ROOT / "dist")
    args = parser.parse_args()
    build(ROOT, args.out)


if __name__ == "__main__":
    main()
