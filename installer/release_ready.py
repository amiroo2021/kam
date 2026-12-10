"""In the staged interpreter only. No accounts, native client construction or venue requests."""
import base64
import importlib
from importlib import metadata
import inspect
import json
import os
from pathlib import Path
import re
import sys
import sysconfig

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'installer'))
from release_payload import need,hashfile,pins
NAMES='aftermath apex arcus aster azverse binance bulk edgex hibachi hyperliquid hyperliquid_spot lighter nado ondoperps pacifica perpl phemex qfex raydium reya rise vestmarkets weex'.split()
STEMS=['x_'+n+'_agent' for n in NAMES]+['x_azverse_agent_spot']


def ready():
    dest=ROOT.parent;env=dest/'product'; pure=Path(sysconfig.get_path('purelib'));need(Path(sys.prefix)==env and sys.flags.isolated and pure.is_relative_to(env),'not isolated product interpreter')
    std=Path(sysconfig.get_path('stdlib')).resolve();entries=[Path(x).resolve() for x in sys.path];need(all(x in (ROOT/'installer',pure,std,std/'lib-dynload',std.parent/'python311.zip') for x in entries),'unexpected interpreter import path')
    locked=pins(ROOT/'installer/release-lock/product.lock');versions={}
    for d in metadata.distributions():
        name=re.sub('[-_.]+','-',d.metadata['Name'].lower());need(d.locate_file('').resolve()==pure and name not in versions,'ambient or duplicate distribution');versions[name]=d.version
    need(versions=={n:v for n,(v,h) in locked.items()},'installed distribution set differs')
    from packaging.requirements import Requirement
    reqs=[l for l in (ROOT/'installer/requirements.txt').read_text().splitlines() if l and not l.startswith('#')];reqs.extend('websocket-client websockets eth-keys edgex-python-sdk==2.0.0 fastapi starlette msgpack uvicorn itsdangerous jinja2 packaging PyYAML python-telegram-bot'.split());gateway=json.loads((ROOT/'installer/release-lock/gateway.json').read_text());reqs.extend(gateway['dependencies'])
    for spec in reqs:
        r=Requirement(spec)
        if r.marker and not r.marker.evaluate():continue
        name=re.sub('[-_.]+','-',r.name.lower());need(name in versions and r.specifier.contains(versions[name],prereleases=True),'missing declared product capability: '+r.name)
    origin=json.loads((ROOT/'installer/tradecore-origin.json').read_text()); pkg=pure/'tradecore'
    need(origin['files']=={p.relative_to(pure).as_posix():hashfile(p) for p in pkg.rglob('*') if p.is_file() and '__pycache__' not in p.parts},'installed TradeCore payload drift')
    # Perform credential-less readiness against an empty profile and block all INET sockets in this process.
    import socket,tempfile
    keep=socket.socket
    class LocalOnly(keep):
        def __init__(self,family=-1,type=-1,proto=-1,fileno=None):
            if family not in (-1,socket.AF_UNIX) or family==-1 and fileno is None:raise PermissionError('readiness cannot contact networks')
            super().__init__(family,type,proto,fileno)
    socket.socket=LocalOnly
    with tempfile.TemporaryDirectory() as home:
        os.environ.clear();os.environ.update(HOME=home,HERMES_HOME=home,TRADECORE_APEX_SDK_PYTHON=str(dest/'worker/bin/python'))
        from tradecore.venues import _apex_sdk, _sui_signer
        want={n+'=='+v for n,(v,h) in pins(ROOT/'installer/release-lock/worker.lock').items()};need(want==set(_apex_sdk._LOCKED_WORKER_DISTRIBUTIONS),'worker ABI differs from lock')
        import time
        began=time.monotonic_ns();print('apex_handshake begin_ns='+str(began),file=sys.stderr,flush=True)
        try:client=_apex_sdk._Client()
        finally:print('apex_handshake end_ns='+str(time.monotonic_ns()),file=sys.stderr,flush=True)
        try:need('create_order_v3' in client._methods,'worker handshake incomplete')
        finally:client._close()
        from release_signer import verify_signer
        verify_signer(pure)
        sys.path.insert(0,str(ROOT))
        from plugins.trade.tradedesk import TradeDesk
        from plugins.trade.spotdesk import SpotDesk
        desks=[TradeDesk(),SpotDesk()];[d.list_exchanges() for d in desks];seen={}
        for stem in STEMS:
            shim=importlib.import_module('plugins.trade.agents.'+stem);mod=importlib.import_module('tradecore.venues.'+stem);d=desks[int(stem in ('x_hyperliquid_spot_agent','x_azverse_agent_spot'))];path=Path(inspect.getfile(mod.execute)).resolve();need((ROOT/'plugins/trade/agents'/(stem+'.py')).is_file() and path==pkg/'venues'/(stem+'.py') and shim.execute is mod.execute and sum(a.execute is mod.execute for a in d._agents.values())==1,'incorrect discovered owner: '+stem);seen[stem]=hashfile(path)
        need(len(seen)==24,'incomplete origin inventory');print(json.dumps({'product':ROOT.parent.parent.parent.name,'origins':seen,'worker':'isolated-handshake','signer':'public-vector-and-native-abi-no-signing'},sort_keys=True))

if __name__=='__main__':ready()
