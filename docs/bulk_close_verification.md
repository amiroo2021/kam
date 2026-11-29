# Bulk close verification — reading a close that actually happened

**Status (2026-11-29): FIXED and deployed.** Working commit
`060d7ccc0e2de86dd0b9095c277d4fa9b82b5496` —
`fix(bulk): read the close outcome from the execution evidence, not a tag count`.

## The production incident

The user closed a BTC-USD long through the Telegram wizard and got:

```
Close Position Failed
Error: Bulk response and verified position state do not establish a completed
close; no automatic retry was made.  (CLOSE_OUTCOME_UNKNOWN)
```

**The position WAS closed.** Bulk's own order history proves it:

```json
{ "orderId": "Cv8Bg1BqMqFrnzhpGG4wM1NFSX3PgEx4q7uKmQbbtezF",
  "symbol": "BTC-USD", "side": "sell", "orderType": "market", "tif": "ioc",
  "originalSize": 0.93834033, "executedSize": 0.93834033,
  "reduceOnly": true, "status": "filled",
  "price": 59467.17036522, "vwap": 59467.1703652177,
  "slot": 960793027, "timestamp": 1795932674352165591 }
```

`executedSize == the full position size` → a complete, correct close.

| time (UTC) | event | source |
|---|---|---|
| 06:11:11.933 | wizard `suffix=close_position` | `agent.log` |
| **06:11:14.352** | **close FILLED** (slot 960793027) | orderHistory |
| 06:11:15.155 | wizard `suffix=confirm` returned | `agent.log` |
| — | live `fullAccount`: `amiroo` → **no positions** | read-only query |

## Root cause — the parser collapsed a two-tag fill into `unknown`

The old rule was **"exactly one status tag, otherwise `unknown`"**:

```python
classification = status_classes[unique[0]] if len(unique) == 1 else "unknown"
```

**A filled Bulk market IOC returns BOTH `working` and `filled` for the same
oid.** `len(unique) == 2` → `unknown`. The full-close branch was gated on
`classification == "filled"`, so it never ran and the report fell through to
`CLOSE_OUTCOME_UNKNOWN`.

| tags in the response | old classification | now |
|---|---|---|
| `["filled"]` | `filled` | `filled` |
| `["working","filled"]` | **`unknown`** ← a *successful* close | **`filled`** |
| `["resting"]` | `pending` | `pending` |
| `["working","resting"]` | `unknown` | `pending` |
| `["cancelledIoc"]` | `cancelled` | `cancelled` |
| `["working","cancelledIoc"]` | `unknown` | `cancelled` |
| `["rejectedInvalid"]` | `rejected` | `rejected` |
| `["working","partiallyFilled","cancelledIoc"]` | `unknown` | `partially_filled_cancelled` |

**The parser also threw away the fill quantity.** The `filled` tag carries
`totalSz` (the executed size) and `avgPx`; the `working` tag carries
`filledSz` (usually 0) and `remainingSz`. The size fields are **signed**
(negative = sell side) and must be read **in the context of their status
tag** — `totalSz` under a `filled` tag IS the filled quantity, while under a
`working` tag it is the order size.

## The position state was NOT stale — the two are indistinguishable from the error alone

`_position_rows()` filters out rows with `size == 0`, so after a close the row
is **absent** and `_lane_position_size([])` returns `Decimal("0")` →
`after_size == 0`. **An absent row already means a zero position — that part
was always correct.** A *stale* snapshot instead gives `after_size ==
0.93834033` and produces the **same** error message, so distinguish them
from the **order history**, never from the error text.

## What the fix does

### A — execution evidence and classification

* `_execution_evidence()` extracts the size fields as **execution
  evidence** — `filledSz`/`fillSz`, `totalSz`, `remainingSz`, the order ids
  and the average price — each read **in the context of its status tag**.
* `_classify_execution()` ranks the tags instead of counting them and is
  driven by the evidence:
  * a **measured fill is CONFIRMED EXECUTION** — a cancellation or a
    rejection of the *remainder* must not erase it (the partially filled
    IOC that was then cancelled);
  * a cancellation with no fill → `cancelled`;
  * a rejection with no fill → `rejected`;
  * a non-terminal tag → `pending`;
  * an asserted fill with **no measurement** *and* a rejection → genuinely
    `unknown` (the two tags may belong to different orders in one batch).
* `_position_action_status()` now returns the outcome **plus** the evidence,
  and keeps its existing keys so every caller is unaffected.

### B — bounded read-only verification

* `_verify_close_position()` — a **bounded read-only** window (about three
  seconds, short steps). It only ever READS; **no order is ever
  resubmitted**.
* The window is guided by the **execution evidence**, not by snapshot
  stability: when a fill was confirmed the position **must** have changed,
  so two consecutive unchanged snapshots do **not** end the polling — a
  stale snapshot is exactly what the window exists to absorb. It ends when
  the live size matches the size the evidence predicts.
* `_expected_remaining_size()` — the position size the close should leave,
  from the requested size and the confirmed execution, with the sign of the
  closed position.
* `_close_history_evidence()` — the **authoritative order history** is the
  tie-breaker when the submission response and the position state
  disagree. It matches on the order ids from the response, the symbol and
  the **reduce-only** flag, so a ladder or entry limit (not reduce-only) and
  a conditional can never be mistaken for the close.
* The close now distinguishes a confirmed **full** close from a confirmed
  **partial** close, and reports the executed size, the expected remainder,
  the number of verification reads and whether the window expired.

### C — post-close protection management

* The dedicated **`openOrders`** endpoint is the **authoritative** source
  for the native conditionals — the account snapshot did not carry the
  take-profit while the trigger book did. `_protection_rows()` falls back
  to the caller's own snapshot and **never issues a fresh read**.
* The position lane is **revalidated** with a fresh read before any
  protection is modified, so a concurrent ladder fill or a reversal is
  detected even when the close snapshot still showed the old side.
* Only protection belonging to the **confirmed closed position** is touched.
* If a protection replacement fails after the cancellation, the original
  protection is **restored** and the remaining unprotected exposure is
  reported explicitly.
* The position-close outcome and the protection-management outcome are
  reported **independently**.

## The `fullAccount` snapshot does NOT carry every conditional

```
POST /account {"type":"fullAccount"}            <- snapshot, can omit a TP
POST /account {"type":"openOrders","user":…}    <- authoritative trigger book
```

Any cleanup that reads the snapshot (`snapshot_only=True`) can **miss a
protection** and leave an orphan behind. Prefer the trigger-book query.

## Testnet environment facts (Bulk `exchange-api.bulk.trade`)

* **Market orders are `cancelledIoc`** — they do NOT fill. The testnet book
  is very wide (BTC-USD best bid 52000 / best ask 65000; ZEC-USD 689 /
  696.01). To close on testnet, submit a **resting reduce-only LIMIT that
  CROSSES the spread** (buy above the best ask / sell below the best bid).
  It fills in ~2 s.
* **Order book endpoint:** `GET /l2book?type=l2book&coin=<SYMBOL>&nlevels=N`.
  Both `type` and `coin` are required.
* **`minNotional` is 40** on testnet ZEC-USD; the size must also conform to
  `sizeIncrement` / `sizeDecimals` from `/exchangeInfo`, or the close fails
  `POSITION_SIZE_INVALID` before it is ever sent.
* **Self-trade prevention**: your own resting orders can make a new order
  `cancelledSelfCrossing`. Cancel yours first.
* **`bulk.execute()` needs a CONFIGURED account alias** — the testnet
  account is not in `.env`, so it returns `UNKNOWN_ACCOUNT`. Drive the
  internals directly, or mock `_lookup_credentials`.
* Deterministic testnet master keypair: seed `bytes(range(32))`, pubkey
  `FAe4sisG95oZ42w7buUn5qEE4TAnfTTFPiguZUHmhiF`.

## Testnet E2E (through the real close orchestration)

`/tmp/bulk_testnet_e2e_close.py` — every case passed:

| case | result |
|---|---|
| A — full close with a live TP and SL | the position closed; the live response `['working','filled']` classified as **`filled`** (it used to be `unknown`); both orphans removed; the executed size extracted from the real history row |
| B — partial close with a live TP and SL | plan = `resize`; the protection re-placed covering **exactly** the remaining size, with the trigger price and the trigger direction **preserved** |
| C — refused close | the protection before and after is the **same two order ids** — untouched |

## Regression tests

`plugins/trade/tests/test_bulk_close_verification.py` (29 tests) pins the
**exact production pattern**: `working` + `filled`, `executedSize
0.93834033`, an absent position row. It also covers `working` + `filled`,
`working` + `partiallyFilled` + `cancelled`, cancellation without fill,
rejection without fill, stale snapshots, delayed settlement, concurrent
position changes, and protection orders present in `openOrders` but missing
from `fullAccount`.

**Suite:** 427 passed, 51 subtests passed (398 existing + 29 new) against
the deployed runtime. The full `plugins/trade/tests/` suite shows the same
failure set as the clean baseline — `comm -23` = 0 new failures.

## Still open

* **Mainnet conditional actually firing** and **independent removal on
  mainnet** remain UNVERIFIED (testnet only). The mainnet close itself is
  now covered by the live history row quoted above.
* The external client that cancelled 25 BTC-USD limits + the take-profit at
  06:14:55 on 2026-11-29 remains unidentified — it came from outside this
  gateway. Historical provenance only.
