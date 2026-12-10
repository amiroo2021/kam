"""No manager, network or host profile access."""
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import TestCase
import json

ROOT = Path(__file__).resolve().parents[2]
PRODUCT = json.loads((ROOT/'RELEASE.json').read_text())['product']
class LightweightUnits(TestCase):
    def test_selects_only_existing_web_apps_and_one_authority(self):
        from installer.light_services import service_names, render
        ctx=NS(product=PRODUCT, roles=['telegram','webtrade','webtrade2'], source=ROOT,
               release=ROOT.parent, hermes_home=Path('/fixture/profile'))
        names=service_names(ctx)
        self.assertEqual(len(names), 3 if PRODUCT=='unitrade' else 2)
        self.assertFalse(any('gateway' in x for x in names))
        if PRODUCT=='unitrade': self.assertEqual(names[0],'kam-trade-backend.service')
        for role in ('webtrade','webtrade2'):
            body=render(ctx,role)
            self.assertIn(f'light_runtime.py {role}',body)
            self.assertNotIn('127.0.0.1',body)
            self.assertIn(' -IB ',body)
            self.assertNotIn('EnvironmentFile=',body)  # credentials never become manager/child env
        ctx.roles=['telegram']
        self.assertEqual(service_names(ctx),['kam-trade-backend.service'] if PRODUCT=='unitrade' else [])

    def test_missing_profile_password_stops_before_web_import(self):
        from installer.light_runtime import web_endpoint
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        import os
        with TemporaryDirectory() as d, patch.dict(os.environ, {'HERMES_HOME':d,'WEB_PASSWORD':'ambient'},clear=True):
            (Path(d)/'.env').write_text('WEB_SESSION_SECRET=fixture\n')
            for role in ('webtrade','webtrade2'):
                with self.assertRaisesRegex(ValueError,'profile'): web_endpoint(role)

    def test_plan_pins_product_and_does_not_create_state(self):
        from installer.light_units import plan
        from tempfile import TemporaryDirectory
        import subprocess
        with TemporaryDirectory() as d:
            dest=Path(d); rev=subprocess.check_output(['git','-C',str(ROOT),'rev-parse','HEAD'],text=True).strip()
            ctx=NS(product=PRODUCT,roles=['webtrade'],source=ROOT,repo=ROOT,revision=rev,
                   release=dest/rev,hermes_home=dest/'profile',unit_dir=dest/'units')
            files=plan(ctx)
            self.assertFalse(any(dest.iterdir()))
            self.assertTrue(all(type(x) is bytes for x in files.values()))
            if PRODUCT=='unitrade':
                build=json.loads(files[Path('/etc/kam-trade-backend/build.json')]); self.assertEqual(build['revision'],rev)
                self.assertEqual(set(build['light_runtime']['units']),{'webtrade','backend'})

    def test_preflight_checks_selected_roles_without_turning_on_authority(self):
        from installer import light_services as svc
        from unittest.mock import patch
        ctx=NS(product=PRODUCT,roles=['telegram','webtrade2'])
        with patch.object(svc,'run') as run:
            svc.preflight(ctx)
            calls=[c.args[1:] for c in run.call_args_list]
            self.assertIn(('check-web','webtrade2'),calls)
            self.assertFalse(any('init-pristine' in c or 'backend' in c for c in calls))

    def test_classic_refuses_ambiguous_route_before_creating_direct_desk(self):
        from installer.light_runtime import serve_web
        from unittest.mock import patch
        import os
        with patch.dict(os.environ,{'TRADE_BACKEND_SOCKET':'/no/socket'},clear=True),self.assertRaisesRegex(RuntimeError,'ambiguous'):
            serve_web('webtrade')
