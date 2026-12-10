"""Product service plan: no shell, package installation, or service manager mutations."""
from pathlib import Path
import re

PRODUCT = 'kam'
WEBS = ('webtrade','webtrade2')

def roles(ctx):
    value = tuple(ctx.roles)
    if ctx.product != PRODUCT or len(set(value)) != len(value) or set(value)-{'telegram',*WEBS}:
        raise ValueError('invalid product or frontend selection')
    return value

def name(role):
    if role == 'backend' and PRODUCT == 'unitrade': return 'kam-trade-backend.service'
    if role not in WEBS: raise ValueError('not a product service')
    return ('kam-socket-' if PRODUCT=='unitrade' else 'kam-classic-') + role + '.service'

def selected(ctx):
    enabled = roles(ctx)
    return (['backend'] if PRODUCT=='unitrade' else []) + [r for r in WEBS if r in enabled]

def service_names(ctx):
    return [name(r) for r in selected(ctx)]

def render(ctx,role):
    if role not in selected(ctx): raise ValueError('role not selected')
    root,release,home=ctx.source,ctx.release,ctx.hermes_home
    for path in (root,release,home):
        if not path.is_absolute() or '..' in path.parts or not re.fullmatch(r'/[a-zA-Z0-9/_.+@-]+',str(path)):
            raise ValueError('invalid unit path')
    ordering='After=local-fs.target'
    extras=''
    if PRODUCT=='unitrade' and role!='backend':
        ordering='After=kam-trade-backend.service\nRequires=kam-trade-backend.service'
        extras='Environment=TRADE_BACKEND_SOCKET=/run/kam-trade-backend/trade.sock TRADE_BACKEND_TOKEN=/run/kam-trade-backend/token\n'
    if role=='backend':
        extras=('RuntimeDirectory=kam-trade-backend\nRuntimeDirectoryMode=0700\n'
                'TimeoutStopSec=infinity\nKillMode=mixed\nCapabilityBoundingSet=\n')
    return (f'[Unit]\nDescription={PRODUCT} {role}\n{ordering}\n\n[Service]\nType=simple\n'
            f'UMask=0077\nNoNewPrivileges=yes\nWorkingDirectory={root}\nEnvironment=HERMES_HOME={home}\n'
            f'{extras}ExecStart={release}/product/bin/python -IB {root}/installer/light_runtime.py {role}\n'
            'Restart=no\n\n[Install]\nWantedBy=multi-user.target\n')

def run(ctx,*args):
    import subprocess
    return subprocess.run([str(ctx.release/'product/bin/python'),'-IB',str(ctx.source/'installer/light_runtime.py'),*args],
                          check=True, timeout=120, cwd='/',stdin=subprocess.DEVNULL,
                          env={'HOME':'/root','PATH':'/usr/bin:/bin','HERMES_HOME':str(ctx.hermes_home)})

def plan(ctx):
    files={ctx.unit_dir/name(r):render(ctx,r).encode() for r in selected(ctx)}

    return files

def preflight(ctx):
    for role in roles(ctx):
        if role in WEBS: run(ctx,'check-web',role)

def verify(ctx):

    for role in roles(ctx):
        if role in WEBS: run(ctx,'verify-web',role)

from contextlib import contextmanager

@contextmanager
def maintenance(ctx):
    from plugins.trade import classic_policy as policy
    with policy._locked(exclusive=True,nonblocking=True) as grant:
        if grant.read_bytes(): raise RuntimeError('Classic grant enabled or foreign; disable explicitly before maintenance')
        yield

def quiesce(ctx):
    with maintenance(ctx): pass

def verify_backend(ctx):
    return

def prepare_custody(ctx, *, fresh):
    import os
    from plugins.trade import classic_policy as policy
    if fresh:
        if os.path.lexists(policy.STATE): raise RuntimeError('existing writer custody; never adopt or reinitialize')
        policy.STATE.mkdir(mode=0o700,exist_ok=False)
        for n in ('owner.lock',policy.GRANT):
            os.close(os.open(policy.STATE/n,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600))
    with maintenance(ctx): pass
