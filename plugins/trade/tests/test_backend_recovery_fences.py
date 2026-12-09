"""Authority loss, interrupted IPC work, and contradictory venue receipts."""
import json
import multiprocessing
import os

import pytest

from plugins.trade import execution_owner as owner
from plugins.trade.canonical import CanonicalLadderResult, make_failure, make_success
from plugins.trade.confirmation import apply_confirmation
from plugins.trade.trade_client import SocketTradeClient
from .test_authority_lifecycle import TradeBackend, request, site


def rows(b):
    return [json.loads(line) for line in b.journal_path.read_text().splitlines()]


@pytest.mark.parametrize('lose_journal', [False, True])
def test_lost_authority_is_not_fresh_even_after_clean_completion(site, lose_journal):
    root, perp, spot, agent = site
    b = TradeBackend(perp, root, spot, fence_check=lambda: True)
    b.start()
    try:
        b.acquire_execution(); b.enable_live_writes()
        assert request(b)['state'] == 'complete'
    finally:
        b.stop()
    b.owner_file.unlink()
    if lose_journal:
        b.journal_path.unlink()
        with pytest.raises(RuntimeError): b.start()
        with pytest.raises(RuntimeError): owner.initialize_legacy(root)
        assert not b.journal_path.exists()
    else:
        prior = b.journal_path.read_bytes()
        b.start()
        try:
            with pytest.raises(RuntimeError): b.acquire_execution()
            with pytest.raises(RuntimeError): b.reclaim_stale_owner()
            assert b.journal_path.read_bytes() == prior
        finally: b.stop()
    assert not b.owner_file.exists() and len(agent.calls) == 1


def test_malformed_legacy_generation_is_not_authority(site):
    root, perp, spot, agent = site
    b = TradeBackend(perp, root, spot, fence_check=lambda: True); b.start()
    try:
        record = json.loads(b.owner_file.read_text()); record['generation'] = int('1' * 32)
        b.owner_file.write_text(json.dumps(record))
        with pytest.raises(RuntimeError): b.acquire_execution()
        assert not perp.execute(dict(operation='new_order', account='paper', exchange='demo')).success
        assert not agent.calls
    finally: b.stop()


def test_fresh_scratch_readonly_is_not_execution_bootstrap(tmp_path):
    b = TradeBackend(None, tmp_path, fence_check=lambda: True)
    b.start()
    try:
        assert b.admin_status()['mode'] == 'read-only'
        with pytest.raises(RuntimeError): b.acquire_execution()
    finally: b.stop()
    assert not b.owner_file.exists()


@pytest.mark.parametrize('damage', ['missing-result','unaccounted-child'])
def test_incomplete_terminal_evidence_never_authorizes_transfer(site, damage):
    root, perp, spot, agent = site
    b = TradeBackend(perp, root, spot, fence_check=lambda: True); b.start()
    try:
        b.acquire_execution(); b.enable_live_writes()
        agent.result_data = dict(partial=True, accepted_count=1, rejected_count=1, requested_order_count=3)
        request(b)
        if damage == 'unaccounted-child':
            assert b.admin_status()['unresolved'] == ['preview-one']
        b.drain()
        if damage == 'unaccounted-child':
            with pytest.raises(RuntimeError): b.transfer_to_legacy()
    finally: b.stop()
    if damage == 'missing-result':
        history = rows(b); history[-1].pop('result'); history[-1]['state'] = 'partial'
        b.journal_path.write_text(''.join(json.dumps(row)+'\n' for row in history))
        with pytest.raises(RuntimeError, match='unreadable journal'): b.start()


@pytest.mark.parametrize('op,before_admission', [('balance',False), ('new_order',False), ('new_order',True)])
def test_process_exit_at_durable_admission_boundary(site, op, before_admission):
    root, perp, spot, agent = site
    b = TradeBackend(perp, root, spot, fence_check=lambda: True)
    ctx = multiprocessing.get_context('fork')
    ready = ctx.Event()
    def run():
        def crash(req):
            # Real socket admission has fsynced its row before the desk delegates here.
            assert rows(b)[-1]['state'] == 'running'
            os._exit(73)
        agent.execute = crash
        if before_admission:
            append = b._append
            def crash_before_running(row):
                if row['state'] == 'running': os._exit(74)
                append(row)
            b._append = crash_before_running
        b.start(); b.acquire_execution(); b.enable_live_writes(); ready.set()
        b._stop.wait(10)
    process = ctx.Process(target=run); process.start()
    try:
        assert ready.wait(5)
        with pytest.raises((json.JSONDecodeError, ConnectionError)): request(b, op=op)
        process.join(5); assert process.exitcode == (74 if before_admission else 73)
        before = rows(b); assert before[-1]['write'] is (op == 'new_order')
        b.start()
        try:
            client = SocketTradeClient(b.socket_path, b.token_path)
            receipt = client.status('preview-one')
            if before_admission:
                assert rows(b) == before and receipt['state'] == 'preview'
                b.reclaim_stale_owner(); b.drain(); b.transfer_to_legacy()
                assert agent.calls == []
                return
            assert rows(b)[:-1] == before
            if op == 'balance':
                assert receipt['state'] == 'rejected' and not receipt['write']
                assert not client.execute(dict(operation=op, operation_id='preview-one', exchange='demo', account='paper', client_order_id='venue-ref')).success
                b.reclaim_stale_owner(); b.drain(); b.transfer_to_legacy()
            else:
                assert receipt['state'] == 'ambiguous' and receipt['write']
                with pytest.raises(RuntimeError): b.reclaim_stale_owner()
                b.drain()
                with pytest.raises(RuntimeError): b.transfer_to_legacy()
            assert agent.calls == []
        finally: b.stop()
    finally:
        if process.is_alive(): process.kill()
        process.join()


@pytest.mark.parametrize('alias', ['newClientOrderId', 'client_order_id'])
def test_mexc_spot_journals_exact_wire_reference_before_dispatch(site, alias):
    root, perp, spot, agent = site
    spot._agents['mexc'] = agent
    b = TradeBackend(perp, root, spot, fence_check=lambda: True); b.start()
    try:
        b.acquire_execution(); b.enable_live_writes()
        raw = '  0123456789abcdef0123456789abcdef-extra  '
        req = dict(operation='new_order', desk='spot', operation_id='mexc-one', exchange='mexc', account='paper', **{alias:raw})
        client = SocketTradeClient(b.socket_path, b.token_path, desk='spot')
        client.register_preview(req); assert client.execute(apply_confirmation(req)).success
        for row in rows(b):
            assert row['correlation']['newClientOrderId'] == '0123456789abcdef0123456789abcdef'
        assert rows(b)[0]['request'] == req and agent.calls[0][alias] == raw
    finally: b.stop()


@pytest.mark.parametrize('legacy_state', [None, 'rejected', 'partial'])
def test_hibachi_failed_mixed_receipt_cannot_transfer_even_after_restart(site, legacy_state):
    root, perp, spot, agent = site
    b = TradeBackend(perp, root, spot, fence_check=lambda: True); b.start()
    try:
        b.acquire_execution(); b.enable_live_writes()
        def mixed(req):
            agent.calls.append(req)
            ladder = CanonicalLadderResult('BTC','buy','linear',2,2,'2','2',1,False,
                status='failed', child_order_ids=[42], accepted_child_count=1)
            return make_failure(operation='ladder', exchange='hibachi', account='paper', code='ORDER_REJECTED', message='one rejected', ladder=ladder)
        perp._agents['hibachi'] = agent; agent.execute = mixed
        req = dict(operation='ladder', desk='perp', operation_id='mixed', exchange='hibachi', account='paper')
        client = SocketTradeClient(b.socket_path,b.token_path); client.register_preview(req); client.execute(apply_confirmation(req))
        if legacy_state is None:
            assert client.status('mixed')['state'] in {'pending','ambiguous'}
            b.drain()
            with pytest.raises(RuntimeError): b.transfer_to_legacy()
    finally: b.stop()
    if legacy_state:
        history = rows(b); history[-1]['state'] = legacy_state
        for row in history: row.pop('write', None)
        b.journal_path.write_text(''.join(json.dumps(row)+'\n' for row in history))
    b.start()
    try:
        assert client.status('mixed')['state'] in {'pending','ambiguous'}
        with pytest.raises(RuntimeError, match='unfinished'): b.reclaim_stale_owner()
        assert len(agent.calls) == 1
    finally: b.stop()


@pytest.mark.parametrize('alias', ['clientId','client_id','client_order_index','clOrdID','clientOrderIndex'])
def test_supported_client_reference_aliases_remain_intact(site, alias):
    root, perp, spot, agent = site
    b = TradeBackend(perp, root, spot, fence_check=lambda: True); b.start()
    try:
        b.acquire_execution(); b.enable_live_writes()
        assert request(b, **{alias:'1234'})['state'] == 'complete'
        assert all(row['correlation'][alias] == '1234' for row in rows(b))
        assert agent.calls[0][alias] == '1234'
    finally: b.stop()


@pytest.mark.parametrize('case,expected', [('all-known','partial'), ('missing-child','pending'),
    ('duplicate-id','pending'), ('unknown','ambiguous'), ('still-pending','pending')])
def test_mexc_partial_rejected_requires_complete_child_accounting(site, case, expected):
    root, perp, spot, agent = site
    spot._agents['mexc'] = agent
    b = TradeBackend(perp, root, spot, fence_check=lambda: True); b.start()
    try:
        b.acquire_execution(); b.enable_live_writes()
        def mixed(req):
            agent.calls.append(req)
            children = [dict(client_order_id='a',status='ACCEPTED',exchange_order_id='42'),
                        dict(client_order_id='b',status='REJECTED')]
            if case == 'duplicate-id': children[1]['client_order_id'] = 'a'
            if case == 'missing-child': children.pop()
            if case == 'unknown': children[1]['status'] = 'UNKNOWN'
            if case == 'still-pending': children[1]['status'] = 'PENDING'
            ladder = CanonicalLadderResult('BTC','buy','linear',2,1,'2','1',1,False,
                partial=True, status='partial', child_order_ids=['42'], accepted_child_count=1,
                omitted_order_count=1, batches=[dict(status='PARTIAL',child_results=children)])
            return make_success(operation='ladder', exchange='mexc', account='paper', ladder=ladder,
                data=dict(planned_child_count=2,accepted=1,rejected=1,unknown=0,not_attempted=0,
                          ambiguous=False,submission_state='PARTIAL_REJECTED',child_results=children))
        agent.execute = mixed
        req = dict(operation='ladder', desk='spot', operation_id='mixed', exchange='mexc', account='paper')
        client = SocketTradeClient(b.socket_path,b.token_path,desk='spot'); client.register_preview(req)
        client.execute(apply_confirmation(req)); assert client.status('mixed')['state'] == expected
        b.drain()
        if expected == 'partial': b.transfer_to_legacy()
        else:
            with pytest.raises(RuntimeError): b.transfer_to_legacy()
        assert len(agent.calls) == 1
    finally: b.stop()
    if expected == 'partial':
        # A pre-upgrade backend stored this exact receipt as pending.
        history = rows(b); history[-1]['state'] = 'pending'
        b.journal_path.write_text(''.join(json.dumps(row)+'\n' for row in history))
        b.start()
        try:
            assert client.status('mixed')['state'] == 'partial'
            b.acquire_execution(); b.drain(); b.transfer_to_legacy()
        finally: b.stop()
