"""Replay the exact create request captured from the exported UI against its isolated sidecar."""

import pytest
import test_packaged_ui_delegated_chat as chat
from test_packaged_ui_delegated_chat import delegated_app  # noqa: F401

pytestmark = pytest.mark.e2e


def test_create_retry_cannot_change_close_consent(delegated_app):  # noqa: F811
    app = delegated_app
    chat.start_session(app)
    with app.page.expect_request(lambda req: req.url.endswith(chat.BASE) and req.method == "POST") as captured:
        _, mandate_id = chat.prepare(app, "review")
    request = captured.value
    original = request.post_data_json
    assert not original.get("close_linkage")
    client = app.page.request
    rejected = client.post(request.url, data={**original, "close_linkage": True})
    assert rejected.status == 409 and "different payload" in rejected.text()
    replay = client.post(request.url, data={**original, "close_linkage": False})
    assert replay.status == 200 and replay.json()["id"] == mandate_id
    assert replay.json()["close_linkage"] is False
    assert len(app.model.inputs) == 1 and chat.submits(app) == []
