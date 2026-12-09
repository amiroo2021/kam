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

`SocketTradeClient` is used only when `TRADE_BACKEND_SOCKET` and `TRADE_BACKEND_TOKEN` are both set. A missing token does not fall back to a second live engine. The default path returns the existing desk object, so current frontend identity is unchanged.

Socket writes require `confirmed`. Existing confirm handlers set that flag. There is no second user prompt. The backend records the existing `on_progress` payloads. A reconnecting client reads them with `status`. A repeated operation id with a different payload is rejected. A corrupt journal line blocks ownership release.

`TRADE_EXECUTION_OWNER_FILE` makes legacy desk writes fail closed while the backend is the owner. Reads still work. The backend supplies the owner token internally. Direct agent calls in tests are not a production write path.

## Ownership

One process holds `owner.lock`. A repeated `operation_id` is not executed again. A dropped client queries that id. A journal line left `running` becomes `ambiguous` on the next start and is not resubmitted. `release_ownership` refuses while any operation is running or ambiguous.

## Cutover, not done

1. Start `TradeBackend` on a `0600` Unix socket outside Telegram and WebTrade.
2. Confirm no running or ambiguous operations.
3. Point one frontend at the socket. Leave the others on the in-process desk only for read-only comparison, never for live writes to the same account.
4. Move the other frontends only after that frontend is the sole writer.
5. Rollback is the reverse transfer, and only after the same unfinished-operation check.

Do not run two live writers for the same account.
