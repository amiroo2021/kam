"""Product discovery shim for the shared Hyperliquid Spot implementation."""
from tradecore.venues import x_hyperliquid_spot_ladder as _venue
from tradecore.venues._legacy import bind_legacy_module

bind_legacy_module(__name__, _venue)
