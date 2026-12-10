"""Compatibility import; the implementation is owned by the installed wheel."""
import sys
from tradecore import spot_ladder as _impl
sys.modules[__name__] = _impl
