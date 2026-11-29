# Bulk signing layouts — mainnet and testnet

Operational record of the Bulk transaction-signing work in
`plugins/trade/agents/x_bulk_agent.py`, and the rules a future change must
follow.

**Working commit:** `4d86fee1620505553f21bf4e6230a1c87ec947d1`
(`fix(bulk): negotiate the signing layout per transaction, like the official SDK`).

**Status:** confirmed against the **live mainnet node** on 2026-11-29.

## The model

Bulk does not have independent "framing" and "payload" knobs. It has **one**
axis: a *signing layout*. Each layout determines **both** the batch prefix
**and** the per-action field arities. The layouts are those of the official
`bulk-keychain` SDK (v0.1.31 `SigningLayout`; v0.1.32 dropped the
negotiation and always emits v12).

| layout | batch prefix | market | limit | stop/tp |
|---|---|---|---|---|
| Legacy | (none) | tuple 5 | struct 7 | tuple 6 |
| V2 | `ff*8 "bulk-actions" 02` | tuple 7 | struct 8 | tuple 7 |
| V3 | `ff*8 "bulk-actions" 03` | tuple 7 | struct 8 | tuple 7 |
| V4 | `ff*8 "bulk-actions" 04` | tuple 7 | struct 8 | tuple 8 |
| V6 | `ff*8 "bulk-actions" 06` | tuple 7 | struct 8 | tuple 8 |
| v12 | `0c 00 00 00` | tuple 7 | struct 8 | tuple 8 |

SDK v0.1.31 negotiated the layout for the whole batch, in this precedence:

```
transfer            -> V6
leaf conditional    -> V4     (st / tp / rng / trl)
builder code        -> V3
explicit slippage   -> V2
otherwise           -> Legacy
```

## Which layout each endpoint uses

| batch contents | mainnet | testnet |
|---|---|---|
| ordinary orders only (market / limit / cancel / cancel-all) | **Legacy** — no prefix, market 5 fields / limit 7 fields, no trailing Option bytes | **V12** — `0c 00 00 00` + `"version": 12` |
| contains a leaf conditional (`st`/`tp`/`rng`/`trl`) | **V4** — `ff*8 "bulk-actions" 04` + the 8-field conditional body | **V12** |

The endpoint selects the **SDK generation** (mainnet = v0.1.31-style
negotiation, testnet = v0.1.32-style always-v12). The **layout is then
derived per transaction** from the actions in that transaction.

**The layout is selected ONCE for the entire transaction batch.** The batch
prefix, the action arities and the JSON envelope are all coupled to it, so
incompatible layouts are never mixed inside a single transaction.

## Rules for future changes

- **No automatic signing-layout retries.** One sign, one POST per submission.
  A signature error is surfaced verbatim; the log line reports
  `layout=<layout>`. Never re-sign the same transaction with a different
  layout.
- **Do not revert to the incompatible signing implementations from `aeca283`
  or `6592f85`.** Both paired the v12/V4 8-field body with the versionless
  prefix — a combination that exists in no published layout and no SDK
  release — which mainnet rejects with `bad signature`. `6592f85` also
  regressed market (30 B → 32 B) and limit (42 B → 43 B) by appending
  trailing Option bytes that the proven-working `f288175` encoder did not
  have.
- **In a conditional action, `d` is the TRIGGER DIRECTION, not the closing
  side.** `true` = at/above the threshold. Setting `d` to the close side
  inverts every take-profit. The exchange derives the reduce-only close side
  itself from the position.
- The **Legacy** market/limit serialization must stay byte-identical to
  `f288175` (market 30 B, limit 42 B, no trailing Option bytes). Its
  2026-11-27 16:33 limit orders filled on mainnet.
- **Cancel and cancel-all are layout-independent** — they carry no layout
  field and encode identically under every layout.
- The per-account override `BULK_<ALIAS>_TRANSACTION_VERSION`
  (`11`/`none`/`versionless` → Legacy, `12` → v12) pins the **whole batch**,
  exactly like the layout it replaces.

## Live evidence

**Mainnet, 2026-11-29:** a **take-profit at 60000** and a **stop-loss at
50000** on a **BTC long** position both registered successfully and
**coexisted** — independently confirmed on the official Bulk website. This
proves mainnet verifies the V4 prefix for a conditional batch and accepts the
Legacy layout for ordinary orders.

**Testnet:** a full end-to-end pass through the real `_submit_order` path —
limit → cancel → 3-level ladder in one batch → reduce-only market →
take-profit → independent TP update (cancel + re-add at a new trigger) →
stop-loss → independent protection removal → cancel-all — all accepted. The
exchange's own book confirmed `trigger.isAbove == d` in both directions
(short TP below → `isAbove=false`; short SL above → `isAbove=true`).

**Focused regression suite:** 335 tests passed, 51 subtests passed
(`test_bulk_agent.py`, `test_bulk_conditional_regression.py`,
`test_bulk_protection_orders.py`, `test_bulk_signing_vectors.py`).

## Still unverified

- **Mainnet triggered execution** — a conditional actually firing on the live
  mainnet node has not been exercised.
- **Mainnet independent removal** — removing one protection while the other
  remains has not been exercised on mainnet. Both paths were exercised on
  **testnet** only; treat mainnet behaviour there as inferred, not proven.

## Where the details live

- The protocol reference (the `d` semantics, the reason catalogue, the
  minNotional exemption, the "was it ever admitted?" diagnostics and the
  official SDK quirks) is in the Hermes skill
  `kam-addon` → `references/bulk-protocol-conditions.md`.
- The permanent deterministic signing vectors are
  `plugins/trade/tests/test_bulk_signing_vectors.py` — 60 signatures captured
  from the official `bulk-keychain-wasm` 0.1.31 and 0.1.32. A stored Ed25519
  signature is a deterministic fingerprint of the signed bytes, so any byte
  change fails the test.
