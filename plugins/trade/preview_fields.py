"""Non-secret execution fields allowed in durable previews. Reject, never silently drop.

The socket is not a credential transport. Credentials/signers are owned by the
selected agent. Add a field here only after tracing its frontend/venue meaning.
"""
from __future__ import annotations
import math

_SCALARS = frozenset('''desk operation_id operation exchange account symbol side ticket order_id
order_type price quantity qty size volume order_count distribution total_volume total_quote_budget
start_price end_price stop_price trigger_price limit_price dry_run execution_id client_order_id
clientOrderId newClientOrderId cloid clOrdId clOrdID client_id clientId client_order_index clientOrderIndex resume force reduce_only reduceOnly
position_side position_size tp sl tp_level sl_level tp_price sl_price take_profit stop_loss leverage
market_type time_in_force tif instrument native_symbol exchange_instrument route_symbol requested_symbol
batch_size batch_interval_seconds adaptive_pacing max_concurrency max_wait_seconds submission_mode
reconcile_on_unverified force_refresh slip_pct isolated target_scope selection_mode classification'''.split())
_INSTRUMENT = frozenset('''symbol requested_symbol native_symbol display_name display_symbol display_base
display_quote base quote baseAsset quoteAsset base_asset quote_asset asset_id coin pair market market_id
market_type status price_increment size_increment quantity_increment minimum_size minimum_notional size_step
price_tick min_qty max_qty min_price max_price min_notional contract_size unit price_unit quantity_unit
volume_unit exchange_instrument isSpotTradingAllowed api_eligible api_enabled_for_key type index
szDecimals quotePrecision baseAssetPrecision is_spot is_active'''.split())
_CHILD = frozenset('''index child_index symbol side quantity size volume amount price native_symbol order_type
size_text price_text qty notional client_order_id clientOrderId newClientOrderId client_id clientId clOrdID clOrdId cloid client_order_index clientOrderIndex exchange_order_id order_id
execution_id reduce_only distribution state status batch_index classification submitted confirmed
requested_volume submitted_volume digest transaction_digest limit_px sz coin'''.split())
_ID_LISTS = frozenset('tickets order_ids client_order_ids known_exchange_order_ids expected_client_order_ids'.split())


def _scalar(value):
    return value is None or type(value) in (int,bool,str) or (type(value) is float and math.isfinite(value))


def _instrument(value):
    if _scalar(value): return True
    return isinstance(value,dict) and all((k in _INSTRUMENT and _scalar(v)) or
        (k=='orderTypes' and isinstance(v,list) and all(type(x) is str for x in v)) for k,v in value.items())


def _child(value):
    return isinstance(value,dict) and all((_scalar(v) and k in _CHILD) or
        (k=='instrument' and _instrument(v)) for k,v in value.items())


def persistable_preview(req):
    for key,value in req.items():
        if key=='instrument' and _instrument(value): continue
        if key in _SCALARS and _scalar(value): continue
        if key in _ID_LISTS and isinstance(value,list) and all(type(x) in (int,str) for x in value): continue
        if key in {'children','preview_children','child_states'} and isinstance(value,list) and all(_child(x) for x in value): continue
        return False
    return True
