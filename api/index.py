"""
Vercel Serverless Function Entrypoint
====================================
Exposes the FastAPI app instance for Vercel's Python Serverless Runtime.
Includes path-recovery middleware for Vercel's rewrites.
"""

import os
import sys

# Ensure root directory is in sys.path
root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if root_dir not in sys.path:
    sys.path.insert(0, root_dir)

from backend.main import app as fastapi_app


class VercelPathFixMiddleware:
    """
    Recovers the real requested path when Vercel rewrites requests to /api/index.py.
    Vercel stores the original requested path in headers like 'x-forwarded-uri' or 'x-matched-path'.
    """
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            headers = dict(scope.get("headers", []))
            # Try to recover original path from Vercel edge proxy headers
            for header_name in (b"x-forwarded-uri", b"x-matched-path", b"x-now-route-matches"):
                val = headers.get(header_name)
                if val:
                    try:
                        orig = val.decode("utf-8", "ignore").split("?")[0].strip()
                        if orig and orig not in ("/api/index.py", "/api/index"):
                            scope["path"] = orig
                            break
                    except Exception:
                        pass
        await self.app(scope, receive, send)


app = VercelPathFixMiddleware(fastapi_app)
