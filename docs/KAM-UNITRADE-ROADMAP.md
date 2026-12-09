# KAM Classic, UniTrade and TradeCore: approved direction

Phase 1 is complete. Phase 2 preserves the Classic source; Phase 3 prepares a private UniTrade repository. Installer development starts only after the separation is verified. These names identify product directions; they do not rename the running services.

| Project | Execution model and scope |
| --- | --- |
| KAM (Classic) | Preserve an independently installable release with all three original direct trading routes: Telegram, WebTrade and WebTrade2. Do not restore these writers on the active unified installation. |
| UniTrade | A separate GitHub project, eventually derived from the verified unified release with relevant history. One independent central backend owns trading execution, rate limiting, operation journals, progress reporting, account isolation and duplicate protection. Telegram, WebTrade and WebTrade2 are socket clients. Provide unified install, update, verification, backup and recovery commands; make frontend selection optional at installation. |
| TradeCore (future) | Gradually extract shared exchange agents, API clients, canonical models, trading algorithms and regression tests into a versioned library consumed by both products. Share integration fixes once rather than maintaining divergent copies. |

## Sequence and gates

1. **Phase 1 — production migration accepted:** Telegram, WebTrade and WebTrade2 now use the unified backend at release `599b622708ef225cbede8126667cea74c2c89471`. Startup persistence was configured for the backend and all three frontends. The operator enabled live writes from independent root SSH and reported `owner=backend mode=live live_writes=true origins=5/5 legacy_writers=0 active=0 unresolved=0 journal_fault=false test_trades=0`. This records the state at enablement, not a live trade test or permission to resume writes after a reboot. The operator subsequently reported successful manual use of all three frontends and successful live order placement and cancellation. Telegram remains the preferred and most developed ladder interface; future WebTrade/WebTrade2 improvements are deferred. This is initial live validation, not coverage of every exchange, operation, frontend/venue combination or failure mode.
2. **Phase 2:** preserve and verify a Classic release and identify the repository separation point. Do not branch from an unverified candidate by assumption.
3. **Phase 3:** create the separate UniTrade GitHub repository from the verified unified release, preserving relevant Git history.
4. **Phase 4:** provide simple installation and update procedures for both products. A new VPS operator chooses Classic or UniTrade; installing both must not imply activating both.
5. **Phase 5:** extract TradeCore incrementally, using versioned releases and regression checks without disrupting either product.

## Classic preservation and prospective backports

Use the KAM tag `kam-classic-pre-unified` (`52384b88de946e87c7dac774789bc13b097525ee`), not today's `main`, when selecting the Classic source on a separate host. It is the parent of the first unified-backend integration (`efc368b`). The Telegram, WebTrade and WebTrade2 desk entry points match the retained pre-cutover runtime copies. It carries the existing install, verify and uninstall tools; this tag does not certify every fresh-VPS prerequisite. Never start Classic against accounts served by a live UniTrade owner.

Review these changes individually before any Classic backport; none were applied to the preservation tag:

- **Aftermath and Reya** (`599b622`): require unambiguous native-account attribution; do not substitute another account's positions or orders. The backend-only profile-discovery change for Apex/Hibachi is not a Classic agent backport.
- **Hyperliquid perpetual and Spot** (`0042a7a`, `c918952`, `cc33f0b`): enforce cancellation scope and compare displayed ladder children against final serialized SDK prices and quantities before the first dispatch. Preserve existing confirmation semantics when adapting this to direct desks.
- **MEXC Spot** (`dadb1ad`, `b8ed404`): preserve per-child client/exchange order association and validate submission acknowledgement identity. Unified ownership/journal lifecycle changes are not drop-in Classic fixes. No MEXC behavior change is authorized by this list.

## One live writer per account, including between hosts

Preserve every exchange integration, configured account and existing execution safeguard. Do not duplicate authority along with credentials. A systemd mask, Unix socket or owner generation on one machine cannot fence another machine. Before live enablement, the operator must establish that no Classic, UniTrade, standby, old VPS or automation can independently submit to the same accounts. For migration: hold submissions; clear active/pending operations through the supported controls; fence the source writer and its boot/restart path; verify the authoritative journal and handoff; only then authorize the destination. If the source is unreachable and cannot be independently fenced, leave destination writes disabled. For rollback, apply the same rule in reverse. Never roll back an owner generation or rewind the journal from a copied backup. Disable replaced units' boot links during an approved generation-checked restoration, so a later boot cannot reactivate both sets.

Phase 1 does not authorize a repository split, service rename, TradeCore refactor, credential change, or an automatic live test.
