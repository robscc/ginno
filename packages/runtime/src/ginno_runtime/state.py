"""LangGraph state schema for the main agent graph."""

from __future__ import annotations

import operator
from typing import Annotated, NotRequired, TypedDict

from langchain_core.messages import BaseMessage
from langgraph.graph.message import add_messages

from .service_tier import TurnServiceTier
from .tool_disclosure import DisclosureState


class AgentState(TypedDict):
    messages: Annotated[list[BaseMessage], add_messages]
    workspace: str
    project_slug: str
    agent_id: str
    active_skills: list[str]
    # Sticky lazy activation (browser-skill design, generalized): names of
    # skills whose `tools:` family is lazily gated in tool_allowed and stays
    # bound for the REST OF THE SESSION after one use_skill (SKILL.md
    # frontmatter `sticky: true`). APPEND-only (operator.add): the tools node
    # (use_skill path) and turn.py (slash-invoke path) both ADD names, and
    # neither ever resets — unlike active_skills, which the WS layer clears
    # every turn.
    sticky_skills: Annotated[list[str], operator.add]
    pending_tool_calls: list[dict]
    approval_scopes: NotRequired[dict[str, str | None]]
    dispatch_stamps: NotRequired[dict[str, str]]
    # Only graph-owned batch cursor and approval references persist here.
    code_mode_batch: dict | None
    code_mode_turn_enabled: NotRequired[bool]
    turn_service_tier: NotRequired[TurnServiceTier | None]
    tool_disclosure_enabled: NotRequired[bool]
    tool_disclosure: NotRequired[DisclosureState]
    # Files attached to the current turn (uploaded or path-referenced). Each
    # item: {id, name, path, kind, schema?}. Injected into the system prompt
    # and surfaced as file blocks in the UI history.
    attached_files: list[dict]
    # Resolved @mention context for the current turn (workflow / memory /
    # non-file artifact). Each item: {kind, id, name, summary}. Injected as a
    # per-turn context message (plan B1). Reset to [] every turn by the WS
    # layer (no reducer — last value wins, like attached_files).
    mention_context: list[dict]
    # MCP tool names for this session — feeds the WorldState `mcp` section so
    # a mid-session MCP reload can be detected and announced (plan A7). Set by
    # the WS layer every invoke; persists across steps like other channels.
    mcp_tool_names: list[str]
    # Session-scoped skill directories (skill-paths design): SKILL.md roots
    # beyond the three fixed discovery tiers, passed at session creation
    # (CreateSessionRequest.skill_paths). Last-value-wins per turn, refreshed
    # from the session meta by the WS layer.
    skill_dirs: list[str]
    # Mounted context folders (docs/context-folders-design.md): serializable
    # dicts {id, path, name, access, load_rules, missing}. Session-scoped and
    # stable across turns (mount changes rebuild the graph); feeds the
    # WorldState environment/folder_rules sections.
    context_dirs: list[dict]
    # Resolved path of the primary mount dir ("" = session files dir is cwd).
    primary_path: str
