"""Real handlers and Unix IPC, synthetic agent/account only."""
import importlib
import sys
from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient
from plugins.trade import execution_owner
from plugins.trade.canonical import make_success
from plugins.trade.spotdesk import SpotDesk
from plugins.trade.tradedesk import TradeDesk
from plugins.trade.trade_backend import TradeBackend
from plugins.trade.trade_client import SocketTradeClient


@contextmanager
def socket_desk(tmp_path, mp, agents, *, spot=False):
    desk = SpotDesk() if spot else TradeDesk()
    desk._loaded, desk._agents = True, agents
    mp.setattr(execution_owner, 'owner_path', lambda: tmp_path / 'owner.json')
    execution_owner.initialize_legacy(tmp_path)
    backend = TradeBackend(None if spot else desk, tmp_path, spot=desk if spot else None, fence_check=lambda: True)
    guard = next(m for n,m in sys.modules.items() if n.endswith('conftest') and hasattr(m,'_is_loopback'))
    mp.setattr(guard, '_is_loopback', lambda addr: addr == str(backend.socket_path))
    backend.start()
    try:
        backend.acquire_execution()
        backend.enable_live_writes()
        yield SocketTradeClient(backend.socket_path, backend.token_path, desk='spot' if spot else 'perp'), desk
    finally:
        backend.stop()


def web(surface, ipc, mp, exchange):
    for key in ['WEB', 'TRADE_WEB']:
        mp.setenv(key + '_PASSWORD', 'synthetic-only')
        mp.setenv(key + '_SESSION_SECRET', 'synthetic-only-session')
    mod = importlib.import_module(f'plugins.trade.{surface}.app')
    cls = {'webtrade':'WebTradeService', 'trademenu':'TradeMenuService','webtrade2':'WebTrade2Service'}[surface]
    kw = dict(service=getattr(mod, cls)(desk=ipc, session_secret='only-test'))
    if surface == 'webtrade2':
        kw['config'] = mod.WebTrade2Config(password='synthetic-only', session_secret='test', dry_run=False,
            write_enabled=True, ladder_enabled=True, live_accounts=f'{exchange}:A1', live_operations='cancel_order_group,ladder')
    http = TestClient(mod.create_app(**kw))
    assert http.post('/login', data={'password':'synthetic-only'}, follow_redirects=False).status_code == 303
    http.headers['X-CSRF-Token'] = http.cookies[surface+'_csrf']
    return http


class Recording:
    def __init__(self): self.calls = []
    def capabilities(self): return ['cancel_order_group','ladder']
    def list_accounts(self): return ['A1']
    def execute(self, req):
        self.calls.append(dict(req))
        return make_success(req['operation'],req['exchange'],req['account'])


@pytest.mark.parametrize('surface', ['webtrade','trademenu','webtrade2'])
@pytest.mark.parametrize('exchange', ['pacifica','mexc','apex'])
def test_exact_cancel_never_degrades_to_group(tmp_path, monkeypatch, surface, exchange):
    agent = Recording()
    with socket_desk(tmp_path, monkeypatch, {exchange:agent}) as (ipc,desk):
        http = web(surface,ipc,monkeypatch,exchange)
        fields = dict(exchange=exchange, account='A1', symbol='ETH', side='buy')
        route = '/api/orders/cancel_group'
        result = http.post(route,json=dict(fields,order_ids=['29'])).json()
        assert not result['success'] and result['error']['code'] == 'EXACT_CANCEL_UNSUPPORTED', result
        for path, payload in [('/api/orders/cancel_exact',fields),
                              (route, dict(fields,order_id='29'))]:
            result = http.post(path,json=payload).json()
            assert not result.get('success') and result.get('error',{}).get('code') == 'INVALID_TARGET', result
        req = dict(fields,operation='cancel_order_group',order_ids=['29'])
        with pytest.raises(RuntimeError, match='invalid request'):
            ipc.register_preview(dict(req, desk='perp',operation_id='raw'))
        assert desk.execute(req).error.code == 'EXACT_CANCEL_UNSUPPORTED'
        assert not agent.calls
        group = http.post(route,json=fields).json()
        assert group['success'] and 'order_ids' not in group['request'], group


@pytest.mark.parametrize('scope', ['open_orders','all_orders'])
def test_spot_history_matches_native_coin_or_raises(tmp_path, monkeypatch, scope):
    from plugins.trade.tests.test_hyperliquid_spot_agent import ALIAS_META, spot
    monkeypatch.setattr(spot, '_lookup_credentials', lambda _: ('wallet',None))
    monkeypatch.setattr(spot, '_fetch_spot_meta', lambda: ALIAS_META)
    rows = [dict(coin=coin,side='B',limitPx='80',sz='1',origSz='1',oid=i)
            for i,coin in enumerate(['@156','@142','SOL'],1)]
    payload = rows if scope == 'open_orders' else [dict(order=r,status='filled',statusTimestamp=42) for r in rows]
    monkeypatch.setattr(spot, '_post_info', lambda q: payload)
    with socket_desk(tmp_path, monkeypatch, {'hyperliquid':spot}, spot=True) as (ipc,_):
        def fetch(): return ipc.reconcile_orders('hyperliquid','A1','SOLUSDC',scope)
        assert [r['native_coin'] for r in fetch()] == ['@156']
        payload = {'error':'unavailable'}
        with pytest.raises(ValueError): fetch()
        payload = {'status':'err','orders':[]}
        with pytest.raises(ValueError): fetch()
        payload = []
        assert fetch() == []


@pytest.mark.parametrize('change', ['display','encoding','children','precision','routing','unavailable'])
def test_spot_ladder_confirm_resolves_material_fields(tmp_path, monkeypatch, change):
    from copy import deepcopy
    from plugins.trade.tests.test_hyperliquid_spot_agent import ALIAS_META, spot
    from plugins.trade.tradespot_wizard import TradeSpotWizard
    meta = deepcopy(ALIAS_META)
    monkeypatch.setattr(spot, '_fetch_spot_meta', lambda: meta)
    monkeypatch.setattr(spot, '_lookup_credentials', lambda _: ('wallet',None))
    monkeypatch.setattr(spot, '_fetch_spot_balances', lambda _: [dict(coin='USOL',total='100',hold='0')])
    writes = []
    execute = spot.execute
    def recording(req):
        if req['operation'] == 'ladder':
            writes.append(req)
            return make_success('ladder','hyperliquid','A1', data={'accepted_count':2})
        result = execute(req)
        if req['operation'] == 'plan_ladder' and after_preview and change in ('children','encoding'):
            child = result.data['plan']['children'][0]
            child['size'] = '1.01' if change == 'children' else '1.000'
        return result
    after_preview = False
    monkeypatch.setattr(spot, 'execute', recording)
    with socket_desk(tmp_path, monkeypatch, {'hyperliquid':spot}, spot=True) as (ipc,_):
        listing = ipc.execute(dict(operation='list_instruments',exchange='hyperliquid',account='A1',query='SOL'))
        wizard = TradeSpotWizard(spotdesk=ipc)
        key = ('test',)
        state = wizard._state_for(key)
        state.state, state.exchange, state.account = 'ladder_distribution','hyperliquid','A1'
        state.selected_instrument = listing.data['instruments'][0]
        state.ladder_side,state.ladder_total_qty,state.ladder_start_price,state.ladder_end_price,state.ladder_order_count = 'SELL','2','80','81',2
        preview = wizard.handle_callback(key, 'distribution:uniform')
        assert preview.state == 'ladder_preview', preview.text
        after_preview = True
        if change == 'display': state.selected_instrument['description'] = 'updated listing'
        if change == 'precision': meta['tokens'][0]['szDecimals'] = 2
        if change == 'routing': meta['universe'][0].update(index=157, name='@157')
        if change == 'unavailable': meta.clear()
        result = wizard.handle_callback(key, preview.buttons[0][0]['callback_data'])
        assert bool(writes) == (change in ('display','encoding')), result.text
        if writes:
            assert writes[0]['children'][0]['symbol'] == '@156'
            assert [r['quantity'] for r in writes[0]['children']] == ['1','1']


@pytest.mark.parametrize('surface',['webtrade','trademenu','webtrade2'])
@pytest.mark.parametrize('drift',[False,True])
def test_final_perp_children_match_before_first_bulk(tmp_path, monkeypatch, surface, drift):
    from decimal import Decimal
    from types import SimpleNamespace
    from plugins.trade.agents import x_hyperliquid_agent as agent
    market = {'name':'ETH','szDecimals':2}
    def info(q):
        if q['type'] == 'metaAndAssetCtxs': return [{'universe':[market]},[{'markPx':'80.00'}]]
        if q['type'] == 'perpDexs': return [None]
        raise AssertionError(q)
    monkeypatch.setattr(agent, '_post_info', info)
    monkeypatch.setattr(agent, '_perp_dex_names_cache',None)
    monkeypatch.setattr(agent, '_perp_market_candidates_cache',None)
    monkeypatch.setattr(agent,'list_accounts',lambda:['A1'])
    monkeypatch.setattr(agent,'_lookup_credentials',lambda _:('wallet',None))
    writes = []
    def bulk(chunk):
        writes.extend(chunk)
        return {'status':'ok','response':{'type':'order','data':{'statuses':[{'error':'fixture stop'} for _ in chunk]}}}
    monkeypatch.setattr(agent,'_build_exchange_client',lambda account:(SimpleNamespace(bulk_orders=bulk),'wallet',None))
    with socket_desk(tmp_path,monkeypatch,{'hyperliquid':agent}) as (ipc,_):
        http = web(surface,ipc,monkeypatch,'hyperliquid')
        fields = dict(exchange='hyperliquid',account='A1',symbol='ETH',side='sell',distribution='uniform',
                      order_count=2,total_size='2.24',start_price='80',end_price='81')
        plan = http.post('/api/trade/preview_ladder',json=fields).json()
        assert plan['success'], plan
        if drift:
            market['szDecimals'] = 1
            monkeypatch.setattr(agent, '_perp_market_candidates_cache',None)
        result = http.post('/api/trade/execute',json={'preview_id':plan['preview_id']}).json()
        if drift:
            assert not writes, writes
            assert result['error']['code'] == 'LADDER_PREVIEW_CHANGED', result
        else:
            actual = [(r['coin'],r['is_buy'],Decimal(str(r['limit_px'])),Decimal(str(r['sz']))) for r in writes]
            assert actual == [('ETH',False,Decimal(r['price']),Decimal(r['size'])) for r in plan['children']], result


def test_unknown_ladder_adapter_cannot_claim_exact_children(tmp_path,monkeypatch):
    with socket_desk(tmp_path,monkeypatch,{'pacifica':Recording()}) as (ipc,desk):
        http = web('webtrade2',ipc,monkeypatch,'pacifica')
        plan = http.post('/api/trade/preview_ladder',json=dict(exchange='pacifica',account='A1',symbol='ETH',side='sell',
                  distribution='uniform',order_count=2,total_size='2.24',start_price='80',end_price='81')).json()
        assert not plan['success'] and plan['error']['code'] == 'EXACT_LADDER_UNSUPPORTED', plan
        req = dict(exchange='pacifica',account='A1',operation='ladder',preview_children=[{'price':'80','size':'1'}])
        assert desk.execute(req).error.code == 'EXACT_LADDER_UNSUPPORTED'


@pytest.mark.parametrize('exchange',['pacifica','mexc'])
def test_only_authorized_group_reaches_native_cancel_selector(tmp_path,monkeypatch,exchange):
    agent = importlib.import_module(f'plugins.trade.agents.x_{exchange}_agent')
    monkeypatch.setattr(agent, 'list_accounts',lambda:['A1'])
    monkeypatch.setattr(agent, '_lookup_credentials',lambda _:dict(account='A1',address='synthetic'))
    cancelled = []
    if exchange == 'pacifica':
        rows = [dict(order_id=i,symbol='ETH',side=side,order_type='limit',initial_amount='1')
                for i,side in [(101,'bid'),(102,'bid'),(103,'ask')]]
        monkeypatch.setattr(agent,'_canonical_market_symbol',lambda _: 'ETH')
        monkeypatch.setattr(agent,'_get_open_orders',lambda _: [r for r in rows if r['order_id'] not in cancelled])
        def cancel(_,symbol,oid):
            assert symbol == 'ETH'
            cancelled.append(oid)
            return True,''
        monkeypatch.setattr(agent,'_signed_cancel_order', cancel)
    else:
        rows = [dict(orderId=str(i),symbol='ETH_USDT',side=side) for i,side in [(101,1),(102,1),(103,3)]]
        monkeypatch.setattr(agent,'_resolve_meta',lambda *_:dict(symbol='ETH_USDT',base='ETH'))
        monkeypatch.setattr(agent,'_fetch_open_order_rows',lambda _,s: [r for r in rows if int(r['orderId']) not in cancelled])
        def cancel(_,method,path,body):
            assert (method,path) == ('POST','/api/v1/private/order/cancel')
            cancelled.extend(map(int,body))
            return {'success':True,'code':0}
        monkeypatch.setattr(agent,'_contract_request', cancel)
    with socket_desk(tmp_path,monkeypatch,{exchange:agent}) as (ipc,_):
        http = web('webtrade2',ipc,monkeypatch,exchange)
        fields = dict(exchange=exchange,account='A1',symbol='ETH',side='buy')
        exact = http.post('/api/orders/cancel_exact',json=dict(fields,order_ids=['101'])).json()
        assert exact['error']['code'] == 'EXACT_CANCEL_UNSUPPORTED' and not cancelled
        protection = http.post('/api/orders/cancel_group',json=dict(fields,order_type='stop_loss')).json()
        assert not protection['success'] and not cancelled, protection
        group = http.post('/api/orders/cancel_group',json=fields).json()
        assert group['success'],group
        result = http.post('/api/trade/execute',json={'preview_id':group['preview_id']}).json()
        assert sorted(cancelled) == [101,102],result


def test_telegram_refuses_unavailable_exact_selection_before_registration():
    from dataclasses import replace
    from plugins.trade.tests.test_cancel_group_result_screen import _group, _positions_response, SequenceDesk
    from plugins.trade.wizard import TradeWizard
    desk = SequenceDesk([replace(_positions_response(), order_groups=[replace(_group(), order_ids=['101','102'])])])
    registered = []
    desk.register_preview = registered.append
    wizard = TradeWizard(tradedesk=desk)
    key = ('cancel-scope',)
    state = wizard._state_for(key)
    state.exchange,state.account,state.state = 'pacifica','A1','cancel_orders'
    screen = wizard.handle_callback(key,'cancel_group:HYPE:sell')
    assert not registered and 'exact' in screen.text.lower()


@pytest.mark.parametrize(('op','selector'),[('cancel_order',{'order_id':'101'}),
    ('cancel_order_group',{'order_index':101}),('cancel_orders',{'tickets':['101']}),
    ('cancel_order_group',{'client_order_indices':[101]})])
def test_raw_unreviewed_selector_cannot_be_ignored(tmp_path,monkeypatch,op,selector):
    agent = Recording()
    with socket_desk(tmp_path,monkeypatch,{'pacifica':agent}) as (ipc,desk):
        fields = dict(operation=op,exchange='pacifica',account='A1',symbol='ETH',side='buy',**selector)
        assert desk.execute(fields).error.code == 'EXACT_CANCEL_UNSUPPORTED'
        with pytest.raises(RuntimeError): ipc.register_preview(dict(fields,desk='perp',operation_id='raw'))
        assert not agent.calls


def test_exact_listing_cancels_only_selected_hyperliquid_oid(tmp_path,monkeypatch):
    from types import SimpleNamespace
    from plugins.trade.agents import x_hyperliquid_agent as agent
    writes = []
    def info(q):
        if q['type'] == 'perpDexs': return [None]
        if q['type'] == 'metaAndAssetCtxs': return [{'universe':[{'name':'ETH','szDecimals':2}]},[{'markPx':'80'}]]
        assert q['type'] == 'frontendOpenOrders'
        return [dict(coin='ETH',side='B',limitPx='80',sz='1',origSz='1',oid=i,orderType='Limit')
                for i in (101,102) if i not in writes]
    def bulk(rows):
        writes.extend(row['oid'] for row in rows)
        return {'status':'ok','response':{'type':'cancel','data':{'statuses':['success']}}}
    monkeypatch.setattr(agent,'_post_info',info)
    monkeypatch.setattr(agent,'_perp_dex_names_cache',None)
    monkeypatch.setattr(agent,'_perp_market_candidates_cache',None)
    monkeypatch.setattr(agent,'list_accounts',lambda:['A1'])
    monkeypatch.setattr(agent,'_build_exchange_client',lambda _:(SimpleNamespace(bulk_cancel=bulk),'wallet',None))
    with socket_desk(tmp_path,monkeypatch,{'hyperliquid':agent}) as (ipc,_):
        http = web('webtrade2',ipc,monkeypatch,'hyperliquid')
        fields = dict(exchange='hyperliquid',account='A1',symbol='ETH',side='buy')
        for bad in ([True],['101','garbage'],['00101'],['9'*5000],[],[101,'101']):
            assert not http.post('/api/orders/cancel_exact',json=dict(fields,order_ids=bad)).json()['success']
        preview = http.post('/api/orders/cancel_exact',json=dict(fields,order_ids=['101'])).json()
        assert preview['success'] and not writes
        result = http.post('/api/trade/execute',json={'preview_id':preview['preview_id']}).json()
        assert result['success'] and writes == [101],result



def test_mexc_exchangeinfo_filters_bound_not_picker_row(tmp_path,monkeypatch):
    from plugins.trade.agents import x_mexc_agent_spot as agent
    from plugins.trade.tradespot_wizard import TradeSpotWizard
    row = dict(symbol='SOLUSDC',baseAsset='SOL',quoteAsset='USDC',status='1',isSpotTradingAllowed=True,
               orderTypes=['LIMIT'], filters=[dict(filterType='LOT_SIZE',stepSize='0.010',minQty='0.01',maxQty='100'),
                                               dict(filterType='PRICE_FILTER',tickSize='0.01')])
    monkeypatch.setattr(agent,'_exchange_info',lambda:dict(symbols=[row],by_symbol={'SOLUSDC':row}))
    monkeypatch.setattr(agent,'_lookup_credentials',lambda _:dict(account='A1'))
    monkeypatch.setattr(agent,'_self_symbols',lambda _:({'SOLUSDC'},None))
    def get(_,method,path):
        assert (method,path) == ('GET','/api/v3/account')
        return {'balances':[{'asset':'SOL','free':'10','locked':'0'}]}
    monkeypatch.setattr(agent,'_signed_request',get)
    original,writes = agent.execute,[]
    def execute(req):
        if req['operation'] != 'ladder': return original(req)
        writes.append(req)
        return make_success('ladder','mexc','A1')
    monkeypatch.setattr(agent,'execute',execute)
    with socket_desk(tmp_path,monkeypatch,{'mexc':agent},spot=True) as (ipc,_):
        wizard = TradeSpotWizard(spotdesk=ipc)
        key = ('spot',)
        state = wizard._state_for(key)
        state.state,state.exchange,state.account = 'ladder_distribution','mexc','A1'
        listing = ipc.execute(dict(operation='list_instruments',exchange='mexc',account='A1'))
        state.selected_instrument = listing.data['instruments'][0]
        state.ladder_side,state.ladder_total_qty,state.ladder_start_price,state.ladder_end_price,state.ladder_order_count = 'SELL','2','80','81',2
        preview = wizard.handle_callback(key,'distribution:uniform')
        assert preview.state == 'ladder_preview',preview.text
        row['filters'][0]['stepSize'] = '0.0100'
        result = wizard.handle_callback(key,preview.buttons[0][0]['callback_data'])
        assert len(writes) == 1,result.text
        assert all(c['symbol']=='SOLUSDC' and c['instrument']['size_step']=='0.01' for c in writes[0]['children'])
