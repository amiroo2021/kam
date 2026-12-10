"""Exercise actual Git fetch, disk cutover and restore. No live systemd or venue."""

import json
import subprocess
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace


def git(tree, *args):
    return subprocess.check_output(
        ["git", "-C", str(tree), *args], text=True, stderr=subprocess.DEVNULL
    ).strip()


class FakeManager:
    def __init__(self, unitdir):
        self.unitdir = unitdir
        self.rows = {}
        self.events = []

    def show(self, scope, name):
        f = (self.unitdir if scope == "system" else self.unitdir.parent / "user") / name
        active, enabled = self.rows.get(
            (scope, name), (scope == "user" and name == "hermes-gateway.service", False)
        )
        return {
            "LoadState": "loaded"
            if f.exists() or (scope == "user" and name == "hermes-gateway.service")
            else "not-found",
            "ActiveState": "active" if active else "inactive",
            "UnitFileState": "enabled" if enabled else ("disabled" if f.exists() else ""),
            "MainPID": "17" if active else "0",
            "DropInPaths": "",
            "FragmentPath": str(f) if f.exists() else "",
        }

    def act(self, scope, verb, *args):
        self.events.append((scope, verb, *args))
        if not args:
            return
        k = (scope, args[0])
        active, enabled = self.rows.get(k, (scope == "user", False))
        self.rows[k] = (
            verb in ("start", "restart") if verb in ("start", "restart", "stop") else active,
            verb == "enable" if verb in ("enable", "disable") else enabled,
        )


class Lifecycle(unittest.TestCase):
    def setUp(self):
        import installer.install_trade as app

        self.app = app
        self.product = json.loads(
            (Path(__file__).resolve().parents[2] / "RELEASE.json").read_text()
        )["product"]
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / "upstream"
        self.repo.mkdir()
        git(self.repo, "init", "-q")
        git(self.repo, "config", "user.name", "Fixture")
        git(self.repo, "config", "user.email", "fixture@invalid")
        self.clone = self.root / "clone"
        self.home = self.root / "profile"
        self.home.mkdir()
        (self.home / "config.yaml").write_text("keep: yes\n")
        (self.home / ".env").write_text("operator-owned")
        self.units = self.root / "etc/systemd/system"
        self.units.mkdir(parents=True)
        (self.root / "opt").mkdir()
        self.manager = FakeManager(self.units)
        self.gw = SimpleNamespace(
            hermes_home=self.home,
            hermes_root=self.root / "hermes",
            gateway_scope="user",
            gateway_python=Path("/usr/bin/python3"),
            gateway_unit="hermes-gateway.service",
        )
        self.gw.hermes_root.mkdir()
        self.flags = []
        self.broken = False
        self.v1 = self.version(7)
        git(self.root, "clone", str(self.repo), str(self.clone))
        self.base = self.root / "opt" / self.product
        self.unit = self.units / "fixture.service"

    def version(self, n):
        (self.repo / "RELEASE.json").write_text(
            json.dumps({"product": self.product, "release_series": f"0.1.0a{n}"})
        )
        (self.repo / "value").write_text(str(n))
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", str(n))
        git(self.repo, "tag", f"v0.1.0a{n}")
        return git(self.repo, "rev-parse", "HEAD")

    def adapters(self, ctx):
        unit = self.unit
        conf = self.home / "config.yaml"
        plugin = self.home / "plugins/fixture"
        broken = lambda: self.broken

        class Units:
            preflight = staticmethod(lambda c: None)
            plan = staticmethod(
                lambda c: {
                    unit: (c.source / "value").read_bytes(),
                    c.config_dir / "settings": b"default",
                }
            )
            service_names = staticmethod(lambda c: [unit.name])
            prepare_custody = staticmethod(lambda *a, **k: None)
            maintenance = staticmethod(lambda c: nullcontext())
            quiesce = staticmethod(lambda c: None)
            verify_backend = staticmethod(lambda c: None)

            @staticmethod
            def verify(c):
                if broken():
                    raise RuntimeError("verification failed")

        def host(c):
            self.flags.append('host')
            if getattr(self, 'unsupported', False):
                raise RuntimeError('unsupported stock host')

        class Plugin:
            preflight = staticmethod(host)
            plan = staticmethod(
                lambda c: {
                    conf: conf.read_bytes().split(b"plugin:")[0] + b"plugin: fixture\n",
                    plugin: c.source / "value",
                }
            )
            shared_paths = staticmethod(lambda c: [conf])
            verify = staticmethod(lambda c: None)
            verify_running = staticmethod(lambda c, pid: None)

        events = self.flags

        class Deps:
            @staticmethod
            def prepare(release, *a, **k):
                events.append("prepare")
                (release / "product").mkdir()
                (release / "worker").mkdir()
                (release / "product/fixture-dep").touch()

            @staticmethod
            def verify(release):
                if not (release / "product/fixture-dep").is_file():
                    raise RuntimeError("dependencies missing")

        return Deps, Units, Plugin

    def run_app(self, cmd, *flags):
        args = self.app.arguments([cmd, *flags])
        return self.app.execute(args, self.clone, self.root, self.manager, self.gw, self.adapters)

    def test_install_remote_update_verify_and_restore(self):
        self.run_app("install", "--dry-run")
        self.assertFalse(self.base.exists())
        self.run_app("install")
        self.assertEqual(self.unit.read_bytes(), b"7")
        cfg = self.root / "etc" / self.product / "settings"
        cfg.write_bytes(b"operator value")
        old = self.manager.rows.copy()
        self.version(8)
        self.run_app("update")
        self.assertEqual(self.unit.read_bytes(), b"8")
        self.assertEqual((self.base / "current/source/value").read_bytes(), b"8")
        self.run_app("verify")
        self.assertEqual(cfg.read_bytes(), b"operator value")
        self.assertEqual(git(self.clone, "rev-parse", "HEAD"), self.v1)
        self.version(9)
        self.broken = True
        old = self.manager.rows.copy()
        prior = (self.base / "installed.json").read_bytes()
        prior_conf = (self.home / "config.yaml").read_bytes()
        with self.assertRaisesRegex(RuntimeError, "verification failed"):
            self.run_app("update")
        self.assertEqual(self.unit.read_bytes(), b"8")
        self.assertEqual((self.base / "installed.json").read_bytes(), prior)
        self.assertEqual((self.home / "config.yaml").read_bytes(), prior_conf)
        self.assertEqual((self.base / "current/source/value").read_bytes(), b"8")
        self.assertEqual(self.manager.rows, old)
        self.assertEqual((self.home / ".env").read_text(), "operator-owned")

    def test_no_restart_and_foreign_unit(self):
        self.unit.write_bytes(b"foreign")
        with self.assertRaisesRegex(RuntimeError, "foreign|unowned"):
            self.run_app("install")
        self.assertEqual(self.unit.read_bytes(), b"foreign")
        self.unit.unlink()
        self.run_app("install", "--no-restart")
        self.assertFalse(self.manager.events)
        self.assertTrue(json.loads((self.base / "installed.json").read_text())["pending"])
        self.run_app("install")
        self.assertFalse(json.loads((self.base / "installed.json").read_text())["pending"])

    def test_skip_deps_requires_verified_preprovision(self):
        with self.assertRaisesRegex(RuntimeError, "dependencies missing"):
            self.run_app("install", "--skip-deps")
        release = self.base / "releases" / self.v1
        (release / "product").mkdir(parents=True)
        (release / "worker").mkdir()
        (release / "product/fixture-dep").touch()
        self.run_app("install", "--skip-deps", "--no-restart")
        with self.assertRaisesRegex(RuntimeError, "activation pending"):
            self.run_app("verify")
        self.assertFalse(self.manager.events)

    def test_unsupported_telegram_never_provisions_including_dry_run_and_retry(self):
        self.unsupported = True
        for flags in (("--dry-run",), (), ()):
            with self.assertRaisesRegex(RuntimeError, "unsupported stock host"):
                self.run_app("install", *flags)
            self.assertNotIn("prepare", self.flags)
            self.assertFalse(self.manager.events)
        self.run_app("install", "--frontends", "webtrade", "--no-restart")
        self.assertEqual(self.flags, ["host"] * 3 + ["prepare"])

    def test_retry_retains_new_verified_pair_after_activation_failure(self):
        self.broken = True
        with self.assertRaisesRegex(RuntimeError, "verification failed"):
            self.run_app("install")
        release = self.base / 'releases' / self.v1
        self.assertEqual({p.name for p in release.iterdir()}, {'product', 'worker'})
        self.broken = False
        self.run_app("install")
        self.assertEqual(self.flags.count('prepare'), 1)

    def test_verified_leftover_without_skip_is_not_removed_by_rollback(self):
        release = self.base / "releases" / self.v1
        for role in ("product", "worker"):
            (release / role).mkdir(parents=True)
        (release / "product/fixture-dep").touch()
        self.broken = True
        with self.assertRaisesRegex(RuntimeError, "verification failed"):
            self.run_app("install")
        self.assertFalse((release / "source").exists())
        self.broken = False
        self.run_app("install")
        self.assertNotIn("prepare", self.flags)

    def test_exact_tag_and_refuse_running_no_restart(self):
        self.run_app("install")
        self.version(8)
        self.version(9)
        old_actions = self.manager.events.copy()
        with self.assertRaisesRegex(RuntimeError, "running product"):
            self.run_app("update", "--tag", "v0.1.0a8", "--no-restart")
        self.assertEqual(self.manager.events, old_actions)
        self.assertEqual(self.unit.read_bytes(), b"7")
        self.run_app("update", "--tag", "v0.1.0a8")
        self.assertEqual(self.unit.read_bytes(), b"8")
        git(self.repo, "tag", "-f", "v0.1.0a8", "HEAD")
        with self.assertRaisesRegex(RuntimeError, "tag moved"):
            self.run_app("update", "--tag", "v0.1.0a8")

    def test_future_foreign_writer_refused_before_service_actions(self):
        self.manager.rows["user", "kam-socket-webtrade.service"] = (False, True)
        with self.assertRaisesRegex(RuntimeError, "conflicting"):
            self.run_app("install")
        self.assertFalse(self.manager.events)
        self.assertFalse(self.unit.exists())

    def test_restore_independent_active_and_enabled_flags(self):
        self.run_app("install")
        self.version(8)
        self.manager.rows["system", "fixture.service"] = (False, True)
        self.broken = True
        with self.assertRaisesRegex(RuntimeError, "verification failed"):
            self.run_app("update")
        self.assertEqual(self.manager.rows["system", "fixture.service"], (False, True))
        self.manager.rows["system", "fixture.service"] = (True, False)
        with self.assertRaisesRegex(RuntimeError, "verification failed"):
            self.run_app("update")
        self.assertEqual(self.manager.rows["system", "fixture.service"], (True, False))
