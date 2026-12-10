from __future__ import annotations

import uvicorn

from .app import app
from .config import WebTrade2Config

cfg = WebTrade2Config()
uvicorn.run(app, host=cfg.host, port=cfg.port)
