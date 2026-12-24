import json
import runpy
from pathlib import Path

import pytest

from ginno_runtime.browser import native_host as nh

pytestmark = pytest.mark.unit


@pytest.fixture
def host_dir(tmp_path, monkeypatch):
    directory = tmp_path / "hosts"
    monkeypatch.setattr(nh, "_MAC_HOST_DIRS", [directory])
    monkeypatch.setattr(nh, "_LINUX_HOST_DIRS", [directory])
    monkeypatch.setattr(nh, "extension_dir", lambda: tmp_path / "extension")
    return directory


def test_build_and_host_agree_on_chrome_id(tmp_path, host_dir):
    build = Path(__file__).resolve().parents[3] / "extension" / "build.py"
    built = runpy.run_path(str(build))["build"](tmp_path / "built")
    out = nh.materialize_extension()
    assert out
    expected = "gddgocdonjdkiidifcdpidgbneaecioo"
    for folder in (out, built):
        assert json.loads((folder / "VERSION.json").read_text())["extensionId"] == expected
    host_dir.mkdir()
    host = host_dir / f"{nh.HOST_NAME}.json"
    host.write_text('{"allowed_origins": []}')
    assert nh.install_host()
    assert json.loads(host.read_text())["allowed_origins"] == [f"chrome-extension://{expected}/"]
    assert not nh.install_host()


@pytest.mark.parametrize("key", [None, "", "invalid!", "dGVzdA=="])
def test_unpacked_key_cannot_authorize_origin(host_dir, key):
    out = nh.materialize_extension()
    assert out
    (out / "manifest.json").write_text(json.dumps({"key": key}))
    assert not nh.install_host(force=True)
    assert not host_dir.exists()
