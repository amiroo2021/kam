import hashlib
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

from installer import light_deps as deps


class Dependencies(unittest.TestCase):
    def test_never_executes_untrusted_pair_for_verification(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for role in deps.ROLES:
                (root/role/'bin').mkdir(parents=True)
                exe = root/role/'bin/python'
                exe.write_text('#!/bin/sh\nexit 0\n'); exe.chmod(0o755)
            with patch.object(deps, '_pip', side_effect=AssertionError('ran candidate')):
                with self.assertRaisesRegex(ValueError, 'interpreter|venv configuration'):
                    deps.verify(root)

    def test_distribution_inventory_rejects_extra_or_drifted_artifact_before_import(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = Path(tmp)/'lib/python3.11/site-packages'; site.mkdir(parents=True)
            meta = site/'fixture-1.dist-info'; meta.mkdir()
            (meta/'METADATA').write_text('Metadata-Version: 2.1\nName: fixture\nVersion: 1\n')
            with self.assertRaisesRegex(ValueError, 'unexpected distribution'):
                deps._inventory(site, {}, {}, None)
            with self.assertRaisesRegex(ValueError, 'archive hash'):
                deps._inventory(site, {'fixture': ('1', {'0'*64})}, {}, None)

    def test_worker_uses_public_sdist_hash_not_derived_wheel_hash(self):
        catalog = deps.catalog()
        rows = deps.requirements('worker', catalog)
        req = next(s for s in rows if 'atomicwrites-1.4.1.' in s)
        self.assertIn('https://files.pythonhosted.org/', req)
        self.assertIn('atomicwrites-1.4.1.tar.gz', req)
        self.assertIn('--hash=sha256:81b2c9071a49367a7f770170e5eec8cb66567cfbbc8c73d20ce5ca4a8d71cf11', req)

    def test_existing_worker_not_touched(self):
        with tempfile.TemporaryDirectory() as path:
            prefix = Path(path)
            (prefix/'worker').mkdir()
            with self.assertRaises(FileExistsError):
                deps.prepare(prefix)
            self.assertFalse((prefix/'product').exists())

    def test_selects_pair_under_same_product_without_copy_or_relocation(self):
        with tempfile.TemporaryDirectory() as tmp:
            product = deps.product_name()
            releases = Path(tmp)/product/'releases'
            old, new = (releases/(x*40) for x in ('a','b'))
            for role in ('product','worker'):
                (old/role).mkdir(parents=True)
            new.mkdir()
            def check(root):
                self.assertEqual([(root/r).resolve() for r in deps.ROLES], [old/r for r in deps.ROLES])
                return 'verified'
            with patch.object(deps, 'verify', side_effect=check), patch.object(deps, '_base', side_effect=AssertionError):
                self.assertEqual(deps.prepare(new), 'verified')
            self.assertEqual((new/'worker').readlink(), old/'worker')
            self.assertEqual((new/'product').readlink(), old/'product')

    def test_existing_links_cannot_mix_worker_or_escape_trusted_bank(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)/deps.product_name()
            old = base/'envs/operator'; new = base/'releases'/('b'*40)
            new.mkdir(parents=True)
            for role in deps.ROLES:
                (old/role).mkdir(parents=True)
                (new/role).symlink_to(old/role)
            self.assertEqual(deps._pair(new), old)
            (new/'worker').unlink()
            (new/'worker').symlink_to(new.parent/'outside/worker')
            with self.assertRaisesRegex(ValueError, 'mixed'):
                deps._pair(new)

    def test_bad_pair_rolls_back_only_links_and_falls_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            releases = Path(tmp)/deps.product_name()/'releases'
            old, new = (releases/(x*40) for x in ('a','b'))
            for role in deps.ROLES:
                (old/role).mkdir(parents=True)
            new.mkdir()
            with patch.object(deps, 'verify', side_effect=ValueError('worker hash mismatch')), patch.object(deps, '_base', side_effect=RuntimeError('fresh provision')):
                with self.assertRaisesRegex(RuntimeError, 'fresh provision'):
                    deps.prepare(new)
            self.assertFalse(list(new.iterdir()))
            self.assertEqual(sorted(p.name for p in old.iterdir()), ['product', 'worker'])

    def test_operator_hint_cannot_escape_product_or_follow_alias(self):
        with tempfile.TemporaryDirectory() as tmp:
            releases = Path(tmp)/deps.product_name()/'releases'
            new = releases/('b'*40); new.mkdir(parents=True)
            other = Path(tmp)/'foreign'; other.mkdir()
            alias = releases/('a'*40); alias.symlink_to(other)
            for hint in (other, alias):
                with patch.object(deps, 'verify', side_effect=AssertionError), patch.object(deps, '_base', side_effect=RuntimeError('fresh provision')):
                    with self.assertRaisesRegex(RuntimeError, 'fresh provision'):
                        deps.prepare(new, reuse_from=hint)
                self.assertFalse(list(new.iterdir()))

    def test_tradecore_is_only_from_canonical_tag_or_hashed_cache(self):
        with tempfile.TemporaryDirectory() as path:
            rows = deps.requirements('product', deps.catalog())
            req = next(s for s in rows if 'tradecore-' in s)
            self.assertIn('amiroo2021/tradecore/v0.1.0a7/packages/tradecore-0.1.0a7', req)
            wheel = Path(path)/'tradecore-0.1.0a7-py3-none-any.whl'
            wheel.write_bytes(b'not a wheel')
            cached = next(s for s in deps.requirements('product', deps.catalog(), path) if 'tradecore-' in s)
            self.assertIn(wheel.as_uri(), cached)
            self.assertIn('15508d06ba95f7efcef2be352f7356c3db7acac722729a1ab41750f508b05cbc', cached)
            self.assertNotIn(hashlib.sha256(wheel.read_bytes()).hexdigest(), cached)
