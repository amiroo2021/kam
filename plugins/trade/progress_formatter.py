"""Compatibility name for the installed TradeCore progress_formatter implementation."""
import sys
from tradecore.reports import progress_formatter as _shared
sys.modules[__name__] = _shared
