# KAM Classic, UniTrade and TradeCore: approved direction

Only Phase 1 is active. These names identify product directions; do not rename the running services or current repositories as part of the migration.

| Project | Execution model and scope |
| --- | --- |
| KAM (Classic) | Preserve an independently installable release with all three original direct trading routes: Telegram, WebTrade and WebTrade2. Do not restore these writers on the active unified installation. |
| UniTrade | A separate GitHub project, eventually derived from the verified unified release with relevant history. One independent central backend owns trading execution, rate limiting, operation journals, progress reporting, account isolation and duplicate protection. Telegram, WebTrade and WebTrade2 are socket clients. Provide unified install, update, verification, backup and recovery commands; make frontend selection optional at installation. |
| TradeCore (future) | Gradually extract shared exchange agents, API clients, canonical models, trading algorithms and regression tests into a versioned library consumed by both products. Share integration fixes once rather than maintaining divergent copies. |

## Sequence and gates

1. **Phase 1 — production migration accepted:** Telegram, WebTrade and WebTrade2 now use the unified backend at release `599b622708ef225cbede8126667cea74c2c89471`. Startup persistence was configured for the backend and all three frontends. The operator enabled live writes from independent root SSH and reported `owner=backend mode=live live_writes=true origins=5/5 legacy_writers=0 active=0 unresolved=0 journal_fault=false test_trades=0`. This records the state at enablement, not a live trade test or permission to resume writes after a reboot. The operator will test manually through the normal interfaces. Wait for that feedback before starting repository separation, UniTrade installer development or TradeCore extraction.
2. **Phase 2:** preserve and verify a Classic release and identify the repository separation point. Do not branch from an unverified candidate by assumption.
3. **Phase 3:** create the separate UniTrade GitHub repository from the verified unified release, preserving relevant Git history.
4. **Phase 4:** provide simple installation and update procedures for both products. A new VPS operator chooses Classic or UniTrade; installing both must not imply activating both.
5. **Phase 5:** extract TradeCore incrementally, using versioned releases and regression checks without disrupting either product.

## One live writer per account, including between hosts

Preserve every exchange integration, configured account and existing execution safeguard. Do not duplicate authority along with credentials. A systemd mask, Unix socket or owner generation on one machine cannot fence another machine. Before live enablement, the operator must establish that no Classic, UniTrade, standby, old VPS or automation can independently submit to the same accounts. For migration: hold submissions; clear active/pending operations through the supported controls; fence the source writer and its boot/restart path; verify the authoritative journal and handoff; only then authorize the destination. If the source is unreachable and cannot be independently fenced, leave destination writes disabled. For rollback, apply the same rule in reverse. Never roll back an owner generation or rewind the journal from a copied backup. Disable replaced units' boot links during an approved generation-checked restoration, so a later boot cannot reactivate both sets.

Phase 1 does not authorize a repository split, service rename, TradeCore refactor, credential change, or an automatic live test.
