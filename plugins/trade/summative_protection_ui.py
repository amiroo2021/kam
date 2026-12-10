"""Compatibility exports; the product chooses the preview authority explicitly."""
from functools import partial
from tradecore.telegram import protection_ui as _ui

build_plan = partial(_ui.build_plan, socket=False)
preview_screen = partial(_ui.preview_screen, socket=False)

def __getattr__(name):
    return getattr(_ui, name)
