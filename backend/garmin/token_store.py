"""
Garmin Session Tokens Shared Through The Database
=================================================
Garmin hands out a new refresh token when it renews a session. On Vercel the
token file lives in /tmp, which disappears with the instance, so the next one
started again from the old GARMIN_TOKENS_BASE64 and was rejected. The newest
tokens are now kept in app_meta, shared by the cloud app and the local one:
whichever side holds the most recently issued token wins.
"""

import base64
import json
import logging
from pathlib import Path
from typing import Callable, Optional

from ..database.models import AppMeta
from ..database.session import SessionLocal

logger = logging.getLogger("garmin.token_store")

TOKENS_KEY = "garmin_tokens"


def issued_at(text: Optional[str]) -> float:
    """When the access token inside a token file was issued (0 if unreadable)."""
    try:
        payload = json.loads(text)["di_token"].split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        return float(claims.get("iat") or claims.get("exp") or 0)
    except Exception:
        return 0.0


def _read(path: Path) -> Optional[str]:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return None


def restore_from_db(path: Path, session_factory: Callable = SessionLocal) -> bool:
    """Writes the database tokens to `path` when they are newer. True if the file changed."""
    try:
        with session_factory() as db:
            row = db.get(AppMeta, TOKENS_KEY)
            stored = row.value if row else None
        if not stored or issued_at(stored) <= issued_at(_read(path)):
            return False
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(stored, encoding="utf-8")
        logger.info("Garmin tokens restored from the database (newer than the local file)")
        return True
    except Exception as e:  # tokens in the database are a help, never a reason to fail
        logger.warning(f"Could not read Garmin tokens from the database: {type(e).__name__}")
        return False


def save_to_db(path: Path, session_factory: Callable = SessionLocal) -> bool:
    """Stores the tokens of `path` in the database when they are newer. True if saved."""
    try:
        current = _read(path)
        if not issued_at(current):
            return False
        with session_factory() as db:
            row = db.get(AppMeta, TOKENS_KEY)
            if row is None:
                db.add(AppMeta(key=TOKENS_KEY, value=current))
            elif row.value != current and issued_at(current) >= issued_at(row.value):
                row.value = current
            else:
                return False
            db.commit()
        return True
    except Exception as e:
        logger.warning(f"Could not save Garmin tokens in the database: {type(e).__name__}")
        return False


def keep_saved(client, path: Path) -> None:
    """Every time the library rewrites the token file (a renewal), copy it to the database at once."""
    inner = getattr(client, "client", None)
    original = getattr(inner, "dump", None)
    if original is None:
        return

    def dump_and_save(target):
        original(target)
        save_to_db(path)

    inner.dump = dump_and_save
