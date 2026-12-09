"""Exercise the real wizard dispatcher; only the venue boundary is recorded."""
from plugins.trade.tests.test_operation_identity import _wizard
from plugins.trade.tests.test_unified_trade_backend import Desk


def callback(screen):
    button = screen.buttons[0][0]
    return button['callback_data'].removeprefix('trade:')


def test_older_order_button_cannot_confirm_next_preview():
    desk = Desk()
    wizard = _wizard(desk)
    key = ('chat',)
    first = callback(wizard._render_new_order_confirm(key))
    wizard._state_for(key).order['price'] = '11'
    second = callback(wizard._render_new_order_confirm(key))
    wizard.handle_callback(key, first)
    assert desk.calls == []
    wizard.handle_callback(key, second)
    assert [req['price'] for req in desk.calls] == ['11']


def test_position_close_is_bound_to_the_displayed_ticket():
    desk = Desk()
    wizard = _wizard(desk)
    key = ('chat',)
    state = wizard._state_for(key)
    state.position = {'symbol': 'BTC', 'side': 'long', 'ticket': 'old', 'size': '1'}
    confirm = callback(wizard._render_position_close_confirm(key))
    state.position['ticket'] = 'new'
    wizard.handle_callback(key, confirm)
    assert desk.calls == []


def test_web_management_previews_before_writing_and_retains_receipt():
    from plugins.trade.webtrade.service import WebTradeService
    from plugins.trade.trademenu.service import TradeMenuService
    for service_type in [WebTradeService, TradeMenuService]:
        desk = Desk()
        svc = service_type(desk=desk, session_secret='test-only')
        preview = svc.set_tp('demo', 'a1', 'BTC', '12')
        assert not desk.calls
        assert preview['operation_id']
        result = svc.execute_preview(preview['preview_id'])
        assert result['success']
        replay = svc.execute_preview(preview['preview_id'])
        assert replay['operation_id'] == result['operation_id'] == preview['operation_id']
        assert len(desk.calls) == 1
        assert desk.calls[0]['desk'] == 'perp'


def test_spot_cancel_does_not_expand_to_new_order_ids():
    from plugins.trade.tests.test_tradespot_wizard import TradeSpotMexcCancelOrdersTests, _spot_open, _callbacks
    flow = TradeSpotMexcCancelOrdersTests()
    flow.setUp()
    flow.desk.open_orders = [_spot_open('1', 'SOLUSDC', 'SOL/USDC', 'BUY', '1', '3')]
    group = next(cb for cb in _callbacks(flow._open_cancel()) if cb.startswith('cg:'))
    confirm = callback(flow.wizard.handle_callback(flow.key, group))
    flow.desk.open_orders.append(_spot_open('2', 'SOLUSDC', 'SOL/USDC', 'BUY', '1', '3'))
    result = flow.wizard.handle_callback(flow.key, confirm)
    assert 'changed' in result.text.lower()
    assert not any(req['operation'] == 'cancel_orders' for req in flow.desk.requests)


def test_authenticated_management_timeout_then_readonly_replay_across_frontends(tmp_path, monkeypatch):
    import importlib
    import sys
    import time
    import threading
    from pathlib import Path
    from fastapi.testclient import TestClient
    from plugins.trade import execution_owner, wizard as module
    from plugins.trade.tradedesk import TradeDesk
    from plugins.trade.trade_backend import TradeBackend
    from plugins.trade.trade_client import SocketTradeClient

    assert Path(module.__file__).resolve().parents[2] == Path(__file__).resolve().parents[3]
    class Agent(Desk):
        def list_accounts(self): return ['a1']
        def capabilities(self): return ['set_tp']
        def execute(self, request):
            assert release.wait(5)
            return super().execute(request)

    for key in ['WEB', 'TRADE_WEB']:
        monkeypatch.setenv(key + '_PASSWORD', 'synthetic-only')
        monkeypatch.setenv(key + '_SESSION_SECRET', 'synthetic-only-session')
    monkeypatch.setattr(execution_owner, 'owner_path', lambda: tmp_path / 'owner.json')
    venue, desk = Agent(), TradeDesk()
    desk._loaded, desk._agents = True, {'demo': venue}
    execution_owner.initialize_legacy(tmp_path)
    backend = TradeBackend(desk, tmp_path, fence_check=lambda: True)
    guard = next(m for n, m in sys.modules.items() if n.endswith('conftest') and hasattr(m, '_is_loopback'))
    monkeypatch.setattr(guard, '_is_loopback', lambda addr: addr == str(backend.socket_path))
    backend.start()
    release = threading.Event()
    try:
        backend.acquire_execution()
        backend.enable_live_writes()
        ipc = SocketTradeClient(backend.socket_path, backend.token_path, timeout_s=.15)
        for n, (surface, service) in enumerate([('webtrade','WebTradeService'), ('trademenu','TradeMenuService'),
                                                 ('webtrade2','WebTrade2Service')], 1):
            release.clear()
            app = importlib.import_module(f'plugins.trade.{surface}.app')
            kw = dict(service=getattr(app, service)(desk=ipc, session_secret='local-test'))
            if surface == 'webtrade2':
                kw['config'] = app.WebTrade2Config(password='synthetic-only', session_secret='test',
                        dry_run=False, write_enabled=True, live_accounts='demo:a1', live_operations='set_tp')
            http = TestClient(app.create_app(**kw))
            assert http.post('/login', data={'password':'synthetic-only'}, follow_redirects=False).status_code == 303
            headers = {'X-CSRF-Token': http.cookies[surface + '_csrf']}
            malformed = http.post('/api/orders/cancel_group', headers=headers,
                    json=dict(exchange='demo',account='a1',symbol='BTC',side='buy',order_ids='001'))
            assert malformed.status_code == 400 and malformed.json()['error']['code'] == 'INVALID_TARGET'
            p = http.post('/api/position/set_tp', headers=headers,
                          json=dict(exchange='demo',account='a1',symbol='BTC',price='12',side='buy',tickets=['001','002'])).json()
            assert p['request']['tickets'] == ['001','002']
            assert ipc.status(p['operation_id'])['state'] == 'preview'
            token = {'preview_id':p['preview_id']}
            pending = http.post('/api/trade/execute', headers=headers, json=token)
            assert pending.status_code == 202 and pending.json()['status'] == 'PENDING', pending.text
            release.set()
            until = time.monotonic() + 2
            while ipc.status(p['operation_id'])['state'] == 'running' and time.monotonic() < until:
                time.sleep(.01)
            result = http.post('/api/trade/execute', headers=headers, json=token).json()
            assert result['success'] and result['operation_id'] == p['operation_id'], result
            # Fresh service + plan store + authenticated session, same signing secret.
            # In particular, do not even issue another write RPC to retrieve the receipt.
            kw['service'] = getattr(app, service)(desk=ipc, session_secret='local-test')
            successor = TestClient(app.create_app(**kw))
            assert successor.post('/login', data={'password':'synthetic-only'}, follow_redirects=False).status_code == 303
            methods = []
            roundtrip = ipc._roundtrip
            def observed(msg):
                methods.append(msg['method'])
                return roundtrip(msg)
            with monkeypatch.context() as mp:
                mp.setattr(ipc, '_roundtrip', observed)
                reread = successor.post('/api/trade/execute', json=token,
                                        headers={'X-CSRF-Token':successor.cookies[surface + '_csrf']})
            assert reread.json()['success'], reread.text
            assert 'status' in methods and 'execute' not in methods
            # The trade authorization expires, the journal receipt does not.
            from plugins.trade.webtrade import preview_plans
            from types import SimpleNamespace
            with monkeypatch.context() as mp:
                mp.setattr(preview_plans, 'time', SimpleNamespace(time=lambda: time.time() + 86400))
                mp.setattr(ipc, '_roundtrip', observed)
                methods.clear()
                expired_receipt = successor.post('/api/trade/execute', json=token,
                                            headers={'X-CSRF-Token':successor.cookies[surface + '_csrf']})
                assert expired_receipt.json()['success'] and methods == ['status']
            assert venue.calls[-1]["tickets"] == ["001", "002"]
            assert len(venue.calls) == n
    finally:
        release.set()
        backend.stop()


def test_restarted_legacy_worker_cannot_submit_consumed_signed_preview_again():
    from plugins.trade.webtrade.service import WebTradeService
    desk = Desk()
    a, b = [WebTradeService(desk=desk, session_secret='shared-test') for _ in range(2)]
    preview = a.close_position('demo', 'a1', 'BTC')
    assert a.execute_preview(preview['preview_id'])['success']
    assert not b.execute_preview(preview['preview_id'])['success']
    assert len(desk.calls) == 1


def test_aggregate_buttons_and_child_requests_belong_to_one_preview(monkeypatch):
    import asyncio
    from copy import deepcopy
    from types import SimpleNamespace
    from plugins.trade import wizard as module, summative_protection_ui as ui
    from plugins.trade.summative_protection_exec import build_request, run_protection_job
    from plugins.trade.tests.test_summative_protection_flow import TestProtectionFlow
    flow = TestProtectionFlow()
    flow.setUp()
    registered = []
    flow.desk.register_preview = lambda req: registered.append(req.copy())
    flow._enter_instrument()
    for button in ['sr:atp', 'sr:prot:dir:sell', 'sr:prot:price:continue']:
        flow.wizard.handle_callback(flow.key, button)
    flow.wizard.handle_text(flow.key, '500.17')
    flow.wizard.handle_callback(flow.key, 'sr:prot:acct:all')
    flow.wizard.handle_callback(flow.key, 'sr:prot:preview')
    state = flow.wizard._state_for(flow.key)
    old = state.report[ui.PLAN_KEY].preview_id
    registered.clear()
    screen = flow.wizard.handle_callback(flow.key, 'sr:prot:preview')
    plan = state.report[ui.PLAN_KEY]
    assert old != plan.preview_id and callback(screen).endswith(plan.preview_id)
    monkeypatch.setattr(module, '_WIZARD', flow.wizard)
    notices = []
    async def edit(**kw): notices.append(kw['text'])
    query = SimpleNamespace(edit_message_text=edit)
    asyncio.run(module._dispatch_protection_in_background(None, query, flow.key, old))
    assert 'changed' in notices[-1] and not flow.desk.writes
    restored = deepcopy(plan)
    assert registered == [build_request(restored, t) for t in restored.targets]
    assert len({r['operation_id'] for r in registered}) == 2
    run_protection_job(flow.desk, restored, job_id=restored.preview_id)
    assert {r['operation_id'] for r in registered} == {r['operation_id'] for r in flow.desk.writes}


def test_resume_cannot_use_a_changed_child_state():
    wizard = _wizard(Desk())
    key = ('chat',)
    state = wizard._state_for(key)
    state.exchange = 'aftermath'
    state.ladder.update(execution_id='original', incomplete={'failed_order_count':1, 'child_states':[{'state':'failed'}]})
    confirm = callback(wizard._render_aftermath_resume_confirm(key))
    state.ladder['incomplete']['child_states'][0]['state'] = 'confirmed'
    wizard.handle_callback(key, confirm)
    assert not wizard._desk.calls


def test_perp_web_preview_refuses_spot_before_registration():
    from plugins.trade.webtrade2.phase2 import WebTrade2Phase2Service
    class Paper(Desk):
        def capabilities(self, exchange): return ['new_order']
    svc = WebTrade2Phase2Service(desk=Paper(), write_enabled=True, dry_run=True)
    out = svc.preview_order(exchange='demo', account='a1', symbol='BTC', side='buy',
                            price='10', size='1', market_type='spot')
    assert not out['success'] and out['error']['code'] == 'UNSUPPORTED_MARKET'


def test_readonly_receipt_keeps_partial_progress_while_verification_pending():
    from plugins.trade.confirmation import read_receipt
    class PendingDesk(Desk):
        def status(self, operation_id):
            return {'ok':True, 'state':'pending', 'operation_id':operation_id,
                    'result':{'ladder':{'partial':True,'accepted_child_count':2,'requested_order_count':3}}}
    row = read_receipt(PendingDesk(), 'same')
    assert (row['status'], row['partial'], row['accepted'], row['requested']) == ('PENDING', True, 2, 3)
    assert '2/3' in row['message']


def test_perp_cancel_registers_the_group_native_ids_shown_in_preview():
    from dataclasses import replace
    from plugins.trade.tests.test_cancel_group_result_screen import _group, _positions_response, SequenceDesk
    from plugins.trade.wizard import TradeWizard
    key = ('chat',)
    response = replace(_positions_response(), order_groups=[replace(_group(), order_ids=['old', 'second'])])
    desk = SequenceDesk([response])
    registered = []
    desk.register_preview = registered.append
    wizard = TradeWizard(tradedesk=desk)
    wizard.open(key)
    for choice in ['exchange:hyperliquid', 'account:TRADE', 'action:cancel_orders', 'cancel_group:HYPE:sell']:
        screen = wizard.handle_callback(key, choice)
    assert registered[-1]['order_ids'] == ['old', 'second']
    wizard._state_for(key).cancel['order_ids'].append('new')
    wizard.handle_callback(key, callback(screen))
    assert not any(r['operation'] == 'cancel_order_group' for r in desk.requests)


def test_restarted_telegram_handlers_refuse_unbound_legacy_receipts(monkeypatch):
    import asyncio
    from types import SimpleNamespace as NS
    from plugins.trade import wizard, tradespot_wizard
    import sys
    monkeypatch.setitem(sys.modules, 'plugins.platforms.telegram.adapter',
        NS(InlineKeyboardButton=lambda *args, **kw: kw, InlineKeyboardMarkup=lambda rows: rows))
    ident = 'a' * 32
    class Observation(Desk):
        def status(self, operation_id):
            assert operation_id == ident
            self.calls.append(operation_id)
            return {'ok': True, 'operation_id': ident, 'state':'reconciled_accepted'}
    class Query:
        def __init__(self, data):
            self.message = NS(chat=NS(id='chat'), text='PENDING: operation ' + ident,
                from_user=NS(id=12, is_bot=True), reply_markup=NS(inline_keyboard=[[NS(callback_data=data)]]))
            self.edits = []
        def get_bot(self): return NS(id=12)
        async def answer(self, **kw): pass
        async def edit_message_text(self, **kw): self.edits.append(kw['text'])
    for mod, prefix in [(wizard, 'trade'), (tradespot_wizard, 'tradespot')]:
        desk = Observation()
        wiz = wizard.TradeWizard(tradedesk=desk) if mod is wizard else tradespot_wizard.TradeSpotWizard(spotdesk=desk)
        monkeypatch.setattr(mod, '_WIZARD', wiz)
        handler = getattr(mod, f'handle_{prefix}_callback')
        data = prefix + ':receipt:' + ident
        query = Query(data)
        asyncio.run(handler(None, query, data))
        assert not query.edits and not desk.calls  # no originating principal/message binding
        query = Query(data)
        query.message.from_user.id = 88
        asyncio.run(handler(None, query, data))
        assert not desk.calls
