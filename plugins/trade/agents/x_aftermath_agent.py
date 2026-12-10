"""Discover the wheel engine with this product's private storage and signer."""
from tradecore.venues import x_aftermath_agent as _implementation
from tradecore.venues._legacy import bind_legacy_module
from . import _aftermath_sui_transport as _policy
from ._sui_signer import SuiSigner, SuiSigningError

_implementation.bind_product(_policy, SuiSigner, SuiSigningError)
bind_legacy_module(__name__, _implementation)
