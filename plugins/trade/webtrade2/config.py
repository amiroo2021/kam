"""Compatibility name for the installed implementation (including patch seams)."""
import sys
from tradecore import webtrade2_config as _implementation

sys.modules[__name__] = _implementation
