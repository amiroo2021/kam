import hashlib
import tempfile
import unittest
from pathlib import Path

from installer import light_deps as deps


class Dependencies(unittest.TestCase):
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
