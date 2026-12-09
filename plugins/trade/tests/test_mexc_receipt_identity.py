"""Preserve client -> exchange ID identity from real MEXC parsing through handoff."""
import json
from types import SimpleNamespace

import pytest
from plugins.trade.agents import x_mexc_agent_spot as mexc
from plugins.trade.confirmation import apply_confirmation
from plugins.trade.trade_client import SocketTradeClient
from .test_authority_lifecycle import TradeBackend, site


@pytest.mark.parametrize('readback,state', [
    ('swapped-ack','pending'), ('extra-ack','pending'),
    ([('b','102'),('a','101')], 'complete'),  # venue row order is immaterial
    ([('b','102')], 'complete'),              # openOrders can omit filled children
    ([('a','102'),('b','101')], 'pending'),   # same set, wrong assignments
    ([('a','102')], 'pending'),               # a sparse view must retain its client ID
    ([('a','999'),('a','101')], 'pending'),   # last duplicate cannot erase a contradiction
])
def test_socket_classifies_real_mexc_readback_by_client(site, monkeypatch, readback, state):
    root, perp, spot, _ = site
    spot._agents['mexc'] = mexc
    monkeypatch.setenv('HERMES_HOME', str(root/'fixture-home'))
    monkeypatch.setattr(mexc, '_lookup_credentials', lambda account: dict(account=account))
    monkeypatch.setattr(mexc, '_balance', lambda *a, **kw: SimpleNamespace(success=True,error=None,data={'assets':[{'asset':'USDC','free':'1000'}]}))
    posts=[]
    def wire(_creds, method, path, params=None, **kw):
        if method=='POST' and path=='/api/v3/batchOrders':
            batch=json.loads(params['batchOrders']);posts.append(batch)
            ack=[dict(orderId=str(101+i),clientOrderId=c['newClientOrderId'],symbol='SOLUSDC',price=c['price'],origQty=c['quantity'],status='NEW') for i,c in enumerate(batch)]
            if readback=='swapped-ack': ack[0]['clientOrderId'],ack[1]['clientOrderId']=ack[1]['clientOrderId'],ack[0]['clientOrderId']
            return ack+[ack[0]] if readback=='extra-ack' else ack
        assert (method,path)==('GET','/api/v3/openOrders')
        if isinstance(readback,str): return []
        clients={key:child['newClientOrderId'] for key,child in zip(('a','b'),posts[0])}
        return [dict(clientOrderId=clients[c],orderId=o) for c,o in readback]
    monkeypatch.setattr(mexc,'_signed_request',wire)
    b=TradeBackend(perp,root,spot,fence_check=lambda: True);b.start()
    try:
        b.acquire_execution(); b.enable_live_writes()
        client=SocketTradeClient(b.socket_path,b.token_path,desk='spot')
        req=dict(operation='ladder',exchange='mexc',account='paper',desk='spot',operation_id='paired',children=[dict(symbol='SOLUSDC',side='BUY',quantity='1',price=price,client_order_id=c,instrument={'symbol':'SOLUSDC'}) for c,price in [('a','100'),('b','99')]])
        client.register_preview(req);confirmed=apply_confirmation(req);client.execute(confirmed)
        row=client.status('paired'); assert len(posts)==1 and row['result']['ladder']['child_order_ids']==['101','102'], row
        assert row['state']==state
        b.drain()
        if state=='complete': b.transfer_to_legacy()
        else:
            with pytest.raises(RuntimeError,match='unfinished'): b.transfer_to_legacy()
            b.stop()
            if readback[0] == ('a','102'):
                # Upgrade from the old unpaired on-disk 'complete' verdict.
                history=[json.loads(line) for line in b.journal_path.read_text().splitlines()]
                history[-1]['state']='complete'
                history[-1]['result']['ladder']['batches'][0].pop('verified_children')
                b.journal_path.write_text(''.join(json.dumps(row)+'\n' for row in history))
            b.start(); assert client.status('paired')['state']=='pending'
            assert client.execute(confirmed).data['state']=='pending'
            with pytest.raises(RuntimeError, match='unfinished'): b.reclaim_stale_owner()
        assert len(posts)==1
    finally: b.stop()
