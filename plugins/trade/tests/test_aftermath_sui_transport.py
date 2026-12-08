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

    def test_parse_tx_gas_budget_from_address_balance_transaction(self) -> None:
        sender = "0x" + "ab" * 32
        data = aftermath._assemble_balance_gas_transaction_data(
            b"\x00kind",
            sender=sender,
            chain_b58="4btiuiMPvEENsttpZC7CZ53DruC3MAgfznDbASZ7DR6S",
            min_epoch=1,
            max_epoch=2,
            nonce=0,
            gas_price=100,
            gas_budget=6343363,
        )
        self.assertEqual(aftermath._parse_tx_gas_budget_mist(data, sender), 6343363)

    def test_sui_direct_reserved_mist_scales_with_batches(self) -> None:
        with mock.patch.object(aftermath, "_ladder_batch_size", return_value=10):
            self.assertEqual(aftermath._sui_direct_reserved_mist(10), int(6_500_000 * 1.25))
            self.assertEqual(aftermath._sui_direct_reserved_mist(50), int(5 * 6_500_000 * 1.25))
            self.assertEqual(aftermath._sui_direct_reserved_mist(250), int(25 * 6_500_000 * 1.25))

    def test_pre_execution_gas_is_definitive_not_unknown(self) -> None:
        err = "Invalid withdraw reservation: Insufficient address balance of coin type 0x2::sui::SUI"
        self.assertTrue(aftermath._aftermath_pre_execution_gas_rejection(err))
        self.assertEqual(aftermath._aftermath_ladder_failure_stage(err), "gas")
        self.assertTrue(aftermath._aftermath_ladder_definitive_pre_exec_failure("gas"))
        self.assertFalse(aftermath._aftermath_ladder_retryable_submit_error(err))

    def test_coins_do_not_cover_address_balance_gas(self) -> None:
        parts = {"coin": 27_470_000_000, "address": 4_808_382, "total": 27_474_808_382}
        with mock.patch.object(aftermath, "_sui_sui_balance_parts", return_value=parts):
            with self.assertRaises(RuntimeError) as raised:
                aftermath._ensure_sui_address_balance_covers_gas("0x" + "ab" * 32, 6_343_323)
        message = str(raised.exception)
        self.assertIn("address balance", message)
        self.assertIn("send_funds", message)
        self.assertIn("Coin<SUI>", message)

    def test_ladder_gas_preflight_blocks_sui_direct_when_short(self) -> None:
        os.environ["AFTERMATH_SUBMISSION_TRANSPORT"] = "sui_direct"
        parts = {"coin": 0, "address": 4_808_382, "total": 4_808_382}
        with mock.patch.object(aftermath, "_sui_sui_balance_parts", return_value=parts), \
             mock.patch.object(aftermath, "_ladder_batch_size", return_value=10):
            failure = aftermath._validate_sui_direct_ladder_gas(
                {"address": "0x" + "ab" * 32, "account": "bitget"},
                50,
            )
        self.assertIsNotNone(failure)
        assert failure is not None
        self.assertFalse(failure.success)
        self.assertEqual(failure.error.code if failure.error else None, "INSUFFICIENT_SUI_ADDRESS_BALANCE")

    def test_sign_and_submit_sui_direct_does_not_execute_when_gas_short(self) -> None:
        os.environ["AFTERMATH_SUBMISSION_TRANSPORT"] = "sui_direct"
        sender = "0x" + "ab" * 32
        tx = aftermath._assemble_balance_gas_transaction_data(
            b"\x00kind",
            sender=sender,
            chain_b58="4btiuiMPvEENsttpZC7CZ53DruC3MAgfznDbASZ7DR6S",
            min_epoch=1,
            max_epoch=2,
            nonce=0,
            gas_price=100,
            gas_budget=6343363,
        )
        from base64 import b64encode
        from pysui_fastcrypto import encode_bech32
        import secrets
        priv = encode_bech32(b"\x00" + secrets.token_bytes(32), "suiprivkey")
        build = {
            "transactionBytes": b64encode(tx).decode(),
            "signingDigest": b64encode(b"\x00" * 32).decode(),
        }
        parts = {"coin": 1_930_000_000, "address": 4_808_382, "total": 1_934_808_382}
        with mock.patch.object(aftermath, "_post_json", return_value=build), \
             mock.patch.object(aftermath, "_sui_sui_balance_parts", return_value=parts), \
             mock.patch.object(aftermath, "_execute_sui_transaction") as execute:
            with self.assertRaises(RuntimeError):
                aftermath._sign_and_submit(
                    {"address": sender, "private_key": priv},
                    "createOrders",
                    {"metadata": {"sender": sender}},
                    persist_meta={"execution_id": "gas-preflight"},
                )
        self.assertFalse(execute.called)
