#!/usr/bin/env python3
"""Install native runtime libraries needed on Luckfox Lyra Zero W.

The Luckfox buildroot image ships Python 3.11 and Pillow but no libopus or
BLAS. The armv7 numpy wheel from piwheels links libopenblas, and opuslib loads
libopus at runtime, so both must be available in the project virtualenv.

Libraries are copied from the Whisplay Debian runtime when that image is
present. Otherwise the matching Debian bookworm armhf packages are downloaded
and the shared objects are extracted into ``venv/lib``.
"""

from __future__ import annotations

import argparse
import glob
import http.client
import io
import os
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent.parent
DEFAULT_VENV = REPO_DIR / "venv"
DEBIAN_BASE = "https://deb.debian.org/debian"

# Vendor runtime directories that may already contain the needed libraries.
SYSTEM_LIB_DIRS = (
    "/opt/whisplay-chatbot-runtimes/*/usr/lib/arm-linux-gnueabihf",
    "/opt/whisplay-debian/usr/lib/arm-linux-gnueabihf",
    "/usr/lib/arm-linux-gnueabihf",
    "/lib/arm-linux-gnueabihf",
    "/usr/lib",
    "/lib",
)


@dataclass(frozen=True)
class Library:
    """One shared library and the Debian source used as a fallback."""

    soname: str
    member_prefix: str
    deb_filename: str
    pool_path: str


# Debian bookworm armhf packages. The pool path is only used to build the URL;
# versions are pinned because newer suites ship zstd-compressed data.tar files
# that the Luckfox buildroot Python cannot decompress.
LIBRARIES = (
    Library(
        "libopus.so.0",
        "libopus.so.0",
        "libopus0_1.3.1-3_armhf.deb",
        "pool/main/o/opus",
    ),
    Library(
        "libopenblas.so.0",
        "libopenblas",
        "libopenblas0-pthread_0.3.21+ds-4_armhf.deb",
        "pool/main/o/openblas",
    ),
    Library(
        "libgfortran.so.5",
        "libgfortran.so.5",
        "libgfortran5_12.2.0-14+deb12u1_armhf.deb",
        "pool/main/g/gcc-12",
    ),
    Library(
        "libgomp.so.1",
        "libgomp.so.1",
        "libgomp1_12.2.0-14+deb12u1_armhf.deb",
        "pool/main/g/gcc-12",
    ),
)


def _log(message: str) -> None:
    print(message, flush=True)


def _request(url: str, attempts: int = 6) -> bytes:
    """Download a URL, resuming when the server supports Range requests.

    The Luckfox Wi-Fi link occasionally truncates multi-megabyte downloads;
    resuming avoids restarting the whole package.
    """
    headers = {"User-Agent": "whisplay-xiaozhi-luckfox-installer/1.0"}
    data = bytearray()
    total: int | None = None
    last_error: Exception | None = None
    for attempt in range(1, attempts + 1):
        request_headers = dict(headers)
        if data:
            request_headers["Range"] = f"bytes={len(data)}-"
        try:
            request = urllib.request.Request(url, headers=request_headers)
            with urllib.request.urlopen(request, timeout=120) as response:
                if response.status == 206:
                    content_range = response.headers.get("Content-Range", "")
                    if "/" in content_range:
                        total = int(content_range.rsplit("/", 1)[1])
                else:
                    content_length = response.headers.get("Content-Length")
                    total = int(content_length) if content_length else None
                    if data:
                        # Server ignored the Range header and restarted the body.
                        data.clear()
                data.extend(response.read())
        except http.client.IncompleteRead as exc:
            data.extend(exc.partial)
        except Exception as exc:  # noqa: BLE001 - retry any network error
            last_error = exc
        if total is not None and len(data) >= total:
            return bytes(data)
        if total is None and data:
            return bytes(data)
        if attempt < attempts:
            time.sleep(attempt)
    raise RuntimeError(f"failed to download {url}: {last_error}")


def _find_vendor_library(library: Library) -> Path | None:
    exact: list[Path] = []
    fuzzy: list[Path] = []
    for pattern in SYSTEM_LIB_DIRS:
        for directory in sorted(glob.glob(pattern)):
            path = Path(directory)
            if not path.is_dir():
                continue
            candidate = path / library.soname
            if candidate.exists():
                exact.append(candidate)
            fuzzy.extend(
                p for p in path.glob(f"{library.member_prefix}*.so*") if p.is_file()
            )
    if exact:
        return exact[0]
    if fuzzy:
        fuzzy.sort(key=lambda p: (len(p.name), p.name))
        return fuzzy[0]
    return None


def _ar_members(data: bytes):
    if not data.startswith(b"!<arch>\n"):
        raise RuntimeError("not a Debian package (missing ar header)")
    offset = 8
    while offset + 60 <= len(data):
        header = data[offset : offset + 60]
        name = header[:16].decode("utf-8", "replace").strip().rstrip("/")
        try:
            size = int(header[48:58].decode().strip())
        except ValueError:
            break
        body = data[offset + 60 : offset + 60 + size]
        yield name, body
        offset += 60 + size + (size & 1)


def _open_data_tar(body: bytes) -> tarfile.TarFile:
    """Open a .deb data.tar member, using the xz CLI when Python lacks lzma."""
    if body.startswith(b"\xfd7zXZ\x00"):
        xz = shutil.which("xz") or shutil.which("unxz")
        if not xz:
            raise RuntimeError("xz is required to unpack the Debian package")
        result = subprocess.run([xz, "-dc"], input=body, capture_output=True)
        if result.returncode != 0:
            raise RuntimeError(
                f"xz failed: {result.stderr.decode('utf-8', 'replace').strip()}"
            )
        return tarfile.open(fileobj=io.BytesIO(result.stdout), mode="r:")
    if body.startswith(b"\x1f\x8b"):
        return tarfile.open(fileobj=io.BytesIO(body), mode="r:gz")
    if body.startswith(b"\x28\xb5\x2f\xfd"):
        raise RuntimeError("zstd-compressed Debian packages are not supported")
    return tarfile.open(fileobj=io.BytesIO(body), mode="r:*")


def _extract_library(deb: bytes, library: Library, destination: Path) -> None:
    data_tar = None
    for name, body in _ar_members(deb):
        if name.startswith("data.tar"):
            data_tar = body
            break
    if data_tar is None:
        raise RuntimeError("Debian package has no data.tar member")

    with _open_data_tar(data_tar) as archive:
        matches = [
            member
            for member in archive.getmembers()
            if member.isfile()
            and "/usr/lib/arm-linux-gnueabihf/" in "/" + member.name
            and Path(member.name).name.startswith(library.member_prefix)
            and ".so" in Path(member.name).name
        ]
        if not matches:
            raise RuntimeError(f"{library.soname} not found in Debian package")
        matches.sort(key=lambda member: (len(member.name), member.name))
        source = matches[0]
        payload = archive.extractfile(source)
        if payload is None:
            raise RuntimeError(f"empty {source.name} in Debian package")
        target = destination / library.soname
        tmp = target.with_suffix(".tmp")
        tmp.write_bytes(payload.read())
        os.replace(tmp, target)
        target.chmod(0o755)


def _deb_url(library: Library) -> str:
    return f"{DEBIAN_BASE}/{library.pool_path}/{library.deb_filename}"


def _install_from_debian(library: Library, destination: Path, cache: Path) -> None:
    cache.mkdir(parents=True, exist_ok=True)
    package = cache / library.deb_filename
    if not package.exists():
        url = _deb_url(library)
        _log(f"  downloading {url.rsplit('/', 1)[-1]}")
        package.write_bytes(_request(url))
    _extract_library(package.read_bytes(), library, destination)
    _log(f"  installed {library.soname} from {package.name}")


def install_libraries(venv: Path, force: bool = False) -> int:
    destination = venv / "lib"
    destination.mkdir(parents=True, exist_ok=True)
    cache = venv / ".cache" / "luckfox-runtime"

    missing = 0
    for library in LIBRARIES:
        target = destination / library.soname
        if target.exists() and not force:
            _log(f"{library.soname}: already installed")
            continue
        _log(f"{library.soname}: installing")
        source = _find_vendor_library(library)
        if source is not None:
            shutil.copyfile(source.resolve(), target)
            target.chmod(0o755)
            _log(f"  copied from {source}")
            continue
        try:
            _install_from_debian(library, destination, cache)
        except Exception as exc:  # noqa: BLE001 - report all installation errors
            _log(f"  ERROR: {exc}")
            missing += 1
    return missing


def verify(venv: Path) -> bool:
    python = venv / "bin" / "python"
    if not python.exists():
        _log(f"ERROR: {python} not found; create the virtualenv first")
        return False
    env = os.environ.copy()
    library_path = str((venv / "lib").resolve())
    env["LD_LIBRARY_PATH"] = (
        f"{library_path}:{env['LD_LIBRARY_PATH']}" if env.get("LD_LIBRARY_PATH") else library_path
    )
    code = (
        "import numpy\n"
        "from audio.audio_codec import OpusEncoder, OpusDecoder\n"
        "print('numpy', numpy.__version__)\n"
        "OpusEncoder(); OpusDecoder()\n"
        "print('opus ok')\n"
    )
    result = subprocess.run(
        [str(python), "-c", code],
        cwd=REPO_DIR,
        env=env,
        text=True,
        capture_output=True,
    )
    if result.returncode != 0:
        _log("ERROR: native library verification failed")
        _log(result.stderr.strip() or result.stdout.strip())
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
    parser.add_argument(
        "--skip-verify", action="store_true", help="skip the numpy/opus import check"
    )
    args = parser.parse_args()

    missing = install_libraries(args.venv, force=args.force)
    if missing:
        _log(
            f"ERROR: {missing} native libraries could not be installed; "
            "audio or numpy may be unavailable"
        )
        return 1
    if not args.skip_verify and not verify(args.venv):
        return 1
    _log("native runtime libraries are ready")
    return 0


if __name__ == "__main__":
    sys.exit(main())
