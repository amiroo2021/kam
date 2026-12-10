"""Discovery shim retaining the product's existing credential lookup policy."""
from tradecore.venues import x_reya_agent as _implementation
from tradecore.venues._reya_policy import bind_reya_module

bind_reya_module(__name__, _implementation, fixed_secondary_env='/root/.hermes/.env')
