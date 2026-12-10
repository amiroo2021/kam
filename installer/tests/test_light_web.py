"""Real wheel ASGI routing. Only manager observations and exchange desks are fixtures."""
import hashlib, importlib, json, os, shutil, subprocess
from contextlib import ExitStack, nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[2]
PRODUCT=json.loads((ROOT/'RELEASE.json').read_text())['product']

class EmptyDesk:
    def __init__(self): self.reads=0;self.writes=0
    def list_exchanges(self): self.reads+=1;return []
    def execute(self,*args): self.writes+=1;raise AssertionError('unexpected venue dispatch')

class RealWeb(TestCase):
    def check_role(self,role):
        from starlette.testclient import TestClient
        from installer.light_runtime import web_endpoint
        with TemporaryDirectory() as d,ExitStack() as stack:
            root=Path(d);profile=root/'profile';profile.mkdir();(profile/'.env').write_text('WEB_PASSWORD=test-me\nWEB_SESSION_SECRET=session-test-key\n')
            stack.enter_context(patch.dict(os.environ,{'HERMES_HOME':str(profile)},clear=True))
            venue=EmptyDesk();self.assertEqual(web_endpoint(role),('0.0.0.0',9001 if role=='webtrade' else 9009))
            stack.enter_context(patch('plugins.trade.tradedesk.get_tradedesk',return_value=venue))
            module=importlib.import_module('plugins.trade.'+role+'.app')
            from plugins.trade.frontend_binding import LazyFrontend
            stack.enter_context(patch.object(module,'_default_app',LazyFrontend(module._serving_app)))
            with TestClient(module.app) as web:
                self.assertEqual(web.get('/api/exchanges').status_code,401)
                self.assertTrue(web.post('/login',data={'password':'test-me'},follow_redirects=False).cookies)
                response=web.get('/api/exchanges');self.assertEqual((response.status_code,response.json()['exchanges']),(200,[]))
                self.assertGreater(venue.reads,0)
                cookie='webtrade_csrf' if role=='webtrade' else 'webtrade2_csrf'
                response=web.post('/api/trade/execute',json={'preview_id':'never-issued'},headers={'X-CSRF-Token':web.cookies.get(cookie,'')})
                self.assertFalse(response.json().get('success'));self.assertEqual(venue.writes,0)
    def test_webtrade_serving_routes(self): self.check_role('webtrade')
    def test_webtrade2_serving_routes(self): self.check_role('webtrade2')
