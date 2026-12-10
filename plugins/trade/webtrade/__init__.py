"""WebTrade package entrypoint."""

from .app import __getattr__, create_app, main

# importlib puts the submodule in this slot. Preserve the package's public
# `app` (the FastAPI instance), but only resolve it on explicit access.
globals().pop("app", None)

__all__ = ["app", "create_app", "main"]
