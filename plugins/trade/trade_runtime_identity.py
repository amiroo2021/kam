"""Measure already-loaded execution code in the calling process. No environment dumps."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from types import CodeType

RUNTIME = Path('/run/kam-trade-backend')
STATE = Path('/var/lib/kam-trade-backend')
MANIFEST = Path('/etc/kam-trade-backend/build.json')
COMMON = {'plugins.trade.trade_client': 'SocketTradeClient.execute', 'plugins.trade.execution_owner': 'desk_gate'}
PERP = {'plugins.trade.tradedesk':'TradeDesk.execute'}
SPOT = {'plugins.trade.spotdesk':'SpotDesk.execute'}
SURFACES = {
    'telegram-perp': {**COMMON, **PERP, 'plugins.trade.wizard':'TradeWizard.handle_callback'},
    'telegram-spot': {**COMMON, **SPOT, 'plugins.trade.tradespot_wizard':'TradeSpotWizard.handle_callback'},
    'webtrade': {**COMMON, **PERP, 'plugins.trade.webtrade.service':'WebTradeService.__init__'},
    'webtrade2': {**COMMON, **PERP, 'plugins.trade.webtrade2.service':'WebTrade2Service.__init__', 'plugins.trade.webtrade2.phase2':'WebTrade2Phase2Service.execute_preview'},
    'backend': {**PERP, **SPOT, 'plugins.trade.trade_backend':'TradeBackend._execute', 'plugins.trade.execution_owner':'desk_gate', 'plugins.trade.backend_admin':'serve'},
}


def blob_id(data):
    return hashlib.sha1(b'blob '+str(len(data)).encode()+b'\0'+data).hexdigest()


def make_manifest(repo, revision, release_root):
    if not re.fullmatch(r'[0-9a-f]{40}', revision):
        raise ValueError('exact commit required')
    raw = subprocess.check_output(['git','-C',str(repo),'ls-tree','-r','-z',revision,'--','plugins/trade'])
    modules = {}
    for record in raw.split(b'\0'):
        if not record: continue
        meta, path = record.decode().split('\t',1)
        if path.endswith('.py') and '/tests/' not in path:
            name = path[:-3].replace('/','.').removesuffix('.__init__')
            modules[name] = meta.split()[2]
    if not modules or not Path(release_root).is_absolute():
        raise ValueError('missing release source')
    return {'revision':revision,'root':str(Path(release_root).resolve()),'modules':modules}


def private_json(path, data):
    # mkstemp creates mode 0600 before any bytes are written.
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd,'w') as out:
            json.dump(data,out,sort_keys=True); out.flush(); os.fsync(out.fileno())
        os.replace(name,path)
    finally:
        Path(name).unlink(missing_ok=True)


def generation(pid):
    boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    ticks = Path(f'/proc/{int(pid)}/stat').read_text().rsplit(')',1)[1].split()[19]
    return f'{boot}:{ticks}'


def _codes(code):
    yield code
    for value in code.co_consts:
        if isinstance(value,CodeType): yield from _codes(value)


def measure(manifest, anchors):
    root = Path(manifest['root']).resolve(strict=True)
    result = {}
    for name, anchor in anchors.items():
        # Module executed via -m has __spec__.name but lives in __main__.
        mod = sys.modules.get(name)
        if mod is None and getattr(getattr(sys.modules['__main__'],'__spec__',None),'name',None)==name:
            mod = sys.modules['__main__']
        if mod is None: raise RuntimeError('module not loaded: '+name)
        file = Path(mod.__file__).resolve(strict=True)
        expected = root.joinpath(*name.split('.')).with_suffix('.py')
        if file != expected: raise RuntimeError('unexpected import origin: '+name)
        data=file.read_bytes(); digest=blob_id(data)
        if digest != manifest['modules'].get(name): raise RuntimeError('release blob differs: '+name)
        func=mod
        for part in anchor.split('.'): func=getattr(func,part)
        if name=='plugins.trade.execution_owner' and anchor=='desk_gate':
            from contextlib import contextmanager
            if func.__code__ is not contextmanager(lambda: None).__code__: raise RuntimeError('unknown authority wrapper')
            func=func.__wrapped__
        live=getattr(func,'__code__',None)
        if live is None or live.co_qualname!=anchor or Path(live.co_filename).resolve()!=file or not any(
            c.co_qualname==anchor and c==live for c in _codes(compile(data,str(file),'exec',dont_inherit=True,optimize=sys.flags.optimize))
        ): raise RuntimeError('loaded code differs: '+name+'.'+anchor)
        result[name]={'path':str(file),'blob':digest,'anchor':anchor}
    return {'revision':manifest['revision'],'modules':result,'pid':os.getpid(),'generation':generation(os.getpid())}


def record(surface, manifest_path, runtime):
    manifest=json.loads(manifest_path.read_text()); observed=measure(manifest,SURFACES[surface])
    observed.update(surface=surface,epoch=(runtime/'epoch').read_text())
    private_json(runtime/f'{surface}.{os.getpid()}.origins.json',observed)
    return observed


def attest_frontend(name, client):
    # Required for actual cutover; missing evidence always blocks enable-live.
    if not MANIFEST.is_file(): return
    from .trade_client import SocketTradeClient
    from .execution_owner import owner_path
    if owner_path() != STATE/'owner.json': raise RuntimeError('unexpected local ownership gate')
    if type(client) is not SocketTradeClient: raise RuntimeError('frontend must use socket client')
    if (Path(client.socket_path) != RUNTIME/'trade.sock' or Path(client.token_path) != RUNTIME/'token'):
        raise RuntimeError('frontend transport points to a different backend')
    if not client.health().get('ok'): raise RuntimeError('backend not reachable during frontend binding')
    desk=getattr(client,'desk',None) or getattr(client,'desk_name',None)
    surface=f'telegram-{desk}' if name=='telegram' else name
    record(surface, MANIFEST, RUNTIME)
