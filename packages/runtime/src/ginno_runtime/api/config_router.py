"""Shared APIRouter for the config endpoint modules (split of api/config.py).

All ``api/config*.py`` modules register their routes on this ONE router object
in import order, so ``ginno_runtime.api.config.router`` stays a single router
whose route list and OpenAPI output are identical to the pre-split module.
"""

from __future__ import annotations

from fastapi import APIRouter

router = APIRouter()
