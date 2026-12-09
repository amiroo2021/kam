"""Exercise actual IPC, desk ownership and durable handoff; no real agents."""
import json
import socket
import threading
from pathlib import Path

import pytest
from plugins.trade import execution_owner as owner
from plugins.trade import trade_backend as implementation
from plugins.trade.canonical import make_failure, make_success
from plugins.trade.confirmation import confirmation_fingerprint
from plugins.trade.spotdesk import SpotDesk
from plugins.trade.trade_backend import TradeBackend
from plugins.trade.tradedesk import TradeDesk


class RecordingAgent:
    def __init__(self):
        self.calls = []
        self.started = threading.Event()
        self.release = threading.Event()
        self.release.set()
        self.failure = None
        self.result_data = None

    def execute(self, req):
        self.calls.append(req.copy())
        self.started.set()
        assert self.release.wait(5)
        ids = {k: req[k] for k in ('operation', 'account', 'exchange')}
        if self.failure:
            return make_failure(**ids, code=self.failure, message='synthetic')
        return make_success(**ids, data=self.result_data)


@pytest.mark.parametrize('data,expected', [
    ({'verification_result':'pending'},'pending'),
    ({'execution_status':'active'},'pending'),
    ({'verification_result':'unknown'},'ambiguous'),
])
def test_venue_verification_prevents_transfer_even_if_canonical_success(site, data, expected):
    root, perp, spot, agent = site
    backend = TradeBackend(perp,root,spot,fence_check=lambda:True)
    backend.start()
    try:
        backend.acquire_execution(); backend.enable_live_writes(); agent.result_data = data
        assert request(backend)['state'] == expected
        backend.drain()
        with pytest.raises(RuntimeError,match='unfinished'): backend.transfer_to_legacy()
        assert backend.reconcile('preview-one','accepted','venue ledger: verified fill #1')['resubmitted'] is False
        backend.transfer_to_legacy()
    finally: backend.stop()


@pytest.fixture
def site(tmp_path, monkeypatch):
    assert Path(implementation.__file__).resolve().parents[3-1] == Path(__file__).resolve().parents[3]
    import plugins.trade.tests.conftest as guard
    root = tmp_path
    monkeypatch.setattr(owner, 'owner_path', lambda: root / 'owner.json')
    allowed = {str(root / 'trade.sock'), str(root / 'runtime' / 'trade.sock')}
    monkeypatch.setattr(guard, '_is_loopback', lambda address: address in allowed)
    agent = RecordingAgent()
    perp, spot = TradeDesk(), SpotDesk()
    for desk in (perp, spot):
        desk._loaded = True
        desk._agents = {'demo': agent}
    return root, perp, spot, agent


def request(backend, id='preview-one', desk='perp', op='new_order', **changes):
    req = dict(operation=op, account='paper', exchange='demo', client_order_id='venue-ref', **changes)
    req.update(operation_id=id, desk=desk)
    if op == 'new_order':
        from plugins.trade.trade_client import SocketTradeClient
        SocketTradeClient(backend.socket_path, backend.token_path, desk=desk).register_preview(req)
    req['confirmation_fingerprint'] = confirmation_fingerprint(req)
    body = dict(token=backend.token_path.read_text(), method='execute', desk=desk, operation_id=id, confirmed=True, request=req)
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(6)
        sock.connect(str(backend.socket_path))
        sock.sendall(json.dumps(body).encode() + b'\n')
        return json.loads(sock.makefile('rb').readline())


@pytest.mark.parametrize('desk',['perp','spot'])
def test_readonly_valid_socket_stops_before_actual_desk(site, desk):
    root, perp, spot, agent = site
    backend = TradeBackend(perp, root, spot)
    backend.start()
    try:
        result = request(backend, desk=desk)
        assert not result['ok'] and 'read-only' in result['error']
        assert agent.calls == []
        assert request(backend, id='read', desk=desk, op='balance')['result']['success']
    finally:
        backend.stop()


def test_successor_constructed_before_predecessor_writes(site):
    root, perp, spot, agent = site
    first, second = (TradeBackend(perp,root,spot) for _ in range(2))
    first.start()
    try:
        assert request(first, 'once', op='balance')['result']['success']
    finally:
        first.stop()
    second.start()
    try:
        assert request(second, 'once', op='balance')['result']['success']
        assert len(agent.calls) == 1
    finally:
        second.stop()


def test_staged_lifecycle_permission_and_generation(site):
    root, perp, spot, agent = site
    backend = TradeBackend(perp,root,spot)
    backend.start()
    try:
        with pytest.raises(RuntimeError, match='fence'):
            backend.acquire_execution()
    finally:
        backend.stop()
    backend = TradeBackend(perp,root,spot,fence_check=lambda: True)
    backend.start()
    try:
        backend.acquire_execution()
        assert not request(backend)['ok']
        record = root / 'owner.json'
        assert record.stat().st_mode & 0o777 == 0o600
        raw = json.loads(record.read_text())
        assert backend.token_path.read_text() not in record.read_text()
        backend.enable_live_writes()
        assert request(backend)['result']['success']
        assert not spot.execute(dict(operation='new_order', exchange='demo', account='paper',execution_owner_token=backend.token_path.read_text())).success
        record.chmod(0o644)
        assert not request(backend, 'denied-mode')['ok']
        record.chmod(0o600)
        record.write_text(json.dumps(dict(raw, generation='f'*32)))
        assert not request(backend, 'denied-generation')['ok']
        assert len(agent.calls) == 1
    finally:
        backend.stop()


def test_rollback_during_admitted_worker(site):
    root, perp, spot, agent = site
    backend = TradeBackend(perp,root,spot,fence_check=lambda:True)
    backend.start()
    try:
        backend.acquire_execution(); backend.enable_live_writes()
        agent.release.clear()
        job = threading.Thread(target=request, args=(backend,))
        job.start(); assert agent.started.wait(2)
        backend.drain()
        with pytest.raises(RuntimeError, match='unfinished|active'):
            backend.transfer_to_legacy()
        assert not request(backend,'after-drain')['ok']
        agent.release.set(); job.join(3)
        backend.transfer_to_legacy()
        assert json.loads((root / 'owner.json').read_text())['owner'] == 'legacy'
        assert perp.execute(dict(operation='new_order',exchange='demo',account='paper')).success
    finally:
        agent.release.set(); backend.stop()


def test_ambiguous_normal_failure_restarted_and_reconciled(site):
    root, perp, spot, agent = site
    backend = TradeBackend(perp,root,spot,fence_check=lambda:True)
    backend.start()
    try:
        backend.acquire_execution(); backend.enable_live_writes()
        agent.failure = 'SUBMIT_TIMEOUT'
        result = request(backend)
        assert result['state'] == 'ambiguous'
        assert json.loads(backend.journal_path.read_text().splitlines()[0])['correlation']['client_order_id'] == 'venue-ref'
        backend.drain()
        with pytest.raises(RuntimeError): backend.transfer_to_legacy()
    finally: backend.stop()
    successor = TradeBackend(perp,root,spot,fence_check=lambda:True)
    successor.start()
    try:
        with pytest.raises(RuntimeError, match='incumbent'): successor.acquire_execution()
        with pytest.raises(RuntimeError, match='unfinished|ambiguous'): successor.reclaim_stale_owner()
        with pytest.raises(ValueError): successor.reconcile('preview-one','accepted','')
        assert successor.reconcile('preview-one','accepted','venue receipt demo:42')['state'] == 'reconciled_accepted'
        # Same-process fixture: prior PID and /proc start still match, so even
        # after a clean stop there is insufficient proof to reclaim here.
        with pytest.raises(RuntimeError, match='still alive'): successor.reclaim_stale_owner()
        replay = request(successor)
        assert replay['state'] == 'reconciled_accepted'
        assert replay['result']['success'] is True
        assert replay['result']['data']['operation_id'] == 'preview-one'
        assert replay['result']['data']['state'] == 'reconciled_accepted'
        assert replay['result'].get('error') is None
        assert len(agent.calls) == 1
    finally: successor.stop()


def test_handoff_cannot_bypass_legacy_worker_and_cannot_use_stale_settings(site, monkeypatch):
    root, perp, spot, agent = site
    monkeypatch.setenv('TRADE_EXECUTION_OWNER_FILE', str(root / 'wrong.json'))
    owner.initialize_legacy(root)
    backend = TradeBackend(perp, root, spot, fence_check=lambda: True)
    backend.start()
    agent.release.clear()
    req = dict(operation='new_order', exchange='demo', account='paper')
    try:
        t = threading.Thread(target=spot.execute, args=(req,)); t.start()
        assert agent.started.wait(2)
        with pytest.raises(RuntimeError, match='in progress'): backend.acquire_execution()
        agent.release.set(); t.join(2)
        backend.acquire_execution()
        assert not perp.execute(req).success
        assert not spot.execute(req).success
        assert len(agent.calls) == 1
    finally:
        agent.release.set(); backend.stop()


def test_deliberate_stale_reclaim_requires_dead_process_generation(site):
    import subprocess, sys
    root, perp, spot, _ = site
    # A predecessor with its own real PID acquires and exits without rollback.
    subprocess.run([sys.executable, '-c',
        'from plugins.trade.trade_backend import TradeBackend; import sys;'
        'b=TradeBackend(None,sys.argv[1],fence_check=lambda:True);'
        'b.start(); b.acquire_execution(); b.stop()', str(root)], check=True)
    original = (root/'owner.json').read_bytes()
    successor = TradeBackend(perp,root,spot,fence_check=lambda:True)
    successor.start()
    try:
        with pytest.raises(RuntimeError, match='incumbent'):
            successor.acquire_execution()
        assert (root/'owner.json').read_bytes() == original
        successor.reclaim_stale_owner()
        assert (root/'owner.json').read_bytes() != original
        assert successor.admin_status()['mode'] == 'acquired'
        assert not request(successor)['ok']
        successor.enable_live_writes()
        assert request(successor)['result']['success']
    finally: successor.stop()


def test_missing_persistent_journal_after_transfer_is_not_fresh_state(site):
    root, perp, spot, _ = site
    backend = TradeBackend(perp, root, spot, fence_check=lambda: True)
    backend.start()
    try:
        backend.acquire_execution(); backend.enable_live_writes()
        assert request(backend)['state'] == 'complete'
        backend.drain(); backend.transfer_to_legacy()
    finally: backend.stop()
    backend.journal_path.unlink()
    with pytest.raises(RuntimeError, match='missing authoritative journal'):
        backend.start()


def test_valid_json_missing_journal_fields_still_blocks_acquire(site):
    root, perp, spot, _ = site
    journal = root / 'operations.jsonl'
    journal.touch(mode=0o600)
    journal.write_text('{"operation_id":"lost-history","state":"complete"}\n')
    backend = TradeBackend(perp, root, spot, fence_check=lambda: True)
    with pytest.raises(RuntimeError, match='unreadable journal'):
        backend.start()


def test_pre_dispatch_correlation_includes_allowlisted_child_references(site):
    root, perp, spot, _ = site
    backend = TradeBackend(perp, root, spot, fence_check=lambda: True)
    backend.start()
    try:
        backend.acquire_execution(); backend.enable_live_writes()
        request(backend, children=[{'client_order_id':'child-1','order_id':'o1','other':'ignore'}])
        payload = next(row for row in map(json.loads,backend.journal_path.read_text().splitlines()) if row['state']=='running')
        assert payload['correlation']['children'] == [{'client_order_id':'child-1','order_id':'o1'}]
        assert payload['started_at'] > 0
    finally: backend.stop()


def test_journal_binding_never_changes_agent_submission_shape(site):
    root, perp, spot, agent = site
    backend = TradeBackend(perp,root,spot,fence_check=lambda:True)
    backend.start()
    try:
        backend.acquire_execution(); backend.enable_live_writes()
        assert request(backend, execution_id='venue-execution-1')['result']['success']
        sent = agent.calls[0]
        assert not ({'operation_id','desk','execution_owner_token','confirmed','confirmation_fingerprint'} & sent.keys())
        assert sent['execution_id'] == 'venue-execution-1'
        assert sent['client_order_id'] == 'venue-ref'
    finally: backend.stop()


def test_environment_never_redirects_authority(tmp_path, monkeypatch):
    monkeypatch.setenv('TRADE_EXECUTION_OWNER_FILE', str(tmp_path / 'redirect.json'))
    monkeypatch.setenv('TRADE_BACKEND_SOCKET', str(tmp_path / 'redirect.sock'))
    assert owner.owner_path() == Path('/var/lib/kam-trade-backend/owner.json')


def test_private_artifacts_even_with_wide_service_umask(site):
    import os, stat
    root, perp, spot, _ = site
    backend = TradeBackend(perp,root,spot,fence_check=lambda:True)
    saved = os.umask(0)
    try:
        backend.start()
        backend.acquire_execution()
        assert stat.S_IMODE(backend.runtime_dir.stat().st_mode) == 0o700
        for path in (backend.socket_path,backend.token_path,backend.owner_file,backend.journal_path,
                     root/'owner.lock',root/'transition.lock'):
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
    finally:
        os.umask(saved); backend.stop()


def test_stop_holds_process_lock_until_worker_exits(site):
    root, perp, spot, agent = site
    backend = TradeBackend(perp,root,spot,fence_check=lambda:True)
    successor = TradeBackend(perp,root,spot)
    backend.start()
    try:
        backend.acquire_execution(); backend.enable_live_writes()
        agent.release.clear()
        job = threading.Thread(target=request,args=(backend,)); job.start(); assert agent.started.wait(2)
        halt = threading.Thread(target=backend.stop); halt.start()
        halt.join(.3)
        assert halt.is_alive()
        with pytest.raises(RuntimeError,match='in progress'): successor.start()
        agent.release.set(); job.join(2); halt.join(2)
        assert not halt.is_alive()
        successor.start(); assert successor._status('preview-one')['state'] == 'complete'
    finally:
        agent.release.set(); backend.stop(); successor.stop()


def test_definite_rejection_is_not_complete(site):
    root, perp, spot, agent = site
    backend = TradeBackend(perp, root, spot, fence_check=lambda:True)
    backend.start()
    try:
        backend.acquire_execution(); backend.enable_live_writes(); agent.failure = 'ORDER_REJECTED'
        assert request(backend)['state'] == 'rejected'
        assert backend.active_or_ambiguous() == []
    finally: backend.stop()
