"""Prepare the pinned Apple Silicon CEF SDK before Tauri signs the whole .app."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import tempfile

DESKTOP = Path(__file__).resolve().parents[1] / "apps/desktop"
BUILD = DESKTOP / "target/ginno-cef"
VERSION = "156.0.35+gee5e2fa+chromium-156.0.8078.149"
ARCHIVE = f"cef_binary_{VERSION}_macosarm64_minimal.tar.xz"
SHA256 = "0e5581353f2afa0dcc514a11e64a69e3b168da04d5e85d92b8c820b69847d6fd"
FRAMEWORK = "Chromium Embedded Framework.framework"
HELPERS = ("", " (Renderer)", " (GPU)", " (Plugin)")


def verify_archive(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    if digest.hexdigest() != SHA256:
        raise ValueError(f"CEF checksum mismatch: {path}")


def prepare():
    BUILD.mkdir(parents=True, exist_ok=True)
    cache = BUILD / f"{SHA256}.tar.xz"
    override = os.environ.get("GINNO_CEF_ARCHIVE")
    archive = Path(override).resolve() if override else cache
    if not override and not archive.exists():
        with tempfile.TemporaryDirectory(dir=BUILD) as tmp:
            download = Path(tmp) / ARCHIVE
            subprocess.run(
                [
                    "curl",
                    "-fLsS",
                    "--proto",
                    "=https",
                    "--retry",
                    "3",
                    "--max-time",
                    "480",
                    "https://cef-builds.spotifycdn.com/" + ARCHIVE.replace("+", "%2B"),
                    "-o",
                    download,
                ],
                check=True,
            )
            verify_archive(download)
            download.replace(cache)
    verify_archive(archive)
    # Keep the headers and shipped framework from the same verified archive.
    sdk = BUILD / SHA256
    if not sdk.exists():
        with tempfile.TemporaryDirectory(dir=BUILD) as tmp:
            extracted = Path(tmp) / "sdk"
            extracted.mkdir()
            subprocess.run(
                [
                    "/usr/bin/tar",
                    "-xf",
                    archive,
                    "--strip-components",
                    "1",
                    "-C",
                    extracted,
                ],
                check=True,
            )
            if not (
                extracted / "Release" / FRAMEWORK / "Chromium Embedded Framework"
            ).is_file():
                raise ValueError("missing CEF framework")
            extracted.replace(sdk)
    (BUILD / "sdk-path").write_text(str(sdk.relative_to(BUILD)))
    binary = BUILD / "Ginno Helper"
    subprocess.run(
        [
            "xcrun",
            "clang",
            "-Wall",
            "-Werror",
            "-O2",
            "-I",
            sdk,
            "-mmacosx-version-min=13.0",
            DESKTOP / "browser/helper.c",
            "-o",
            binary,
        ],
        check=True,
    )
    files = {
        "Resources/cef/" + name: str((sdk / name).relative_to(DESKTOP))
        for name in ("LICENSE.txt", "CREDITS.html")
    }
    for suffix in HELPERS:
        name = "Ginno Helper" + suffix
        path = BUILD / (name + ".app")
        macos = path / "Contents/MacOS"
        macos.mkdir(parents=True, exist_ok=True)
        shutil.copy2(binary, macos / name)
        meta = dict(
            CFBundleExecutable=name,
            CFBundleName=name,
            CFBundlePackageType="APPL",
            CFBundleIdentifier="io.ginno.desktop.browser.helper" + suffix.strip(" ()"),
            CFBundleVersion="1",
            CFBundleShortVersionString="1.0",
            LSUIElement=True,
            LSMinimumSystemVersion="13.0",
            NSHighResolutionCapable=True,
        )
        (path / "Contents/Info.plist").write_bytes(plistlib.dumps(meta))
        subprocess.run(["codesign", "--force", "--sign", "-", path], check=True)
        files["Frameworks/" + path.name] = str(path.relative_to(DESKTOP))
    config = {
        "bundle": {
            "macOS": {
                "minimumSystemVersion": "13.0",
                "frameworks": [str((sdk / "Release" / FRAMEWORK).relative_to(DESKTOP))],
                "files": files,
            }
        }
    }
    (BUILD / "bundle.json").write_text(json.dumps(config, indent=2) + "\n")
    print(f"Verified CEF {VERSION}")


def verify(app):
    contents = app / "Contents"
    frameworks = contents / "Frameworks"
    framework = frameworks / FRAMEWORK
    required = [
        framework / "Chromium Embedded Framework",
        framework / "Libraries/libcef_sandbox.dylib",
        framework / "Resources/icudtl.dat",
        contents / "Resources/cef/LICENSE.txt",
        contents / "Resources/cef/CREDITS.html",
    ]
    for suffix in HELPERS:
        name = "Ginno Helper" + suffix
        helper = frameworks / (name + ".app")
        if not os.access(helper / "Contents/MacOS" / name, os.X_OK):
            raise ValueError(f"Missing executable for {name}")
        subprocess.run(["codesign", "--verify", "--strict", helper], check=True)
    for path in required:
        if not path.is_file():
            raise ValueError(f"Missing packaged browser file {path}")
    links = subprocess.check_output(["otool", "-L", contents / "MacOS/ginno-desktop"])
    if (
        b"@executable_path/../Frameworks/Chromium Embedded Framework.framework/"
        not in links
    ):
        raise ValueError("No embedded Chromium linkage")
    subprocess.run(["codesign", "--verify", "--strict", app], check=True)
    print(
        "Verified embedded Chromium, sandbox library, helpers, notices and app signature"
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("prepare")
    commands.add_parser("verify").add_argument("app", type=Path)
    opts = parser.parse_args()
    if opts.action == "prepare":
        prepare()
    else:
        verify(opts.app)
