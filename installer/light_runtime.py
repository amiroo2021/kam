"""Run only the product's canonical services in its private interpreter."""
import importlib
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
WEBS = ('webtrade','webtrade2')

def web_endpoint(role):
    if role not in WEBS: raise ValueError('unknown web frontend')
    env=Path(os.environ['HERMES_HOME'])/'.env'
    if not env.is_file() or any(os.environ.get(p+s) for p in ('WEB_', 'TRADE_WEB_', 'WEBTRADE2_')
                                 for s in ('PASSWORD','SESSION_SECRET')):
        raise ValueError('web authentication must come from the selected profile .env')
    # Check explicit secrets before the wheel can generate or persist a replacement.
    if role=='webtrade':
        from tradecore.webtrade_config import _load_dotenv, load_config
        values=_load_dotenv(env); prefixes=('WEB_',)
    else:
        from tradecore.webtrade2_config import _parse_env_file, WebTrade2Config
        values=_parse_env_file(env); prefixes=('WEBTRADE2_','TRADE_WEB_','WEB_')
    if not all(any(values.get(p+s,'').strip() for p in prefixes) for s in ('PASSWORD','SESSION_SECRET')):
        raise ValueError('web authentication missing from selected profile .env')
    cfg=load_config() if role=='webtrade' else WebTrade2Config()
    if not cfg.password.strip() or not cfg.session_secret.strip(): raise ValueError('invalid web authentication')
    host=(values.get('WEBTRADE_HOST') or cfg.host) if role=='webtrade' else cfg.host
    if not host.strip() or not 1<=cfg.port<=65535: raise ValueError('invalid web listener')
    return host,cfg.port

def serve_web(role):
    if os.environ.get('TRADE_BACKEND_SOCKET') or os.environ.get('TRADE_BACKEND_TOKEN'):
        raise RuntimeError('ambiguous Classic authority')
    host,port=web_endpoint(role)
    import uvicorn
    app=importlib.import_module('plugins.trade.'+role+'.app').app
    from installer.classic_frontend_measure import measure
    measure(role)  # Measure actual registered methods and their direct receiver, not imports.
    uvicorn.run(app, host=host, port=port, reload=False, workers=1, lifespan='on')

def verify_web(role):
    from http.client import HTTPConnection
    host,port=web_endpoint(role)
    conn=HTTPConnection('127.0.0.1' if host=='0.0.0.0' else '::1' if host=='::' else host,port,timeout=4)
    try:
        conn.request('GET','/api/exchanges'); reply=conn.getresponse()
        if reply.status!=401: raise RuntimeError('protected trading route did not reject anonymous access')
    finally: conn.close()

def main(args):
    if not sys.flags.isolated or Path(sys.prefix)!=ROOT.parent/'product': raise RuntimeError('expected isolated product venv')
    sys.path.insert(0,str(ROOT))
    os.environ['TRADECORE_APEX_SDK_PYTHON']=str(ROOT.parent/'worker/bin/python')
    if len(args)==2 and args[0]=='check-web':
        web_endpoint(args[1])
        from tradecore.web_registration import surface_resources
        return surface_resources(args[1])
    if len(args)==2 and args[0]=='verify-web': return verify_web(args[1])
    if len(args)==1 and args[0] in WEBS: return serve_web(args[0])

    raise ValueError('unknown service action')

if __name__=='__main__': main(sys.argv[1:])
