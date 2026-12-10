"""Compatibility name for the installed TradeCore portfolio_report implementation."""
import sys
from tradecore.reports import portfolio_report as _shared
sys.modules[__name__] = _shared
