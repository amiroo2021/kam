"""Failure evidence and strict stopped-writer checks. Never reset a failed unit."""
import errno
import os
from pathlib import Path
import re
import sys
import traceback


def reason(exc):
    # Only classify fixed messages; errors from gateways, SDKs or admin sockets may contain secrets.
    if isinstance(exc, LifecycleRefusal):
        return str(exc)
    frames = traceback.extract_tb(exc.__traceback__)[-4:] if exc.__traceback__ else []
    where = ''.join('@%s:%s' % (Path(f.filename).name,f.lineno) for f in frames)
    tag = type(exc).__name__ + where
    if isinstance(exc, OSError):
        tag += ':' + errno.errorcode.get(exc.errno or 0, 'OSERROR')
    if str(exc) in ('cannot independently inspect cgroup v2 hierarchy', 'manager launch namespace verified; fresh PID1 observation required', 'missing backend/selected frontend process origins', 'stale Classic registration'):
        tag += ': ' + str(exc)
    for prefix in ('unmanaged trading/gateway process;', 'missing or stale in-process build evidence:', 'selected service exited during readiness:', 'unobservable residual cgroup:'):
        if str(exc).startswith(prefix):tag += ': '+prefix.rstrip(';:')
    return tag


class LifecycleRefusal(ValueError):
    pass


def guarded_start(rec, variant, start, stop):
    try:
        start(rec, variant)
    except BaseException as primary:
        # A stalled or interrupted stop must not erase the first diagnostic.
        try: print('lifecycle start refused: '+reason(primary),file=sys.stderr,flush=True)
        except OSError: pass
        try:
            stop(rec, variant)
        except BaseException as cleanup:
            raise LifecycleRefusal('start=' + reason(primary) + '; cleanup=' + reason(cleanup)) from BaseExceptionGroup('lifecycle', [primary, cleanup])
        raise LifecycleRefusal('start=' + reason(primary) + '; cleanup=verified') from primary


def empty_groups(names, reported):
    root = Path('/sys/fs/cgroup')
    import fcntl
    for kind,typ,ino in [('pid',0x20000000,0xeffffffc),('cgroup',0x02000000,0xeffffffb)]:
        fd=os.open('/proc/thread-self/ns/'+kind,os.O_RDONLY|os.O_CLOEXEC)
        try:
            if fcntl.ioctl(fd,0xb703)!=typ or os.fstat(fd).st_ino!=ino:
                raise LifecycleRefusal('noninitial installer namespace')
        finally:os.close(fd)
    ns = Path('/proc/self/ns/cgroup').stat()
    if not os.path.samestat(ns, Path('/proc/1/ns/cgroup').stat()):
        raise LifecycleRefusal('unverified manager cgroup namespace')
    mounts = [line.split() for line in Path('/proc/self/mountinfo').read_text().splitlines()]
    rows = [r for r in mounts if r[4] == str(root) or r[4].startswith(str(root) + '/')]
    if len(rows) != 1 or rows[0][3:5] != ['/',str(root)] or rows[0][rows[0].index('-')+1] != 'cgroup2':
        raise LifecycleRefusal('incomplete cgroup2 mount')
    (root/'cgroup.procs').read_text(); (root/'cgroup.controllers').read_text()
    paths = set()
    for path in reported:
        if not path: continue
        if not path.startswith('/') or path.startswith('//') or '..' in Path(path).parts or Path(path).name not in names:
            raise LifecycleRefusal('foreign reported cgroup')
        paths.add(root/path.lstrip('/'))
    def fail(exc): raise exc
    for directory, _, _ in os.walk(root,onerror=fail):
        group=Path(directory)
        if group.name in names or group in paths:
            values=[line.split() for line in (group/'cgroup.events').read_text().splitlines()]
            if [v for v in values if v[:1]==['populated']] != [['populated','0']]:
                raise LifecycleRefusal('writer cgroup populated or unobservable')


def state(row):
    fields=('LoadState','ActiveState','SubState','UnitFileState','MainPID','Result')
    def safe(x):return x if re.fullmatch(r'[a-z0-9-]{0,40}',x) else '?'
    return ','.join(k+'='+safe(row.get(k,'?')) for k in fields)


def owned(row, path):
    return (row['LoadState']=='loaded' and row['FragmentPath']==str(path) and not row['DropInPaths'] and row['NeedDaemonReload']=='no')


def strict_stop(rec,v,ctl,probe,unitpath,current,empty=empty_groups):
    if not rec:return
    errors=[]; claimed=set(); names={v.UNITS[r][1] for r in rec['units']}
    # Do not stop a foreign override, even on the exception path. Stop consumers before backend.
    roles=[r for r in reversed(list(rec['units'])) if r!='backend']+(['backend'] if 'backend' in rec['units'] else [])
    def verify_owned(r):
        u=v.UNITS[r];path=unitpath(u);row=probe(u)
        if current(path)!=rec['units'][r] or not owned(row,path):raise LifecycleRefusal('foreign effective unit')
        claimed.add(row['ControlGroup']);return row
    for r in roles:
        try:
            before=verify_owned(r)
            if before['ActiveState']=='failed':errors.append(r+'/pre:'+state(before))
            ctl(v.UNITS[r],'disable','--now')
        except Exception as exc:errors.append(r+'/disable:'+reason(exc))
    # Re-read every role after all attempts. A failed unit is NOT an inactive one.
    for r in roles:
        try:
            row=verify_owned(r)
            if (row['ActiveState'],row['SubState'],row['MainPID'],row['UnitFileState'],row['Result'])!=('inactive','dead','0','disabled','success'):
                raise LifecycleRefusal(state(row))
        except Exception as exc:errors.append(r+'/post:'+reason(exc))
    try:empty(names,claimed)
    except Exception as exc:errors.append('cgroups:'+reason(exc))
    if errors:raise LifecycleRefusal('; '.join(errors))
