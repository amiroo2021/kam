"""Compatibility exports for the installed Telegram progress pump."""
from functools import partial
from tradecore.telegram import progress as _progress

_read_capability = _progress.direct_capability
dispatch_ladder_progress = partial(_progress.dispatch_ladder_progress, capability=_read_capability)

def __getattr__(name):
    return getattr(_progress, name)
