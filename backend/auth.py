"""
Owner-only writes
=================
The app can be shared publicly: anyone with the link can LOOK at everything,
but only the owner can change anything (sync with Garmin, log sessions, edit
sets, plan runs, send workouts to the watch, change demos...).

* ADMIN_TOKEN (env): the owner's key. The frontend sends it as
  "Authorization: Bearer <key>" (or "X-Admin-Token") on requests that change data.
* CRON_SECRET (env): Vercel sends it on the daily cron; it is accepted too.
* If ADMIN_TOKEN is not set the app stays open as before (protection off), so
  nothing breaks until the key is configured.

Enforced in one middleware for every route (both /api/... and the root-mounted
copies), so a new endpoint can't forget it.
"""

import hmac
import os
from typing import Optional

from fastapi import Request
from fastapi.responses import JSONResponse

WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
# GET endpoints with side effects (they talk to Garmin or start a sync)
PROTECTED_GET = {"/sync", "/sync/cron", "/garmin/workouts/exercise-fixes"}
READ_ONLY_MESSAGE = "Read-only: sign in as the owner (Settings → Owner access) to make changes."


def admin_token() -> Optional[str]:
    return (os.getenv("ADMIN_TOKEN") or "").strip() or None


def protection_enabled() -> bool:
    return admin_token() is not None


def _presented_token(request: Request) -> Optional[str]:
    auth = request.headers.get("authorization") or ""
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return (request.headers.get("x-admin-token") or "").strip() or None


def _matches(given: Optional[str], expected: Optional[str]) -> bool:
    return bool(given and expected and hmac.compare_digest(given.encode(), expected.encode()))


def is_owner(request: Request) -> bool:
    return _matches(_presented_token(request), admin_token())


def is_authorized(request: Request) -> bool:
    """Owner key, or the Vercel cron secret."""
    token = _presented_token(request)
    return _matches(token, admin_token()) or _matches(token, (os.getenv("CRON_SECRET") or "").strip() or None)


def _route_path(path: str) -> str:
    path = path.rstrip("/") or "/"
    if path == "/api":
        return "/"
    return path[4:] if path.startswith("/api/") else path


def needs_owner(method: str, path: str) -> bool:
    if method == "OPTIONS":  # CORS preflight
        return False
    return method in WRITE_METHODS or (method == "GET" and _route_path(path) in PROTECTED_GET)


async def owner_only_middleware(request: Request, call_next):
    if protection_enabled() and needs_owner(request.method, request.url.path) and not is_authorized(request):
        return JSONResponse(status_code=401, content={"detail": READ_ONLY_MESSAGE})
    return await call_next(request)
