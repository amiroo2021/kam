"""Compatibility name for the installed TradeCore summative_report_ui implementation."""
import sys
from tradecore.reports import summative_report_ui as _shared
from . import summative_protection, summative_protection_ui
_shared.bind_protection_ui(summative_protection, summative_protection_ui)
sys.modules[__name__] = _shared
