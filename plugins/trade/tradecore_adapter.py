"""Opt-in Classic composition root. Not installed as an HTTP or Telegram route."""
from collections import deque
from collections.abc import Callable
from dataclasses import asdict
from functools import partial
from secrets import token_hex

from tradecore.contracts import BoundLimitReader, LadderLimitPort, Scope, ScopeDenied, TradingScope
from tradecore.trading_port import Grant, Receipt, SessionPort, TradingPort, check_binding, scoped_receipt

from . import tradedesk
from .webtrade.preview_plans import PreviewPlanStore


def bind_ladder_limits(scope: Scope, authorized: Callable[[Scope], bool]) -> LadderLimitPort:
    """Bind a trusted session ACL, never a grant supplied by a frontend request."""
    if type(scope) is not Scope or (scope.desk, scope.venue) != ('perp', 'ondoperps') or authorized(scope) is not True:
        raise ScopeDenied('not authorized for this pilot')
    read = tradedesk.get_tradedesk().ladder_max_orders_per_instrument
    return BoundLimitReader(scope, authorized, partial(read, scope.venue))



def bind_trading(scope: TradingScope, authorized: Grant) -> TradingPort:
    """Composition root for an explicit trusted Classic session, not a route."""
    check_binding(scope, authorized)
    return _ClassicSession(scope, authorized, tradedesk.get_tradedesk())


def _reported_state(result, req):
    if (result.operation, result.exchange, result.account) != (req['operation'], req['exchange'], req['account']):
        return 'ambiguous'
    if getattr(result.error, 'code', None) in ('CLASSIC_READ_ONLY', 'SCOPED_PREVIEW_CHANGED', 'LADDER_PREVIEW_CHANGED'):
        return 'rejected'
    # Preserve canonical ambiguity before considering success/partial; this is
    # an agent report, never a durable venue settlement or reconciliation.
    flags = set()
    def inspect(value):
        if isinstance(value, dict):
            for key, item in value.items():
                if key in ('ambiguous','unknown','uncertain','unknown_count','unknown_child_count',
                           'unknown_order_count','uncertain_child_count','ambiguous_count','uncertain_count') and item:
                    flags.add('ambiguous')
                if key in ('verification_pending','pending_verification') and item:
                    flags.add('pending')
                if key == 'verified' and item is False:
                    flags.add('pending')
                if key == 'partial' and item is True:
                    flags.add('partial')
                if key in ('status','state','submission_state','outcome') and isinstance(item,str):
                    label = item.lower()
                    if any(word in label for word in ('unknown','uncertain','ambiguous','timeout')):
                        flags.add('ambiguous')
                    elif 'pending' in label or 'unverified' in label:
                        flags.add('pending')
                    elif 'partial' in label:
                        flags.add('partial')
                inspect(item)
        elif isinstance(value, (tuple,list)):
            for item in value: inspect(item)
    inspect(asdict(result))
    for state in ('ambiguous','pending','partial'):
        if state in flags: return state
    return 'reported' if result.success is True else 'ambiguous'


class _ClassicSession(SessionPort):
    def __init__(self, scope, grant, desk):
        super().__init__(scope, grant, desk)
        self._plans = PreviewPlanStore(token_hex(32))
        self._rows = {}

    def _preview_price(self, scope, price, size_decimals):
        from .agents.x_hyperliquid_agent import _normalize_hyperliquid_order_price
        return _normalize_hyperliquid_order_price(price, size_decimals)

    def _register(self, p):
        # Presentation cache only. No owner file, history recovery or new writer.
        if len(self._rows) >= 128:
            for key, row in self._rows.items():
                if row['state'] != 'running':
                    del self._rows[key]
                    break
            else:
                raise ValueError('too many active previews')
        token = self._plans.issue({'request': p.request()})
        self._rows[p.operation_id] = dict(token=token, state='preview', events=deque(maxlen=64))

    def _submit(self, p):
        with self._lock:
            row = self._rows[p.operation_id]
            plan, err = self._plans.consume(row.pop('token'))
            if err or not plan or plan['request'] != p.request():
                raise ValueError('invalid or consumed local preview')
            row['state'] = 'running'
        def progress(info):
            if isinstance(info, dict):
                with self._lock:
                    row['events'].append({k:info[k] for k in ('phase','status','placed','total')
                                          if type(info.get(k)) in (str,int)})
        req = plan['request']
        try:
            result = self._authority.execute(dict(req, on_progress=progress))
            receipt = scoped_receipt(p, _reported_state(result, req), result.to_dict())
        except Exception:
            receipt = Receipt(p.operation_id, 'ambiguous')
        with self._lock:
            row.update(state=receipt.state, receipt=receipt)
        return receipt

    def _row(self, scope, p, action):
        self._check_preview(scope, p, action)
        if p.operation_id not in self._rows:
            raise ValueError('no receipt in this Classic instance')
        return self._rows[p.operation_id]

    def status(self, scope, preview):
        with self._lock:
            row = self._row(scope, preview, 'status')
            return row.get('receipt') or Receipt(preview.operation_id, row['state'])

    def progress(self, scope, preview):
        with self._lock:
            return tuple(dict(event) for event in self._row(scope, preview, 'progress')['events'])
