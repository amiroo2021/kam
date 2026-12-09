"""Fail closed for selections narrower than the venue adapter can enforce."""
import re

# Audited group implementations intersect explicit IDs with venue order rows
# (MEXC spot instead deletes each supplied ID). Perp MEXC is NOT spot MEXC.
_EXACT_IDS = {'perp': {'hyperliquid', 'lighter', 'aftermath'}, 'spot': {'mexc', 'hyperliquid'}}


_SINGLE_KEYS = {
    'arcus': {'order_index', 'order_id'}, 'lighter': {'order_index'},
    'ondoperps': {'order_id', 'order_index', 'exchange_order_id'},
    'rise': {'exchange_order_id', 'order_id', 'resting_order_id'}, 'vestmarkets': {'order_id'},
}
_SELECTORS = set("""order_ids oids orderIds ids id order_id oid orderId exchange_order_id exchange_order_ids
    order_index orderIndex order_indices client_order_indices client_order_id client_order_ids clientOrderId
    client_order_index clientOrderIndex resting_order_id ticket tickets cloid clOrdId clOrdID""".split())


def scope_error(req, desk):
    op, exchange = str(req.get('operation') or '').strip(), req.get('exchange')
    if desk == 'perp' and op == 'ladder' and 'preview_children' in req and exchange != 'hyperliquid':
        return {'code':'EXACT_LADDER_UNSUPPORTED', 'message':'This adapter cannot verify the final ladder against the displayed children.'}
    if op not in {'cancel_order_group', 'cancel_orders', 'cancel_order'}:
        return None
    keys = _SELECTORS.intersection(req)
    unsupported = {'code': 'EXACT_CANCEL_UNSUPPORTED', 'message': 'This adapter cannot guarantee this exact order selection. No cancellation was sent.'}
    if desk == 'perp' and exchange == 'mt5' and keys <= {'ticket', 'tickets'}:
        return None  # existing ticket route, not an OID group adapter
    if op == 'cancel_order':
        if desk == 'perp' and len(keys) == 1 and keys <= _SINGLE_KEYS.get(exchange, set()):
            value = req[next(iter(keys))]
            if type(value) in (int, str) and str(value) and str(value).strip() == str(value):
                return None
        return unsupported
    if not keys and op == 'cancel_order_group' and desk == 'perp' and 'tickets' not in req:
        # An entry-order group is not authorization to remove protective orders
        # (or vice versa). Only these reviewed group selectors honor classification.
        kind = str(req.get('classification') or req.get('order_type') or 'limit').lower().replace(' ', '_')
        if kind not in {'limit','buy_limit','sell_limit','entry_limit'} and not (
            exchange in {'hyperliquid','lighter'} and req.get('classification') in {'take_profit','stop_loss','trigger','other'}
        ):
            return {'code':'GROUP_SCOPE_UNSUPPORTED', 'message':'Cannot guarantee cancellation of only the selected order type.'}
    if not keys:
        return None
    if keys == {'client_order_indices'} and (desk, exchange, op) == ('perp', 'lighter', 'cancel_order_group'):
        ids = req['client_order_indices']
    elif keys == {'order_ids'} and exchange in _EXACT_IDS[desk] and op == ('cancel_orders' if desk == 'spot' else 'cancel_order_group'):
        ids = req['order_ids']
    else:
        return unsupported
    if (not isinstance(ids, list) or not ids or
        any(type(v) not in (str,int) or not str(v) or str(v).strip() != str(v) for v in ids) or
        len({str(v) for v in ids}) != len(ids) or
        ((desk,exchange) != ('spot','mexc') and any(not re.fullmatch(r'[1-9][0-9]{0,77}',str(v)) for v in ids))):
        return {'code':'INVALID_TARGET','message':'Invalid native order ID selection.'}
    return None
