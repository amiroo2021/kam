"""Tests for the Reya DEX perpetual agent (KAM /trade).

Offline only — every HTTP call is mocked. No network, no orders.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

_HERE = Path(__file__).resolve().parent
_REPO_ROOT = _HERE.parent.parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from plugins.trade.agents import x_reya_agent as reya  # noqa: E402
from plugins.trade.tradedesk import _exchange_name_from_filename  # noqa: E402

_WALLET = "0xFbA31DFA3C6612abCa9a27F65af77d9fed7E2DB7"
_KEY = "0x" + "11" * 32


class ReyaFilenameTests(unittest.TestCase):
    def test_trade_filename_parser_accepts_reya_agent(self) -> None:
        self.assertEqual(_exchange_name_from_filename("x_reya_agent.py"), "reya")


class ReyaCredentialDiscoveryTests(unittest.TestCase):
    def test_discovers_account_from_public_and_private(self) -> None:
        env = {
            "REYA_BITGET_PUBLIC": _WALLET,
            "REYA_BITGET_PRIVATE": _KEY,
        }
        with mock.patch.object(
            reya, "_combined_reya_env",
            return_value={k: (k, v, "env") for k, v in env.items()},
        ):
            self.assertEqual(reya.list_accounts(), ["bitget"])

    def test_alias_requires_both_public_and_private(self) -> None:
        env = {
            "REYA_BITGET_PUBLIC": _WALLET,
            "REYA_OTHER_PRIVATE": _KEY,
        }
        with mock.patch.object(
            reya, "_combined_reya_env",
            return_value={k: (k, v, "env") for k, v in env.items()},
        ):
            self.assertEqual(reya.list_accounts(), [])

    def test_malformed_wallet_address_is_rejected(self) -> None:
        env = {
            "REYA_BITGET_PUBLIC": "not-an-address",
            "REYA_BITGET_PRIVATE": _KEY,
        }
        with mock.patch.object(
            reya, "_combined_reya_env",
            return_value={k: (k, v, "env") for k, v in env.items()},
        ):
            self.assertEqual(reya.list_accounts(), [])

    def test_malformed_private_key_is_rejected(self) -> None:
        env = {
            "REYA_BITGET_PUBLIC": _WALLET,
            "REYA_BITGET_PRIVATE": "0xdeadbeef",
        }
        with mock.patch.object(
            reya, "_combined_reya_env",
            return_value={k: (k, v, "env") for k, v in env.items()},
        ):
            self.assertEqual(reya.list_accounts(), [])

    def test_unrelated_reya_helper_keys_do_not_create_accounts(self) -> None:
        env = {
            "REYA_API_BASE": "https://api.reya.xyz/v2",
            "REYA_BITGET_PUBLIC": _WALLET,
            "REYA_BITGET_PRIVATE": _KEY,
        }
        with mock.patch.object(
            reya, "_combined_reya_env",
            return_value={k: (k, v, "env") for k, v in env.items()},
        ):
            self.assertEqual(reya.list_accounts(), ["bitget"])

    def test_capabilities_are_balance_only(self) -> None:
        self.assertEqual(reya.capabilities(), ["balance"])


class ReyaBalanceTests(unittest.TestCase):
    def _creds(self) -> dict:
        return {
            "account": "bitget",
            "wallet": _WALLET,
            "private_key": _KEY,
            "api_base": "https://api.reya.xyz/v2",
        }

    def test_balance_maps_account_summary_to_canonical(self) -> None:
        payload = [
            {
                "accountId": "123304",
                "collateralValue": "9859.35",
                "unrealizedPnl": "12.5",
                "marginBalance": "9871.85",
                "equity": "9871.85",
                "initialMarginRequirement": "100.25",
                "liquidationMarginRequirement": "60.15",
                "freeCollateral": "9771.60",
                "initialMarginRatio": "0.0102",
                "liquidationMarginRatio": "0.0061",
                "updatedAt": 1796079784945,
                "pricesUpdatedAt": 1796079784000,
            }
        ]
        accounts = [
            {"accountId": 123304, "name": "Main", "type": "MAINPERP"},
            {"accountId": 10000103268, "name": "Spot", "type": "SPOT"},
        ]

        def fake_get(creds, path, params=None):
            if path.endswith("/accountSummaries"):
                return payload
            if path.endswith("/accounts"):
                return accounts
            raise AssertionError(f"unexpected path {path}")

        with mock.patch.object(reya, "_lookup_credentials", return_value=self._creds()), mock.patch.object(
            reya, "_get_json", side_effect=fake_get
        ) as get:
            response = reya.execute(
                {"operation": "balance", "exchange": "reya", "account": "bitget"}
            )

        self.assertTrue(response.success)
        self.assertIsNotNone(response.balance)
        balance = response.balance
        assert balance is not None
        self.assertEqual(balance.value, "9859.35")
        self.assertEqual(balance.unit, "rUSD")

        summary = response.portfolio_summary
        assert summary is not None
        self.assertEqual(summary.account_value, "9871.85")   # marginBalance
        self.assertEqual(summary.withdrawable, "9771.60")     # freeCollateral
        self.assertEqual(summary.margin_used, "100.25")       # initialMarginRequirement
        self.assertEqual(summary.total_position_value, "12.50")  # unrealizedPnl
        self.assertEqual(summary.unit, "rUSD")

        data = response.data
        assert data is not None
        self.assertEqual(data["accountId"], "123304")
        self.assertEqual(data["freeCollateral"], "9771.60")
        self.assertEqual(data["accounts"][0]["accountId"], "123304")

        # The request must target the owner wallet's perp summary endpoint.
        paths = [c[0][1] for c in get.call_args_list]
        self.assertIn(f"/wallet/{_WALLET}/accountSummaries", paths)

    def test_perp_account_is_selected_over_spot(self) -> None:
        """A wallet owning MAINPERP + SPOT must report the perp balance."""
        summaries = [
            {"accountId": "10000103268", "collateralValue": "500.00"},  # spot first
            {"accountId": "123304", "collateralValue": "9859.35"},     # perp second
        ]
        accounts = [
            {"accountId": 10000103268, "name": "Spot", "type": "SPOT"},
            {"accountId": 123304, "name": "Main", "type": "MAINPERP"},
        ]

        def fake_get(creds, path, params=None):
            if path.endswith("/accountSummaries"):
                return summaries
            if path.endswith("/accounts"):
                return accounts
            raise AssertionError(f"unexpected path {path}")

        with mock.patch.object(reya, "_lookup_credentials", return_value=self._creds()), mock.patch.object(
            reya, "_get_json", side_effect=fake_get
        ):
            response = reya.execute(
                {"operation": "balance", "exchange": "reya", "account": "bitget"}
            )

        self.assertTrue(response.success)
        assert response.balance is not None
        self.assertEqual(response.balance.value, "9859.35")
        assert response.data is not None
        self.assertEqual(response.data["accountId"], "123304")

    def test_select_perp_summary_falls_back_to_first(self) -> None:
        chosen = reya._select_perp_summary(
            [{"accountId": "1"}], [{"accountId": 2, "type": "SPOT"}]
        )
        assert chosen is not None
        self.assertEqual(chosen["accountId"], "1")

    def test_select_perp_summary_returns_none_when_empty(self) -> None:
        self.assertIsNone(reya._select_perp_summary([], []))

    def test_balance_reads_no_signature(self) -> None:
        """Read-only wallet queries must not send a signature."""
        creds = self._creds()

        def fake_get(creds_arg, path, params=None):
            return []

        with mock.patch.object(reya, "_lookup_credentials", return_value=creds), mock.patch.object(
            reya, "_get_json", side_effect=fake_get
        ):
            reya.execute({"operation": "balance", "exchange": "reya", "account": "bitget"})
        # _get_json never signs — assert the agent exposes no signing path yet.
        self.assertFalse(hasattr(reya, "_sign_order"))

    def test_balance_fails_when_no_perp_account(self) -> None:
        with mock.patch.object(reya, "_lookup_credentials", return_value=self._creds()), mock.patch.object(
            reya, "_get_json", return_value=[]
        ):
            response = reya.execute(
                {"operation": "balance", "exchange": "reya", "account": "bitget"}
            )
        self.assertFalse(response.success)
        self.assertIsNotNone(response.error)
        assert response.error is not None
        self.assertEqual(response.error.code, "REYA_NO_ACCOUNTS")

    def test_balance_fails_without_credentials(self) -> None:
        with mock.patch.object(reya, "_lookup_credentials", return_value=None):
            response = reya.execute(
                {"operation": "balance", "exchange": "reya", "account": "bitget"}
            )
        self.assertFalse(response.success)
        assert response.error is not None
        self.assertEqual(response.error.code, "MISSING_CREDENTIALS")

    def test_balance_error_is_redacted(self) -> None:
        creds = self._creds()
        secret = creds["private_key"]
        with mock.patch.object(reya, "_lookup_credentials", return_value=creds), mock.patch.object(
            reya, "_get_json", side_effect=RuntimeError(f"boom {secret} {creds['wallet']}")
        ):
            response = reya.execute(
                {"operation": "balance", "exchange": "reya", "account": "bitget"}
            )
        self.assertFalse(response.success)
        assert response.error is not None
        self.assertNotIn(secret, response.error.message)
        self.assertNotIn(creds["wallet"], response.error.message)
        self.assertIn("***", response.error.message)

    def test_error_body_dict_is_not_mistaken_for_a_summary(self) -> None:
        """A RequestError body (dict) must not be parsed as an account summary."""
        with mock.patch.object(reya, "_lookup_credentials", return_value=self._creds()), mock.patch.object(
            reya, "_get_json",
            return_value={"error": "NO_ACCOUNTS_FOUND_ERROR", "message": "no accounts"},
        ):
            response = reya.execute(
                {"operation": "balance", "exchange": "reya", "account": "bitget"}
            )
        self.assertFalse(response.success)
        assert response.error is not None
        self.assertEqual(response.error.code, "REYA_NO_ACCOUNTS")


class ReyaOperationTests(unittest.TestCase):
    def test_unknown_operation_is_not_implemented(self) -> None:
        response = reya.execute(
            {"operation": "new_order", "exchange": "reya", "account": "bitget"}
        )
        self.assertFalse(response.success)
        assert response.error is not None
        self.assertEqual(response.error.code, "NOT_IMPLEMENTED")

    def test_no_mutating_capabilities_are_advertised(self) -> None:
        caps = set(reya.capabilities())
        for forbidden in (
            "new_order", "cancel_order", "cancel_order_group", "cancel_orders",
            "ladder", "close_position", "set_tp", "set_sl",
        ):
            self.assertNotIn(forbidden, caps)


if __name__ == "__main__":
    unittest.main()
