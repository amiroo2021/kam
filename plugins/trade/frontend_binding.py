"""Delay default frontend construction until the owning entry point uses it."""
from threading import Lock


class LazyFrontend:
    def __init__(self, factory):
        self._factory = factory
        self._instance = None
        self._lock = Lock()

    def get(self):
        with self._lock:
            if self._instance is None:
                self._instance = self._factory()
            return self._instance

    def __getattr__(self, name):
        return getattr(self.get(), name)


def direct_frontend_desk(market):
    """Classic has exactly one transport: its product-owned in-process desk."""
    if market == 'perp':
        from .tradedesk import get_tradedesk
        return get_tradedesk()
    if market == 'spot':
        from .spotdesk import get_spotdesk
        return get_spotdesk()
    raise ValueError('unknown desk')


def telegram_perp_desk():
    return direct_frontend_desk("perp")


def telegram_spot_desk():
    return direct_frontend_desk("spot")
