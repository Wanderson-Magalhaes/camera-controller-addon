"""Package the Camera Controller add-ons for a GitHub release.

    python tools/package_release.py --out dist [--engine windows-x64=path/to/bcc-streamer.exe ...]

Produces, for the version in blender_camera_controller/blender_manifest.toml:

* ``blender_camera_controller-<version>-<platform>.zip`` per ``--engine`` given
  (full add-on with that platform's native streaming engine in ``bin/<platform>/``),
* ``blender_camera_controller-<version>-linux-mjpeg-only.zip`` (full add-on, no native engine:
  Linux, where H.264 is not offered for patent-licensing reasons: the phone gets MJPEG),
* ``blender_camera_controller_light-<version>.zip``,
* ``SHA256SUMS.txt`` covering every ZIP.

These names are what the add-on's updater (``github_updates.py``) looks for.
The add-on folders' own ``bin/`` and caches are never packaged: engines are
injected into the ZIP only, from the paths given.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FULL = ROOT / "blender_camera_controller"
LIGHT = ROOT / "blender_camera_controller_light"
PLATFORMS = ("windows-x64", "windows-arm64", "linux-x64", "linux-arm64", "macos-x64", "macos-arm64")
SKIP_DIRS = {"__pycache__", "qr_cache"}
SKIP_SUFFIXES = {".pyc", ".pyo"}


def manifest_version(addon: Path) -> str:
    text = (addon / "blender_manifest.toml").read_text(encoding="utf-8")
    match = re.search(r'^version\s*=\s*"([^"]+)"\s*$', text, flags=re.MULTILINE)
    if not match:
        raise SystemExit(f"No version in {addon / 'blender_manifest.toml'}")
    return match.group(1)


def write_addon(archive: zipfile.ZipFile, addon: Path) -> None:
    for root, dirs, files in os.walk(addon):
        root_path = Path(root)
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not (root_path == addon and d == "bin"))
        for name in sorted(files):
            path = root_path / name
            if path.suffix in SKIP_SUFFIXES or name in {".gitignore", ".fileignore"} or name.startswith("bcc_help_shown_v"):
                continue
            archive.write(path, arcname=str(path.relative_to(addon.parent)).replace("\\", "/"))


def build_zip(destination: Path, addon: Path, engine: tuple[str, Path] | None = None) -> Path:
    with zipfile.ZipFile(destination, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        write_addon(archive, addon)
        if engine is not None:
            platform_name, binary = engine
            archive.write(binary, arcname=f"{addon.name}/bin/{platform_name}/{binary.name}")
    return destination


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", type=Path, default=ROOT / "dist")
    parser.add_argument("--engine", action="append", default=[], metavar="PLATFORM=PATH",
                        help=f"native engine to embed; PLATFORM is one of {', '.join(PLATFORMS)}")
    args = parser.parse_args(argv)

    version = manifest_version(FULL)
    light_version = manifest_version(LIGHT)
    if light_version != version:
        raise SystemExit(f"Version mismatch: full {version}, light {light_version}")

    engines = []
    for item in args.engine:
        platform_name, _, path = item.partition("=")
        binary = Path(path)
        if platform_name not in PLATFORMS or not binary.is_file():
            raise SystemExit(f"Bad --engine {item!r}")
        engines.append((platform_name, binary))

    args.out.mkdir(parents=True, exist_ok=True)
    packages = [build_zip(args.out / f"blender_camera_controller-{version}-{p}.zip", FULL, (p, b)) for p, b in engines]
    # Linux gets no H.264 engine (patent licensing): the add-on there streams MJPEG only.
    packages.append(build_zip(args.out / f"blender_camera_controller-{version}-linux-mjpeg-only.zip", FULL))
    packages.append(build_zip(args.out / f"blender_camera_controller_light-{version}.zip", LIGHT))

    lines = [f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.name}" for p in packages]
    (args.out / "SHA256SUMS.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    for line in lines:
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
