"""API tests: file upload / preview / listing + artifact session attribution."""

from __future__ import annotations

import asyncio
import io
from pathlib import Path

import pytest

from ginno_runtime.files import extractors as ex
from ginno_runtime.files import reset_registries
from ginno_runtime.testing.fake_model import script

pytestmark = pytest.mark.api


@pytest.fixture(autouse=True)
def _fresh_files(isolated_home):
    reset_registries()
    yield
    reset_registries()


@pytest.fixture
def sid(client, patch_build_model, tmp_path):
    patch_build_model(script(text="ok"))
    ws = tmp_path / "ws"
    ws.mkdir()
    r = client.post(
        "/api/sessions",
        json={"project_slug": "default", "workspace": str(ws), "agent_id": "dev"},
    ).json()
    assert r["ok"] is True
    return r["id"]


def _xlsx_bytes() -> bytes:
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.title = "销售"
    ws.append(["产品", "金额"])
    ws.append(["A", 10.0])
    ws.append(["B", 20.0])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _docx_bytes() -> bytes:
    from docx import Document

    doc = Document()
    doc.add_paragraph("合同正文内容")
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def test_upload_xlsx_registers_file_and_artifact(client, sid, tmp_path):
    r = client.post(
        "/api/files",
        data={"session_id": sid},
        files={"file": ("报表.xlsx", _xlsx_bytes(), "application/vnd.ms-excel")},
    ).json()
    assert r["ok"] is True
    f = r["file"]
    assert f["kind"] == "spreadsheet"
    assert f["session_id"] == sid
    assert f["artifact_id"]
    # landed under the session files dir: projects/<slug>/sessions/<sid>/uploads/
    assert f"/sessions/{sid}/uploads/" in f["path"]
    assert Path(f["path"]).is_file()
    # artifact created WITH session attribution (the §7.6 fix)
    arts = client.get("/api/artifacts?project_slug=default").json()
    art = next(a for a in arts if a["id"] == f["artifact_id"])
    assert art["kind"] == "file"
    assert art["session_id"] == sid
    assert art["ref"] == f["path"]


def test_upload_unknown_session_404(client):
    r = client.post(
        "/api/files",
        data={"session_id": "nope"},
        files={"file": ("a.csv", b"a,b\n1,2\n", "text/csv")},
    )
    assert r.status_code == 404


def test_upload_sanitizes_filename(client, sid):
    r = client.post(
        "/api/files",
        data={"session_id": sid},
        files={"file": ("../../evil/..\\x.xlsx", _xlsx_bytes(), "application/octet-stream")},
    ).json()
    assert r["ok"] is True
    name = r["file"]["name"]
    assert "/" not in name and "\\" not in name and ".." not in name
    assert Path(r["file"]["path"]).name.endswith(name)


def test_preview_spreadsheet(client, sid):
    up = client.post(
        "/api/files",
        data={"session_id": sid},
        files={"file": ("报表.xlsx", _xlsx_bytes(), "application/octet-stream")},
    ).json()
    pv = client.get(f"/api/files/{up['file']['id']}/preview").json()
    assert pv["ok"] is True
    assert pv["kind"] == "spreadsheet"
    assert pv["sheets"] == [{"name": "销售", "rows": 2, "cols": 2}]
    assert pv["columns"][0]["name"] == "产品"
    assert pv["rows"][0][0] == "A"
    assert float(pv["rows"][0][1]) == 10.0  # calamine may read integral cells as int
    assert pv["total_rows"] == 2
    assert pv["file"]["name"] == "报表.xlsx"


def test_preview_pagination_params(client, sid):
    up = client.post(
        "/api/files",
        data={"session_id": sid},
        files={"file": ("t.csv", b"a\n1\n2\n3\n", "text/csv")},
    ).json()
    pv = client.get(f"/api/files/{up['file']['id']}/preview?offset=1&limit=1").json()
    assert pv["ok"] is True
    assert pv["rows"] == [["2"]]
    assert pv["offset"] == 1 and pv["total_rows"] == 3


def test_preview_table_parse_runs_off_event_loop(client, sid, monkeypatch):
    preview_url = _upload_preview_table(client, sid)
    loop_states = []
    read_table = ex.read_table

    def probe(path):
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            loop_states.append(False)
        else:
            loop_states.append(True)
        return read_table(path)

    monkeypatch.setattr(ex, "read_table", probe)
    assert client.get(preview_url).json()["ok"] is True
    assert loop_states == [False]


def test_preview_table_pages_share_parse(client, sid, monkeypatch):
    preview_url = _upload_preview_table(client, sid)
    calls = []
    read_table = ex.read_table

    def counted(path):
        calls.append(path)
        return read_table(path)

    monkeypatch.setattr(ex, "read_table", counted)
    for offset in (0, 500, 999):
        page = client.get(preview_url, params={"offset": offset, "limit": 1}).json()
        assert page["ok"] is True
        assert page["total_rows"] == 1000
        assert page["rows"] == [[str(offset)]]
    assert len(calls) == 1


def _upload_preview_table(client, sid):
    csv = ("value\n" + "\n".join(map(str, range(1000))) + "\n").encode()
    result = client.post(
        "/api/files",
        data={"session_id": sid},
        files={"file": ("preview.csv", csv, "text/csv")},
    ).json()
    assert result["ok"] is True
    return f"/api/files/{result['file']['id']}/preview"


def test_preview_docx_returns_markdown(client, sid):
    up = client.post(
        "/api/files",
        data={"session_id": sid},
        files={"file": ("c.docx", _docx_bytes(), "application/octet-stream")},
    ).json()
    pv = client.get(f"/api/files/{up['file']['id']}/preview").json()
    assert pv["ok"] is True
    assert pv["kind"] == "document"
    assert "合同正文内容" in pv["markdown"]


def test_preview_unsupported_format(client, sid):
    up = client.post(
        "/api/files",
        data={"session_id": sid},
        files={"file": ("x.exe", b"MZ\x90\x00", "application/octet-stream")},
    ).json()
    assert up["ok"] is True  # upload itself is format-agnostic
    pv = client.get(f"/api/files/{up['file']['id']}/preview").json()
    assert pv["ok"] is False
    assert "Unsupported" in pv["error"]


def test_preview_unknown_id(client):
    pv = client.get("/api/files/deadbeef00/preview").json()
    assert pv["ok"] is False and "not found" in pv["error"]


def test_list_files_scoped_by_session(client, sid, patch_build_model, tmp_path):
    patch_build_model(script(text="ok"))
    ws2 = tmp_path / "ws2"
    ws2.mkdir()
    sid2 = client.post(
        "/api/sessions",
        json={"project_slug": "default", "workspace": str(ws2), "agent_id": "dev"},
    ).json()["id"]

    client.post(
        "/api/files",
        data={"session_id": sid},
        files={"file": ("a.csv", b"a\n1\n", "text/csv")},
    )
    client.post(
        "/api/files",
        data={"session_id": sid2},
        files={"file": ("b.csv", b"b\n2\n", "text/csv")},
    )
    mine = client.get(f"/api/files?project_slug=default&session_id={sid}").json()
    assert [f["name"] for f in mine] == ["a.csv"]
    all_ = client.get("/api/files?project_slug=default").json()
    assert {f["name"] for f in all_} == {"a.csv", "b.csv"}


# --------------------------------------------------------------------------
# download / export
# --------------------------------------------------------------------------

@pytest.mark.parametrize(("filename", "body", "mime"), [
    ("流程图.PNG", bytes.fromhex(
        "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
        "1f15c4890000000d49444154789c626001000000ffff030000060005"
        "57bfabd40000000049454e44ae426082"
    ), "image/png"),
    ("流程图.svg", b'<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"/>',
     "image/svg+xml"),
], ids=["png", "svg"])
def test_registered_image_serves_inline_and_download(client, sid, filename, body, mime):
    upload = client.post(
        "/api/files",
        data={"session_id": sid},
        files={"file": (filename, body, "application/octet-stream")},
    )
    assert upload.status_code == 200
    entry = upload.json()["file"]
    route = f"/api/files/{entry['id']}"
    preview = client.get(f"{route}/inline")
    assert preview.status_code == 200
    assert preview.content == body
    assert preview.headers["content-type"] == mime
    assert preview.headers["content-disposition"].startswith("inline; filename*=")
    assert preview.headers["x-content-type-options"] == "nosniff"
    assert preview.headers["content-security-policy"].split("; ")[0] == "sandbox"

    download = client.get(f"{route}/download")
    assert download.status_code == 200
    assert download.content == body
    assert download.headers["content-disposition"].startswith("attachment;")

    Path(entry["path"]).unlink()
    missing = client.get(f"{route}/inline")
    assert missing.status_code == 404
    assert missing.json() == {"ok": False, "error": "File has been moved or deleted"}


def test_resolve_markdown_image_matches_registered_and_relative_paths(client, sid):
    from ginno_runtime import paths
    from ginno_runtime.files import get_registry

    image = paths.session_files_dir("default", sid) / "流程图 #1.png"
    image.write_bytes(b"fixture image")
    endpoint = "/api/files/resolve-image"
    registry = get_registry("default")
    expected_id = None
    for src in ("流程图%20%231.png", str(image).replace("#", "%23"), image.as_uri()):
        response = client.post(endpoint, json={"session_id": sid, "src": src})
        assert response.status_code == 200
        entry = response.json()
        assert entry["ok"] and entry["name"] == image.name
        expected_id = expected_id or entry["fileId"]
        assert entry["fileId"] == expected_id
        assert entry["mtime"] == image.stat().st_mtime
    assert registry.get(expected_id)["session_id"] == sid
    assert len(registry.list_session(sid)) == 1

    image.unlink()
    assert client.post(endpoint, json={"session_id": sid, "src": str(image)}).json() == {"ok": False}


def test_resolve_markdown_image_limits_automatic_file_access(client, sid, tmp_path):
    from ginno_runtime import paths
    from ginno_runtime.files import get_registry

    base = paths.session_files_dir("default", sid)
    outside = tmp_path / "external.png"
    outside.write_bytes(b"fixture image")
    (base / "escape.png").symlink_to(outside)
    registry = get_registry("default")
    workspace_image = tmp_path / "ws" / "registered.png"
    workspace_image.write_bytes(b"fixture image")
    own = registry.register(workspace_image.name, workspace_image, session_id=sid)
    other = tmp_path / "other-session.png"
    other.write_bytes(b"fixture image")
    registry.register(other.name, other, session_id="another-session")
    fake_image = base / "report.txt"
    fake_image.write_bytes(b"not an image")
    endpoint = "/api/files/resolve-image"

    for blocked in (str(outside), "escape.png", str(other), str(fake_image),
                    "https://example.com/image.png", "file://some-host/image.png"):
        assert client.post(endpoint, json={"session_id": sid, "src": blocked}).json() == {"ok": False}
    allowed = client.post(endpoint, json={"session_id": sid, "src": str(workspace_image)}).json()
    assert allowed["ok"] and allowed["fileId"] == own["id"]
    assert len(registry.list_all()) == 2


def test_mp4_preview_streams_ranges_even_for_legacy_registration(client, sid):
    from ginno_runtime.files import registry

    body = b"\x00\x00\x00\x18ftypmp42" + bytes(range(64))
    upload = client.post(
        "/api/files", data={"session_id": sid},
        files={"file": ("视频.MP4", body, "application/octet-stream")},
    )
    assert upload.status_code == 200
    entry = upload.json()["file"]
    route = f"/api/files/{entry['id']}"
    assert entry["kind"] == "video"
    assert client.get(f"{route}/preview").json()["kind"] == "video"
    registry.get_by_id(entry["id"])["kind"] = "unknown"
    partial = client.get(f"{route}/inline", headers={"Range": "bytes=8-15"})
    assert partial.status_code == 206
    assert partial.content == body[8:16]
    assert partial.headers["content-type"] == "video/mp4"
    assert partial.headers["content-range"] == f"bytes 8-15/{len(body)}"
    assert partial.headers["accept-ranges"] == "bytes"
    assert partial.headers["content-disposition"].startswith("inline;")
    assert partial.headers["x-content-type-options"] == "nosniff"
    assert client.get(f"{route}/inline", headers={"Range": "bytes=1000-"}).status_code == 416
    assert client.get(f"{route}/download").content == body

    Path(entry["path"]).unlink()
    assert client.get(f"{route}/preview").status_code == 404
    assert client.get(f"{route}/inline", headers={"Range": "bytes=0-1"}).status_code == 404


def test_inline_rejects_non_previewable_file(client, sid):
    upload = client.post(
        "/api/files", data={"session_id": sid}, files={"file": ("table.csv", b"a,b\n", "text/csv")},
    )
    assert upload.status_code == 200
    response = client.get(f"/api/files/{upload.json()['file']['id']}/inline")
    assert response.status_code == 415


def test_download_raw_returns_original_bytes(client, sid):
    body = "名称,金额\n甲,1\n".encode()
    up = client.post(
        "/api/files",
        data={"session_id": sid},
        files={"file": ("报表.csv", body, "text/csv")},
    ).json()
    r = client.get(f"/api/files/{up['file']['id']}/download")
    assert r.status_code == 200
    assert r.content == body
    cd = r.headers["content-disposition"]
    assert "attachment" in cd
    assert "filename*=UTF-8''" in cd and "%E6%8A%A5%E8%A1%A8" in cd  # 报表 percent-encoded


def test_download_csv_export_from_xlsx(client, sid):
    up = client.post(
        "/api/files",
        data={"session_id": sid},
        files={"file": ("报表.xlsx", _xlsx_bytes(), "application/octet-stream")},
    ).json()
    r = client.get(f"/api/files/{up['file']['id']}/download?fmt=csv&sheet=销售")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/csv")
    text = r.content.decode("utf-8-sig")
    assert "产品,金额" in text and "A,10" in text


def test_download_csv_export_rejects_docx(client, sid):
    up = client.post(
        "/api/files",
        data={"session_id": sid},
        files={"file": ("c.docx", _docx_bytes(), "application/octet-stream")},
    ).json()
    r = client.get(f"/api/files/{up['file']['id']}/download?fmt=csv")
    assert r.status_code == 400
    assert "table-like" in r.json()["detail"]


def test_download_unknown_id_404(client):
    r = client.get("/api/files/deadbeef00/download")
    assert r.status_code == 404


def test_save_to_downloads_raw_and_dedupe(client, sid, monkeypatch, tmp_path):
    dl = tmp_path / "downloads"
    monkeypatch.setenv("GINNO_DOWNLOADS", str(dl))
    body = b"a,b\n1,2\n"
    up = client.post(
        "/api/files",
        data={"session_id": sid},
        files={"file": ("t.csv", body, "text/csv")},
    ).json()
    fid = up["file"]["id"]

    r1 = client.post(f"/api/files/{fid}/save-to-downloads", json={"fmt": "raw"}).json()
    assert r1["ok"] is True and r1["name"] == "t.csv"
    assert (dl / "t.csv").read_bytes() == body

    # second save must not clobber → " (1)" suffix
    r2 = client.post(f"/api/files/{fid}/save-to-downloads", json={}).json()
    assert r2["ok"] is True and r2["name"] == "t (1).csv"
    assert (dl / "t (1).csv").is_file()


def test_save_to_downloads_csv_export(client, sid, monkeypatch, tmp_path):
    dl = tmp_path / "downloads"
    monkeypatch.setenv("GINNO_DOWNLOADS", str(dl))
    up = client.post(
        "/api/files",
        data={"session_id": sid},
        files={"file": ("报表.xlsx", _xlsx_bytes(), "application/octet-stream")},
    ).json()
    r = client.post(
        f"/api/files/{up['file']['id']}/save-to-downloads",
        json={"fmt": "csv", "sheet": "销售"},
    ).json()
    assert r["ok"] is True and r["name"] == "报表.csv"  # single sheet → no suffix
    text = (dl / "报表.csv").read_bytes().decode("utf-8-sig")
    assert "产品,金额" in text


def test_save_to_downloads_unknown_id(client):
    r = client.post("/api/files/deadbeef00/save-to-downloads", json={}).json()
    assert r["ok"] is False and "not found" in r["error"]


# ------------------- artifact metadata inspector ------------------- #
def test_artifact_metadata_and_user_corrections(client, sid):
    from ginno_runtime import server

    up = client.post(
        "/api/files",
        data={"session_id": sid},
        files={"file": ("报表.xlsx", _xlsx_bytes(), "application/octet-stream")},
    ).json()
    file_id = up["file"]["id"]
    arts = client.get("/api/artifacts?project_slug=default").json()
    art = next(a for a in arts if a["kind"] == "file")

    # Inspector payload: exact injectable schema + provenance + file facts
    meta = client.get(f"/api/artifacts/{art['id']}/metadata").json()
    assert meta["ok"] is True and meta["exists"] is True
    assert meta["schema_source"] == "computed"
    assert "产品" in meta["schema"] and meta["file"]["id"] == file_id

    # User corrections round-trip: rename + schema override + kind fix
    r = client.put(
        f"/api/artifacts/{art['id']}",
        json={"name": "2026销售报表", "schema": "[销售] 2行×2列（人工修正）", "file_kind": "table"},
    ).json()
    assert r["ok"] is True and r["artifact"]["name"] == "2026销售报表"
    meta = client.get(f"/api/artifacts/{art['id']}/metadata").json()
    assert meta["schema"] == "[销售] 2行×2列（人工修正）"
    assert meta["schema_source"] == "override"
    assert meta["file"]["kind"] == "table"  # registry correction persisted

    # The override (not the recomputed summary) is what injection now uses
    item = server._resolve_attached_files([{"id": file_id}], "default", sid)[0]
    assert item["schema"] == "[销售] 2行×2列（人工修正）"

    # Foolproof guards: unknown ids, blank names
    assert client.get("/api/artifacts/nope/metadata").json()["ok"] is False
    assert client.put("/api/artifacts/nope", json={"name": "x"}).json()["ok"] is False
    bad = client.put(f"/api/artifacts/{art['id']}", json={"name": "   "}).json()
    assert bad["ok"] is False
    assert client.get(f"/api/artifacts/{art['id']}/metadata").json()["artifact"]["name"] == "2026销售报表"


# ---- 大小限额（R3 巡检 Q1/Q2）：upload 与 attach-path 同一口径 ----


def test_upload_too_large_returns_code(client, sid):
    """upload 超限：ok:false + code=file_too_large（前端据此弹专门文案）。"""
    r = client.post(
        "/api/files",
        data={"session_id": sid},
        files={"file": ("big.bin", b"x" * (100 * 1024 * 1024 + 1), "application/octet-stream")},
    ).json()
    assert r["ok"] is False
    assert r["code"] == "file_too_large"
    assert "100MB" in r["error"]
    # 未落盘、未注册
    assert client.get(f"/api/files?session_id={sid}").json() == []


def test_attach_path_too_large_rejected_without_copy(client, sid, tmp_path):
    """attach-path（原生拖拽）超限：与 upload 同一常量拒绝，不 copyfile、
    不注册——修复原生拖拽绕过 100MB 限额（Q2）。sparse 文件省时省盘。"""
    big = tmp_path / "原生大文件.iso"
    with big.open("wb") as f:
        f.truncate(100 * 1024 * 1024 + 1)

    r = client.post(
        "/api/files/attach-path", json={"session_id": sid, "path": str(big)}
    ).json()
    assert r["ok"] is False
    assert r["code"] == "file_too_large"
    assert r["size"] == 100 * 1024 * 1024 + 1  # 前端文案呈现实际大小
    assert "100MB" in r["error"]
    # 未落盘（uploads 目录无新文件）、未注册
    from ginno_runtime import paths as gpaths

    uploads = gpaths.session_uploads_dir("default", sid)
    assert not uploads.exists() or list(uploads.iterdir()) == []
    assert client.get(f"/api/files?session_id={sid}").json() == []


def test_attach_path_normal_file_lands_and_registers(client, sid, tmp_path):
    """attach-path 正常路径回归：小文件 copyfile 落盘 + 注册 + artifact。"""
    src = tmp_path / "说明.md"
    src.write_text("# 说明\n", encoding="utf-8")

    r = client.post(
        "/api/files/attach-path", json={"session_id": sid, "path": str(src)}
    ).json()
    assert r["ok"] is True, r
    f = r["file"]
    assert f["name"] == "说明.md"
    assert f["size"] == src.stat().st_size
    assert f"/sessions/{sid}/uploads/" in f["path"]
    assert Path(f["path"]).is_file()  # 真的拷贝落盘了
    assert f["artifact_id"]
    listed = client.get(f"/api/files?session_id={sid}").json()
    assert [x["id"] for x in listed] == [f["id"]]


@pytest.mark.parametrize("other_copy", [False, True])
def test_missing_artifact_is_relinked_only_after_explicit_selection(client, sid, tmp_path, other_copy):
    from ginno_runtime import artifacts
    from ginno_runtime.files import get_registry

    vault = tmp_path / "vault"
    original = b"# Original report\n"
    target = vault / "Z original" / "report.md"
    target.parent.mkdir(parents=True)
    if other_copy:
        wrong = vault / "A unrelated" / target.name
        wrong.parent.mkdir()
        wrong.write_bytes(b"# Unrelated same-name report\n")
    source = tmp_path / target.name
    source.write_bytes(original)
    art = artifacts.add_artifact("default", "file", target.name, str(source), sid)
    registry = get_registry("default")
    entry = registry.register(target.name, source, session_id=sid, artifact_id=art["id"])
    file_id = entry["id"]
    url = f"/api/artifacts/{art['id']}"
    preview = f"/api/files/{file_id}/preview"
    download = f"/api/files/{file_id}/download"
    assert client.get(url + "/metadata").json()["exists"] is True
    assert client.get(preview).json()["ok"] is True
    assert client.get(download).content == original
    assert client.put("/api/kb/wiki/config", json={"vault_path": str(vault), "enabled": False}).is_success
    source.rename(target)

    meta = client.get(url + "/metadata?candidates=true").json()
    expected = [str(p.resolve()) for p in ([wrong, target] if other_copy else [target])]
    assert meta["relink_candidates"] == expected
    assert meta["exists"] is False and meta["file"]["id"] == file_id
    assert client.get(preview).status_code == 404
    assert client.get(download).status_code == 404
    assert client.get(url).json() == art
    assert entry["path"] == str(source.resolve())

    choice = {"path": str(target), "expected_ref": art["ref"], "expected_file_id": file_id}
    bad = client.put(url, json={"relink": {**choice, "path": str(vault / "vanished.md")}})
    assert (bad.status_code, bad.json()["error"]) == (404, "relink_invalid_target")
    stale = client.put(url, json={"relink": {**choice, "expected_file_id": "superseded"}})
    assert (stale.status_code, stale.json()["error"]) == (409, "relink_conflict")
    if other_copy:
        occupied = registry.register(wrong.name, wrong, session_id=sid)
        conflict = client.put(url, json={"relink": {**choice, "path": str(wrong)}})
        assert (conflict.status_code, conflict.json()["error"]) == (409, "relink_target_in_use")
        assert registry.find_by_path(wrong) is occupied
    assert client.get(url).json() == art
    assert entry["path"] == str(source.resolve())

    relinked = client.put(url, json={"relink": choice}).json()
    assert relinked == {"ok": True, "artifact": {**art, "ref": str(target.resolve())}}
    assert client.put(url, json={"relink": choice}).status_code == 409
    reset_registries()
    meta = client.get(url + "/metadata").json()
    assert meta["exists"] is True and meta["file"]["id"] == file_id
    assert meta["file"]["path"] == str(target.resolve())
    assert client.get(preview).json()["ok"] is True
    assert client.get(download).content == original


def test_artifact_metadata_resolves_only_local_workspace_refs(client, sid):
    from ginno_runtime import artifacts
    from ginno_runtime.session_meta import _resolve_session_meta

    source = Path(_resolve_session_meta(sid)["workspace"]) / "local.md"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(b"# Local workspace file")
    local = artifacts.add_artifact("default", "file", source.name, "./local.md", sid)
    peer = artifacts.add_artifact("default", "file", source.name, str(source), sid, origin="remote")
    remote_url = f"/api/artifacts/{peer['id']}"
    meta = client.get(f"/api/artifacts/{local['id']}/metadata").json()
    assert meta["exists"] is True
    assert meta["artifact"]["ref"] == str(source.resolve())
    assert meta["file"]["path"] == str(source.resolve())
    original_id = meta["file"]["id"]
    assert client.get(f"/api/files/{original_id}/download").content == source.read_bytes()
    remote = client.get(remote_url + "/metadata?candidates=true").json()
    assert remote["artifact"] == peer
    assert remote["exists"] is False and remote["file"] is None and remote["relink_candidates"] == []
    assert client.put(remote_url, json={"relink": {"path": str(source)}}).status_code == 409


def test_relink_registry_write_failure_restores_old_ref(client, sid, tmp_path, monkeypatch):
    from ginno_runtime import artifacts
    from ginno_runtime.files import registry

    old = tmp_path / "old.md"
    target = tmp_path / "new.md"
    old.write_text("original")
    artifact = artifacts.add_artifact("default", "file", old.name, str(old), sid)
    reg = registry.get_registry("default")
    entry = reg.register(old.name, old, session_id=sid, artifact_id=artifact["id"])
    file_id = entry["id"]
    old.rename(target)

    def fail_persist(_slug):
        raise OSError("disk write failed")

    monkeypatch.setattr(registry, "_persist", fail_persist)
    url = f"/api/artifacts/{artifact['id']}"
    response = client.put(url, json={"relink": {
        "path": str(target), "expected_ref": str(old), "expected_file_id": file_id,
    }})
    assert (response.status_code, response.json()["error"]) == (500, "relink_failed")
    assert client.get(url).json() == artifact
    assert reg.find_by_path(old)["id"] == file_id
    assert reg.find_by_path(target) is None
    assert target.read_bytes() == b"original"


def test_markdown_promotes_already_captured_build_image(client, sid):
    from ginno_runtime import artifacts, files, paths

    image = paths.session_files_dir('default', sid) / 'dist/ginno-runtime/_internal/extension_src/icons/16.png'
    image.parent.mkdir(parents=True)
    image.write_bytes(b'fixture')
    art = artifacts.add_artifact('default', 'image', image.name, str(image), sid, automatic=True)
    entry = files.get_registry('default').register(image.name, image, session_id=sid, artifact_id=art['id'])
    assert art['source'] == 'build'
    response = client.post('/api/files/resolve-image', json={'session_id': sid, 'src': str(image)})
    assert response.json()['fileId'] == entry['id']
    promoted, = artifacts.list_artifacts('default', sid)
    assert promoted['id'] == art['id'] and promoted['source'] == 'explicit'


def test_diagram_reference_uses_live_upload_mtime_and_rejects_redirects(client, sid, tmp_path):
    import os

    entry = client.post(
        "/api/files", data={"session_id": sid},
        files={"file": ("sample.drawio", b"<mxGraphModel/>", "application/xml")},
    ).json()["file"]
    path = Path(entry["path"])

    def modified():
        entries = client.get(f"/api/files?session_id={sid}").json()
        return next(e["diagram_mtime"] for e in entries if e["id"] == entry["id"])

    assert modified() == path.stat().st_mtime
    changed = int(entry["mtime"]) - 60
    os.utime(path, (changed, changed))
    assert modified() == changed
    path.unlink()
    assert modified() is None
    outside = tmp_path / "sample.drawio"
    outside.write_text("<mxGraphModel/>")
    path.symlink_to(outside)
    assert modified() is None
