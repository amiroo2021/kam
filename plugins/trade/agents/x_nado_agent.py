"""Discovery shim: retain the product's rate budget and wire identity."""
from plugins.trade.agents import nado_rate_limit
from plugins.trade.candles import handle_candles_operation, has_native_candles
from tradecore.venues import x_nado_agent as _implementation
from tradecore.venues._nado_binding import bind_nado_module

bind_nado_module(__name__, _implementation, handle_candles_operation, has_native_candles,
                 nado_rate_limit, 'kam-nado-agent/1.0 (+https://github.com/amiroo2021/kam)')
