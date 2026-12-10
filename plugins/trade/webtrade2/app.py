"""FastAPI app for independent read-only WebTrade2 (Phase 2: write surface)."""

from __future__ import annotations

import logging
from typing import Optional

from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from tradecore.webtrade2_routes import WebTrade2Routes
from tradecore.web_registration import install_routes, surface_resources, resolve_routes
from ..web_capabilities import CAPABILITIES
from .auth import LoginRateLimiter, SessionManager
from .config import WebTrade2Config
from .phase2 import WebTrade2Phase2Service
from .service import WebTrade2Service


def create_app(
    config: Optional[WebTrade2Config] = None,
    service: Optional[WebTrade2Service] = None,
    phase2: Optional[WebTrade2Phase2Service] = None,
) -> FastAPI:
    cfg = config or WebTrade2Config()
    svc = service or WebTrade2Service(desk=phase2.desk if phase2 is not None else None, session_secret=cfg.session_secret)
    p2 = phase2 or WebTrade2Phase2Service(
        desk=svc.desk,
        session_secret=cfg.session_secret,
        write_enabled=cfg.write_enabled,
        dry_run=cfg.dry_run,
        preview_ttl_seconds=cfg.preview_ttl_seconds,
        ladder_enabled=cfg.ladder_enabled,
        live_accounts=cfg.live_accounts,
        live_operations=cfg.live_operations,
    )
    sessions = SessionManager(cfg)
    limiter = LoginRateLimiter(cfg.login_max_failures, cfg.login_lockout_seconds)
    app = FastAPI(title="WebTrade2", version="0.2.0", docs_url=None, redoc_url=None)
    # Ensure audit-log entries for writes are visible.
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    app.state.config = cfg
    app.state.service = svc
    app.state.phase2 = p2
    assets = surface_resources('webtrade2')
    endpoints = WebTrade2Routes(
        cfg=cfg, sessions=sessions, limiter=limiter, svc=svc, assets=assets,
        capabilities=CAPABILITIES, p2=p2,
    )
    install_routes(app, 'webtrade2', endpoints)
    return app


# Importing a service type must not bind execution authority. Uvicorn's
# explicit module:app lookup constructs the real ASGI app before serving.
from ..frontend_binding import LazyFrontend


def _serving_app():
    app = create_app()
    return app


_default_app = LazyFrontend(_serving_app)


def resolve_registered_routes():
    if _default_app._instance is None:
        raise RuntimeError("frontend not registered")
    return resolve_routes(_default_app._instance, 'webtrade2', service_types=(WebTrade2Service, WebTrade2Phase2Service),
                          session_type=SessionManager, capabilities=CAPABILITIES)


def __getattr__(name):
    if name == "app":
        return _default_app.get()
    raise AttributeError(name)
