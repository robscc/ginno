"""PERF-01 skill hot-path benchmark (72 synthetic ~5KB SKILL.md, 0/1/3 active).

Reproducible baseline for the skill-loading optimisation. Runs against a
throwaway ``$GINNO_HOME`` (never touches real user data) with the integrity
gate at its production default (off).

Usage (from ``packages/runtime``):
    uv run --no-sync python scripts/skill_load_bench.py [--skills 72] [--runs 20]

What it measures (median, milliseconds):
  * ``extra_allow``      — ``graph._skill_extra_allow(state)`` (called at least
                           four times per agent node: bind_tools, disclosure
                           catalog, permission context, code mode).
  * ``policy_snapshot``  — ``turn._skill_policy_snapshot`` equivalent: turn
                           start, resolves the policy.
  * ``skills_section``   — ``world_state.SkillsSection().snapshot(ctx)``.
  * ``turn_surface``     — policy snapshot + SkillsSection + 4× extra_allow.
"""

from __future__ import annotations

import argparse
import os
import statistics
import tempfile
import time
from pathlib import Path


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--skills", type=int, default=72)
    ap.add_argument("--runs", type=int, default=20)
    ap.add_argument("--body-bytes", type=int, default=5000)
    args = ap.parse_args()

    home = Path(tempfile.mkdtemp(prefix="ginno-skill-bench-"))
    os.environ["GINNO_HOME"] = str(home)
    os.environ.pop("GINNO_SKILL_INTEGRITY", None)

    from ginno_runtime import agents as agents_reg
    from ginno_runtime import paths
    from ginno_runtime.skills.loader import SkillLoader, SkillScope
    from ginno_runtime.skills.policy import sticky_ref_of

    paths.ensure_layout()
    body = ("# Synthetic skill\n\n" + ("Follow these instructions carefully. " * 400))[: args.body_bytes]
    for i in range(args.skills):
        d = paths.global_skills_dir() / f"skill-{i:03d}"
        d.mkdir(parents=True, exist_ok=True)
        (d / "SKILL.md").write_text(
            f"---\nname: skill-{i:03d}\ndescription: Synthetic skill {i:03d} for benchmark\n"
            f"tools: [read_file]\n---\n{body}\n",
            encoding="utf-8",
        )
    agents_reg.list_agents()
    if agents_reg.get_agent("bench-agent") is None:
        agents_reg.create_agent({"id": "bench-agent", "name": "Bench", "skill_policy": {"mode": "inherit"}})

    from ginno_runtime.graph import _skill_extra_allow
    from ginno_runtime.world_state import SessionCtx, SkillsSection

    visible = sorted(s.name for s in SkillLoader(project_slug="default").load(include_body=False))

    def make_state(active: list[str]) -> dict:
        snap = {"mode": "inherit", "visible": visible, "hidden": {}}
        state = {
            "agent_id": "bench-agent",
            "project_slug": "default",
            "active_skills": list(active),
            "sticky_skills": list(active),
            "sticky_skill_refs": {},
            "skill_policy": snap,
        }
        if active:
            loader = SkillLoader(scope=SkillScope.from_state(state))
            for n in active:
                sk = loader.get(n)
                if sk is not None:
                    state["sticky_skill_refs"][n] = sticky_ref_of(sk)
        return state

    def timed(fn, runs: int) -> float:
        samples = []
        for _ in range(runs):
            t0 = time.perf_counter()
            fn()
            samples.append((time.perf_counter() - t0) * 1000)
        return statistics.median(samples)

    print(f"skills={len(visible)} body={args.body_bytes}B runs={args.runs} integrity=off")
    for k in (0, 1, 3):
        active = visible[:k]
        # warm the caches (as if one turn already ran)
        state = make_state(active)
        _skill_extra_allow(state)
        SkillLoader(scope=SkillScope.from_state(state)).policy()

        extra_turn = timed(lambda: _skill_extra_allow(state), args.runs)

        def policy_snapshot():
            scope = SkillScope.for_session(agent_id="bench-agent", session_id=None, project_slug="default")
            return SkillLoader(scope=scope).policy().to_snapshot()

        def skills_section():
            ctx = SessionCtx(agent_id="bench-agent", session_id="s1", project_slug="default", skill_dirs=[])
            SkillsSection().snapshot(ctx)

        pol = timed(policy_snapshot, args.runs)
        sec = timed(skills_section, args.runs)

        def turn_surface():
            scope = SkillScope.for_session(agent_id="bench-agent", session_id=None, project_slug="default")
            snap = SkillLoader(scope=scope).policy().to_snapshot()
            ctx = SessionCtx(agent_id="bench-agent", session_id="s1", project_slug="default", skill_dirs=[])
            SkillsSection().snapshot(ctx)
            st = {**state, "skill_policy": snap}
            for _ in range(4):
                _skill_extra_allow(st)

        surface = timed(turn_surface, args.runs)
        print(
            f"active={k}: extra_allow={extra_turn:6.2f}ms  "
            f"policy_snapshot={pol:6.2f}ms  skills_section={sec:6.2f}ms  turn_surface={surface:6.2f}ms"
        )


if __name__ == "__main__":
    main()
