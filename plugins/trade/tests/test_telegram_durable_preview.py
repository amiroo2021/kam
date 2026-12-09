"""Telegram retains the original keyboard even if its frontend loses the result."""
import asyncio
import sys
from types import SimpleNamespace as NS

from plugins.trade import wizard
from plugins.trade.tests.test_operation_identity import _start_enabled
from plugins.trade.tests.test_unified_trade_backend import Desk
from plugins.trade.trade_client import SocketTradeClient


class Message:
    def __init__(self, user=71, mid=51):
        self.from_user = NS(id=user, is_bot=user == 12)
        self.chat = NS(id=-21)
        self.message_id = mid
        self.text = '10'
        self.reply_markup = None

    async def reply_text(self, text):
        self.sent = Message(12, 52)
        return self.sent

    async def edit_text(self, text, reply_markup):
        self.text, self.reply_markup = text, reply_markup


class Query:
    def __init__(self, message):
        self.message = message
        self.from_user = NS(id=71)
        self.notices = []
        self.edits = 0

    def get_bot(self): return NS(id=12)

    async def answer(self, text=None, **kw): self.notices.append(text)

    async def edit_message_text(self, **kw):
        self.edits += 1
        raise asyncio.CancelledError  # failed Telegram edit


def keyboard(monkeypatch):
    monkeypatch.setitem(sys.modules, 'plugins.platforms.telegram.adapter', NS(
        InlineKeyboardButton=lambda text, callback_data: NS(text=text, callback_data=callback_data),
        InlineKeyboardMarkup=lambda rows: NS(inline_keyboard=rows)))


def test_original_preview_survives_lost_result_and_fresh_wizard(tmp_path, monkeypatch):
    import pytest
    import threading
    keyboard(monkeypatch)
    admitted, release = threading.Event(), threading.Event()
    class BlockingDesk(Desk):
        def execute(self, request):
            admitted.set()
            assert release.wait(5)
            return super().execute(request)
    desk = BlockingDesk()
    backend = _start_enabled(desk, tmp_path, monkeypatch)
    try:
        client = SocketTradeClient(backend.socket_path, backend.token_path)
        wiz = wizard.TradeWizard(tradedesk=client)
        monkeypatch.setattr(wizard, '_WIZARD', wiz)
        msg = Message()
        state = wiz._state_for(('-21', ('user', 71)))
        state.exchange, state.account, state.symbol = 'demo', 'a1', 'BTC'
        state.state = 'awaiting_price'
        state.order = dict(symbol='BTC', side='buy', order_type='limit', volume='1')
        adapter = NS(send_inline_keyboard=lambda **kw: asyncio.sleep(0))
        assert asyncio.run(wizard.handle_trade_text(adapter, msg))
        preview = getattr(msg, 'sent', None)
        assert preview is not None, 'expected a message-bound durable preview'
        buttons = [b.callback_data for row in preview.reply_markup.inline_keyboard for b in row]
        check = next(data for data in buttons if data.startswith('trade:receipt:'))
        confirm = next(data for data in buttons if data.startswith('trade:confirm:'))
        query = Query(preview)
        def tap(data): asyncio.run(wizard.handle_trade_callback(adapter, query, data))
        tap(check)
        assert 'NOT_ADMITTED' in query.notices[-1]
        query.from_user.id += 1
        tap(confirm)
        tap('trade:back')  # cannot navigate away / invalidate somebody else's preview
        assert state.state == 'new_order_confirm'
        assert not desk.calls
        query.from_user.id -= 1
        # Spoofing a different callback namespace cannot replace this keyboard.
        from plugins.trade import tradespot_wizard as spot
        monkeypatch.setattr(spot, '_WIZARD', spot.TradeSpotWizard(spotdesk=client))
        asyncio.run(spot.handle_tradespot_callback(adapter, query, 'tradespot:back'))
        assert query.edits == 0
        async def lose_frontend():
            submit = asyncio.create_task(wizard.handle_trade_callback(adapter, query, confirm))
            try:
                assert await asyncio.to_thread(admitted.wait, 2)
                submit.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await submit
                assert query.edits == 0
                successor = SocketTradeClient(backend.socket_path, backend.token_path)
                monkeypatch.setattr(wizard, '_WIZARD', wizard.TradeWizard(tradedesk=successor))
                await wizard.handle_trade_callback(adapter, query, check)
                assert 'PENDING' in query.notices[-1] and query.edits == 0
            finally:
                release.set()
        asyncio.run(lose_frontend())
        assert len(desk.calls) == 1
        assert not {'principal', 'message_id', 'chat_id', 'user_id'}.intersection(desk.calls[0])
        recovered = SocketTradeClient(backend.socket_path, backend.token_path)
        monkeypatch.setattr(wizard, '_WIZARD', wizard.TradeWizard(tradedesk=recovered))
        observed = []
        original = recovered._roundtrip
        def rpc(msg):
            observed.append((msg['method'], msg['operation_id']))
            return original(msg)
        monkeypatch.setattr(recovered, '_roundtrip', rpc)
        for obj, key, bad in [(query.from_user, 'id', 404), (preview.chat, 'id', -999),
                              (preview, 'message_id', 123), (preview, 'forward_origin', object()),
                              (preview.from_user, 'id', 13)]:
            with monkeypatch.context() as mp:
                mp.setattr(obj, key, bad, raising=False)
                tap(check)
                tap(confirm)
        assert not observed
        tap(confirm)  # old write button is now read-only
        tap(check)
        assert 'COMPLETE' in query.notices[-1]
        assert observed == [('status', confirm.split(':')[-1])] * 2
        assert len(desk.calls) == 1
    finally:
        backend.stop()

class EditingQuery(Query):
    def __init__(self, message):
        super().__init__(message)
        self.frames = []

    async def edit_message_text(self, **kw):
        await self.message.edit_text(**kw)
        self.frames.append((kw['text'], button_data(self.message)))


def button_data(msg):
    return [b.callback_data for row in msg.reply_markup.inline_keyboard for b in row]


def test_aggregate_children_on_preview_and_every_progress_edit(tmp_path, monkeypatch):
    from plugins.trade.tests.test_summative_protection_flow import TestProtectionFlow
    keyboard(monkeypatch)
    flow = TestProtectionFlow()
    flow.setUp()
    flow.key = ('-21', ('user', 71))
    flow.wizard.open(flow.key)
    flow._enter_instrument()
    for cb in ['sr:atp', 'sr:prot:dir:sell', 'sr:prot:price:continue']:
        flow.wizard.handle_callback(flow.key, cb)
    flow.wizard.handle_text(flow.key, '500.17')
    flow.wizard.handle_callback(flow.key, 'sr:prot:acct:all')
    from plugins.trade.desk_reads import PerpReads
    flow.desk.plan_protection = PerpReads().plan_protection
    backend = _start_enabled(flow.desk, tmp_path, monkeypatch)
    try:
        client = SocketTradeClient(backend.socket_path, backend.token_path)
        flow.wizard._desk = client
        monkeypatch.setattr(wizard, '_WIZARD', flow.wizard)
        msg = Message(12)
        q = EditingQuery(msg)
        async def drive():
            async def tap(data): await wizard.handle_trade_callback(None, q, data)
            await tap('trade:sr:prot:preview')
            confirm = next(b for b in button_data(msg) if b.startswith('trade:sr:prot:confirm:'))
            checks = {b for b in button_data(msg) if b.startswith('trade:receipt:')}
            assert len(checks) == 2
            for b in checks:
                await tap(b)
                assert 'NOT_ADMITTED' in q.notices[-1]
            await tap(confirm)
            # First edit precedes worker launch; progress and result retain the same IDs.
            assert checks == set(q.frames[1][1])
            for _ in range(300):
                if not flow.wizard._state_for(flow.key).report['protection_in_flight']:
                    break
                await asyncio.sleep(.01)
            assert len(flow.desk.writes) == 2
            assert all(checks.issubset(buttons) for _, buttons in q.frames)
            monkeypatch.setattr(wizard, '_WIZARD', wizard.TradeWizard(tradedesk=client))
            for b in checks:
                await tap(b)
                assert 'COMPLETE' in q.notices[-1]
            assert len(flow.desk.writes) == 2
        asyncio.run(drive())
    finally:
        backend.stop()


def test_spot_cancel_original_preview_and_restarted_status(tmp_path, monkeypatch):
    import pytest
    from plugins.trade import tradespot_wizard as spot
    from plugins.trade.tests.test_tradespot_wizard import TradeSpotMexcCancelOrdersTests, _spot_open, _callbacks
    keyboard(monkeypatch)
    flow = TradeSpotMexcCancelOrdersTests()
    flow.setUp()
    flow.key = ('-21', ('user', 71))
    flow.desk.open_orders = [_spot_open('1', 'SOLUSDC', 'SOL/USDC', 'BUY', '1', '3')]
    group = next(cb for cb in _callbacks(flow._open_cancel()) if cb.startswith('cg:'))
    backend = _start_enabled(Desk(), tmp_path, monkeypatch)
    backend.spot = flow.desk
    try:
        client = SocketTradeClient(backend.socket_path, backend.token_path, desk='spot')
        flow.wizard._desk = client
        monkeypatch.setattr(spot, '_WIZARD', flow.wizard)
        msg = Message(12)
        q = EditingQuery(msg)
        asyncio.run(spot.handle_tradespot_callback(None, q, 'tradespot:' + group))
        buttons = button_data(msg)
        confirm = next(b for b in buttons if b.startswith('tradespot:cx:'))
        check = next(b for b in buttons if b.startswith('tradespot:receipt:'))
        assert len(check.encode()) <= 64
        q = Query(msg)
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(spot.handle_tradespot_callback(None, q, confirm))
        monkeypatch.setattr(spot, '_WIZARD', spot.TradeSpotWizard(spotdesk=client))
        for b in [confirm, check]:
            asyncio.run(spot.handle_tradespot_callback(None, q, b))
            assert 'COMPLETE' in q.notices[-1]
        assert len([r for r in flow.desk.requests if r['operation'] == 'cancel_orders']) == 1
    finally:
        backend.stop()


def test_status_never_claims_acceptance_from_missing_or_mismatched_receipt():
    from plugins.trade.confirmation import read_receipt
    for row in [None, {'ok': False, 'state': 'complete'},
                {'ok': True, 'state': 'complete', 'operation_id': 'someone-else'}]:
        result = read_receipt(NS(status=lambda ident: row), 'original')
        assert not result['success'] and result['status'] == 'UNKNOWN'


def test_resume_ladder_pending_and_progress_keep_original_status(tmp_path, monkeypatch):
    import threading
    keyboard(monkeypatch)
    entered, release = threading.Event(), threading.Event()
    class Ladder(Desk):
        def execute(self, request):
            request['on_progress'](dict(status='submitting', phase='submitted', placed=1, total=2))
            entered.set()
            assert release.wait(5)
            return super().execute(request)
    desk = Ladder()
    backend = _start_enabled(desk, tmp_path, monkeypatch)
    try:
        client = SocketTradeClient(backend.socket_path, backend.token_path)
        wiz = wizard.TradeWizard(tradedesk=client)
        monkeypatch.setattr(wizard, '_WIZARD', wiz)
        monkeypatch.setattr(wizard, '_CANCEL_PROGRESS_MIN_INTERVAL_S', .01)
        state = wiz._state_for(('-21', ('user', 71)))
        state.state, state.exchange, state.account = 'action', 'aftermath', 'synthetic'
        state.ladder.update(symbol='BTC', order_count=2, execution_id='original',
                            incomplete=dict(failed_order_count=1, child_states=[{'state':'failed'}]))
        msg = Message(12)
        q = EditingQuery(msg)
        async def drive():
            async def tap(data): await wizard.handle_trade_callback(None, q, data)
            await tap('trade:resume')
            confirm = next(b for b in button_data(msg) if b.startswith('trade:resume_confirm:'))
            check = next(b for b in button_data(msg) if b.startswith('trade:receipt:'))
            await tap(confirm)
            try:
                assert await asyncio.to_thread(entered.wait, 2)
                await tap(check)
                assert 'PENDING' in q.notices[-1]
                assert q.frames[1][1] == [check]
            finally:
                release.set()
            for _ in range(300):
                if not state.ladder.get('in_flight'):
                    break
                await asyncio.sleep(.01)
            assert all(check in buttons for _, buttons in q.frames)
            assert desk.calls[0]['resume'] and len(desk.calls) == 1
        asyncio.run(drive())
    finally:
        release.set()
        backend.stop()
