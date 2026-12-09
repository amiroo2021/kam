"""Desk-owned read/planning adapters. Never expose a module over IPC."""
from decimal import Decimal
import re


class ProgressReads:
    def progress_capability(self, exchange):
        self._ensure_loaded()
        entry = self._agents.get(exchange)
        if not entry:
            return None, None
        agent = getattr(entry, "_agent_module", None) or getattr(entry, "module", None) or entry
        mode = getattr(agent, "AGENT_LADDER_PROGRESS_MODE", None)
        if not mode or mode == "none" or "ladder" not in agent.capabilities():
            return None, None
        return mode, getattr(agent, "AGENT_LADDER_VERIFY_MODE", "ack")


class PerpReads(ProgressReads):
    def plan_protection(self, *, candidates, **kwargs):
        from .summative_protection import build_plan, ProtectionTarget
        targets = [ProtectionTarget(**c) if isinstance(c, dict) else c for c in candidates]
        return build_plan(candidates=targets, **kwargs)

    def preview_price(self, exchange, price, size_decimals):
        self._ensure_loaded()
        return self._agents[exchange]._normalize_hyperliquid_order_price(price, size_decimals)

    def preview_ladder_children(self, exchange, params):
        from .ladder_math import ladder_vwap
        self._ensure_loaded()
        agent = self._agents[exchange]
        rows, submitted = agent._build_ladder_order_requests(**params)
        def number(value):
            return format((agent._decimal_from_request(value) or Decimal("0")).normalize(), "f")
        children = [{"price": number(row.get("limit_px")), "size": number(row.get("sz"))} for row in rows]
        return [children, submitted, ladder_vwap(children)]


class SpotReads(ProgressReads):
    def reconcile_ladder(self, exchange, account, symbol, execution_id):
        # Agents use execution_id as a filename component; accept only opaque IDs.
        if not isinstance(execution_id, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", execution_id):
            raise ValueError("invalid execution id")
        agent = self.agent_for(exchange)
        rec = agent._ladder_load_record(account, execution_id)
        if not rec:
            raise ValueError("no durable record for that execution")
        if (rec.get("account"), rec.get("execution_id"), rec.get("exchange"),
            rec.get("exchange_symbol") or rec.get("instrument")) != (account, execution_id, exchange, symbol):
            raise ValueError("record identity mismatch")
        expected = [c["client_order_id"] for c in rec["children"]]
        if not expected or not all(isinstance(cid, str) and cid for cid in expected) or len(set(expected)) != len(expected):
            raise ValueError("missing or duplicate child identity")
        response = self.execute(dict(operation="ladder_reconcile", exchange=exchange, account=account,
                                     symbol=symbol, execution_id=execution_id, expected_client_order_ids=expected))
        if not response.success:
            raise ValueError("reconciliation unavailable")
        return dict(side=rec.get("side"), expected=len(expected), summary=response.data["summary"])

    def reconcile_orders(self, exchange, account, symbol, scope):
        if not symbol or scope not in ("open_orders", "all_orders"):
            raise ValueError("invalid order history request")
        if scope == "all_orders" and exchange == "mexc":
            # Existing MEXC canonical 'orders' is open-only, not history.
            agent = self.agent_for(exchange)
            credentials = agent._lookup_credentials(account)
            if not credentials:
                raise ValueError("account unavailable")
            rows = agent._signed_request(credentials, "GET", "/api/v3/allOrders", {"symbol": symbol, "limit": 1000})
        else:
            op = "open_orders" if scope == "open_orders" else "order_history"
            response = self.execute(dict(operation=op, exchange=exchange, account=account, symbol=symbol))
            if not response.success:
                raise ValueError("orders unavailable")
            rows = (response.data or {}).get("orders")
        if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
            raise ValueError("invalid order history")
        return rows
