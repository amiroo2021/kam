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

The confirmation fingerprint binds the request the confirm handler sealed. It covers exchange, account, operation, instrument, side, ticket, price, quantity, ladder fields and TP/SL fields when those fields are present. It is not independent proof that a person clicked confirm. A process that can read the mode `0600` token can compute a matching fingerprint. The user-facing confirm remains the existing preview button. Do not add a second prompt.

A confirm preview stores `operation_id` before execution. A repeated click reuses that id and fingerprint. A new preview, including an identical order after the previous one completed, gets a new id. Changing the preview fields invalidates the old id and does not execute it.

`TradeBackend.start()` is read-only. It does not write the owner file. `acquire_execution()` takes live-write authority and refuses while a legacy write holds the transition lock. An old in-process desk still checks that file on every write, so a missing socket setting does not bypass it.

The existing Telegram pump is unchanged. `SocketTradeClient` feeds remote `on_progress` payloads into that callback, so the current formatter and Aftermath verification label are preserved. WebTrade and WebTrade2 read the same operation with `operation_progress`.

`TRADE_BACKEND_SOCKET` without a valid owner file fails closed. A dead owner pid stays blocked. `stop()` does not hand writes back to the legacy desks. `transfer_to_legacy` clears the owner file only after unfinished operations are reconciled. Ambiguous operations are resolved by a read-only verifier or left for the operator. They are never resubmitted.

`TRADE_EXECUTION_OWNER_FILE` makes legacy desk writes fail closed while the backend is the owner. Reads still work. The backend supplies the owner token internally. Direct agent calls in tests are not a production write path.

## Ownership

One process holds `owner.lock`. A repeated `operation_id` is not executed again. A dropped client queries that id. A journal line left `running` becomes `ambiguous` on the next start and is not resubmitted. `release_ownership` refuses while any operation is running or ambiguous.

## Cutover, not installed

These commands are the procedure. They have not been run against production.

Read-only startup. Does not take write authority:

```
mkdir -p /run/hermes
install -m 0700 -d /run/hermes
# unit ExecStart runs TradeBackend.start() only
# Environment=TRADE_EXECUTION_OWNER_FILE=/run/hermes/trade-owner.json
# socket /run/hermes/trade.sock mode 0600
# token /run/hermes/trade.token mode 0600
```

Do not call `acquire_execution()` in this stage. Legacy desks remain the writers. Compare reads only.

Execution ownership. Refuse if any journal row is still `running` or `ambiguous`. Refuse if a legacy write holds `trade-owner.json.legacy.lock`. Then call `acquire_execution()`. After that, in-process desk writes fail closed even if `TRADE_BACKEND_SOCKET` is unset.

Frontend migration. Set both variables together and restart only that frontend:

```
TRADE_BACKEND_SOCKET=/run/hermes/trade.sock
TRADE_BACKEND_TOKEN=/run/hermes/trade.token
```

Move one frontend first. Leave the others able to read. A missing token raises. It does not fall back to a local live write.

Live execution authorization is the existing confirm button on a migrated frontend. The backend rejects an unsealed write.

Rollback. Stop new writes. Reconcile unfinished operations. `transfer_to_legacy` raises while any operation is `running` or `ambiguous` and does not clear the owner file in that case. Only after that check, unset the two socket variables and restart the frontends onto the in-process desk.

Do not run two live writers for the same account.
