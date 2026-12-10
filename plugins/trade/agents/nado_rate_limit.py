"""Compatibility interface; this product process owns its Nado limiter."""
from tradecore.nado_rate_limit import (
    QUERY_WEIGHT_PER_MINUTE,
    QUERY_WEIGHT_PER_10S,
    EXECUTE_WEIGHT_PER_MINUTE,
    EXECUTE_WEIGHT_PER_10S,
    PLACE_ORDER_WEIGHT_NO_SPOT,
    PLACE_ORDER_COUNT_PER_MINUTE,
    PLACE_ORDER_COUNT_PER_10S,
    CANCEL_WEIGHT_PER_DIGEST,
    DEFAULT_SAFETY_MARGIN,
    LONG_WINDOW_S,
    SHORT_WINDOW_S,
    BACKOFF_BASE_S,
    BACKOFF_CAP_S,
    BACKOFF_JITTER,
    MAX_DEFER_S,
    MAX_READ_ATTEMPTS,
    query_weight,
    _margin,
    _Window,
    RateLimitExceeded,
    NadoRateLimiter,
)
from tradecore.nado_rate_limit import __all__ as _shared_exports

LIMITER = NadoRateLimiter()
__all__ = ["LIMITER", *_shared_exports]
