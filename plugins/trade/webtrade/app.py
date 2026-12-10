"""WebTrade FastAPI application — discovery + chart + positions/orders + writes."""

from __future__ import annotations

import logging
from typing import Optional

from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from tradecore.webtrade_routes import WebTradeRoutes
from tradecore.web_registration import install_routes, surface_resources, resolve_routes
from ..web_capabilities import CAPABILITIES
from .auth import LoginRateLimiter, SessionManager
from .config import WebTradeConfig, WebTradeConfigError, load_config
from .service import WebTradeService

logger = logging.getLogger("webtrade")


def create_app(
    config: Optional[WebTradeConfig] = None,
    service: Optional[WebTradeService] = None,
) -> FastAPI:
    try:
        cfg = config or load_config()
    except WebTradeConfigError:
        # Fail-closed app: only health-style error page, no data APIs.
        app = FastAPI(title="webtrade", version="0.2.0")

        @app.get("/")
        async def locked_root() -> HTMLResponse:
            return HTMLResponse(
                "<!doctype html><html><body style='font-family:sans-serif;background:#0b0e11;color:#eee;padding:40px'>"
                "<h1>webtrade unavailable</h1>"
                "<p>WEB_PASSWORD is not configured. Refusing to start unprotected.</p>"
                "</body></html>",
                status_code=503,
            )

        @app.api_route("/{full_path:path}", methods=["GET", "POST"])
        async def locked_all(full_path: str) -> HTMLResponse:
            return await locked_root()

        return app

    sessions = SessionManager(cfg)
    limiter = LoginRateLimiter(cfg.login_max_failures, cfg.login_lockout_seconds)
    svc = service or WebTradeService(session_secret=cfg.session_secret)

    app = FastAPI(title="webtrade", version="0.2.0")
    assets = surface_resources('webtrade')
    endpoints = WebTradeRoutes(
        cfg=cfg, sessions=sessions, limiter=limiter, svc=svc, assets=assets,
        capabilities=CAPABILITIES,
    )
    install_routes(app, 'webtrade', endpoints)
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
    return resolve_routes(_default_app._instance, 'webtrade', service_types=(WebTradeService,),
                          session_type=SessionManager, capabilities=CAPABILITIES)


def __getattr__(name):
    if name == "app":
        return _default_app.get()
    raise AttributeError(name)


def main() -> None:
    import uvicorn

    cfg = load_config()
    uvicorn.run(
        "plugins.trade.webtrade.app:app",
        host=cfg.host,
        port=cfg.port,
        reload=False,
        log_level="info",
    )


if __name__ == "__main__":
    main()
