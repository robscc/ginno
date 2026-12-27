"""Cache mixin for the file checkpointer (hot records / materialized parents).

Split out of ``checkpointer.py`` (structural refactor, no behavior change).
``FileCheckpointer`` inherits this; the class-level cache attributes stay
reachable as ``FileCheckpointer._HOT`` / ``_PARENT`` / ``_TUPLE_CACHE``.

Methods that read module globals monkeypatched through
``ginno_runtime.checkpointer`` (``_file_sig`` / ``_read_tail``) stay in
``checkpointer.py``.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import OrderedDict
from typing import Any

from .checkpoint_fingerprint import Fingerprints
from .checkpoint_log import _fold_onto, _load_typed

_log = logging.getLogger(__name__)

_MESSAGES_CHANNEL = "messages"


class _CheckpointCacheMixin:
    # own pending-writes policy, including on cache hits across instances.
    _TUPLE_CACHE: OrderedDict[tuple[str, str], tuple[tuple[int, ...], dict]] = OrderedDict()
    _TUPLE_CACHE_LOCK = threading.Lock()
    _TUPLE_CACHE_BUDGET = 64 * 1024 * 1024
    _TUPLE_CACHE_BYTES: "dict[tuple[str, str], int]" = {}
    _TUPLE_CACHE_TOTAL = 0

    # ---- 写路径热缓存（2026-12-12 回合循环开销治理）----
    # 剖析（100 轮工具调用、零耗时假模型）：单次 put 约 30ms，其中 _read_hot
    # 的尾窗 fold 约 16ms、_try_messages_delta 的父链物化 + 前缀指纹约 10ms。
    # 两者都是「磁盘上不可变内容的纯函数」，在一次写和下一次写之间反复重算。
    #
    # _HOT：_read_hot 的尾窗 fold 结果，类级共享（sessions.py 等每请求新建
    # 实例），按 (slug, sid) 存、按 _file_sig 校验。任何改动文件的操作都会
    # 改变签名（另一个实例/进程的写入、truncate_to、原子重写、切段）→ 失效
    # 回源。本进程自己的追加由 _commit_hot 把刚提交的事件按 _fold_events
    # 的同一规则折叠到旧记录上（copy-on-write，见 _fold_onto）；提交前后
    # 的签名与缓存签名对不上时一律丢弃缓存，绝不带着不确定的状态续用。
    #
    # _PARENT：_try_messages_delta 需要的父检查点物化结果与消息字节指纹，
    # 按 checkpoint_id 缓存。条目一旦落盘就不会变（truncate 只改折叠视图）。
    # 线性追加时每次 put 的父都是上一次刚写的检查点，所以不是「读时查找」
    # 而是「写时递增」：put 提交后 _seed_parent 用刚写入的增量在父视图上
    # 折出 新检查点的视图与指纹（与磁盘重建走同一个 _apply_delta），下一次
    # put 直接命中，不再走 delta 链、不再重算父侧指纹。冷启动（或缓存被
    # 外部写入打掉后）的第一次从日志推导。签名变化即整体重建。
    #
    # Only decoded log data is cached. Reducer provenance narrows eligibility
    # but never exempts live values from comparison against that data.
    _HOT: "OrderedDict[tuple[str, str], tuple[tuple[int, int, int], dict]]" = OrderedDict()
    _HOT_LOCK = threading.Lock()
    # Allow more small active sessions without retaining eight giant logs.
    # File size is a conservative proxy for encoded tail size, not an RSS cap.
    _HOT_MAX = 8
    _LOG_BUDGET = 128 * 1024 * 1024
    _PARENT: "OrderedDict[tuple[str, str], dict[str, Any]]" = OrderedDict()
    _PARENT_LOCK = threading.Lock()
    _PARENT_MAX_SESSIONS = _HOT_MAX
    _PARENT_KEEP = 4
    # Process-wide retained fingerprint budget, including list/tuple overhead.
    _FP_BUDGET = 32 * 1024 * 1024


    @classmethod
    def _trim_sessions(cls, cache, limit, signature):
        # Preserve the old two-session working set even for very large logs.
        while len(cache) > limit or (
            len(cache) > 2 and sum(signature(v)[2] for v in cache.values()) > cls._LOG_BUDGET
        ):
            cache.popitem(last=False)


    @staticmethod
    def _hot_key(project_slug: str, session_id: str) -> tuple[str, str]:
        return (project_slug, str(session_id))


    def _drop_caches(self, session_id: str) -> None:
        """Forget every cached view of this session's log (truncate / rewrite)."""
        key = self._hot_key(self.project_slug, session_id)
        with type(self)._HOT_LOCK:
            type(self)._HOT.pop(key, None)
        with type(self)._PARENT_LOCK:
            type(self)._PARENT.pop(key, None)


    def _peek_hot_sig(self, session_id: str) -> tuple[int, int, int] | None:
        key = self._hot_key(self.project_slug, session_id)
        with type(self)._HOT_LOCK:
            hit = type(self)._HOT.get(key)
            return hit[0] if hit is not None else None


    def _commit_hot(
        self,
        session_id: str,
        events: list[dict],
        sig_used: tuple[int, int, int] | None,
        bracket: "tuple[tuple[int, int, int] | None, tuple[int, int, int] | None, bool] | None",
    ) -> bool:
        """Advance the caches over our own append, or drop them when unsure.

        Returns True when the caches now describe the log as of this append.

        ``sig_used`` is the signature the hot record was read under; ``before``
        / ``after`` bracket the append (both taken while holding the path
        lock, so no other writer can sit between them). The caches advance
        only when all three line up with what is cached — a torn tail trimmed
        by _repair_tail, a concurrent foreign write, or a cold read all fall
        back to "drop and re-read next time". The one cold case that is
        still exact is a log created by this very append (``created``): it
        then holds nothing but the events being folded.
        """
        before, after, created = bracket or (None, None, False)
        key = self._hot_key(self.project_slug, session_id)
        with type(self)._HOT_LOCK:
            hit = type(self)._HOT.get(key)
            continued = (
                after is not None
                and hit is not None
                and hit[0] == sig_used
                and sig_used == before
            )
            fresh = after is not None and created and hit is None and sig_used is None
            if continued or fresh:
                base = hit[1] if continued else {"session_id": session_id, "checkpoints": []}
                type(self)._HOT[key] = (after, _fold_onto(base, events))
                type(self)._HOT.move_to_end(key)
                self._trim_sessions(self._HOT, self._HOT_MAX, lambda hit: hit[0])
            else:
                type(self)._HOT.pop(key, None)
        with type(self)._PARENT_LOCK:
            parent = type(self)._PARENT.get(key)
            if parent is None:
                return continued or fresh
            advanced = (continued or fresh) and parent["sig"] == before
            if advanced:
                parent["sig"] = after  # existing entries are immutable: stay valid
            else:
                type(self)._PARENT.pop(key, None)
        return continued or fresh


    def _parent_view(self, session_id, record, entry, seed):
        cid = str(entry["checkpoint_id"])
        cache = self._parent_cache(session_id, seed.get("signature"))
        parent = None
        if cache is not None:
            with self._PARENT_LOCK:
                parent = cache["cps"].get(cid)
                fp = cache["fps"].get(cid)
                if parent is not None and fp is not None:
                    seed["revision"] = cache["revisions"].get(cid)
                    self.stats["parent_hits"] += 1
                    return parent, fp
        self.stats["parent_misses"] += 1
        if parent is None:
            try:
                parent = self._reconstruct_checkpoint(record, entry)
            except Exception:
                return None, None
        msgs = (parent.get("channel_values") or {}).get(_MESSAGES_CHANNEL) or []
        fp = self._fingerprints(msgs)
        self._parent_store(cache, cid, parent, fp)
        return parent, fp


    @classmethod
    def fingerprint_bytes(cls):
        with cls._PARENT_LOCK:
            return sum(fp.size for c in cls._PARENT.values() for fp in c["fps"].values())


    def _parent_store(self, cache, cid, materialized, fp, version=None):
        if cache is None:
            return
        with self._PARENT_LOCK:
            cache["cps"][cid] = materialized
            cache["cps"].move_to_end(cid)
            cache["revisions"][cid] = version
            while len(cache["cps"]) > self._PARENT_KEEP:
                old, _ = cache["cps"].popitem(last=False)
                cache["revisions"].pop(old, None)
                cache["fps"].pop(old, None)
            cache["fps"].pop(cid, None)
            if fp.size <= self._FP_BUDGET:
                cache["fps"][cid] = fp
            else:
                self.stats["over_budget"] += 1
            total = sum(f.size for c in self._PARENT.values() for f in c["fps"].values())
            # Shed older versions before stealing another active session's head.
            for keep in (1, 0):
                for c in self._PARENT.values():
                    while total > self._FP_BUDGET and len(c["fps"]) > keep:
                        total -= c["fps"].popitem(last=False)[1].size
                        self.stats["fp_evictions"] += 1


    def _fingerprints(self, messages, prefix=None):
        start = time.perf_counter_ns()
        fp = Fingerprints(messages, self.serde.dumps_typed, prefix)
        self.stats["serialized"] += len(messages) - len(prefix or ())
        self.stats["fingerprint_ns"] += time.perf_counter_ns() - start
        return fp


    def _seed_parent(self, session_id, cid, entry, seed, signature, version):
        """Decode committed bytes only. Never retain references to the live graph."""
        try:
            cache = self._parent_cache(session_id, signature)
            if cache is None:
                return
            if entry["mode"] == "full":
                materialized = self.serde.loads_typed(_load_typed(entry["checkpoint"]))
            else:
                materialized = self._apply_delta(seed["parent_cp"], entry)
            msgs = (materialized.get("channel_values") or {}).get(_MESSAGES_CHANNEL) or []
            fp = self._fingerprints(msgs, seed.get("prefix") if entry["mode"] == "delta" else None)
            self._parent_store(cache, cid, materialized, fp, version)
        except Exception:
            # Already durable. A cache failure must not prompt a second append.
            self._drop_caches(session_id)
            _log.warning("checkpoint_seed_failed session=%s", session_id, exc_info=True)


    def _read_hot(self, session_id: str) -> dict[str, Any]:
        return self._read_hot_sig(session_id)[0]
