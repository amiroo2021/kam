"""Legacy import and file-discovery shim for the installed venue implementation."""
from tradecore.venues import x_azverse_agent_spot as _implementation
from tradecore.venues._legacy import bind_legacy_module

bind_legacy_module(__name__, _implementation)
