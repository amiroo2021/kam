"""Regression tests for live Aftermath ladder progress reporting."""

from plugins.trade import wizard
from plugins.trade.agents import x_aftermath_agent as aftermath


def test_progress_text_renders_batch_accounting_and_elapsed_time():
    text = wizard._aftermath_ladder_progress_text({
        "placed": 20,
        "total": 50,
        "confirmed_volume": "0.43999",
        "quantized_total_volume": "1.099976",
        "batch": 2,
        "total_batches": 5,
        "child_start": 11,
        "child_end": 20,
        "unknown": 0,
        "failed": 0,
        "unsubmitted": 30,
        "status": "verifying",
        "elapsed_seconds": 12.4,
        "symbol": "BTC",
    })
    assert "20/50" in text
    assert "40%" in text
    assert "████" in text
    assert "0.43999 BTC" in text
    assert "Batch: 2/5" in text
    assert "Children: 11–20" in text
    assert "Unknown: 0" in text
    assert "Failed: 0" in text
    assert "Unsubmitted: 30" in text
    assert "Status: verifying" in text
    assert "Elapsed: 12s" in text


def test_progress_text_defaults_to_requested_total_and_quantized_volume():
    text = wizard._aftermath_ladder_progress_text({
        "placed": 0,
        "total": 50,
        "confirmed_volume": "0",
        "quantized_total_volume": "1.099976",
    })
    assert "Placing ladder: 0/50" in text
    assert "Confirmed volume: 0 BTC" in text
    assert "Target volume: 1.099976 BTC" in text


def test_progress_callback_failure_is_isolated_from_execution():
    def broken_callback(_payload):
        raise RuntimeError("Telegram edit failed")

    aftermath._aftermath_ladder_emit_progress(broken_callback, placed=10, total=50)


def test_telegram_progress_edit_failure_is_swallowed():
    class BrokenQuery:
        async def edit_message_text(self, **_kwargs):
            raise RuntimeError("Telegram edit rate limit")

    import asyncio
    asyncio.run(wizard._edit_query_text(BrokenQuery(), "progress"))
