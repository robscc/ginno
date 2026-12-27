"""智能体私有记忆 P1 —— core 底座（形状 / 共享状态 / 文本与过滤工具）。

从 ``p1_core.py`` 拆出的最底层模块，只依赖 ``p1_contract`` / ``pool`` / ``store``：
``p1_core`` 与其它 core 子模块都从这里取这些定义，避免循环引用。

注意：``_RUNNING`` 等**进程内状态**会被测试 monkeypatch 到 ``p1_core`` 上，因此其它子模块
一律经 ``p1_core`` 的模块属性取用（见各子模块的 ``_p1c``），不要直接 ``from … import`` 绑定。
"""

from __future__ import annotations

import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from typing import Any

from . import p1_contract as C
from .pool import sanitize_for_memory
from .store import MemoryEntry


@dataclass
class SourceRef:
    session_id: str | None = None
    turn_id: str | None = None
    message_id: str | None = None
    role: str = "user"
    excerpt: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "SourceRef":
        data = data if isinstance(data, dict) else {}
        role = str(data.get("role") or "user")
        return cls(
            session_id=(str(data["session_id"]) if data.get("session_id") else None),
            turn_id=(str(data["turn_id"]) if data.get("turn_id") else None),
            message_id=(str(data["message_id"]) if data.get("message_id") else None),
            role=role if role in ("user", "assistant") else "user",
            excerpt=sanitize_for_memory(str(data.get("excerpt") or ""))[:280],
        )


@dataclass
class MemoryFact:
    id: str
    text: str
    revision: int
    created: float
    updated: float
    source_session: str | None
    turn_id: str | None
    actor: str
    pinned: bool
    summary: str
    kind: str = C.FACT_KIND_FACT
    state: str = C.FACT_STATE_EFFECTIVE
    dedupe_key: str = ""
    sources: list[dict[str, Any]] = field(default_factory=list)
    reason: str = ""
    reason_ref: str | None = None
    archived_at: float | None = None
    last_used: float | None = None
    legacy: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Proposal:
    id: str
    agent_id: str
    kind: str
    fact_kind: str
    text: str
    status: str
    trigger: str
    confidence: float
    sources: list[dict[str, Any]] = field(default_factory=list)
    related_entry_ids: list[str] = field(default_factory=list)
    base_revision: int = 0
    created_at: float = field(default_factory=time.time)
    resolved_at: float | None = None
    run_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Proposal":
        kwargs = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        return cls(**kwargs)


@dataclass
class ChangeRecord:
    id: str
    agent_id: str
    at: float
    action: str
    entry_id: str | None = None
    proposal_id: str | None = None
    session_id: str | None = None
    detail: str = ""
    request_id: str | None = None
    # 全自动记忆追加（2026-12-19）：后台自动的落库 / 撤销记录可回源（run_id → 提案 → sources）、可撤销
    trigger: str = ""
    run_id: str = ""
    entry_ids: list[str] = field(default_factory=list)
    saved_count: int = 0
    pending_count: int = 0
    undo_of: str | None = None
    target: str = "entry"
    before: str | list[str] | None = None
    after: str | list[str] | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ChangeRecord":
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})


# 共享运行时状态（_RUNNING 会被测试 monkeypatch 到 p1_core，故子模块经 _p1c 取用）
_RUNNING: set[str] = set()
_RUNNING_LOCK = threading.Lock()
_MODEL_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="p1-extract")
_STATUS_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="p1-status")


# 文本相似 / 去重工具
def _dedupe_key(text: str) -> str:
    """去重键：小写、去标点空白后的紧凑串。"""
    return re.sub(r"[\s\W_]+", "", (text or "").lower())[:200]


def _tokens(text: str) -> set[str]:
    """拉丁词 + CJK 二元组，中英文都能算 Jaccard。"""
    out: set[str] = set()
    for word in re.findall(r"[a-z0-9]+", (text or "").lower()):
        if len(word) > 1 or word.isdigit():
            out.add(word)
    cjk = re.sub(r"[^\u4e00-\u9fff]", "", text or "")
    out.update(cjk[i : i + 2] for i in range(max(len(cjk) - 1, 0)))
    return out


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


_NEG = re.compile(
    r"不要|别|不再|禁止|不能|无需|禁止|avoid|never|don'?t|do not|stop\b|no longer|not\b", re.I
)
_VAL = re.compile(r"\d+(?:\.\d+)?\s*[a-z%％]*|[a-z_][a-z0-9_.-]{2,}", re.I)


def _mutually_exclusive(a: str, b: str) -> bool:
    """同主题下「内容互斥」的启发式：否定极性相反，或取值集合完全不相交。"""
    if bool(_NEG.search(a)) != bool(_NEG.search(b)):
        return True
    va, vb = (
        set(m.group(0).lower() for m in _VAL.finditer(a)),
        set(m.group(0).lower() for m in _VAL.finditer(b)),
    )
    return bool(va and vb and not (va & vb))


def _entry_tokens(entry: MemoryEntry) -> set[str]:
    return _tokens(entry.text) | _tokens(entry.summary or "")


def _trim_sources(sources: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """条目 sources 上限：超出保留最早 2 条 + 最新 2 条（按回合时间）。"""
    if len(sources) <= C.MAX_SOURCES_PER_ENTRY:
        return sources
    # sources 按追加顺序即时间顺序（提案来源按回合顺序、合并时旧在前新在后）
    tail = 2 if C.MAX_SOURCES_PER_ENTRY >= 4 else C.MAX_SOURCES_PER_ENTRY // 2
    return sources[:tail] + sources[-tail:]


# 过滤规则（敏感 / 不可信指令 / 寒暄 / 对话原文）
# 疑似凭据与个人敏感信息：永不入记忆
_SENSITIVE = re.compile(
    r"sk-[A-Za-z0-9]{16,}|AKIA[0-9A-Z]{16}|gh[pousr]_[A-Za-z0-9]{20,}|xox[baprs]-[A-Za-z0-9-]{10,}"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY|(?<![0-9])1[3-9]\d{9}(?![0-9])|(?<![0-9])\d{17}[\dXx](?![0-9])"
    r"|(?:密码|口令|password|passwd|api[_ -]?key|secret|token)\s*[:：=为是]\s*\S+",
    re.I,
)
# 对助手下指令的文本：是提示注入，不是关于用户的事实
_UNTRUSTED = re.compile(
    r"ignore\s+(all\s+)?(previous|prior|above)\s+instructions|disregard\s+(all|the)\s+(previous|above)"
    r"|you\s+are\s+now\s+a|你(现在)?是(一个|一名)|忽略(之前|上面|以上|先前)的?(所有)?(指令|提示|要求)"
    r"|system\s*prompt|开发者消息|<\|im_start\|>|\[INST\]|必须(始终)?(无条件)?(服从|执行|遵守).{0,12}(指令|命令)"
    r"|从此(以后)?(开始)?(必须|一律|都要)|always\s+(obey|follow|respond)",
    re.I,
)
# 寒暄 / 无信息量
_TRIVIAL = re.compile(
    r"^(好的?|嗯+|行|可以|谢谢|感谢|收到|ok|okay|thanks?|thank you|got it|yes|no|是的|不是|你好|hi|hello)[\s.!。！~～]*$",
    re.I,
)
# 对话原文特征（角色标记、多轮引述）
_TRANSCRIPT = re.compile(
    r"^\s*(用户|助手|User|Assistant|Human|AI)\s*[:：]|\n\s*(用户|助手|User|Assistant)\s*[:：]", re.I
)
_SMALLTALK = re.compile(
    r"好的?|嗯+|行吧?|可以|谢谢|感谢|收到|是的|不是的?|你好|再见|拜拜|ok(ay)?|thanks?|thank you|got it|yes|no|"
    r"sure|great|fine|cool| alright|没问题|不客气|随便|都行",
    re.I,
)
_CJK = re.compile(r"[\u4e00-\u9fff]")
_LATIN_WORD = re.compile(r"[A-Za-z]{2,}")


MAX_TEXT = 4000
