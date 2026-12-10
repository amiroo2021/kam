"""Execution promises this product can make to its browser clients."""
from tradecore.web_registration import WebCapabilities

CAPABILITIES = WebCapabilities(
    bound_management=False, cross_frontend_status=False, durable_replay=False,
)
