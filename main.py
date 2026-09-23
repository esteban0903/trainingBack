"""
Garmin Training Analytics Backend - Main Deployment Entrypoint
==============================================================
Enables standard deployment runners:
  - Render / Railway / Heroku: uvicorn main:app --host 0.0.0.0 --port $PORT
  - Local / CLI: python main.py
"""

import os
import uvicorn
from backend.main import app

if __name__ == "__main__":
    port = int(os.getenv("PORT", os.getenv("BACKEND_PORT", 8000)))
    host = os.getenv("BACKEND_HOST", "0.0.0.0")
    uvicorn.run("backend.main:app", host=host, port=port)

