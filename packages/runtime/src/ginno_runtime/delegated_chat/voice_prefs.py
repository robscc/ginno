"""Per-contact tone preferences for delegated chat.

A preference is free text the owner saves for one contact (``instance_id`` +
``binding_ref``), e.g. "对张工用正式语气、简短、先说结论". All preferences live in
one JSON document under the Ginno app data root:

    {"<instance_id>:<binding_ref>": {"tone_text": "...", "updated_at": "..."}}

The document is pure local data. Nothing here talks to a model or a channel.
"""

from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from pathlib import Path

from .. import paths
from ..atomic_json import write_json

FILENAME = "delegated-chat-voice-prefs.json"
MAX_TONE_TEXT = 1000


def contact_key(instance_id: str, binding_ref: str) -> str:
    """Stable key for one contact. ``instance_id`` never contains ':' in practice;
    the key is opaque to clients anyway and only round-trips through the REST API."""
    return f"{instance_id}:{binding_ref}"


def default_path() -> Path:
    return paths.home() / FILENAME


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _valid_entry(value) -> bool:
    return isinstance(value, dict) and isinstance(value.get("tone_text"), str) and bool(value["tone_text"].strip())


class VoicePrefs:
    """Read-modify-write access to the preferences document, guarded by a lock."""

    def __init__(self, path: str | Path | None = None):
        self._path = Path(path) if path is not None else None
        self._lock = threading.Lock()

    @property
    def path(self) -> Path:
        return self._path if self._path is not None else default_path()

    def _load(self) -> dict:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        if not isinstance(raw, dict):
            raise ValueError("voice preferences file is not an object")
        return {key: value for key, value in raw.items() if _valid_entry(value)}

    def _save(self, prefs: dict) -> None:
        path = self.path
        path.parent.mkdir(parents=True, exist_ok=True)
        write_json(path, prefs)

    def list(self) -> dict[str, dict]:
        """All preferences keyed by contact key, deep-copied."""
        with self._lock:
            return json.loads(json.dumps(self._load(), ensure_ascii=False))

    def get(self, key: str) -> dict | None:
        with self._lock:
            value = self._load().get(key)
            return dict(value) if value is not None else None

    def set(self, key: str, tone_text: str) -> dict | None:
        """Save the preference, or clear it when the text is blank. Returns the stored entry or None."""
        text = (tone_text or "").strip()
        with self._lock:
            prefs = self._load()
            if not text:
                prefs.pop(key, None)
                entry = None
            else:
                if len(text) > MAX_TONE_TEXT:
                    raise ValueError("tone text too long")
                entry = {"tone_text": text, "updated_at": _now()}
                prefs[key] = entry
            self._save(prefs)
            return entry

    def clear(self, key: str) -> None:
        with self._lock:
            prefs = self._load()
            if key in prefs:
                del prefs[key]
                self._save(prefs)

    def tone_text(self, instance_id: str | None, binding_ref: str | None) -> str | None:
        """Preference text for a contact, or None. Never raises: a broken or missing
        document must not fail a delegated turn."""
        if not instance_id or not binding_ref:
            return None
        try:
            entry = self.get(contact_key(instance_id, binding_ref))
        except (OSError, ValueError):
            return None
        return entry["tone_text"] if entry else None


_default = VoicePrefs()


def store() -> VoicePrefs:
    """Process-wide store rooted at the app data directory (resolved per call, so
    ``$GINNO_HOME`` overrides in tests are honored)."""
    return _default
