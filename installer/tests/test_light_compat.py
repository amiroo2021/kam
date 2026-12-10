"""Module import and preflight must not depend on provisioned product packages."""

import os
import subprocess
import sys
import unittest
from pathlib import Path


class Preflight(unittest.TestCase):
    def test_public_preflight_imports_without_site_packages(self):
        root = Path(__file__).resolve().parents[2]
        subprocess.run(
            [
                sys.executable,
                "-ISBc",
                "import sys;sys.path.insert(0,sys.argv[1]);"
                "from installer.light_plugin import preflight;"
                "from installer.light_gateway import preflight as impl;"
                "assert callable(preflight) and callable(impl)",
                str(root),
            ],
            check=True,
        )

    @unittest.skipUnless(os.getenv("LIGHT_STOCK_FALLBACK"), "requires stock legacy checkout")
    def test_preflight_without_release_payload(self):
        import tempfile
        from types import SimpleNamespace

        from installer.light_plugin import preflight

        with tempfile.TemporaryDirectory() as home:
            ctx = SimpleNamespace(
                hermes_home=Path(home),
                hermes_root=Path(os.environ["LIGHT_STOCK_FALLBACK"]),
                gateway_python=sys.executable,
            )
            self.assertEqual(preflight(ctx), "anchored")

    @unittest.skipUnless(os.getenv("LIGHT_STOCK_FALLBACK"), "requires stock legacy checkout")
    def test_unknown_rebuild_and_ambiguous_writes_refused(self):
        from installer.light_plugin.compat import anchors, source

        raw = source(os.environ["LIGHT_STOCK_FALLBACK"]).read_bytes()
        first, sep, last = raw.rpartition(b"self._bot = self._app.bot")
        self.assertTrue(sep)
        for replacement in (b"self._bot = builder.bot", sep + b"; " + sep):
            with self.subTest(replacement=replacement), self.assertRaises(RuntimeError):
                anchors(first + replacement + last)

    def test_topic_not_downgraded_to_unscoped_authorization(self):
        from types import SimpleNamespace as S

        from installer.light_plugin.routes import allowed

        calls = []
        actor = S(id=7, is_bot=False)
        source = S(chat_type="forum", chat_id="group", thread_id="topic")

        def check(user_id, chat_type=None, chat_id=None):
            calls.append(user_id)
            return True

        adapter = S(
            config=S(extra={}),
            _source_from_message_for_auth=lambda msg: source,
            _is_sender_authorized=check,
        )
        self.assertFalse(allowed(adapter, object(), actor))
        self.assertFalse(calls)

    def test_ambiguous_paths_and_foreign_descriptor_refused(self):
        import tempfile

        from installer.light_plugin import compat

        with tempfile.TemporaryDirectory() as t:
            for name in compat.PATHS:
                path = Path(t) / name
                path.parent.mkdir(parents=True)
                path.write_text("class TelegramAdapter: pass")
            with self.assertRaisesRegex(RuntimeError, "ambiguous"):
                compat.source(t)
            path.unlink()
            current = Path(t) / compat.PATHS[0]
            with current.open("a") as f:
                f.write("\nfrom plugins.trade.wizard import handle_trade_command\n")
            with self.assertRaisesRegex(RuntimeError, "conflicting"):
                compat.detect(Path(t), object)

        class Other:
            _bot = property(lambda self: None)

        with self.assertRaisesRegex(RuntimeError, "already has an owner"):
            compat.install(Other, None, None, ())
