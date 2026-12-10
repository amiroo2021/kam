"""File-discovery shim; only the product's candle reader is bound here."""
from plugins.trade.candles import handle_candles_operation, has_native_candles
from tradecore.venues import x_hyperliquid_agent as _implementation
from tradecore.venues._candle_port import bind_candle_module

bind_candle_module(__name__, _implementation, handle_candles_operation, has_native_candles)
