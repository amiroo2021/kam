"""Compatibility name for the installed TradeCore summative_progress implementation."""
import sys
from tradecore.reports import summative_progress as _shared
sys.modules[__name__] = _shared
