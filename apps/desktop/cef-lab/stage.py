"""Assemble only the local CEF test application in the caller's fresh directory."""

import plistlib
import shutil
import subprocess
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent / "target"
LAB = ROOT / "cef-lab"
SDK = ROOT / "ginno-cef" / (ROOT / "ginno-cef/sdk-path").read_text().strip()
APP = Path("PaneLab.app")
FRAMEWORKS = APP / "Contents/Frameworks"


def bundle(path: Path, name: str, identity: str, binary: Path):
    contents = path / "Contents"
    (contents / "MacOS").mkdir(parents=True)
    meta = {
        "CFBundleExecutable": name,
        "CFBundleName": name,
        "CFBundleIdentifier": identity,
        "CFBundlePackageType": "APPL",
        "CFBundleVersion": "1",
        "CFBundleShortVersionString": "1.0",
        "LSUIElement": True,
        "NSHighResolutionCapable": True,
    }
    (contents / "Info.plist").write_bytes(plistlib.dumps(meta))
    shutil.copy2(binary, contents / "MacOS" / name)


def sign(path: Path):
    subprocess.run(["codesign", "--force", "--sign", "-", path], check=True)


def main():
    identity = "local.ginno.PanelProbe"
    bundle(APP, "PaneLab", identity, ROOT / "debug/examples/cef-window")
    framework = "Chromium Embedded Framework.framework"
    FRAMEWORKS.mkdir()
    subprocess.run(
        ["cp", "-R", SDK / "Release" / framework, FRAMEWORKS], check=True
    )
    for suffix in ["", " (Renderer)", " (GPU)", " (Plugin)"]:
        name = "PaneLab Helper" + suffix
        dest = FRAMEWORKS / (name + ".app")
        bundle(dest, name, identity + ".helper" + suffix.strip(" ()"), LAB / "helper")
        sign(dest)
    sign(APP)
    subprocess.run(["codesign", "-v", APP], check=True)


if __name__ == "__main__":
    main()
