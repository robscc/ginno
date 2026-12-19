"""Turn capture routing by MemoryScope (技术方案 §6「默认写入」列).

|执行环境|capture 去向|
|---|---|
|原生个人|绑定智能体的私有池 ``agents/<id>/.memory/pool``（capture=review 时不被动采集回合）|
|团队实例 / 子树|该实例的候选文件 ``teams/<tid>/members/<iid>/memory-candidates.jsonl``（不进任何私有池/全局池）|
|团队主会话 / 话题|``teams/<tid>/memory-candidates.jsonl``（接受后才进 TEAM.md，需确认）|
|hindsight / off / 身份不明|不采集|

被动采集（回合结束）一律走这里且默认先审。工具 ``memory_save`` 的去向看
``scope.direct_save``：个人 ``write_target=agent`` → 直接进本人私有记忆；
否则同样走这里成为候选（个人 → 私有池；团队实例 → 候选文件）。

全自动（``capture=auto-save`` × ``write_target=agent`` × 本人个人原生会话）：每个采集成功的
回合经 ``queue_auto_turn`` 交给 ``p1_auto`` 的后台短延迟合批循环提炼，不等私有池阈值。
这里只做 O(1) 入队，绝不调模型、绝不阻塞回合。
"""

from __future__ import annotations

import json
import logging
import time

from .pool import append_to_pool
from .scope import MemoryScope

_log = logging.getLogger("ginno.memory.capture")


def candidate_path(scope: MemoryScope):
    """Candidate file for this team scope (main / topic → team root, instance → beside its notes)."""
    from .team_candidates import candidate_path as _path

    return _path(scope.team_id, scope.instance_id)


def append_team_candidate(scope: MemoryScope, session_id: str, text: str, *, cited: bool = False,
                          tags: list[str] | None = None, turn_id: str | None = None) -> bool:
    """Append a sanitized *candidate* (deduped by turn + content). Never writes
    a memory pool, notes or TEAM.md — only the user's review does that."""
    from .team_candidates import append_candidate

    return append_candidate(
        scope.team_id, scope.instance_id, session_id=session_id, agent_id=scope.agent_id, content=text,
        cited=cited, tags=tags, turn_id=turn_id, team_role=scope.team_role,
    ) is not None


def capture_turn(scope: MemoryScope, session_id: str, text: str, *, cited: bool = False,
                 tags: list[str] | None = None, turn_id: str | None = None,
                 user_message_id: str | None = None, user_text: str | None = None) -> bool:
    """Route one sanitized turn into the scope's write target. Returns False when nothing was written.

    ``user_message_id`` / ``user_text`` are the trusted provenance of this reply (the finalize
    stage passes the turn's own user row id and text). When given, they are stored on the private
    pool sample together with a ``capture_proof`` — the policy under which the sample was allowed
    — and a per-session capture evidence marker is written for the archive trigger
    (``memory/p1/capture-evidence.json``). Automatic paths use that evidence instead of guessing.
    """
    if not scope.capture or not text.strip():
        return False
    user_text = _plain_user_text(user_text)
    if scope.is_team:
        return append_team_candidate(scope, session_id, text, cited=cited, tags=tags, turn_id=turn_id)
    from ..knowledge.config import load_knowledge_config

    try:
        cfg = load_knowledge_config()
        global_capture, auto_summarize = bool(cfg.capture), bool(cfg.auto_summarize)
    except Exception:  # noqa: BLE001 — 配置读不出 = 无法证明被允许，不写证据
        global_capture, auto_summarize = False, False
    if user_message_id and (not global_capture or not scope.passive_capture):
        return False
    if user_message_id and scope.auto_save:
        # 全自动个人回合：池样本会无人审核地进入提炼。用户明确说「别记这个」、疑似凭证 / 个人敏感信息、
        # 对助手下指令的注入文本，在这里就不落池、不写证据、不入队（与 p1_core.allow_automatic_input 同一规则；
        # 先审策略不经这里——那些回合只产待审提案，由用户自己决定）。
        from .p1_core import allow_automatic_input

        if not allow_automatic_input(user_text or "", text):
            _log.info("auto_turn_capture_rejected session=%s", session_id)
            return False
    # 采集证明：这一刻「就是全自动」才成立——策略 capture=auto-save × write_target=agent、全局采集开着、
    # 全局自动提炼开着、会话是原生模式。缺任一字段的旧样本不算证明（自动路径只认四项齐全）。
    proof = {"policy": str(scope.policy.get("capture") or ""), "write_target": str(scope.policy.get("write_target") or ""),
             "global": global_capture, "auto_summarize": auto_summarize, "mode": scope.mode, "at": time.time()}
    written = append_to_pool(
        session_id, scope.agent_id, text, cited=cited, tags=tags, target="agent",
        user_message_id=user_message_id if user_message_id else None,
        user_text=user_text if user_message_id else None,
        capture_proof=proof if user_message_id else None,
    )
    if written and user_message_id:
        try:
            note_capture_evidence(scope.agent_id, session_id, user_message_id,
                                  auto=bool(scope.auto_save) and auto_summarize and global_capture)
        except Exception:  # noqa: BLE001 — 证据只是加速器，写失败不影响已落盘的样本
            _log.debug("capture_evidence_write_failed", exc_info=True)
    return written


# ------------------------------------------------------- fully automatic ----

def queue_auto_turn(scope: MemoryScope, session_id: str, user_message_id: str | None) -> bool:
    """把一个**采集成功**的全自动回合交给后台合批循环（短延迟后提炼，单回合也提炼）。

    只收 ``scope.auto_save``（capture=auto-save × write_target=agent × 本人个人原生会话）且带
    用户行 id 的回合；稳定 ID = 用户行 id（同一回合重复入队幂等）。O(1) 入队后立即返回，
    模型调用在独立后台线程里跑：不阻塞聊天，也不占用 scheduler 的 tick。"""
    if not user_message_id or not scope.auto_save or scope.session_id != session_id:
        return False
    if not scope.passive_capture:
        return False
    try:
        from ..knowledge.config import load_knowledge_config

        if not load_knowledge_config().auto_summarize:
            return False   # 全局自动提炼关着：没有后台提炼，自动保存无从发生（面板显示被降级为先审）
    except Exception:  # noqa: BLE001 — 配置读不出 = 无法证明被允许，不入队
        return False
    try:
        from . import p1_auto

        return p1_auto.queue_auto_turn(scope.agent_id, session_id, str(user_message_id))
    except Exception:  # noqa: BLE001 — 自动路径绝不打断回合
        _log.debug("auto_turn_queue_failed", exc_info=True)
        return False


def _plain_user_text(value: object) -> str | None:
    """用户原文 → 纯文本。回合文本可能是多模态内容（``[{"type":"text",...},...]``），
    只取 text 片段拼接；其它类型 / 空串 → None（不写证据，也不让类型错误打断回合）。"""
    if value is None:
        return None
    if isinstance(value, str):
        return value or None
    if isinstance(value, (list, tuple)):
        parts = [str(p.get("text") or "") for p in value if isinstance(p, dict) and p.get("type") == "text"]
        return "".join(parts) or None
    return str(value) or None


def note_capture_evidence(agent_id: str | None, session_id: str, user_message_id: str,
                         *, auto: bool = False) -> dict:
    """Record "passive capture was **allowed** when this user message was answered".

    Store only exact IDs within the bounded history window. ``auto=True`` 另把这条用户行 id 记进
    ``auto_ids``：采集那一刻就是全自动（capture=auto-save × write_target=agent × 全局采集 × 全局自动提炼）。
    调用方只在四项齐全时传 ``auto=True``（与池样本 ``capture_proof`` 同条件）。只有
    ``auto_ids`` 里的回合才允许被**自动写入**；先审期间采集的回合不因后来切到全自动而被倒灌，
    升级前没有 ``auto_ids`` 的证据行同样不触发自动写入。
    """
    from .p1_contract import MAX_HISTORY_TURNS_PER_SESSION

    if not agent_id or not session_id or not user_message_id:
        return {}
    from .store import _lock, agent_store

    store = agent_store(agent_id)
    path = store.work_dir / "p1" / "capture-evidence.json"
    with _lock(f"p1:{store.key}"):
        try:
            data = json.loads(path.read_text(encoding="utf-8") or "{}")
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        row = data.get(session_id) if isinstance(data.get(session_id), dict) else {}
        ids = _proven_ids(row)
        if user_message_id not in ids:
            ids.append(user_message_id)
        ids = ids[-MAX_HISTORY_TURNS_PER_SESSION:]
        auto_ids = _auto_ids(row)
        if auto and user_message_id not in auto_ids:
            auto_ids.append(user_message_id)
        auto_ids = [uid for uid in auto_ids if uid in ids][-MAX_HISTORY_TURNS_PER_SESSION:]
        data[session_id] = {"user_message_id": user_message_id, "user_message_ids": ids,
                            "auto_ids": auto_ids,
                            "count": len(ids), "at": time.time()}
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
        return dict(data[session_id])


def read_capture_evidence(agent_id: str, session_id: str) -> dict:
    """The capture-evidence row of one session (``{}`` when none / unreadable)."""
    from .store import agent_store

    try:
        store = agent_store(agent_id)
        data = json.loads((store.work_dir / "p1" / "capture-evidence.json").read_text(encoding="utf-8") or "{}")
        row = data.get(session_id) if isinstance(data, dict) else None
        return dict(row) if isinstance(row, dict) else {}
    except Exception:  # noqa: BLE001 — 没有证据就按没有处理
        return {}


def _proven_ids(evidence: dict) -> list[str]:
    ids = evidence.get("user_message_ids", [evidence.get("user_message_id")])
    return [uid for uid in ids if isinstance(uid, str) and uid] if isinstance(ids, list) else []


def _auto_ids(evidence: dict) -> list[str]:
    """采集时就是全自动的用户行 id（证据行的 ``auto_ids``；旧行没有 → 空）。"""
    ids = evidence.get("auto_ids")
    return [uid for uid in ids if isinstance(uid, str) and uid] if isinstance(ids, list) else []


def proven_turns(evidence: dict, turns: list[dict]) -> list[dict]:
    # A later opt-in never authorizes earlier turns or gaps in collection.
    allowed = set(_proven_ids(evidence))
    return [turn for turn in turns if turn.get("user_message_id") in allowed]


def maybe_auto_distill_private(scope: MemoryScope, cfg, *, threshold: int | None = None) -> bool:
    """Private-pool counterpart of ``effects._maybe_auto_distill``.

    When the bound agent's private pool reaches ``pool_flush_threshold`` and no
    private draft is pending, project it into a PENDING review draft. Never LLM,
    never auto-applied: a private draft only becomes memory through
    ``accept_agent_draft`` (or the panel's 接受). Team candidates have no
    automatic distillation at all. Returns True when a draft was created.
    """
    if not scope.identity_ok or scope.is_team or not scope.capture:
        return False
    from .agent_drafts import MIN_DRAFT_SAMPLES, build_agent_draft, list_agent_drafts
    from .pool import read_pool

    if scope.auto_save:
        return False   # 全自动的池样本只由回合循环（p1_auto.queue_auto_turn）消费：不再有第二条自动应用路径
    limit = max(int(threshold or getattr(cfg, "pool_flush_threshold", 0) or 30), MIN_DRAFT_SAMPLES)
    if len(read_pool(scope.agent_id)) < limit:
        return False
    if list_agent_drafts(scope.agent_id, status="pending"):
        return False
    return bool(build_agent_draft(scope.agent_id).get("draft"))
