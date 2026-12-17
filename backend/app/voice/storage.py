"""Clip access for workers: audio bytes by id (a short-lived session of its own)."""
from __future__ import annotations

from sqlalchemy import select

from app.core.db import session_factory
from app.models import VoiceClip


def load_clips(ids: list[int]) -> dict[int, bytes]:
    if not ids:
        return {}
    db = session_factory()()
    try:
        return {cid: data for cid, data in db.execute(select(VoiceClip.id, VoiceClip.data).where(VoiceClip.id.in_(ids)))}
    finally:
        db.close()
