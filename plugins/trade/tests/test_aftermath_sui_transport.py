from __future__ import annotations

import hashlib
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from plugins.trade.agents import _aftermath_sui_transport as transport  # noqa: E402
from plugins.trade.agents import x_aftermath_agent as aftermath  # noqa: E402


class AftermathSuiTransportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.home = tempfile.mkdtemp()
        self._saved = {k: os.environ.get(k) for k in ("HERMES_HOME", "AFTERMATH_SIGNED_TX_DIR", "AFTERMATH_SUBMISSION_TRANSPORT")}
        os.environ["HERMES_HOME"] = self.home
        os.environ.pop("AFTERMATH_SIGNED_TX_DIR", None)
        os.environ.pop("AFTERMATH_SUBMISSION_TRANSPORT", None)
        transport._RETRY_AFTER_UNTIL.clear()

    def tearDown(self) -> None:
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        transport._RETRY_AFTER_UNTIL.clear()

    def test_default_transport_is_aftermath_api(self) -> None:
        self.assertEqual(transport.submission_transport(), "aftermath_api")

    def test_signing_digest_differs_from_transaction_digest(self) -> None:
        tx = b"\x00" + b"sample-transaction-data" * 8
        signing = transport.sui_intent_signing_digest(tx)
        txn = transport.sui_transaction_digest_bytes(tx)
        self.assertEqual(len(signing), 32)
        self.assertEqual(len(txn), 32)
        self.assertNotEqual(signing, txn)
        self.assertEqual(signing, hashlib.blake2b(bytes((0, 0, 0)) + tx, digest_size=32).digest())
        self.assertEqual(txn, hashlib.blake2b(b"TransactionData::" + tx, digest_size=32).digest())
        self.assertNotEqual(transport.sui_transaction_digest_b58(tx), transport.signing_digest_b58(tx))

    def test_decimal_order_id_is_not_a_sui_digest(self) -> None:
        self.assertFalse(aftermath._looks_like_sui_transaction_digest("340281565815736830386520283710126247732"))
        self.assertFalse(aftermath._looks_like_sui_transaction_digest(""))
        self.assertTrue(aftermath._looks_like_sui_transaction_digest(transport.sui_transaction_digest_b58(b"abc")))

    def test_retry_after_is_honored(self) -> None:
        slept: list[float] = []
        clock = {"t": 100.0}
        with mock.patch.object(transport.time, "monotonic", side_effect=lambda: clock["t"]), \
             mock.patch.object(transport.time, "sleep", side_effect=lambda s: slept.append(float(s)) or clock.update(t=clock["t"] + float(s))):
            transport.note_retry_after("/api/ccxt/submit/createOrders", "HTTP 502 Retry-After: 60")
            transport.honor_retry_after("/api/ccxt/submit/createOrders")
        self.assertEqual(slept, [60.0])

    def test_persist_roundtrip_and_permissions(self) -> None:
        record = {
            "execution_id": "exec-1",
            "child_indices": [12],
            "client_order_ids": ["123"],
            "transaction_digest": "Digest111111111111111111111111111",
            "signing_digest": "Sign11111111111111111111111111111",
            "transaction_bytes": "QUFBQQ==",
            "signatures": ["c2ln"],
            "sender": "0x1",
            "gas_owner": "0x1",
            "sponsor_signature": "",
            "transport": "aftermath_api",
        }
        path = transport.persist_signed_transaction(record)
        mode = stat.S_IMODE(path.stat().st_mode)
        self.assertEqual(mode, 0o600)
        loaded = transport.load_signed_transaction("exec-1", "Digest111111111111111111111111111")
        self.assertIsNotNone(loaded)
        assert loaded is not None
        self.assertEqual(loaded["transaction_bytes"], "QUFBQQ==")
        self.assertEqual(loaded["signatures"], ["c2ln"])
        public = transport.artifact_public_fields(loaded)
        self.assertNotIn("transaction_bytes", public)
        self.assertNotIn("signatures", public)
        self.assertNotIn("private_key", public)

    def test_match_excludes_preexisting_and_keeps_new(self) -> None:
        live = [
            {"id": "old", "side": "buy", "price": 20, "remaining": 1, "clientOrderId": "1"},
            {"id": "new", "side": "buy", "price": 20, "remaining": 1, "clientOrderId": "2"},
        ]
        expected = [{"price": 20, "amount": 1, "side": "buy", "clientOrderId": "2"}]
        accepted, rows, remaining = aftermath._match_ladder_children(
            live, expected, exclude_order_ids={"old"}
        )
        self.assertEqual(accepted, 1)
        self.assertEqual(rows[0]["order_id"], "new")
        self.assertEqual(remaining, [])

    def test_identical_bytes_payload_does_not_rebuild(self) -> None:
        record = {
            "execution_id": "exec-1",
            "transaction_digest": "D1",
            "transaction_bytes": "YmFzZTY0",
            "signatures": ["sig-a", "sig-b"],
        }
        path = transport.persist_signed_transaction(record)
        loaded = transport.load_signed_transaction("exec-1", "D1")
        assert loaded is not None
        self.assertEqual(loaded["transaction_bytes"], "YmFzZTY0")
        self.assertEqual(loaded["signatures"], ["sig-a", "sig-b"])
        self.assertTrue(path.is_file())
