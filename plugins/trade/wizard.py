"""Product-owned composition and resolver for the actual Telegram dispatch imports."""
if globals().get("_sealed_exports"):
    raise RuntimeError("Telegram registration already sealed; restart required")

import sys
from threading import Lock
from tradecore.telegram.receiver import ServingExports, publish
from tradecore.telegram.perp import DirectPerp as TradeWizard
from tradecore.telegram.perp import DirectPerpState as WizardState
from tradecore.telegram import perp as _workflow
from .frontend_binding import LazyFrontend, telegram_perp_desk

TradeWizard.bind_default_desk(telegram_perp_desk)
_WIZARD = LazyFrontend(TradeWizard)
_sealed_exports = frozenset()
_registration_lock = Lock()
_PREFIX = "handle_trade_"
_SLOTS = ("command", "callback", "text")


def register_serving():
    publish(sys.modules[__name__], TradeWizard, _WIZARD.get)


def __getattr__(name):
    if name.startswith(_PREFIX) and name[len(_PREFIX):] in _SLOTS:
        raise RuntimeError("Telegram frontend not registered")
    if name in ('_dispatch_aftermath_ladder_in_background', '_dispatch_cancel_group_in_background', '_dispatch_protection_in_background', '_dispatch_summative_progressively', 'render_summative_with_progress'):
        if not _sealed_exports:
            raise RuntimeError("Telegram frontend not registered")
        return getattr(globals()[_PREFIX + "command"].__self__, name)
    return getattr(_workflow, name)


def resolve_registration():
    """Read exactly the exports the adapter imports, including any shadowing."""
    if not _sealed_exports:
        raise RuntimeError("Telegram frontend not registered")
    handlers = {slot: vars(sys.modules[__name__])[_PREFIX + slot] for slot in _SLOTS}
    receivers = {getattr(method, "__self__", None) for method in handlers.values()}
    if len(receivers) != 1 or None in receivers:
        raise RuntimeError("Telegram serving registration shadowed")
    return handlers, {}


sys.modules[__name__].__class__ = ServingExports
