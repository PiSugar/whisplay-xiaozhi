#!/usr/bin/env python3
"""Install the Cairo runtime needed for SVG emoji on Luckfox Lyra Zero W.

The Luckfox Whisplay image ships a headless libcairo stack inside its Debian
chatbot runtime, but the buildroot root filesystem has no libcairo. cairosvg
loads libcairo with ctypes, so the shared objects must be reachable through
LD_LIBRARY_PATH (``venv/lib`` is added by run.sh).

If the image has no libcairo stack, this script reports it and leaves emoji
rendering disabled instead of failing the whole installation.
"""

from __future__ import annotations

import argparse
import glob
import os
import shutil
import subprocess
import sys
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent.parent
DEFAULT_VENV = REPO_DIR / "venv"

# libcairo and its runtime dependencies, resolved by the dynamic loader.
LIBRARIES = (
    "libcairo.so.2",
    "libpixman-1.so.0",
    "libfontconfig.so.1",
    "libpng16.so.16",
    "libxcb-shm.so.0",
    "libxcb.so.1",
    "libxcb-render.so.0",
    "libXrender.so.1",
    "libX11.so.6",
    "libXext.so.6",
    "libXau.so.6",
    "libXdmcp.so.6",
    "libbrotlidec.so.1",
    "libbrotlicommon.so.1",
    "libbsd.so.0",
    "libmd.so.0",
)

# Vendor runtimes that already contain the libcairo stack.
SEARCH_DIRS = (
    "/opt/whisplay-chatbot-runtimes/*/usr/lib/arm-linux-gnueabihf",
    "/opt/whisplay-debian/usr/lib/arm-linux-gnueabihf",
    "/usr/lib/arm-linux-gnueabihf",
    "/usr/lib",
)


def _log(message: str) -> None:
    print(message, flush=True)


def _find_library(name: str) -> Path | None:
    for pattern in SEARCH_DIRS:
        for directory in sorted(glob.glob(pattern)):
            candidate = Path(directory) / name
            if candidate.exists():
                return candidate
    return None


def install_cairo(venv: Path, force: bool = False) -> int:
    destination = venv / "lib"
    destination.mkdir(parents=True, exist_ok=True)
    missing = 0
    for name in LIBRARIES:
        target = destination / name
        if target.exists() and not force:
            continue
        source = _find_library(name)
        if source is None:
            _log(f"  missing {name}")
            missing += 1
            continue
        shutil.copyfile(source.resolve(), target)
        target.chmod(0o755)
        _log(f"  copied {name}")
    return missing


def verify(venv: Path) -> bool:
    python = venv / "bin" / "python"
    if not python.exists():
        _log(f"ERROR: {python} not found; create the virtualenv first")
        return False
    svg = REPO_DIR / "assets" / "emoji_svg" / "1f604.svg"
    if not svg.is_file():
        _log("WARNING: assets/emoji_svg is missing; skipping the emoji render check")
        return True
    env = os.environ.copy()
    library_path = str((venv / "lib").resolve())
    env["LD_LIBRARY_PATH"] = (
        f"{library_path}:{env['LD_LIBRARY_PATH']}"
        if env.get("LD_LIBRARY_PATH")
        else library_path
    )
    code = (
        "import cairosvg\n"
        f"png = cairosvg.svg2png(url={str(svg)!r}, output_width=40, output_height=40)\n"
        "assert len(png) > 0\n"
        "print('cairo emoji ok')\n"
    )
    result = subprocess.run(
        [str(python), "-c", code],
        cwd=REPO_DIR,
        env=env,
        text=True,
        capture_output=True,
    )
    if result.returncode != 0:
        _log("WARNING: cairosvg could not render an emoji")
        _log((result.stderr or result.stdout).strip())
        return False
    _log(result.stdout.strip())
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--venv", type=Path, default=DEFAULT_VENV, help="virtualenv directory"
    )
    parser.add_argument(
        "--force", action="store_true", help="reinstall libraries that already exist"
    )
    args = parser.parse_args()

    missing = install_cairo(args.venv, force=args.force)
    if missing:
        _log(
            "WARNING: the image has no complete libcairo stack; "
            "SVG emoji will fall back to text."
        )
        _log(
            "Install libcairo2 (or use the Luckfox Whisplay image) to enable emoji."
        )
        return 0
    if not verify(args.venv):
        return 0
    _log("Cairo emoji runtime is ready")
    return 0


if __name__ == "__main__":
    sys.exit(main())
