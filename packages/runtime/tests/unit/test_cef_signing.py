import importlib.util
from pathlib import Path

import pytest


@pytest.fixture
def browser_package(monkeypatch):
    script = Path(__file__).resolve().parents[4] / "scripts" / "package_browser.py"
    spec = importlib.util.spec_from_file_location("package_browser", script)
    package = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(package)
    monkeypatch.delenv("APPLE_SIGNING_IDENTITY", raising=False)
    return package


def test_cef_signers_follow_local_and_release_configuration(browser_package, tmp_path, monkeypatch):
    pkg = browser_package
    args = ["--config", "tauri.package.conf.json", "--features", "embedded-browser"]
    assert pkg.signing_identity(args) == "Ginno Local Code Signing"
    override = tmp_path / "release.conf.json"
    override.write_text('{"bundle":{"macOS":{"signingIdentity":"-"}}}')
    assert pkg.signing_identity([*args, "--config", str(override)]) == "-"
    monkeypatch.setenv("APPLE_SIGNING_IDENTITY", "Alternate certificate")
    assert pkg.signing_identity(args) == "Alternate certificate"


def test_cef_sign_and_check_final_helpers(browser_package, tmp_path, monkeypatch):
    pkg = browser_package
    calls = []
    monkeypatch.setattr(pkg.subprocess, "run", lambda args, check: calls.append(args))
    pkg.sign_helpers("Local")
    assert len(calls) == 4
    assert all(call[3] == "Local" for call in calls)
    monkeypatch.setattr(pkg, "leaf_certificate", lambda path: b"other" if "GPU" in path.name else b"host")
    with pytest.raises(ValueError, match="GPU"):
        pkg.verify_signers(tmp_path / "Ginno.app", "Local")
    pkg.verify_signers(tmp_path / "Ginno.app", "-")


def test_make_signs_after_preparing_and_before_bundling(browser_package):
    recipe = (browser_package.DESKTOP.parents[1] / "Makefile").read_text()
    assert recipe.index("@$(MAKE) -j app-impl") < recipe.index("package_browser.py sign-helpers") < recipe.index("tauri.js build")
    assert recipe.index("tauri.js build") < recipe.index("package_browser.py verify")
