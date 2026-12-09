"""One durable, host-local fence shared by both desks and the backend."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import stat

STATE_DIR = Path('/var/lib/kam-trade-backend')
RUNTIME_DIR = Path('/run/kam-trade-backend')
READ_OPERATIONS = frozenset({
    'balance', 'positions_orders', 'positions_management', 'positions', 'open_orders', 'market_price', 'candles',
    'resolve_instrument', 'list_instruments', 'get_tickers', 'plan_ladder',
    'preview', 'portfolio', 'account_snapshot', 'ladder_capacity',
    'ladder_reconcile', 'orders', 'order_history', 'preview_order', 'fills', 'order_status',
})
# Not serialized; only installed around a locally admitted worker holding a fence fd.
_worker = ContextVar('trade_admitted_worker', default=None)


def owner_path() -> Path:
    return STATE_DIR / 'owner.json'


def private_dir(path, *, create=False):
    path = Path(path)
    if create:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    st = path.lstat()
    if (path.resolve() != path.absolute() or not stat.S_ISDIR(st.st_mode)
            or st.st_uid != os.geteuid() or stat.S_IMODE(st.st_mode) != 0o700):
        raise RuntimeError('unsafe state or runtime directory')


def open_private(path, flags):
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    st = os.fstat(fd)
    if (not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_uid != os.geteuid()
            or stat.S_IMODE(st.st_mode) != 0o600):
        os.close(fd)
        raise RuntimeError('unsafe private file')
    return fd


def sync_dir(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_private(path, text):
    tmp = path.with_name('.new-' + secrets.token_hex(16))
    try:
        with os.fdopen(open_private(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY), 'w') as file:
            file.write(text)
            file.flush()
            os.fsync(file.fileno())
        os.replace(tmp, path)
        sync_dir(path.parent)
    finally:
        tmp.unlink(missing_ok=True)


@contextmanager
def file_lock(path, *, exclusive=True, nonblocking=True, fresh=False):
    private_dir(path.parent)
    try:
        fd = open_private(path, os.O_CREAT | os.O_RDWR | (os.O_EXCL if fresh else 0))
    except FileExistsError as exc:
        raise RuntimeError('not pristine; use controlled transfer') from exc
    try:
        flags = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        try:
            fcntl.flock(fd, flags | (fcntl.LOCK_NB if nonblocking else 0))
        except BlockingIOError as exc:
            raise RuntimeError('another backend or legacy execution in progress') from exc
        yield
    finally:
        os.close(fd)


def transition(path, *, exclusive=True):
    return file_lock(path.with_name('transition.lock'), exclusive=exclusive)


def load_owner(path=None):
    path = path or owner_path()
    private_dir(path.parent)
    try:
        fd = open_private(path, os.O_RDONLY)
    except FileNotFoundError:
        return None
    with os.fdopen(fd) as file:
        record = json.load(file)
    if (not isinstance(record, dict) or record.get('owner') not in {'legacy', 'backend'}
            or not isinstance(record.get('generation'), str)
            or not re.fullmatch(r'[0-9a-f]{32}', record['generation'])):
        raise RuntimeError('invalid execution owner')
    if record['owner'] == 'backend':
        if (not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', str(record.get('boot_id', '')))
                or any(type(record.get(k)) is not int or record[k] < 1 for k in ('pid', 'start_ticks', 'pid_namespace'))):
            raise RuntimeError('invalid execution owner process identity')
    return record


def _boot_id():
    return Path('/proc/sys/kernel/random/boot_id').read_text().strip()


def _start_ticks(pid):
    # comm may contain whitespace and ')' characters. Field 22 follows the last ')'.
    return int(Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()[19])


def process_identity():
    pid = os.getpid()
    return dict(pid=pid, start_ticks=_start_ticks(pid), boot_id=_boot_id(),
                pid_namespace=Path('/proc/self/ns/pid').stat().st_ino)


def verify_incumbent_dead(record):
    if record['boot_id'] != _boot_id():
        return  # previous boot, cannot be running
    if record['pid_namespace'] != Path('/proc/self/ns/pid').stat().st_ino:
        raise RuntimeError('cannot inspect incumbent PID namespace')
    pid = record['pid']
    try:
        ticks = _start_ticks(pid)
    except FileNotFoundError:
        # A hidden /proc/<pid> is not independent evidence of death.
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        raise RuntimeError('cannot verify incumbent process identity')
    if ticks == record['start_ticks']:
        raise RuntimeError('incumbent process still alive')
    # A different start time in the same namespace proves numeric PID reuse.


def set_owner(path, owner):
    record = {'owner': owner, 'generation': secrets.token_hex(16)}
    if owner == 'backend':
        record.update(process_identity())
    atomic_private(path, json.dumps(record) + '\n')
    return record


def initialize_legacy(state_dir=STATE_DIR):
    """Explicit offline bootstrap only. Never recover a lost record this way."""
    path = Path(state_dir) / 'owner.json'
    private_dir(path.parent, create=True)
    runtime = RUNTIME_DIR if path.parent == STATE_DIR else path.parent / 'runtime'
    if any(path.parent.iterdir()) or (runtime.exists() and any(runtime.iterdir())):
        raise RuntimeError('not pristine; use controlled transfer')
    with file_lock(path.with_name('owner.lock'), fresh=True), transition(path):
        if any(entry.name not in {'owner.lock','transition.lock'} for entry in path.parent.iterdir()):
            raise RuntimeError('not pristine; use controlled transfer')
        os.close(open_private(path.with_name('operations.jsonl'), os.O_CREAT | os.O_EXCL | os.O_WRONLY))
        sync_dir(path.parent)
        return set_owner(path, 'legacy')


@contextmanager
def admitted_worker(path, generation):
    """Caller holds shared transition lock through journal finalization."""
    token = _worker.set((path, generation))
    try:
        yield
    finally:
        _worker.reset(token)


@contextmanager
def desk_gate(request):
    if request.get('operation') in READ_OPERATIONS:
        yield None
        return
    worker = _worker.get()
    path = worker[0] if worker else owner_path()
    # Acquire independently for legacy calls, never trust fields in request.
    from contextlib import ExitStack
    with ExitStack() as stack:
        try:
            if not worker:
                stack.enter_context(transition(path, exclusive=False))
            record = load_owner(path)
            if record is None:
                error = 'EXECUTION_OWNER_INVALID'
            elif worker:
                expected = dict(process_identity(), owner='backend', generation=worker[1])
                error = None if record == expected else 'EXECUTION_OWNED'
            elif record['owner'] == 'legacy':
                # A surviving owner record alone is not authority after history loss.
                # Use the same read-only journal check as handoff, under our fence.
                from .trade_backend import release_ownership
                release_ownership(path.parent)
                error = None
            else:
                error = 'EXECUTION_OWNED'
        except (ValueError, OSError, RuntimeError):
            error = 'EXECUTION_OWNER_INVALID'
        yield error


def strip_owner_token(request):
    return {k: v for k, v in request.items() if k not in {
        'execution_owner_token', 'confirmed', 'confirmation_fingerprint', 'desk', 'operation_id',
    }}
