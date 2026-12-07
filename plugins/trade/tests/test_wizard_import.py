from __future__ import annotations

"""Wizard must import on the runtime overlay; missing sibling modules
break Telegram /trade and fall through to the Telegram-only slash stub.
"""

from plugins.trade.wizard import handle_trade_callback, handle_trade_command, handle_trade_text


def test_wizard_entrypoints_import() -> None:
    assert callable(handle_trade_command)
    assert callable(handle_trade_text)
    assert callable(handle_trade_callback)
