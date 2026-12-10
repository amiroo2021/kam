"""Manager fixtures only: no systemd commands or live process inspection."""

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace


class ActiveGateway(unittest.TestCase):
    def test_disabled_system_unit_does_not_hide_root_user_process(self):
        from installer.light_discovery import discover

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            root = tmp / "hermes"
            home = tmp / "prod"
            home.mkdir()
            for rel in [
                "hermes_cli/main.py",
                "hermes_cli/commands.py",
                "plugins/platforms/telegram/adapter.py",
                "venv/bin/python",
            ]:
                p = root / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.touch()
                p.chmod(0o755)
            proc = tmp / "17"
            proc.mkdir()
            (proc / "cwd").symlink_to(root)
            (proc / "exe").symlink_to(root / "venv/bin/python")
            (proc / "cmdline").write_bytes(
                os.fsencode(root / "venv/bin/python") + b"\0-m\0hermes_cli.main\0gateway\0"
            )
            (proc / "environ").write_bytes(b"HERMES_HOME=" + os.fsencode(home) + b"\0")

            class Manager:
                def gateways(self, scope):
                    return ["hermes-gateway.service"]

                def show(self, scope, name):
                    return {
                        "ActiveState": "active" if scope == "user" else "inactive",
                        "MainPID": "17",
                        "User": "root",
                    }

            args = SimpleNamespace(gateway_scope="auto", hermes_root=None, hermes_home=None)
            g = discover(args, Manager(), proc_root=tmp)
            self.assertEqual(
                (g.gateway_scope, g.gateway_python, g.hermes_home, g.hermes_root),
                ("user", root / "venv/bin/python", home, root),
            )
            class Both(Manager):
                def show(self, scope, name):
                    return dict(super().show(scope,name), ActiveState='active')

            args.gateway_scope = "user"
            with self.assertRaisesRegex(RuntimeError, "multiple active"):
                discover(args, Both(), proc_root=tmp)
            args.gateway_scope = "system"
            with self.assertRaisesRegex(RuntimeError, "active"):
                discover(args, Manager(), proc_root=tmp)
            args.gateway_scope = "user"
            args.hermes_home = str(tmp)
            with self.assertRaisesRegex(RuntimeError, "profile"):
                discover(args, Manager(), proc_root=tmp)
