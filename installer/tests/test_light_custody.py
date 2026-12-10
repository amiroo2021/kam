"""Classic custody uses no backend or unified journal."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
import json

class ClassicCustody(TestCase):
    def test_pristine_custody_has_no_writer_and_update_refuses_active_grant(self):
        from installer.light_services import prepare_custody, maintenance
        from plugins.trade import classic_policy as policy
        with TemporaryDirectory() as d,patch.object(policy,'STATE',Path(d)/'state'):
            prepare_custody(None,fresh=True)
            self.assertEqual({p.name for p in policy.STATE.iterdir()},{'owner.lock','classic.writer'})
            with self.assertRaises(RuntimeError): prepare_custody(None,fresh=True)
            with maintenance(None): self.assertEqual((policy.STATE/policy.GRANT).read_bytes(),b'')
            (policy.STATE/policy.GRANT).write_text('foreign')
            with self.assertRaises(RuntimeError),maintenance(None): pass

    def test_grant_requires_current_committed_deployment_and_expires_on_replace(self):
        from plugins.trade import classic_policy as policy
        with TemporaryDirectory() as d,patch.object(policy,'LIGHT_BASE',Path(d)):
            b=Path(d); rev='1'*40; root=b/'releases'/rev/'source';root.mkdir(parents=True); (b/'current').symlink_to(root.parent)
            row=dict(product='kam',pending=False,revision=rev,deployment='1'*32)
            record=b/'installed.json';record.write_text(json.dumps(row)); first=policy.grant_value(root)
            self.assertTrue(json.loads(first)['boot']);row['deployment']='2'*32;record.write_text(json.dumps(row))
            self.assertNotEqual(first,policy.grant_value(root));row['pending']=True;record.write_text(json.dumps(row))
            with self.assertRaises(ValueError): policy.grant_value(root)
