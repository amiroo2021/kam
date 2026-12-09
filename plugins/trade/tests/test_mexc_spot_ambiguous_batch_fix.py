"""Regression tests for the MEXC spot ambiguous-batch reporting.

An ambiguous batch (timeout / 429 / malformed JSON / local error) means the
network write may have reached MEXC. The submission must be reported as
UNKNOWN and must never be re-sent. These tests pin:

* the batch is submitted exactly once (no automatic resubmission),
* the ambiguity is explicit in the response (``unknown``/``ambiguous``/
  ``retry_safe`` and ``ladder.verified``/``status``),
* accepted children are still reported as accepted.
"""
from __future__ import annotations

import os
import unittest
from decimal import Decimal
from unittest import mock

from plugins.trade.agents import x_mexc_agent_spot as spot


def _children(n: int, price_first: str = "100", price_step: str = "0.01") -> list:
    out = []
    for i in range(n):
        qty = f"{(i + 1) * Decimal('0.000001'):f}".rstrip("0").rstrip(".") or "0"
        price = (Decimal(price_first) - Decimal(price_step) * i).quantize(Decimal("0.01"))
        out.append({
            "symbol": "SOLUSDC",
            "side": "BUY",
            "quantity": qty,
            "price": str(price),
            "client_order_id": f"lad_amb_{i:03d}",
            "instrument": {"symbol": "SOLUSDC"},
        })
    return out


def _request(n: int, **overrides) -> dict:
    body = {"operation": "ladder", "exchange": "mexc", "account": "amiroo",
            "children": _children(n)}
    body.update(overrides)
    return body


class MexcSpotAmbiguousBatchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.saved = {k: os.environ.get(k) for k in list(os.environ)
                      if k.startswith("MEXC_") or k == "HERMES_HOME"}
        for k in list(os.environ):
            if k.startswith("MEXC_"):
                os.environ.pop(k, None)
        os.environ["HERMES_HOME"] = "/tmp/no-such-hermes-mexc-ambiguous"
        os.environ["MEXC_AMIROO_ACCESSKEY"] = "key"
        os.environ["MEXC_AMIROO_SECRETKEY"] = "secret"
        self._balance_patcher = mock.patch.object(
            spot, "_balance",
            return_value=mock.Mock(
                success=True, error=None,
                data={"assets": [
                    {"asset": "USDC", "free": "1000000", "locked": "0"},
                    {"asset": "SOL", "free": "1000000", "locked": "0"},
                ]},
            ),
        )
        self._balance_patcher.start()
        self.addCleanup(self._balance_patcher.stop)
        spot._MARKET_CACHE.update({"ts": 0.0, "symbols": [], "by_symbol": {}})

    def tearDown(self) -> None:
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        spot._MARKET_CACHE.update({"ts": 0.0, "symbols": [], "by_symbol": {}})

    def _run(self, n, fake_submit):
        posts = []

        def record(_creds, batch_payload):
            posts.append(list(batch_payload))
            return fake_submit(len(posts))

        with mock.patch.object(spot, "_load_dotenv_values", return_value={}), \
                mock.patch.object(spot, "_submit_batch_orders", side_effect=record):
            resp = spot.execute(_request(n))
        return posts, resp

    def test_timeout_submits_once_and_reports_ambiguity(self):
        def fake(n):
            return spot.BatchRequestOutcome(kind="AMBIGUOUS_TIMEOUT", mexc_message="timed out")

        posts, resp = self._run(50, fake)
        self.assertEqual(len(posts), 1, "an ambiguous batch must not be re-sent")
        self.assertEqual(resp.data["unknown"], 20)
        self.assertEqual(resp.data["not_attempted"], 30)
        self.assertIs(resp.data["ambiguous"], True)
        self.assertIs(resp.data["retry_safe"], False)
        self.assertFalse(resp.ladder.verified)
        self.assertIn(resp.ladder.status, ("unknown", "partial"))

    def test_rate_limited_is_unknown_not_rejected_and_not_retried(self):
        def fake(n):
            return spot.BatchRequestOutcome(kind="HTTP_RATE_LIMITED", http_status=429,
                                            mexc_code=1007, mexc_message="Too Many Requests",
                                            retry_after_seconds=5)

        posts, resp = self._run(10, fake)
        self.assertEqual(len(posts), 1)
        self.assertEqual(resp.data["unknown"], 10)
        self.assertEqual(resp.data["rejected"], 0)
        self.assertIs(resp.data["retry_safe"], False)

    def test_malformed_json_is_unknown(self):
        def fake(n):
            return spot.BatchRequestOutcome(kind="MALFORMED_JSON", mexc_message="bad json")

        posts, resp = self._run(10, fake)
        self.assertEqual(len(posts), 1)
        self.assertEqual(resp.data["unknown"], 10)
        self.assertIs(resp.data["ambiguous"], True)

    def test_clean_success_is_retry_safe_and_verified(self):
        def fake(n):
            return spot.BatchRequestOutcome(kind="OK", payload=[
                {"orderId": 5000 + i, "clientOrderId": f"lad_amb_{i:03d}", "status": "NEW"}
                for i in range(10)
            ])

        posts, resp = self._run(10, fake)
        self.assertEqual(len(posts), 1)
        self.assertEqual(resp.data["unknown"], 0)
        self.assertIs(resp.data["ambiguous"], False)
        self.assertIs(resp.data["retry_safe"], True)
        self.assertTrue(resp.ladder.verified)


if __name__ == "__main__":
    unittest.main()
