"""Vercel entrypoint for the Chattrader FastAPI backend.

Vercel rewrites every ``/api/*`` request (including the ``/api/live/ticks``
WebSocket upgrade) to this function. The backend modules import each other as
top-level ``app.*`` (they are normally run from inside ``backend/``), so this
wrapper puts ``backend/`` on the path before importing the application.
"""

import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.main import app  # noqa: E402,F401
