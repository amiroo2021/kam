"""The direct Classic routes share a deny-by-default operation boundary."""
import fcntl
import os
from pathlib import Path
import stat
from contextlib import contextmanager, ExitStack

# UniTrade bootstrap also claims owner.lock with O_EXCL and refuses non-pristine
# state. Never create or modify a unified owner record, journal, or unit.
STATE = Path('/var/lib/kam-trade-backend')
GRANT = 'classic.writer'
LIGHT_BASE = Path('/opt/kam')


READS = frozenset({'balance', 'positions_orders', 'positions', 'open_orders',
                   'market_price', 'candles', 'resolve_instrument', 'list_instruments',
                   'get_tickers', 'order_history', 'order_status', 'fills'})

def _private(path, kind, mode):
    s = path.lstat()
    if (not kind(s.st_mode) or s.st_uid != os.geteuid() or stat.S_IMODE(s.st_mode) != mode
            or path.absolute() != path.resolve() or (kind == stat.S_ISREG and s.st_nlink != 1)):
        raise ValueError('unsafe Classic writer state')


@contextmanager
def _locked(exclusive=False, *, nonblocking=False):
    _private(STATE, stat.S_ISDIR, 0o700)
    if {p.name for p in STATE.iterdir()} != {'owner.lock', GRANT}:
        raise ValueError('conflicting or incomplete writer state')
    _private(STATE / 'owner.lock', stat.S_ISREG, 0o600)
    _private(STATE / GRANT, stat.S_ISREG, 0o600)
    with (STATE / 'owner.lock').open('rb') as lock:
        fcntl.flock(lock, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | (fcntl.LOCK_NB if nonblocking else 0))
        yield STATE / GRANT


def grant_value(root):
    """The immutable release direct grant expires on boot or deployment replacement."""
    import json
    root=Path(root).resolve();base=Path('/opt/kam-classic-private')
    if root.parent.parent == LIGHT_BASE/'releases':
        import re
        rec=json.loads((LIGHT_BASE/'installed.json').read_text())
        if (rec.get('product')!='kam' or rec.get('pending') is not False or root.name!='source'
                or (LIGHT_BASE/'current').resolve(strict=True)!=root.parent or rec.get('revision')!=root.parent.name
                or not re.fullmatch('[0-9a-f]{40}',root.parent.name) or not re.fullmatch('[0-9a-f]{32}',str(rec.get('deployment','')))):
            raise ValueError('release is not the committed Classic deployment')
        return json.dumps({'root':str(root),'deployment':rec['deployment'],'boot':Path('/proc/sys/kernel/random/boot_id').read_text().strip()},sort_keys=True)
    if root.parent.parent != base/'releases': return str(root)  # checkpoint development trees; never matches a release grant
    active=json.loads((base/'active.json').read_text()); deployment=json.loads((base/'epoch.json').read_text())
    if (base/'pending.json').exists() or active['rev']!=root.parent.name or not isinstance(deployment,str) or len(deployment)!=32:
        raise ValueError('release is not the active Classic generation')
    return json.dumps({'root':str(root),'deployment':deployment,'boot':Path('/proc/sys/kernel/random/boot_id').read_text().strip()},sort_keys=True)


def permission(root, enabled):
    root = str(Path(root).resolve())
    if not STATE.exists():
        if not enabled:
            return
        STATE.mkdir(mode=0o700)  # Never adopt a pre-existing unified state directory.
        for name in ('owner.lock', GRANT):
            os.close(os.open(STATE / name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    with _locked(exclusive=True) as grant:
        binding=grant_value(root);previous=grant.read_text()
        if not enabled and previous.startswith('{'):
            import json
            if json.loads(previous).get('root')==root:previous=''  # revoke a stale same-root grant only
        if previous not in ('', binding):
            raise ValueError('another Classic tree owns the writer grant')
        grant.write_text(binding if enabled else '')


@contextmanager
def admission(operation):
    if isinstance(operation, str) and operation in READS:
        yield True
        return
    with ExitStack() as stack:
        try:
            grant = stack.enter_context(_locked())
            allowed = grant.read_text() == grant_value(Path(__file__).resolve().parents[2])
        except (OSError, ValueError):
            allowed = False
        yield allowed  # Hold the lock through dispatch; disable waits for in-flight calls.
