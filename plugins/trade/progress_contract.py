"""Compatibility name for the installed TradeCore progress_contract implementation."""
import sys
from tradecore.reports import progress_contract as _shared
sys.modules[__name__] = _shared
