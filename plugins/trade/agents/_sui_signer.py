"""Legacy path for the optional Aftermath Ed25519 signing implementation."""
from tradecore.venues import _sui_signer as _implementation
from tradecore.venues._legacy import bind_legacy_module

bind_legacy_module(__name__, _implementation)
