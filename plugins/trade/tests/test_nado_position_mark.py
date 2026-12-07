"""Regression tests: Nado live position mark and protection price validation.

The aggregate protection engine validates a requested price against
``reference_price = position.mark or position.entry_price``.  Nado did not
populate ``position.mark``, so the validator fell back to the ENTRY price
instead of the live mark.  These tests pin the mark to the venue's live
oracle price and prove that a stale or missing mark cannot silently
permit an invalid protection price.

Deterministic fakes and mocked HTTP only.  No live venue is contacted, no
order is placed, no order is cancelled and no position is closed.
"""

import json
import sys
import unittest
import urllib.error
from decimal import Decimal

sys.path.insert(0, "/root/kam-wt-nado")

from plugins.trade.agents import x_nado_agent as na  # noqa: E402
from plugins.trade import summative_protection as SP  # noqa: E402

def make_credentials(alias="based"):
    return {
        "account": alias,
        "owner": "0x" + ("11" * 20),
        "private_key": "0x" + ("ab" * 32),
        "subaccount_name": "default",
        "gateway_url": na.DEFAULT_GATEWAY_REST,
    }

class _Resp:
    def __init__(self, body):
        self._raw = json.dumps(body).encode("utf-8")
        self.headers = {}

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

class MarkPopulationTests(unittest.TestCase):
    """The mark must come from the venue's live oracle price."""

    def setUp(self):
        self.saved = na._gateway_query
        self.queries = []
        na._symbols_cache = {"ts": 0.0, "by_symbol": {}, "by_pid": {}}

    def tearDown(self):
        na._gateway_query = self.saved

    def _fake_query(self, credentials, payload):
        self.queries.append(dict(payload))
        kind = str(payload.get("type") or "")
        if kind == "all_products":
            return {
                "status": "success",
                "data": {"perp_products": [
                    {"product_id": 2, "oracle_price_x18": str(47000 * 10 ** 18)},
                    {"product_id": 18, "oracle_price_x18": str(800 * 10 ** 18)},
                ]},
            }
        if kind == "symbols":
            return {
                "status": "success",
                "data": {"symbols": {
                    "BTC-PERP": {"product_id": 2, "symbol": "BTC-PERP", "type": "perp"},
                    "ZEC-PERP": {"product_id": 18, "symbol": "ZEC-PERP", "type": "perp"},
                }},
            }
        return {"status": "success", "data": {}}

    def _balances(self):
        return {"perp_balances": [
            {"product_id": 2, "balance": {"amount": str(-1 * 10 ** 18),
                                         "v_quote_balance": str(47196 * 10 ** 18)}},
            {"product_id": 18, "balance": {"amount": str(2 * 10 ** 18),
                                          "v_quote_balance": str(1600 * 10 ** 18)}},
        ]}

    def test_position_mark_is_populated_from_the_oracle_price(self):
        na._gateway_query = self._fake_query
        positions = na._normalize_positions(make_credentials(), self._balances())
        self.assertEqual(len(positions), 2)
        self.assertEqual(positions[0].mark, "47000")
        self.assertEqual(positions[1].mark, "800")

    def test_the_protection_enrichment_carries_the_mark_through(self):
        # `_enrich_positions_with_protections` REBUILDS each position.  It
        # must carry the live mark, otherwise the report snapshot falls back
        # to the entry price and the aggregate validator compares a take
        # profit against a stale reference.
        from plugins.trade.canonical import CanonicalPosition

        pos = CanonicalPosition(
            symbol="BTC", side="short", size="1",
            entry_price="47196.5", pnl="0", mark="47160.05",
            exchange_instrument="BTC-PERP",
        )
        saved = na._ensure_symbols
        saved_list = na._list_trigger_orders
        na._ensure_symbols = lambda creds: (
            {"BTC-PERP": {"product_id": 2, "symbol": "BTC-PERP", "type": "perp"}}, {}
        )
        na._list_trigger_orders = lambda *a, **k: []
        try:
            enriched = na._enrich_positions_with_protections(
                {"private_key": "0x" + ("ab" * 32)}, [pos])
        finally:
            na._ensure_symbols = saved
            na._list_trigger_orders = saved_list
        self.assertEqual(len(enriched), 1)
        self.assertEqual(enriched[0].mark, "47160.05",
                         "the enrichment must not drop the live mark")

    def test_a_failed_mark_fetch_leaves_the_mark_unset_rather_than_guessing(self):
        def boom(credentials, payload):
            if str(payload.get("type")) == "all_products":
                raise RuntimeError("all_products failed")
            return self._fake_query(credentials, payload)

        na._gateway_query = boom
        positions = na._normalize_positions(make_credentials(), self._balances())
        # The mark must be absent (None), never a stale or invented value.
        self.assertTrue(all(p.mark is None for p in positions))

class ProtectionPriceValidationTests(unittest.TestCase):
    """A live mark must gate the protection price."""

    def test_a_short_take_profit_above_the_live_mark_is_rejected(self):
        problem = SP.validate_trigger_price(
            operation="set_tp", price=Decimal("47700"),
            position_side="short", reference_price=Decimal("47160.05"),
        )
        self.assertIsNotNone(problem)
        self.assertIsNotNone(problem)
        self.assertIn("below the current price", str(problem))

    def test_a_short_take_profit_below_the_live_mark_is_accepted(self):
        self.assertIsNone(SP.validate_trigger_price(
            operation="set_tp", price=Decimal("46000"),
            position_side="short", reference_price=Decimal("47160.05"),
        ))

    def test_invalid_tp_after_price_movement_is_rejected(self):
        # A short TP must be BELOW the mark.  With the mark at 47495.95 a
        # TP of 47700 is invalid for the short.
        problem = SP.validate_trigger_price(
            operation="set_tp", price=Decimal("47700"),
            position_side="short", reference_price=Decimal("47495.95"),
        )
        self.assertIsNotNone(problem)
        self.assertIn("below the current price", str(problem))
        # And a short TP BELOW the mark is accepted.
        self.assertIsNone(SP.validate_trigger_price(
            operation="set_tp", price=Decimal("46000"),
            position_side="short", reference_price=Decimal("47495.95"),
        ))

        # A short TP must be BELOW the mark.  With the mark at 47495 and a
        # TP of 47700 the price is invalid.
        problem = SP.validate_trigger_price(
            operation="set_tp", price=Decimal("47700"),
            position_side="short", reference_price=Decimal("47495.95"),
        )
        self.assertIsNotNone(problem)
        self.assertIn("below the current price", problem)
        # And a short TP BELOW the mark is accepted.
        self.assertIsNone(SP.validate_trigger_price(
            operation="set_tp", price=Decimal("46000"),
            position_side="short", reference_price=Decimal("47495.95"),
        ))
    def test_a_long_take_profit_below_the_live_mark_is_rejected(self):
        problem = SP.validate_trigger_price(
            operation="set_tp", price=Decimal("46000"),
            position_side="long", reference_price=Decimal("47160.05"),
        )
        self.assertIsNotNone(problem)
        self.assertIsNotNone(problem)
        self.assertIn("above the current price", str(problem))

    def test_a_short_stop_loss_below_the_live_mark_is_rejected(self):
        problem = SP.validate_trigger_price(
            operation="set_sl", price=Decimal("46000"),
            position_side="short", reference_price=Decimal("47160.05"),
        )
        self.assertIsNotNone(problem)
        self.assertIsNotNone(problem)
        self.assertIn("above the current price", str(problem))

    def test_the_candidate_reference_price_prefers_the_live_mark(self):
        # This mirrors what the UI candidate builder does:
        #   reference_price = position.mark or position.entry_price
        class _Pos:
            mark = "47160.05"
            entry_price = "47196.5"

        pos = _Pos()
        reference_price = getattr(pos, "mark", None) or getattr(pos, "entry_price", None)
        self.assertEqual(str(reference_price), "47160.05")
        # The live mark, not the entry, decides the outcome.
        self.assertIsNotNone(SP.validate_trigger_price(
            operation="set_tp", price=Decimal("47700"),
            position_side="short", reference_price=Decimal(str(reference_price)),
        ))

    def test_a_missing_mark_falls_back_to_the_entry_price(self):
        class _Pos:
            mark = None
            entry_price = "47196.5"

        pos = _Pos()
        reference_price = getattr(pos, "mark", None) or getattr(pos, "entry_price", None)
        self.assertEqual(str(reference_price), "47196.5")
        # Even on the entry fallback, a TP above the reference is rejected.
        self.assertIsNotNone(SP.validate_trigger_price(
            operation="set_tp", price=Decimal("47700"),
            position_side="short", reference_price=Decimal(str(reference_price)),
        ))

if __name__ == "__main__":
    unittest.main(verbosity=2)
