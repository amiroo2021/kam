# Unified trade backend

Not installed in production. Frontends still call `get_tradedesk()` until an approved cutover.

## Inventory

The three frontends call the same desk methods:

- `list_exchanges`
- `list_accounts`
- `capabilities`
- `ladder_max_orders_per_instrument`
- `execute`
- Spot also uses `plan_ladder`

`InProcessTradeClient` delegates to those methods. `SocketTradeClient` is used only when `TRADE_BACKEND_SOCKET` and `TRADE_BACKEND_TOKEN` are both set. A missing socket does not fall back to a second live engine.

## Ownership

One process holds `owner.lock`. A repeated `operation_id` is not executed again. A dropped client queries that id. A journal line left `running` becomes `ambiguous` on the next start and is not resubmitted. `release_ownership` refuses while any operation is running or ambiguous.

## Cutover, not done

1. Start `TradeBackend` on a `0600` Unix socket outside Telegram and WebTrade.
2. Confirm no running or ambiguous operations.
3. Point one frontend at the socket. Leave the others on the in-process desk only for read-only comparison, never for live writes to the same account.
4. Move the other frontends only after that frontend is the sole writer.
5. Rollback is the reverse transfer, and only after the same unfinished-operation check.

Do not run two live writers for the same account.
