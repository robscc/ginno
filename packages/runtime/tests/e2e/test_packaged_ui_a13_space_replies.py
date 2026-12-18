"""Packaged-UI e2e（agent13 QA space）：回帖幂等与话题投递落点（P09-03 / P08-02 / P09-01）。

it_20 证据表里 P09-03 只有 tests/api 层的幂等台账断言，P08-02 / P09-01 的打包 UI
用例只核对投递台账，**没有核对成员回帖到底落进了哪条公共流**。这里用真实 turn
（假模型按针词路由返回固定回帖正文）补三层证据：

1. ``test_p09_03_action_key_ledger_idempotency``：同一动作键重放 → 同一回执、台账
   1 条、预算不重复扣；同键不同正文 → 409 IDEMPOTENCY_CONFLICT；UI 回执面板 1 行。
2. ``test_p09_03_reply_once_in_named_topic_stream``（严格）：成员回帖必须落在**被点名
   话题**的公共流里、id = ``team-reply-<delivery_id>``、署名带昵称+短 ID、回执
   delivered；页面重载后只有一张回帖卡；向页面重放两条重复的 ``team.reply`` 帧仍只有
   一张；同话题另一成员实例 0 次投递（P08-02）；另一话题无本话题工作记录。
3. ``test_p09_03_receipt_panel_state_matches_ledger``：回执面板的状态标签/说明文字与
   服务端台账一致（待核实 / 已送达都有文字说明，不只靠颜色），1280 en + 390 zh。

运行模式与防假绿同 test_packaged_ui_tasks_overview。
"""

from __future__ import annotations

import json
import re

import pytest
from playwright.sync_api import expect, sync_playwright
import test_packaged_ui_a13_space_harness as H

pytestmark = pytest.mark.e2e

TOPIC = "同题"


def _setup(port: int, routed: dict[str, str]) -> dict:
    team = H.create_team(port, "回帖幂等群")
    a = H._api(port, "POST", f"/api/teams/{team['id']}/members",
               {"agent_id": "research", "display_name": "研究员"})["member"]
    b = H._api(port, "POST", f"/api/teams/{team['id']}/members",
               {"agent_id": "research", "display_name": "研究员"})["member"]
    other = H._api(port, "POST", f"/api/teams/{team['id']}/topics", {"title": "另一话题"})["topic"]
    tp = H._api(port, "POST", f"/api/teams/{team['id']}/topics", {"title": TOPIC})["topic"]
    team_now = H._api(port, "GET", f"/api/teams/{team['id']}")["team"]
    return {"id": team["id"], "name": team["name"], "a": a, "b": b, "topic": tp, "other": other,
            "main": team_now["main_session_id"]}


def _reply_messages(port: int, sid: str) -> list[dict]:
    return [m for m in H.history_messages(port, sid) if m.get("id", "").startswith("team-reply-")]


def _msg_text(m: dict) -> str:
    # history API 返回 UI 气泡，正文与元数据由 messages_ui 序列化。
    return "".join(b["text"] for b in m["blocks"] if b["kind"] == "text")


def test_p09_03_action_key_ledger_idempotency(tmp_path):
    H._require_runtime()
    sidecar, log = H.spawn(tmp_path, routed={"QAASK-IDEM": "幂等回帖正文"})
    port = sidecar.port
    try:
        g = _setup(port, {})
        tid, tp = g["id"], g["topic"]["topic_id"]
        body = {"instance_id": g["a"]["instance_id"], "text": "QAASK-IDEM 请回答", "topic_id": tp}

        first = H._api(port, "POST", f"/api/teams/{tid}/deliver", {**body, "action_key": "qa-key-1"})
        did = first["delivery_id"]
        H.wait_delivery_settled(port, tid, tp)

        # 同键同载荷重放：返回原回执，不再投递、不再扣预算。
        replay = H._api(port, "POST", f"/api/teams/{tid}/deliver", {**body, "action_key": "qa-key-1"})
        assert replay.get("replay") is True and replay["delivery_id"] == did, replay
        # 同键不同正文：409，不另投递、不另扣预算。
        status, raw = H.http_raw(port, "POST", f"/api/teams/{tid}/deliver",
                                 {**body, "text": "QAASK-IDEM 改过的正文", "action_key": "qa-key-1"})
        assert status == 409 and json.loads(raw).get("code") == "IDEMPOTENCY_CONFLICT", (status, raw)

        rows = H.deliveries(port, tid, tp)
        assert len(rows) == 1 and rows[0]["delivery_id"] == did, rows
        assert H.topic(port, tid, tp)["budget"]["used"] == 1
        assert H.deliveries(port, tid, g["other"]["topic_id"]) == []

        with sync_playwright() as pw:
            browser, page = H.new_page(pw, width=1280, height=800, locale="en", theme="light")
            try:
                H.open_team(page, port, g["name"])
                H.select_topic(page, TOPIC)
                page.get_by_test_id("topic-receipts-toggle").click()
                panel = page.get_by_test_id("topic-deliveries")
                expect(panel).to_be_visible()
                expect(panel.locator("li")).to_have_count(1)
                expect(panel.locator("li").first).to_contain_text(g["a"]["instance_id"][-4:])
                expect(page.get_by_text(re.compile(r"Responses 1\s*/\s*6")).first).to_be_visible()
                assert panel.get_by_test_id("topic-retry").count() == 0  # 非 failed：没有重试入口
            finally:
                browser.close()
        H.save_evidence("P09-03", "ledger-idempotency.json", {
            "build": H.build_fingerprint(port), "first": first, "replay": replay,
            "conflict": {"status": status, "body": json.loads(raw)},
            "deliveries": rows, "budget": H.topic(port, tid, tp)["budget"],
        })
    finally:
        sidecar.stop()


def test_p09_03_reply_once_in_named_topic_stream(tmp_path):
    """严格断言（不改标准）：回帖落点、幂等 id、回执三态、重载与重复帧都只留一张。"""
    H._require_runtime()
    reply_body = "幂等回帖正文"
    sidecar, log = H.spawn(tmp_path, routed={"QAASK-REPLY": reply_body})
    port = sidecar.port
    try:
        g = _setup(port, {})
        tid, tp = g["id"], g["topic"]["topic_id"]
        a_short = g["a"]["instance_id"][-4:]
        r = H._api(port, "POST", f"/api/teams/{tid}/deliver", {
            "instance_id": g["a"]["instance_id"], "text": "QAASK-REPLY 请回答", "topic_id": tp,
            "action_key": "qa-reply-1"})
        did = r["delivery_id"]
        rows = H.wait_delivery_settled(port, tid, tp)
        H.wait_requests(log, "QAASK-REPLY")
        problems: list[str] = []

        # —— 服务端：回执 delivered（turn 真跑了且模型有请求为证）——
        if r["receipt"] != "delivered":
            problems.append(f"receipt={r['receipt']} (turn 确已执行：模型输入台账有 QAASK-REPLY 请求)")
        # —— 服务端：回帖落在被点名话题的公共流，id 由 delivery_id 确定 ——
        # 投递回执表示已启动，等待独立的公共流回帖写入后再核查数量和来源。
        import time

        deadline = time.monotonic() + 12
        while True:
            topic_replies = _reply_messages(port, g["topic"]["main_session_id"])
            if topic_replies or time.monotonic() >= deadline:
                break
            time.sleep(0.1)
        main_replies = _reply_messages(port, g["main"])
        other_replies = _reply_messages(port, g["other"]["main_session_id"])
        if len(topic_replies) != 1:
            problems.append(f"话题公共流应有 1 条回帖，实际 {len(topic_replies)}；"
                            f"团队主流 {len(main_replies)} 条、另一话题 {len(other_replies)} 条")
        if topic_replies and topic_replies[0]["id"] != f"team-reply-{did}":
            problems.append(f"回帖 id 应为 team-reply-{did}，实际 {topic_replies[0].get('id')}")
        if topic_replies and _msg_text(topic_replies[0]) != reply_body:
            problems.append(f"回帖正文应为路由回复，实际 {_msg_text(topic_replies[0])!r}")
        if topic_replies:
            meta = topic_replies[0]["teamReply"]
            assert meta["delivery_id"] == did
            assert meta["instance_id"] == g["a"]["instance_id"]
            assert meta["member_session_id"] == rows[0]["target_sid"] != g["a"]["session_id"]
            if meta.get("topic_id") != tp:
                problems.append(f"回帖元数据 topic_id={meta.get('topic_id')!r}，应为 {tp!r}")
            if meta.get("instance_label") != f"研究员 ·{a_short}":
                problems.append(f"回帖署名={meta.get('instance_label')!r}，应为 '研究员 ·{a_short}'")
        if main_replies:
            problems.append(f"团队主流（默认话题）出现 {len(main_replies)} 条本应属于话题的回帖")
            if not str(main_replies[0].get("id", "")).startswith(f"team-reply-{did}"):
                problems.append(f"主流里该回帖 id={main_replies[0].get('id')!r} 未按 delivery_id 确定（重复回执事件无法原位合并）")
        # —— P08-02：同身份另一实例 0 次投递 ——
        if any(d["target_instance"] == g["b"]["instance_id"] for d in rows):
            problems.append("同身份的另一实例被投递")

        # —— 显示：话题页只有一张回帖卡；重载仍一张；重放两条重复 team.reply 帧仍一张 ——
        with sync_playwright() as pw:
            browser, page = H.new_page(pw, width=1280, height=800, locale="en", theme="light")
            try:
                sockets = []

                def _on_ws(ws):
                    # 透传真实流量（页面 ↔ sidecar），同时保留句柄用于注入重复帧。
                    server = ws.connect_to_server()
                    ws.on_message(lambda m: server.send(m))
                    server.on_message(lambda m: ws.send(m))
                    sockets.append(ws)

                page.route_web_socket(re.compile(r".*/api/ws/sessions/.*"), _on_ws)
                H.open_team(page, port, g["name"])
                H.select_topic(page, TOPIC)
                page.wait_for_load_state("networkidle")
                card = page.get_by_text(reply_body, exact=True)
                live = card.count()
                if live != 1:
                    problems.append(f"话题页应显示 1 张回帖卡，实际 {live}")
                badge = page.get_by_text("reply", exact=True)
                if badge.count() != live:
                    problems.append(f"回帖徽标数 {badge.count()} 与回帖正文数 {live} 不一致")
                page.reload(wait_until="load")
                H.select_topic(page, TOPIC)
                page.wait_for_load_state("networkidle")
                after_reload = card.count()
                if after_reload != live:
                    problems.append(f"重载后回帖卡 {after_reload} 张，重载前 {live} 张")

                # 模拟重复回帖事件：把同一帧（真实事件形状）连发两次给页面。
                frame = json.dumps({
                    "event": "team.reply", "frame_session": g["topic"]["main_session_id"],
                    "team_id": tid, "instance_id": g["a"]["instance_id"], "agent_id": "research",
                    "display_name": "研究员", "message_id": f"team-reply-{did}", "text": reply_body,
                    "truncated": False, "member_session_id": rows[0].get("target_sid") or "",
                    "instance_label": f"研究员 ·{a_short}", "topic_id": tp, "delivery_id": did,
                    "reply_to": "", "hop": 0, "stopped": False,
                }, ensure_ascii=False)
                topic_sockets = [s for s in sockets if g["topic"]["main_session_id"] in s.url]
                if not topic_sockets:
                    problems.append("页面没有打开话题公共流的 WebSocket（无法注入重复帧）")
                else:
                    for _ in range(2):
                        topic_sockets[-1].send(frame)
                    page.wait_for_timeout(800)
                    after_dup = card.count()
                    dup_note = {"frames": 2, "cards_before": after_reload, "cards_after": after_dup}
                    if after_dup != after_reload:
                        problems.append(f"重放 2 条重复回帖帧后回帖卡 {after_dup} 张（应为 {after_reload}）")
                shot = H.evidence_dir("P09-03") / "reply-topic-1280-en-light.png"
                page.screenshot(path=str(shot))
            finally:
                browser.close()

        # —— 预算不重复扣 ——
        if H.topic(port, tid, tp)["budget"]["used"] != 1:
            problems.append(f"预算 used={H.topic(port, tid, tp)['budget']['used']}，应为 1")
        H.save_evidence("P09-03", "reply-in-named-topic.json", {
            "build": H.build_fingerprint(port), "problems": problems, "receipt": r,
            "topic_replies": topic_replies, "main_replies": main_replies, "deliveries": rows,
            "sidecar_log_tail": _log_tail(tmp_path), "duplicate_frames": dup_note,
        })
        assert not problems, "\n".join(problems)
    finally:
        sidecar.stop()


def _log_tail(tmp_path, n: int = 40) -> list[str]:
    p = tmp_path / "logs" / "sidecar.log"
    if not p.exists():
        return []
    keep = [ln for ln in p.read_text(encoding="utf-8").splitlines()
            if re.search(r"team_|turn_start|turn_done", ln) and "GET /api" not in ln]
    return keep[-n:]


def _ui_kind(state: str) -> str:
    """与前端 receiptKind 同映射（stalled → unconfirmed）。"""
    return {"delivered": "delivered", "queued": "queued", "stopped": "stopped",
            "pending": "pending"}.get(state, "unconfirmed")


_STATE_TEXT = {  # UI kind -> (en, zh-CN) 标签（messages/*/chat.json team.topic.state）
    "delivered": ("Delivered", "已送达"), "unconfirmed": ("Unverified", "待核实"),
    "pending": ("Delivering", "投递中"), "queued": ("Queued", "排队中"),
    "failed": ("Not delivered", "未送达"), "blocked": ("Waiting on approval · not delivered", "等待审批 · 未投递"),
    "stopped": ("Stopped", "已停止"),
}


@pytest.mark.parametrize("width,height,locale,theme", [(1280, 800, "en", "light"), (390, 844, "zh-CN", "dark")])
def test_p09_03_receipt_panel_state_matches_ledger(tmp_path, width, height, locale, theme):
    """回执面板：状态有独立文字（不只靠颜色）、与台账一致、待核实带说明且无重发按钮；
    桌面 1280 en 浅色 / 窄屏 390 zh 深色均无横向溢出、面板行可达。"""
    H._require_runtime()
    sidecar, log = H.spawn(tmp_path, lang=locale, routed={"QAASK-STATE": "ok"})
    port = sidecar.port
    try:
        g = _setup(port, {})
        tid, tp = g["id"], g["topic"]["topic_id"]
        H._api(port, "POST", f"/api/teams/{tid}/deliver", {
            "instance_id": g["a"]["instance_id"], "text": "QAASK-STATE 请回答", "topic_id": tp})
        rows = H.wait_delivery_settled(port, tid, tp)
        state = _ui_kind(rows[0]["state"])
        with sync_playwright() as pw:
            browser, page = H.new_page(pw, width=width, height=height, locale=locale, theme=theme, zoom=1.0)
            try:
                H.open_team(page, port, g["name"])
                H.select_topic(page, TOPIC)
                page.get_by_test_id("topic-receipts-toggle").click()
                panel = page.get_by_test_id("topic-deliveries")
                expect(panel).to_be_visible()
                li = panel.locator("li")
                expect(li).to_have_count(1)
                expect(li.first).to_have_attribute("data-receipt", state)
                expect(li.first).to_contain_text(_STATE_TEXT[state][0 if locale == "en" else 1])
                expect(li.first).to_contain_text(f"研究员 ·{g['a']['instance_id'][-4:]}")
                if state in ("stalled", "pending"):
                    expect(li.first).to_contain_text(
                        "never resent automatically" if locale == "en" else "不会自动重发")
                expect(panel.get_by_test_id("topic-retry")).to_have_count(0)
                H.in_viewport(li.first, f"{width} {locale} receipt row")
                H.no_horizontal_overflow(page, f"{width} {locale}")
                out = H.evidence_dir("P09-03")
                page.screenshot(path=str(out / f"receipt-{width}-{locale}-{theme}-{state}.png"))
                H.save_evidence("P09-03", f"receipt-{width}-{locale}-{theme}.json", {
                    "build": H.build_fingerprint(port), "ledger_state": rows[0]["state"], "ui_kind": state,
                })
            finally:
                browser.close()
    finally:
        sidecar.stop()
