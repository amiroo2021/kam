"""Receipts and preview records through actual Unix IPC and the actual desk."""
import json
import threading
import pytest
from .test_authority_lifecycle import site, request, TradeBackend
from plugins.trade.confirmation import confirmation_fingerprint
from plugins.trade.trade_client import SocketTradeClient


@pytest.mark.parametrize('unexpected', [
    {'api_passphrase':'fixture-secret'}, {'auth_token':'fixture-secret'},
    {'instrument':{'extra_provider_field':'fixture-secret'}},
    {'children':[{'price':'1','quantity':{'provider_auth':'fixture-secret'}}]},
])
def test_noncanonical_or_nested_credentials_never_reach_preview_history(site, unexpected):
    root,perp,spot,agent=site; b=TradeBackend(perp,root,spot); b.start()
    try:
        client=SocketTradeClient(b.socket_path,b.token_path)
        with pytest.raises(RuntimeError,match='preview'):
            client.register_preview(dict(account='paper',exchange='demo',desk='perp',operation='new_order',operation_id='private',**unexpected))
        assert 'fixture-secret' not in b.journal_path.read_text() and not client.status('private')['ok']
    finally: b.stop()


def test_preview_contains_immutable_complete_normalized_request(site):
    root, perp, spot, agent=site
    b=TradeBackend(perp, root, spot); b.start()
    try:
        client=SocketTradeClient(b.socket_path,b.token_path)
        payload=dict(account='paper',exchange='demo',desk='perp',operation='new_order',operation_id='stored',dry_run=False,children=[{'volume':'1.00000000000000001'}],resume=False)
        client.register_preview(payload)
        row=json.loads(b.journal_path.read_text().splitlines()[0]); assert row['request']==payload
        assert confirmation_fingerprint(row['request'])==row['fingerprint']
        assert agent.calls==[]
    finally: b.stop()


@pytest.mark.parametrize('data,expected', [({'partial':True,'accepted_count':1,'rejected_count':1},'partial'),({'partial':True,'unknown_count':1},'ambiguous')])
def test_partial_venue_outcomes_are_not_complete(site, data, expected):
    root,perp,spot,agent=site; b=TradeBackend(perp,root,spot,fence_check=lambda:True);b.start()
    try:
        b.acquire_execution();b.enable_live_writes();agent.result_data=data
        assert request(b)['state']==expected
        b.drain()
        if expected=='ambiguous':
            with pytest.raises(RuntimeError): b.transfer_to_legacy()
        else: b.transfer_to_legacy()
    finally: b.stop()


def test_detach_during_admission_cannot_flush_late_progress(site):
    from plugins.trade.confirmation import apply_confirmation
    from concurrent.futures import ThreadPoolExecutor
    root,perp,spot,agent=site; b=TradeBackend(perp,root,spot,fence_check=lambda:True); b.start()
    ready=threading.Event(); release=threading.Event(); seen=[]
    try:
        b.acquire_execution();b.enable_live_writes();original=agent.execute
        def delayed(req):
            ready.set(); assert release.wait(5)
            req['on_progress']({'placed':1,'total':1});return original(req)
        agent.execute=delayed;client=SocketTradeClient(b.socket_path,b.token_path)
        req=dict(operation='new_order',exchange='demo',account='paper',desk='perp',operation_id='detach')
        client.register_preview(req)
        with ThreadPoolExecutor() as pool:
            work=pool.submit(client.execute,dict(apply_confirmation(req),on_progress=seen.append));assert ready.wait(2)
            assert client.detach_progress('detach')==1
            release.set(); assert work.result(4).success
        assert seen==[] and len(agent.calls)==1
    finally: release.set();b.stop()


def test_pending_venue_subscription_outlives_submit_rpc_until_explicit_detach(site):
    from plugins.trade.confirmation import apply_confirmation
    root,perp,spot,agent=site; b=TradeBackend(perp,root,spot,fence_check=lambda:True);b.start()
    try:
        b.acquire_execution(); b.enable_live_writes(); agent.result_data={'verification_result':'pending'}
        client=SocketTradeClient(b.socket_path,b.token_path)
        req=dict(operation='new_order',exchange='demo',account='paper',desk='perp',operation_id='pending-stream')
        client.register_preview(req); resp=client.execute(dict(apply_confirmation(req),on_progress=lambda event: None))
        assert resp.data['state']=='pending'
        assert client.detach_progress('pending-stream')==1
        assert client.detach_progress('pending-stream')==0
    finally: b.stop()


def test_progress_callbacks_do_no_journal_io_and_bounded_replay_has_a_cursor(site):
    root,perp,spot,agent=site; b=TradeBackend(perp,root,spot,fence_check=lambda:True);b.start()
    try:
        b.acquire_execution();b.enable_live_writes(); original=agent.execute; measurements=[]
        def burst(req):
            before=b.journal_path.stat().st_size
            for i in range(600): req['on_progress']({'placed':i,'total':600})
            measurements.append((before,b.journal_path.stat().st_size)); return original(req)
        agent.execute=burst
        row=request(b)
        assert len(agent.calls)==1 and measurements[0][0]==measurements[0][1]
        assert 0<len(row['events'])<=257 and row['event_offset']>0
        assert row['events'][-2]['placed']==599
        seen={'n':0}; received=[]
        SocketTradeClient._emit_new(received.append,row['events'],seen,row['event_offset']); n=len(received)
        SocketTradeClient._emit_new(received.append,row['events'],seen,row['event_offset']);assert len(received)==n and received[-1]['placed']==599
    finally: b.stop()
