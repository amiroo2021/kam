"""Offline-release utility and local operator plane. Never submit an exchange request."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import signal
import socket
import struct
import subprocess
import sys
import threading
import uuid

from . import trade_runtime_identity as identity

# The prior gateway is a user unit; the web processes are system units.
UNITS = {'telegram':('user','hermes-gateway.service'), 'webtrade':('system','webtrade.service'), 'webtrade2':('system','webtrade2.service')}
MIGRATED = {role:(scope,'kam-socket-'+unit) for role,(scope,unit) in UNITS.items()}
PROPS = ('LoadState','ActiveState','SubState','MainPID','ControlGroup')


def unit_state(role, units=UNITS):
    scope, unit=units[role]
    cmd=['/usr/bin/systemctl']+(['--user'] if scope=='user' else [])+['show',unit]+['--property='+k for k in PROPS]
    env={'PATH':'/usr/bin:/bin','XDG_RUNTIME_DIR':'/run/user/0','LC_ALL':'C'}
    reply=subprocess.run(cmd,env=env,stdin=subprocess.DEVNULL,capture_output=True,text=True,timeout=5,check=True)
    return dict(line.split('=',1) for line in reply.stdout.splitlines() if '=' in line)


def verify_stopped(probe=unit_state, cgroups=Path('/sys/fs/cgroup')):
    for role in UNITS:
        item=probe(role)
        if (item.get('LoadState'),item.get('ActiveState'),item.get('SubState'),item.get('MainPID')) != ('masked','inactive','dead','0'):
            raise RuntimeError('pre-gate service not stopped and masked: '+role)
        group=item['ControlGroup']
        if group:
            f=cgroups/group.lstrip('/')/'cgroup.events'
            # systemd destroys an empty stopped unit cgroup; an existing one must prove empty.
            if f.parent.exists() and 'populated 0' not in f.read_text().splitlines():
                raise RuntimeError('pre-gate service still populated: '+role)
    return True


def verify_migrated(manifest, runtime, probe=lambda role:unit_state(role,MIGRATED)):
    result={}
    for surface, anchors in identity.SURFACES.items():
        role='telegram' if surface.startswith('telegram-') else surface
        try:
            if role=='backend': pid=os.getpid()
            else:
                unit=probe(role)
                if unit['LoadState']!='loaded' or unit['ActiveState']!='active': raise ValueError()
                pid=int(unit['MainPID'])
            report=json.loads((runtime/f'{surface}.{pid}.origins.json').read_text())
            if (pid<=0 or report['pid']!=pid or report['generation']!=identity.generation(pid) or
                report['revision']!=manifest['revision'] or report['surface']!=surface or
                report['epoch']!=(runtime/'epoch').read_text() or set(report['modules'])!=set(anchors)):
                raise ValueError()
            for name, anchor in anchors.items():
                m=report['modules'][name]
                expected=Path(manifest['root']).joinpath(*name.split('.')).with_suffix('.py')
                if (m['anchor']!=anchor or m['path']!=str(expected) or m['blob']!=manifest['modules'][name]): raise ValueError()
            result[surface]=report
        except (OSError,ValueError,KeyError,TypeError) as exc:
            raise RuntimeError('missing or stale in-process build evidence: '+surface) from exc
    return result


def control(backend, message, verify):
    action=message.get('command')
    if action=='status': return backend.admin_status()
    if action=='acquire': backend.acquire_execution()
    elif action=='reclaim': backend.reclaim_stale_owner()
    elif action=='origins': return verify()
    elif action=='enable-live': verify(); backend.enable_live_writes()
    elif action=='drain': backend.drain()
    elif action=='reconcile': return backend.reconcile(message['operation_id'],message.get('outcome'),message.get('evidence'))
    elif action=='transfer': backend.transfer_to_legacy()
    else: raise ValueError('unknown administrative command')
    return backend.admin_status()


def serve(backend=None, runtime=identity.RUNTIME, manifest_path=identity.MANIFEST, stop=None, verify=None):
    from .trade_backend import TradeBackend
    from .tradedesk import get_tradedesk
    from .spotdesk import get_spotdesk
    from . import execution_owner  # needed as an actually loaded ownership gate
    if backend is None:
        backend=TradeBackend(get_tradedesk(),identity.STATE,get_spotdesk(),runtime_dir=runtime,fence_check=verify_stopped)
    if stop is None:
        stop=threading.Event()
        for sig in (signal.SIGTERM,signal.SIGINT): signal.signal(sig,lambda *_:stop.set())
    manifest=json.loads(manifest_path.read_text())
    def deployment_checks():
        verify_stopped()
        return verify_migrated(manifest,runtime)
    readiness_check = verify or deployment_checks
    backend.start()  # exclusively locks state before replacing any runtime artifacts
    admin=runtime/'admin.sock'
    try:
        identity.private_json(runtime/'epoch',uuid.uuid4().hex)
        identity.record('backend',manifest_path,runtime)
        admin.unlink(missing_ok=True)
        with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as server:
            server.bind(str(admin)); admin.chmod(0o600); server.listen(4); server.settimeout(0.2)
            while not stop.is_set():
                try: conn,_=server.accept()
                except socket.timeout: continue
                with conn:
                    conn.settimeout(2)
                    try:
                        peer,uid,_=struct.unpack('3i',conn.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12))
                        if uid!=0: raise PermissionError('operator UID required')
                        # Same-UID service scripts must not acquire authority through the admin plane.
                        groups=Path(f'/proc/{peer}/cgroup').read_text().splitlines()
                        units={unit for _,unit in (*UNITS.values(),*MIGRATED.values())}
                        if not groups or any(units.intersection(row.split(':',2)[-1].split('/')) for row in groups):
                            raise PermissionError('frontend service is not an operator')
                        msg=json.loads(_line(conn,8192)); data=control(backend,msg,readiness_check)
                        response={'ok':True,'result':data}
                    except Exception as exc: response={'ok':False,'error':str(exc)}
                    try: conn.sendall(json.dumps(response).encode()+b'\n')
                    except OSError: pass
    finally:
        admin.unlink(missing_ok=True); backend.stop()


def _line(conn,limit):
    data=b''
    while b'\n' not in data:
        buf=conn.recv(min(4096,limit-len(data))) if len(data)<limit else b''
        if not buf: raise ValueError('incomplete or oversized administrative frame')
        data+=buf
    return data.split(b'\n',1)[0]


def admin_call(message,runtime=identity.RUNTIME):
    with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as conn:
        conn.settimeout(15); conn.connect(str(runtime/'admin.sock')); conn.sendall(json.dumps(message).encode()+b'\n'); response=json.loads(_line(conn,1024*1024))
    if not response.get('ok'): raise RuntimeError(response.get('error','operator request refused'))
    return response['result']


def main():
    parser=argparse.ArgumentParser(description=__doc__); sub=parser.add_subparsers(dest='command',required=True)
    for name in ('serve','init-legacy','acquire','reclaim','enable-live','drain','status','origins','transfer'): sub.add_parser(name)
    manifest=sub.add_parser('manifest'); manifest.add_argument('--repo',type=Path,required=True); manifest.add_argument('--revision',required=True);manifest.add_argument('--release-root',type=Path,required=True);manifest.add_argument('--out',type=Path,required=True)
    rec=sub.add_parser('reconcile'); rec.add_argument('operation_id'); rec.add_argument('--outcome',choices=['accepted','rejected']);rec.add_argument('--evidence',help='non-secret case or venue receipt reference; never supply credentials')
    args=parser.parse_args(); os.umask(0o077)
    try:
        if args.command=='manifest': identity.private_json(args.out,identity.make_manifest(args.repo,args.revision,args.release_root))
        elif args.command=='init-legacy':
            from .execution_owner import initialize_legacy
            verify_stopped(); initialize_legacy()
        elif args.command=='serve': serve()
        else:
            if args.command=='reconcile' and bool(args.outcome)!=bool(args.evidence): parser.error('outcome and evidence must be supplied together')
            print(json.dumps(admin_call(vars(args)),sort_keys=True))
    except (OSError,RuntimeError,ValueError,subprocess.SubprocessError) as exc:
        print('refused: '+str(exc),file=sys.stderr);return 1
    return 0


if __name__=='__main__': raise SystemExit(main())
