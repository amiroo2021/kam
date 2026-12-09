"""Durable single-writer backend. Frontend IPC never grants administrative rights."""
from __future__ import annotations

from contextlib import ExitStack
import hmac
import json
import os
from pathlib import Path
import secrets
import socket
import stat
import subprocess
import sys
import threading
import time

from . import execution_owner as authority
from .canonical_codec import response_from_dict as _response_from_dict
from .confirmation import confirmation_fingerprint
from .trade_rpc import dispatch_call, response_to_wire

_UNRESOLVED = {'running', 'pending', 'ambiguous'}
_STATES = _UNRESOLVED | {'preview', 'complete', 'partial', 'rejected', 'reconciled_accepted', 'reconciled_rejected'}
_CORRELATION = ('desk', 'exchange', 'account', 'operation', 'symbol', 'ticket', 'tickets', 'order_id',
                'order_ids', 'client_order_id', 'client_order_ids', 'execution_id', 'exchange_order_id',
                'exchange_instrument', 'side', 'price', 'quantity', 'volume', 'size', 'cloid', 'clOrdId', 'clOrdID', 'clientOrderId',
                'clientId', 'client_id', 'client_order_index', 'clientOrderIndex', 'newClientOrderId')
_DEFINITE = {'INVALID_REQUEST', 'MISSING_ACCOUNT', 'MISSING_EXCHANGE', 'UNKNOWN_EXCHANGE',
             'UNKNOWN_SPOT_EXCHANGE', 'UNSUPPORTED_OPERATION', 'INVALID_ORDER', 'VENUE_REJECTED',
             'LADDER_PREVIEW_CHANGED', 'ORDER_REJECTED', 'EXECUTION_OWNER_INVALID', 'EXECUTION_OWNED'}
_LIMIT = 4 * 1024 * 1024


def _correlation(request):
    def subset(fields):
        return {k:v for k,v in fields.items() if k in _CORRELATION and
                (isinstance(v,(str,int,float)) or
                 isinstance(v,list) and all(isinstance(x,(str,int,float)) for x in v))}
    result = subset(request)
    if (request.get('desk') == 'spot' and str(request.get('exchange')).strip().lower() == 'mexc'
            and request.get('operation') == 'new_order'):
        # Match the single-order wire key, precedence, whitespace and venue length cap.
        cid = str(request.get('client_order_id') or request.get('newClientOrderId') or '').strip()
        result.pop('newClientOrderId', None)
        if cid:
            result['newClientOrderId'] = cid[:32]
    if isinstance(request.get('children'), list):
        result['children'] = [subset(child) for child in request['children'] if isinstance(child,dict)]
    return result


def _latest(journal):
    latest = {}
    with os.fdopen(authority.open_private(journal, os.O_RDONLY)) as handle:
        for line in handle:
            try:
                row = json.loads(line)
                op, state = row['operation_id'], row['state']
                fp = row['fingerprint']
                if (not line.endswith('\n') or not isinstance(op, str) or not op or state not in _STATES
                        or not isinstance(fp,str) or len(fp) != 64 or any(c not in '0123456789abcdef' for c in fp)
                        or row['desk'] not in {'perp','spot'} or not isinstance(row['correlation'],dict)
                        or not isinstance(row['events'],list)):
                    raise ValueError
                if state=='preview' and (not isinstance(row.get('request'),dict) or confirmation_fingerprint(row['request'])!=fp):
                    raise ValueError('preview payload missing or corrupted')
                # Older rows predate the explicit bit. Only a known read is safe to
                # recover as non-writing; a contradictory bit or changed operation is corruption.
                operation = row['correlation'].get('operation')
                write = operation not in authority.READ_OPERATIONS
                if row.get('write', write) is not write or (state == 'preview' and not write):
                    raise ValueError('invalid operation type')
                row['write'] = write
                if write and state in {'complete','partial','rejected'} and not isinstance(row.get('result'), dict):
                    raise ValueError('missing terminal venue result')
                previous = latest.get(op)
                if previous is None:
                    if state not in {'preview','running'}:
                        raise ValueError
                elif (previous['fingerprint'] != fp or previous['desk'] != row['desk'] or
                      previous['correlation'].get('operation') != operation or
                      state not in {'preview': {'running'}, 'running': _UNRESOLVED | {'complete','partial','rejected'},
                                    'pending': {'reconciled_accepted','reconciled_rejected'},
                                    'ambiguous': {'reconciled_accepted','reconciled_rejected'}}.get(previous['state'], set())):
                    raise ValueError
            except (TypeError, KeyError, ValueError) as exc:
                raise RuntimeError('unreadable journal: unfinished history') from exc
            # Older releases could mark an unverified mixed result entirely rejected,
            # partial or complete. Never accept that terminal label as transfer evidence.
            if write and state in {'partial', 'complete', 'rejected'} and isinstance(row.get('result'), dict):
                effective = _result_state(row['result'], True, row['desk'])
                if effective in {'pending', 'ambiguous', 'partial'}:
                    row['state'] = effective
            if (state in {'reconciled_accepted', 'reconciled_rejected'} and previous is not None
                    and not _independent_mexc_reference(previous, row.get('evidence'))):
                # Retain the unresolved receipt: this was not an independent decision.
                continue
            latest[op] = row
    for row in latest.values():
        if not row['write'] and row['state'] == 'ambiguous':  # older interrupted-read recovery
            row.update(state='rejected', error='Interrupted')
        elif (row['state'] == 'pending' and isinstance(row.get('result'), dict)
              and _mexc_ladder(row['result'], row['desk'])
              and _result_state(row['result'], row['write'], row['desk']) == 'partial'):
            row['state'] = 'partial'
    return latest


def _verification_states(payload):
    """Canonical success alone does not establish venue settlement."""
    if isinstance(payload, (list,tuple)):
        for value in payload:
            yield from _verification_states(value)
    elif isinstance(payload, dict):
        accepted = payload.get('accepted_child_count', payload.get('accepted_count'))
        rejected = payload.get('rejected_child_count', payload.get('rejected_count'))
        if type(accepted) is int and type(rejected) is int and min(accepted, rejected) > 0:
            planned = payload.get('requested_order_count', payload.get('planned_child_count'))
            if planned is None or planned == accepted + rejected:
                yield 'accounted_partial'
            else:
                yield 'ambiguous'
        for key, value in payload.items():
            if key in {'ambiguous','unknown','uncertain','uncertain_child_count','unknown_order_count','unknown_count','unknown_child_count','ambiguous_count','uncertain_count'} and value:
                yield 'ambiguous'
            elif key in {'verification_pending','pending_verification','pending_count','pending_child_count','pending_order_count'} and value:
                yield 'pending'
            elif key in {'accepted_child_count','accepted_count','child_order_ids','exchange_order_id'} and value:
                yield 'accepted_evidence'
            elif key == 'verified' and value is True and payload.get('partial') is True:
                yield 'verified'
            elif key=='partial' and value is True:
                yield 'partial'
            elif key == 'verified' and value is False:
                yield 'unverified'
            elif key in {'status','state','outcome','verification_status','verification_result',
                         'verification_state','execution_status','submission_status','submission_state','code'} and isinstance(value,str):
                label = value.lower()
                if value not in _DEFINITE and any(x in label for x in ('unknown','uncertain','ambiguous','timeout')):
                    yield 'ambiguous'
                elif label in {'partial','partially_completed','partial_success'}:
                    yield 'partial'
                elif 'pending' in label or 'unverified' in label or label in {'active','running','submitting','processing'}:
                    yield 'pending'
            yield from _verification_states(value)


def _mexc_ladder(payload, desk):
    return desk == 'spot' and payload.get('exchange') == 'mexc' and payload.get('operation') == 'ladder'


def _independent_mexc_reference(row, evidence):
    """An operator attests a separate venue/case reference, not the submission receipt."""
    receipt = row.get('result')
    if not isinstance(receipt, dict) or not _mexc_ladder(receipt, row['desk']):
        return True
    if not isinstance(evidence, str) or not evidence.strip():
        return False
    reference = evidence.strip()
    try:
        reference = json.loads(reference)
    except ValueError:
        pass  # Normal operator-supplied text reference.
    if isinstance(reference, dict):
        reference = reference.get('result', reference)

    def present(value):
        if value == reference or (isinstance(value, str) and value == evidence.strip()):
            return True
        parts = value.values() if isinstance(value, dict) else value if isinstance(value, list) else ()
        return any(present(part) for part in parts)

    return not present(receipt)


def _mexc_ladder_state(payload):
    """MEXC exposes the same submission in flat, per-batch and summary views."""
    data, ladder = payload.get('data'), payload.get('ladder')
    if not isinstance(data, dict) or not isinstance(ladder, dict) or payload.get('success') is not True:
        return 'pending'
    children, batches = data.get('child_results'), ladder.get('batches')
    if not isinstance(children, list) or not isinstance(batches, list) or not batches:
        return 'pending'

    seen_clients, accepted_ids, flat = set(), [], []
    for index, batch in enumerate(batches):
        if not isinstance(batch, dict) or not isinstance(batch.get('child_results'), list) or not batch['child_results']:
            return 'pending'
        attempted, accepted = [], []
        for child in batch['child_results']:
            if not isinstance(child, dict):
                return 'pending'
            cid, oid = child.get('client_order_id'), child.get('exchange_order_id')
            if not isinstance(cid, str) or not cid.strip() or cid != cid.strip() or cid in seen_clients:
                return 'pending'
            status = child.get('status')
            if child.get('submission_classification', status) != status:
                return 'pending'
            if child.get('reply_client_order_id',cid[:32]) != cid[:32]:
                return 'pending'
            seen_clients.add(cid)
            attempted.append(cid)
            if status == 'ACCEPTED':
                if (not isinstance(oid, str) or not oid.strip() or oid != oid.strip()
                        or child.get('error_code') not in (None, 0, '0')):
                    return 'pending'
                accepted.append(oid)
            elif status != 'REJECTED' or oid is not None:
                return 'pending'
        if batch.get('reply_child_count',len(attempted)) != len(attempted):
            return 'pending'
        flat.extend(batch['child_results'])
        accepted_ids.extend(accepted)
        # The agent's PARTIAL batch label is cumulative over preceding batches.
        batch_status = 'ACCEPTED' if len(flat) == len(accepted_ids) else 'PARTIAL'
        if (batch.get('status') != batch_status or batch.get('batch_index', index) != index
                or batch.get('children_attempted', attempted) != attempted
                or batch.get('exchange_order_ids', accepted) != accepted):
            return 'pending'
        verified = batch.get('verified_exchange_order_ids', [])
        if (not isinstance(verified, list) or any(not isinstance(v, str) for v in verified)
                or len(set(verified)) != len(verified) or not set(verified).issubset(accepted)):
            return 'pending'
        if 'verified_children' in batch:
            pairs = batch['verified_children']
            by_client = {c['client_order_id']: c.get('exchange_order_id') for c in batch['child_results']}
            if not isinstance(pairs, list) or len(pairs) != len(verified):
                return 'pending'
            for pair, oid in zip(pairs, verified):
                if (not isinstance(pair, dict) or not isinstance(pair.get('client_order_id'), str)
                        or pair.get('exchange_order_id') != oid or by_client.get(pair['client_order_id']) != oid):
                    return 'pending'
        elif verified:
            # Old receipts omit absent clients. Only a complete ordered readback
            # associates every observed ID with an attempted client unambiguously.
            if len(verified) != len(attempted) or verified != accepted:
                return 'pending'

    planned, accepted = len(flat), len(accepted_ids)
    rejected = planned - accepted
    if (not accepted or children != flat or len(set(accepted_ids)) != accepted
            or ladder.get('child_order_ids') != accepted_ids or data.get('ambiguous') is not False
            or ladder.get('verified') is not (rejected == 0) or ladder.get('partial') is not (rejected > 0)
            or ladder.get('status') != ('partial' if rejected else 'success')
            or data.get('submission_state') != ('PARTIAL_REJECTED' if rejected else 'ACCEPTED')):
        return 'pending'
    data_counts = dict(planned_child_count=planned, accepted=accepted, rejected=rejected, unknown=0, not_attempted=0)
    ladder_counts = dict(requested_order_count=planned, accepted_child_count=accepted, submitted_order_count=accepted,
                         omitted_order_count=rejected, batch_count=len(batches))
    counts = dict(**data_counts, **ladder_counts, accepted_count=accepted, rejected_count=rejected,
                  rejected_child_count=rejected, not_attempted_child_count=0, uncertain_child_count=0,
                  unknown_count=0, not_attempted_count=0, omitted_below_minimum=0)
    for view, required in ((data, data_counts), (ladder, ladder_counts)):
        for key, expected in counts.items():
            value = view.get(key)
            if (key in required or value is not None) and (type(value) is not int or value != expected):
                return 'pending'
    return 'partial' if rejected else 'complete'


def _result_state(payload, write, desk):
    flags = set(_verification_states(payload)) if write else set()
    if 'ambiguous' in flags:
        return 'ambiguous'
    if 'pending' in flags:
        return 'pending'
    if write and _mexc_ladder(payload, desk) and (payload.get('success') is True or payload.get('ladder') is not None):
        return _mexc_ladder_state(payload)
    failed_with_ids = payload.get('success') is False and 'accepted_evidence' in flags
    if 'partial' in flags or failed_with_ids:
        if 'unverified' in flags:
            return 'pending'
        if 'verified' in flags or 'accounted_partial' in flags:
            return 'partial'
        return 'ambiguous'  # partial is not by itself a disposition for every child
    if payload.get('success') is True:
        return 'pending' if 'unverified' in flags else 'complete'
    code = (payload.get('error') or {}).get('code')
    return 'rejected' if not write or code in _DEFINITE else 'ambiguous'


class TradeBackend:
    def __init__(self, perp, state_dir=None, spot=None, *, runtime_dir=None, fence_check=None, root=None):
        if state_dir is not None and root is not None:
            raise ValueError('choose one state directory')
        self.perp, self.spot = perp, spot
        self.root = Path(state_dir or root or authority.STATE_DIR)
        self.runtime_dir = Path(runtime_dir or (authority.RUNTIME_DIR if self.root == authority.STATE_DIR else self.root / 'runtime'))
        self.socket_path = self.runtime_dir / 'trade.sock'
        self.token_path = self.runtime_dir / 'token'
        self.journal_path = self.root / 'operations.jsonl'
        self.owner_file = self.root / 'owner.json'
        self._fence_check = fence_check
        self._condition = threading.Condition()
        self._ops = {}
        self._active = set()
        self._locks = None
        self._server = self._thread = None
        self._stop = threading.Event()
        self._mode = 'stopped'
        self._generation = None
        self._token = None
        self._journal_fault = False

    def start(self):
        with self._condition, ExitStack() as cleanup:
            if self._locks is not None:
                raise RuntimeError('backend already started')
            authority.private_dir(self.root, create=True)
            # Production must be explicitly initialized offline. A caller-supplied
            # empty scratch directory may host a read-only desk, never write authority.
            missing = not self.journal_path.exists()
            if missing and (self.root == authority.STATE_DIR or any(self.root.iterdir()) or
                            (self.runtime_dir.exists() and any(self.runtime_dir.iterdir()))):
                raise RuntimeError('missing authoritative journal; pristine bootstrap required')
            cleanup.enter_context(authority.file_lock(self.root / 'owner.lock', fresh=missing))
            if missing and any(entry.name != 'owner.lock' for entry in self.root.iterdir()):
                raise RuntimeError('missing authoritative journal')
            authority.private_dir(self.runtime_dir, create=True)
            cleanup.enter_context(authority.file_lock(self.runtime_dir / 'socket.lock'))
            owner = authority.load_owner(self.owner_file)
            if not self.journal_path.exists():
                if owner or not missing:
                    raise RuntimeError('missing authoritative journal')
                os.close(authority.open_private(self.journal_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL))
                authority.sync_dir(self.root)
            self._ops = _latest(self.journal_path)
            self._journal_fault = False
            # Persist recovery so status, reconciliation and transfer see the same latest state.
            for row in list(self._ops.values()):
                if row['state'] == 'running':
                    self._append(dict(row, state='ambiguous' if row['write'] else 'rejected', error='Interrupted'))
            if self.socket_path.is_symlink() or (self.socket_path.exists() and not stat.S_ISSOCK(self.socket_path.lstat().st_mode)):
                raise RuntimeError('unsafe socket path')
            self.socket_path.unlink(missing_ok=True)
            self._token = secrets.token_hex(32)
            authority.atomic_private(self.token_path, self._token)
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            cleanup.callback(server.close)
            # umask is process-wide. Bind the shared descriptor in a short-lived child
            # so other threads never observe a temporary mask or a permissive socket.
            subprocess.run([sys.executable, '-I', '-S', '-c',
                            'import socket,sys,os;os.umask(0o177);socket.socket(fileno=int(sys.argv[1])).bind(sys.argv[2])',
                            str(server.fileno()), str(self.socket_path)], pass_fds=(server.fileno(),), env={}, check=True)
            cleanup.callback(self.socket_path.unlink, missing_ok=True)
            server.listen(32)
            server.settimeout(0.2)
            self._server = server
            self._mode = 'read-only'
            self._generation = None
            self._stop.clear()
            self._thread = threading.Thread(target=self._serve, daemon=True)
            self._thread.start()
            self._locks = cleanup.pop_all()

    def _assert_started(self):
        if self._locks is None or self._stop.is_set():
            raise RuntimeError('backend is not running')

    def _assert_clean(self):
        durable = _latest(self.journal_path)
        if (self._journal_fault or self._active or durable != self._ops or
                any(row['state'] in _UNRESOLVED for row in durable.values())):
            raise RuntimeError('unfinished operations or unreadable journal')

    def _assert_generation(self):
        expected = dict(authority.process_identity(), owner='backend', generation=self._generation)
        if not self._generation or authority.load_owner(self.owner_file) != expected:
            raise RuntimeError('execution owner generation mismatch')

    def acquire_execution(self):
        self._acquire(reclaim=False)

    def reclaim_stale_owner(self):
        """Separate operator action: never overwrite an incumbent on ordinary acquisition."""
        self._acquire(reclaim=True)

    def _acquire(self, *, reclaim):
        with self._condition:
            self._assert_started()
            if self._mode != 'read-only':
                raise RuntimeError('acquisition requires read-only startup')
            with authority.transition(self.owner_file):
                if self._fence_check is None or self._fence_check() is not True:
                    raise RuntimeError('pre-gate writer fence not verified')
                incumbent = authority.load_owner(self.owner_file)
                if incumbent is None:
                    raise RuntimeError('missing execution owner; explicit offline bootstrap or recovery required')
                if (incumbent['owner'] == 'backend') != reclaim:
                    raise RuntimeError('incumbent backend requires deliberate reclaim' if not reclaim
                                       else 'no incumbent backend to reclaim')
                self._assert_clean()
                if reclaim:
                    authority.verify_incumbent_dead(incumbent)
                self._generation = authority.set_owner(self.owner_file, 'backend')['generation']
                self._mode = 'acquired'

    def enable_live_writes(self):
        with self._condition:
            self._assert_started()
            if self._mode != 'acquired':
                raise RuntimeError('execution not acquired')
            with authority.transition(self.owner_file):
                self._assert_generation()
                self._assert_clean()
                if self._fence_check is None or self._fence_check() is not True:
                    raise RuntimeError('pre-gate writer fence not verified')
                self._mode = 'live'

    def drain(self):
        with self._condition:
            self._assert_started()
            self._mode = 'draining'

    def admin_status(self):
        with self._condition:
            return {'mode': self._mode, 'live_writes': self._mode == 'live',
                    'active': sorted(self._active), 'unresolved': self.active_or_ambiguous(),
                    'journal_fault': self._journal_fault}

    def active_or_ambiguous(self):
        with self._condition:
            return sorted(op for op, row in self._ops.items() if row['state'] in _UNRESOLVED)

    def transfer_to_legacy(self):
        with self._condition:
            self._assert_started()
            if self._mode != 'draining' or self._active:
                raise RuntimeError('drain first: active or unfinished workers')
            with authority.transition(self.owner_file):
                self._assert_generation()
                self._assert_clean()
                authority.set_owner(self.owner_file, 'legacy')
                self._mode = 'transferred'
                self._generation = None

    def reconcile(self, operation_id, outcome=None, evidence=None):
        with self._condition:
            self._assert_started()
            row = self._ops.get(operation_id)
            if row is None:
                raise ValueError('unknown operation')
            if outcome is None:
                return dict(row, resubmitted=False)
            if (outcome not in {'accepted','rejected'} or not isinstance(evidence,str) or not evidence.strip()
                    or len(evidence) > 2048):
                raise ValueError('authoritative venue evidence required')
            if operation_id in self._active or row['state'] not in {'pending','ambiguous'}:
                raise RuntimeError('only inactive pending or ambiguous writes can be reconciled')
            if not _independent_mexc_reference(row, evidence):
                raise ValueError('independent venue evidence required, not the original MEXC receipt')
            # This operator contract records only wholly accepted/rejected outcomes.
            # Independently confirmed mixed dispositions must remain unresolved.
            state = 'reconciled_' + outcome
            context = row['correlation']
            # The original venue response remains in the preceding durable row.
            # Do not return its old failure (or success) as the reconciled result.
            receipt = {k:context.get(k, '') for k in ('operation','exchange','account')}
            receipt.update(success=outcome == 'accepted',
                           data={'state':state,'operation_id':operation_id,'resubmitted':False})
            if outcome == 'rejected':
                receipt['error'] = {'code':'RECONCILED_REJECTED','message':'Venue rejection confirmed by reconciliation.'}
            resolved = dict(row, state=state, result=receipt, evidence=evidence, resubmitted=False)
            self._append(resolved)
            return dict(resolved)

    def stop(self):
        with self._condition:
            if self._locks is None:
                return
            self._stop.set()
            self._mode = 'draining'
            self._condition.wait_for(lambda: not self._active)
            self._thread.join()
            self._locks.close()
            self._locks = None
            self._mode = 'stopped'
            self._generation = self._token = None

    def _append(self, row):
        try:
            with os.fdopen(authority.open_private(self.journal_path, os.O_APPEND | os.O_WRONLY), 'a') as handle:
                handle.write(json.dumps(row, allow_nan=False) + '\n')
                handle.flush()
                os.fsync(handle.fileno())
        except Exception:
            self._journal_fault = True
            self._mode = 'draining'
            raise
        self._ops[row['operation_id']] = row

    def _serve(self):
        while not self._stop.is_set():
            try:
                conn, _ = self._server.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn):
        with conn:
            conn.settimeout(5)
            try:
                with conn.makefile('rb') as reader:
                    raw = reader.readline(_LIMIT+1)
                if len(raw)>_LIMIT or not raw.endswith(b'\n'):
                    raise ValueError('invalid IPC frame')
                msg = json.loads(raw)
                token = msg.get('token')
                if not self._token or not isinstance(token,str) or not hmac.compare_digest(self._token, token):
                    body = {'ok':False,'error':'unauthorized'}
                elif msg.get('method') == 'health':
                    body = {'ok':True,'ready':self._mode not in {'stopped','draining','transferred'},
                            'mode':self._mode,'draining':self._mode == 'draining'}
                elif msg.get('method') == 'status':
                    body = self._status(msg.get('operation_id'))
                elif msg.get('method') == 'register_preview':
                    body = self._register_preview(msg)
                elif msg.get('method') == 'execute':
                    body = self._execute(msg)
                elif msg.get('method') == 'call':
                    body = self._call(msg)
                else:
                    body = {'ok':False,'error':'unknown method'}
            except (OSError, ValueError, RuntimeError, TypeError, AttributeError):
                body = {'ok':False,'error':'invalid request or unavailable authority'}
            try:
                conn.sendall(json.dumps(body,allow_nan=False).encode()+b'\n')
            except OSError:
                pass  # work has already been finalized

    def _status(self, op):
        with self._condition:
            if op not in self._ops:
                return {'ok':False,'error':'unknown operation','operation_id':op}
            return {'ok':True, **{k:v for k,v in self._ops[op].items() if k!='request'}}

    def _call(self, message):
        return dispatch_call(self, message)

    def _identity(self, msg):
        req = dict(msg.get('request') or {})
        desk, op = msg.get('desk'), msg.get('operation_id')
        if (desk not in {'perp','spot'} or not isinstance(op,str) or not op or len(op)>256
                or not isinstance(req.get('operation'),str) or not req['operation']
                or any(k in req for k in ('execution_owner_token','on_progress'))):
            raise ValueError('invalid desk/request/operation id')
        write = req['operation'] not in authority.READ_OPERATIONS
        if (req.get('desk', None if write else desk) != desk or req.get('operation_id', None if write else op) != op):
            raise ValueError('desk or operation id mismatch')
        from .venue_scope import scope_error
        error = scope_error(req, desk)
        if error:
            raise ValueError(error['code'])
        req.update(desk=desk, operation_id=op)
        return req, write, confirmation_fingerprint(req)

    def _register_preview(self, msg):
        req, write, fp = self._identity(msg)
        op = req['operation_id']
        with self._condition:
            self._assert_started()
            existing = self._ops.get(op)
            if existing:
                if existing.get('fingerprint') != fp:
                    return {'ok':False,'error':'operation payload conflict'}
                return {'ok':True,'state':existing['state'],'operation_id':op}
            if not write or self._journal_fault:
                return {'ok':False,'error':'invalid preview'}
            preview = {k:v for k,v in req.items() if k not in {'on_progress','confirmed','confirmation_fingerprint'}}
            from .preview_fields import persistable_preview
            if not persistable_preview(preview):
                return {'ok':False,'error':'credentials not accepted in trading previews'}
            correlation = _correlation(req)
            self._append(dict(operation_id=op, write=write, state='preview', request=preview, fingerprint=fp, desk=req['desk'], correlation=correlation, events=[]))
            return {'ok':True,'state':'preview','operation_id':op}

    def _execute(self, msg):
        req, write, fp = self._identity(msg)
        op, desk = req['operation_id'], req['desk']
        with ExitStack() as worker:
            with self._condition:
                self._assert_started()
                existing = self._ops.get(op)
                if existing and existing.get('fingerprint') != fp:
                    return {'ok':False,'error':'operation payload conflict','operation_id':op}
                if write and (msg.get('confirmed') is not True or req.get('confirmation_fingerprint') != fp):
                    return {'ok':False,'error':'confirmation mismatch','operation_id':op}
                if existing and existing['state'] != 'preview':
                    return {'ok':True, **existing}
                if self._journal_fault or self._mode in {'draining','transferred'}:
                    return {'ok':False,'error':'draining','operation_id':op}
                if write:
                    if self._mode != 'live':
                        return {'ok':False,'error':'read-only: writes not enabled','operation_id':op}
                    if not existing or existing.get('request') != {k:v for k,v in req.items() if k not in {'on_progress','confirmed','confirmation_fingerprint'}}:
                        return {'ok':False,'error':'registered preview required','operation_id':op}
                    try:
                        worker.enter_context(authority.transition(self.owner_file, exclusive=False))
                        self._assert_generation()
                    except (OSError,ValueError,RuntimeError):
                        return {'ok':False,'error':'invalid execution owner','operation_id':op}
                    worker.enter_context(authority.admitted_worker(self.owner_file, self._generation))
                target = self.perp if desk=='perp' else self.spot
                if target is None:
                    return {'ok':False,'error':'desk unavailable'}
                row = dict(operation_id=op, fingerprint=fp, desk=desk, write=write, state='running',
                           correlation=_correlation(req), started_at=time.time(),
                           events=[{'kind':'started','operation':req['operation']}])
                self._append(row)
                self._active.add(op)
            try:
                req = authority.strip_owner_token(req)
                req['on_progress'] = lambda info: self._append_progress(op,info)
                try:
                    result = response_to_wire(target.execute(req))
                    state = _result_state(result, write, desk)
                    fields = {'result':result}
                except Exception as exc:
                    state = 'ambiguous' if write else 'rejected'
                    fields = {'error':type(exc).__name__}
                with self._condition:
                    final = dict(self._ops[op], state=state, **fields)
                    final['events'] = final['events'] + [{'kind':state}]
                    self._append(final)
                    return {'ok':True, **final}
            finally:
                with self._condition:
                    worker.close()
                    self._active.discard(op)
                    self._condition.notify_all()

    def _append_progress(self, op, info):
        event = dict(info) if isinstance(info,dict) else {'detail':str(info)}
        event.setdefault('kind','progress')
        with self._condition:
            if op in self._active and self._ops[op]['state'] == 'running':
                row = self._ops[op]
                # Live frames are advisory. Admission and terminal state alone require fsync.
                # Atomically replace a bounded snapshot so concurrent socket encoders never observe mutation.
                frames = row['events'] + [event]
                skipped = max(0, len(frames)-256)
                self._ops[op] = dict(row, events=frames[skipped:], event_offset=row.get('event_offset',0)+skipped)


def release_ownership(root):
    """Read-only diagnostic for older callers. Cannot transfer authority."""
    path = Path(root) / 'operations.jsonl'
    try:
        rows = _latest(path)
    except (RuntimeError, OSError, ValueError) as exc:
        raise RuntimeError('ownership transfer blocked: unfinished history') from exc
    if any(row['state'] in _UNRESOLVED for row in rows.values()):
        raise RuntimeError('ownership transfer blocked: unfinished operations')


def reconcile_operation(*args, **kwargs):
    raise RuntimeError('use running backend reconcile under its durable lock')


def transfer_to_legacy(*args, **kwargs):
    raise RuntimeError('use running backend drained transfer under its durable lock')
