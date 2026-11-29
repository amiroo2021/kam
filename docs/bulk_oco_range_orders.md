# Bulk native OCO (range order) support

**Status (2026-11-29): implemented, testnet-verified, deployed.**
Commits: `b6495d7` (discovery), `c3a1c53` (signing), `03ddcc1` (management +
closure), `4d558f3` (tests), `991817e` (live row shape), `119d11f` (display).

Scope: the `rng` (Range / OCO) action, the unified set-TP / set-SL behaviour
matrix, and the integration of a native OCO with the position-close path.

---

## 1. The native OCO schema

A Bulk **range order** is ONE native order that carries BOTH protection legs:
a stop loss at the lower collar level and a take profit at the upper one,
linked so that firing either leg cancels the other (One-Cancels-Other).

Wire form (`POST /order`, action key `rng`, discriminant **7**):

```json
{"rng": {"c": "BTC-USD", "d": true, "sz": 0.5,
         "pmin": 96000.0, "pmax": 106000.0,
         "lmin": null, "lmax": null, "i": false}}
```

| field | meaning |
|---|---|
| `c` | market symbol |
| `d` | **position direction** (`true` = long collar) — see §2 |
| `sz` | absolute quantity (unsigned) |
| `pmin` | the LOWER collar level |
| `pmax` | the UPPER collar level |
| `lmin` / `lmax` | OPTIONAL limit prices for the two legs; absent = market fill |
| `i` | isolated-margin lane |

### The LIVE row shape (measured on testnet, 2026-11-29)

The exchange does **not** report the levels as `pmin` / `pmax`:

```json
{"orderId": "FKwPb6Va54ggVZWkNWML3C9YjMQrxmAz767Vyg9cXPiz",
 "orderType": "range", "symbol": "BTC-USD", "size": 5.0152286,
 "price": 65000.0, "status": "resting", "d": null,
 "trigger": {"px": 59100.0, "pxHi": 65000.0,
             "oco": "FKwPb6Va54ggVZWkNWML3C9YjMQrxmAz767Vyg9cXPiz"}}
```

* the levels are `trigger.px` (the LOWER one) and `trigger.pxHi` (the UPPER one)
* `trigger.oco` names the linked order
* there is **no `d` field** — the position side comes from the **size sign**,
  which for a range order DOES follow the position (unlike a standalone
  conditional, whose sign follows the trigger leg)

Reading `pmin` / `pmax` off a live row yields nothing, which made the agent
believe the protection had vanished.

---

## 2. Long / short trigger mapping

A range order is a **collar around the position**, so both legs sit on the
far side of the entry and the **position direction** says which leg is which.
This is the mirror of the standalone `tp` / `st` convention (where a take
profit *above* the mark protects a long):

| position | lower level | upper level |
|---|---|---|
| **long** | stop loss | **take profit** |
| **short** | **take profit** | stop loss |

Implementation: `_range_order_legs()` expands a range order into its two
legs; `_range_levels_for()` maps a requested price and the other leg's price
onto the two collar levels; `_range_order_position_side()` reads the
direction from `d`, then `positionSide`/`side`, then the size sign.

**Both legs SHARE the range order's own order id** — there is no separate id
per leg. Each leg keeps it in `orderId`, `oid` and `range_oid`, and is
marked `is_range_leg`. Cancelling either leg therefore cancels the whole
range, which is exactly what the One-Cancels-Other semantics require.

---

## 3. Canonical `rng` signing

### The encoder

```python
disc u32 LE | symbol (u64 len + utf8) | d u8 | size u64 scaled
| pmin u64 scaled | pmax u64 scaled
| lmin Option<scaled> | lmax Option<scaled> | iso u8
| [commission Option]        when arity >= 9
| [sl_slippage Option]      when arity == 11
| [tp_slippage Option]      when arity == 11
```

This matches the official bulk-keychain SDK's `TxRangeOco` serialisation
exactly:

| layout | tuple length |
|---|---|
| V4 / V6 | **11** (symbol, is_buy, size, collar_min, collar_max, limit_min, limit_max, iso, commission, sl_slippage, tp_slippage) |
| V2 / V3 | 9 |
| else | 8 |

### `d` is the POSITION DIRECTION — the one difference from `tp` / `st`

For `tp` / `st`, `d` selects the **trigger** direction. For `rng`, `d` says
whether the **position** is long or short. Proven by the official WASM
oracle: the long collar matches with `d = true` and the short collar with
`d = false`, and the **cross-combinations match nothing**.

### Layouts

A range order is a leaf conditional, so the existing negotiation routes it
correctly — no new rule was needed:

| network | generation | layout |
|---|---|---|
| mainnet | v0.1.31 | **V4** (`ff*8 "bulk-actions" 04` + the 11-field body) |
| testnet | v0.1.32 | **V12** (`0c 00 00 00` + the 11-field body) |

**No automatic signing-layout retry**: one sign, one POST, a layout failure
surfaced verbatim.

### Permanent signature vectors

`plugins/trade/tests/test_bulk_signing_vectors.py` embeds **28** range
vectors — 7 cases (long, short, long with both optional limit prices, long
in the isolated lane, short with both optional limit prices, a market+range
batch, a market+range+take-profit batch) × 2 generations × 2 networks —
captured from `bulk-keychain-wasm` 0.1.31 and 0.1.32. An Ed25519 signature
is a deterministic fingerprint of the message bytes, so a single changed byte
fails the test. All 28 reproduce **exactly**.

---

## 4. The unified TP / SL behaviour matrix

`_protection_plan()` decides what a request means for the live protection:

| request | live state | plan | outcome |
|---|---|---|---|
| set TP, price > 0 | no protection | `create` | a standalone take profit |
| set SL, price > 0 | no protection | `create` | a standalone stop loss |
| set TP, price > 0 | a standalone SL exists | `convert` | the SL is replaced by a **native OCO** carrying both legs |
| set SL, price > 0 | a standalone TP exists | `convert` | the TP is replaced by a **native OCO** carrying both legs |
| set TP, price > 0 | an OCO exists | `replace_range` | the range is replaced; the SL keeps its price, type and direction |
| set SL, price > 0 | an OCO exists | `replace_range` | the range is replaced; the TP keeps its price, type and direction |
| set TP, price 0 | anything | `remove` | only the TP goes; the SL survives — and if it was an OCO leg it is **re-placed as a standalone conditional** |
| set SL, price 0 | anything | `remove` | only the SL goes; the TP survives, likewise re-placed standalone |
| set TP/SL, price > 0 | the protection is already correct | `noop` | **nothing changes** (idempotent) |
| set TP/SL, price > 0 | the trigger is right but covers less | `noop_partial` | **nothing changes** — an intentionally partial protection is never increased |

### Quantities are never silently changed

A conversion and a replacement preserve the **existing** protection's
quantity **exactly** — never clamped to the position size and never
increased. A difference from the position size is **reported** in the
message, so an intentionally partial protection survives as it was and the
operator is told.

### Verification

The result is verified through the authoritative `openOrders` read: exactly
one take profit and one stop loss, at the two expected trigger prices.

---

## 5. Authoritative `openOrders` discovery

`POST /account {"type":"openOrders","user":…}` is the **authoritative**
source for the conditionals. The `fullAccount` snapshot can omit one (on
2026-11-29 the take profit was missing from the snapshot while the trigger
book had it), so a snapshot-only read can **miss a protection** and leave an
orphan.

* `_protection_rows()` reads the trigger book first and falls back to the
  caller's own snapshot — it **never issues a fresh read**, because an extra
  read races the close and consumes a read the close path needs.
* `_conditional_rows()` includes range orders in the snapshot fallback.
* `_reconcile_protection_order()` answers "is this order still resting?"
  from the trigger book. **`None` means "could not be read", not "gone"** —
  an unreadable book is never treated as an absence of protection.

---

## 6. Non-atomic cancel-and-create batches

The docs say the actions in a transaction are "executed atomically", but they
also say "one status is returned per action". Measured on Bulk testnet on
2026-11-29, the second reading is the correct one:

> A single transaction that **cancelled a conditional** and then placed an
> order the exchange refused (a limit price outside the allowed band) came
> back with **two status tags** — `cancelled` and `rejectedRiskLimit` — and
> the conditional was **gone**.

**A batch is therefore NOT an atomic replacement.** The agent keeps the
cancellation and the replacement in **separate transactions**, and the
replacement is submitted only after the cancellation is **CONFIRMED**,
which minimises the protection gap without pretending the batch is atomic.

---

## 7. The `mod` action is rejected by the node

`mod` (modify order) exists in the protocol and in the official SDK:
discriminant **2**, `TxModifyOrder { order_id, symbol, amount }`, with
`amount` a **RAW IEEE754 f64** (not the fixed-point integer the other size
fields use).

Its signed bytes were proved **byte-identical** to the official WASM
signer's (4/4 official signatures matched, both generations, both domains).

**And yet the node rejects it.** Measured on Bulk testnet on 2026-11-29:

* a `mod` against a real resting order → **"bad signature"** under the
  **v12** framing
* the same → **"bad signature"** under the **legacy** (versionless) framing
* the **official SDK's own envelope**, signed by the official WASM signer
  and posted unchanged → **"bad signature"** as well

**The node does not accept the `mod` action at all**, so it cannot be used to
resize a resting order or a conditional. The agent ships **no `mod`
encoder** and resizes with a verified cancel-and-replace instead. The
finding is recorded in the encoder's docstring so it is not re-attempted.

---

## 8. Safe replacement and restoration

| situation | what the agent does |
|---|---|
| cancellation confirmed, replacement submitted | the normal path |
| **cancellation ambiguous** | reconcile the trigger book **first**: if the order is still resting, **no replacement is placed** (it would duplicate the protection); if the book cannot be read, stop and say so; if it is confirmed gone, proceed |
| **replacement ambiguous** | reconcile the trigger book **before restoring**: if the range order is resting, **nothing is restored** (a restore would create a duplicate); if the book cannot be read, stop and say so; if it is confirmed absent, restore |
| replacement definitively rejected | the **original protection is restored** (a range order as a pair of standalone conditionals) and the remaining unprotected exposure is reported explicitly |
| the position lane reversed or changed | the protection is **left untouched** (`skipped_reversal`) — the lane is revalidated with a fresh read first |
| a conditional fired or the position closed during the replacement | the stale protection is **not recreated** — the lane and the remaining quantity are revalidated before any write |
| unrelated ladder orders | **never** cancelled: the plan works on the protection rows of the confirmed position only |

The position-close outcome and the protection-management outcome are always
reported **independently** (`protection_status`, `protection_failures`,
`protection_note`).

---

## 9. Full and partial close integration

The two legs of one range order share its order id, so cancelling either leg
cancels the whole range. The post-close plan therefore works on the **range
as a unit** and emits **one** instruction per range order, so the shared
order id is cancelled **EXACTLY ONCE**.

| close | behaviour |
|---|---|
| **full, confirmed** | the OCO is cancelled — exactly one `cx` for the shared id |
| **partial, confirmed** | the range is **resized** only when its quantity **exceeds** the remaining position; the re-placed range keeps **both trigger prices** and the **optional limit prices**; only the quantity changes |
| partial, protection already smaller | **kept** — an intentionally partial protection is never silently increased |
| **rejected / pending / ambiguous** | the protection is **preserved** — the cleanup is only ever reached from a confirmed-close branch |

---

## 10. Regression and testnet E2E results

### Regression suite

`plugins/trade/tests/test_bulk_oco.py` (46 tests) plus the existing Bulk
suites: **575 passed, 51 subtests passed** against the deployed runtime. The
full `plugins/trade/tests/` suite shows the same failure set as the clean
baseline (`comm -23` = **0 new failures**).

### Genuine testnet E2E — through the REAL agent orchestration

`/tmp/bulk_testnet_e2e_oco.py` and `/tmp/bulk_testnet_e2e_oco2.py`, driving
`bulk._bulk_protection_action` and the post-close cleanup against
`exchange-api.bulk.trade`:

| scenario | result |
|---|---|
| standalone SL + set TP → native OCO | **passed** — both legs, one order id, the right levels and size |
| standalone TP + set SL → native OCO | **passed** — the direction-correct mapping |
| update the OCO's TP | **passed** — the TP moved, the **SL kept** its level |
| update the OCO's SL | **passed** — the SL moved, the **TP kept** its level |
| set TP to 0 | **passed** — the TP gone, the **SL survives as a standalone** |
| set SL to 0 | **passed** — the SL gone, the **TP survives as a standalone** |
| full close with a live OCO | **passed** — the shared id cancelled **exactly once** (1 `cx` submission counted directly), **no unrelated order** touched |
| partial close with a live OCO | **passed** — the range resized to the remaining size with **both trigger prices preserved** |
| a refused replacement | **passed** — the original protection survived |
| no duplicate protection | **passed** — one order id per bucket |

### Mainnet acceptance — what is and is not verified

| functionality | testnet | mainnet |
|---|---|---|
| the `rng` **signing bytes** | **verified** (28 official vectors) | **byte-identical** to the official SDK, but **not submitted to the live mainnet node** |
| the `rng` **action** (the node accepts it) | **verified live** | **NOT VERIFIED** — no mainnet `rng` order has been submitted |
| the **live row shape** (`trigger.px` / `pxHi`) | **verified live** | **verified live** — the production GUI-created OCO has exactly that shape |
| **discovery** of a GUI-created OCO | verified | **verified live** (production, read-only) |
| the **display** of a GUI-created OCO's TP and SL | verified | **verified live** — the BTC row returns `tp: "65000"`, `sl: "59100"` |
| the **conversion / replacement / removal** behaviour | **verified live** | **NOT VERIFIED** — no mainnet protection was written |
| the **close integration** | **verified live** | **NOT VERIFIED** — no mainnet position was closed |

**Only the READ paths have been exercised against the live mainnet node.**
Every write path (placing a native OCO, converting, replacing, removing) is
testnet-verified only.

### Production read-only verification (2026-11-29)

The `bulk/amiroo` BTC-USD long 5.0152286 with its GUI-created native OCO
(`FKwPb6Va54ggVZWkNWML3C9YjMQrxmAz767Vyg9cXPiz`) was read through the
deployed agent's own path:

```
{"symbol": "BTC", "side": "long", "size": "5.0152286",
 "entry_price": "59010.91600016", "tp": "65000", "sl": "59100",
 "tp_count": 1, "sl_count": 1, "mark": "60055.785"}
```

so the Telegram Manage Positions view renders **TP 65000** and **SL 59100**
for the GUI-created OCO. The position and its protection were **not
modified**.

---

## 11. The Telegram interface is unchanged

The wizard's Manage Positions screen already rendered `position.tp` /
`position.sl`; it now receives the right values for a native OCO. **No
wizard code was touched** — the whole feature lives inside
`plugins/trade/agents/x_bulk_agent.py`.
