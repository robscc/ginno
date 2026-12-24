"""Chrome extension identity shared by the standalone build and runtime."""

import base64
import hashlib
import json
from pathlib import Path


def extension_id(manifest: Path) -> str:
    data = json.loads(manifest.read_text(encoding="utf-8"))
    key = data.get("key") if isinstance(data, dict) else None
    if not isinstance(key, str) or not key.strip():
        raise ValueError("missing extension public key")
    der = base64.b64decode("".join(key.split()), validate=True)
    # Chrome maps each nibble of the first 128 SHA-256 bits to a letter a-p.
    return hashlib.sha256(der).hexdigest()[:32].translate(
        str.maketrans("0123456789abcdef", "abcdefghijklmnop")
    )
