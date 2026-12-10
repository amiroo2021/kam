"""Offline integration: run with a stock Hermes interpreter and an installed product venv."""

import json
import os
from pathlib import Path
from types import SimpleNamespace
import unittest
import tempfile
import yaml

ROOT = Path(__file__).resolve().parents[2]
PRODUCT = json.loads((ROOT / "RELEASE.json").read_text())["product"]


class Profile(unittest.TestCase):
    def test_additive_plan(self):
        from installer import light_gateway as gateway

        with tempfile.TemporaryDirectory() as t:
            home = Path(t)
            config = home / "config.yaml"
            config.write_text(
                "# existing settings\nplugins:\n  enabled: [backtest, example]  # keep names\n  disabled: [other]\ncustom: keep  # independent\n"
            )
            ctx = SimpleNamespace(
                product=PRODUCT,
                source=ROOT,
                release=home / "release",
                hermes_home=home,
                hermes_root=home / "host",
                venv=home / "product",
                worker_venv=home / "worker",
                revision="a" * 40,
            )
            from unittest.mock import patch

            with patch.object(gateway, "preflight"):
                outputs = gateway.plan(ctx)
            wanted = yaml.safe_load(outputs[config])
            slug = PRODUCT + "-gateway"
            self.assertEqual(
                wanted,
                {
                    "plugins": {"enabled": ["backtest", "example", slug], "disabled": ["other"]},
                    "custom": "keep",
                },
            )
            self.assertIn(b"# keep names", outputs[config])
            self.assertIn(b"custom: keep  # independent", outputs[config])
            self.assertEqual(set(gateway.shared_paths(ctx)), {config})
            self.assertTrue(
                all(p == config or p.is_relative_to(home / "plugins" / slug) for p in outputs)
            )
            self.assertNotIn("token", outputs[home / "plugins" / slug / "binding.json"].decode())
            self.assertEqual(
                yaml.safe_load(config.read_bytes())["plugins"]["enabled"], ["backtest", "example"]
            )

    def test_rollback_preserves_later_unrelated_plugin_and_comments(self):
        from installer import light_gateway as gateway

        slug = PRODUCT + "-gateway"
        with tempfile.TemporaryDirectory() as t:
            home = Path(t)
            cfg = home / "config.yaml"
            ctx = SimpleNamespace(product=PRODUCT, hermes_home=home)
            cfg.write_text(
                "plugins:\n  enabled:\n    - backtest  # untouched\n  disabled:\n    - "
                + slug
                + "\nother: 1\n"
            )
            before = gateway.snapshot(ctx)
            written = gateway._edit(ctx)
            self.assertIn(b"backtest  # untouched", written)
            cfg.write_bytes(
                written.replace(b"other: 1", b"custom: changed\nother: 1").replace(
                    b"    - backtest", b"    - outside\n    - backtest"
                )
            )
            result = gateway.remove_selection(ctx, before)
            self.assertEqual(
                yaml.safe_load(result),
                {
                    "plugins": {"enabled": ["outside", "backtest"], "disabled": [slug]},
                    "custom": "changed",
                    "other": 1,
                },
            )
            self.assertIn(b"backtest  # untouched", result)

    @unittest.skipUnless(
        os.environ.get("HERMES_TEST_ROOT") and os.environ.get("LIGHT_TEST_PREFIX"),
        "requires isolated stock Hermes and product SDK fixture",
    )
    def test_stock_application_and_replacement(self):
        import subprocess

        host = Path(os.environ["HERMES_TEST_ROOT"])
        prefix = Path(os.environ["LIGHT_TEST_PREFIX"])
        child = {
            "HERMES_TEST_ROOT": str(host),
            "LIGHT_TEST_PREFIX": str(prefix),
            "PATH": os.defpath,
            "TMPDIR": tempfile.gettempdir(),
        }
        subprocess.run(
            [
                str(host / "venv/bin/python"),
                "-IB",
                str(Path(__file__).with_name("light_ptb_fixture.py")),
            ],
            env=child,
            check=True,
            timeout=150,
        )
