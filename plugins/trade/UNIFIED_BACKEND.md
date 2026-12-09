# Unified backend: disposable rehearsal only

**Not approved for any production deployment, including read-only.** No command here grants production authorization. Use a disposable Linux/systemd image, synthetic accounts and no network access. Never use production credentials or a venue to rehearse a transfer.

## Release and service layout

Render `installer/systemd/kam-trade-backend.service` with `__TRADE_RELEASE_ROOT__` set to an immutable release checkout and `__TRADE_PYTHON__` to the approved absolute interpreter path. Publish a manifest from the reviewed git commit, not runtime file hashes. `REV` is its full SHA; `RELEASE`, `REPO`, `PY` are absolute paths. The unit starts the real entry point, `python -m plugins.trade.backend_admin serve`, and does not enable itself.

```sh
cd "$RELEASE"
install -d -m 0700 /etc/kam-trade-backend
"$PY" -m plugins.trade.backend_admin manifest --repo "$REPO" --revision "$REV" --release-root "$RELEASE" --out /etc/kam-trade-backend/build.json
ctl() { (cd "$RELEASE" && "$PY" -m plugins.trade.backend_admin "$@"); }
```

`/run/kam-trade-backend/{trade.sock,token,admin.sock,epoch}` and process evidence are volatile. `/var/lib/kam-trade-backend/` holds durable ownership and journal state. Use one local filesystem visible to every writer; never put the journal under `/run`, remove an owner record or use a frontend-private copy. The data socket checks a private token. A separate private admin socket checks UID and excludes frontend service cgroups. Root and the host administrator are trusted, as are the authenticated frontend confirm handlers; a client hash is not independent proof of human consent.

## Stages (disposable system only)

First installation requires explicit offline bootstrap **before the first backend start**; the service will not create a missing authoritative journal. Initialize legacy authority **once**, only on pristine durable state with all old units independently stopped and masked, using `ctl init-legacy`. Never use it to recover lost state. On backend process death, start a read-only successor. Ordinary `ctl acquire` refuses an incumbent owner. `ctl reclaim` is a separate operator action: require the old process generation to be dead, all old units fenced and the correct journal; resolve outstanding writes before live enablement or transfer.

1. **Read-only.** `systemctl start kam-trade-backend.service`; `ctl status`. Startup is not acquisition or enablement. No production read-only test is authorized.
2. **Fence and acquire.** Independently inventory any signer for the same accounts outside the three known services. If one exists or inventory is uncertain, stop: automated checks cover the named systemd units only. The old Telegram gateway is a root user unit, both old web services are system units. Stop and mask them and leave them masked throughout backend ownership. The verifier checks mask, inactive/dead state, zero MainPID and an empty residual cgroup. If a locally installed unit cannot be masked in place, refuse migration rather than bypass the fence.

   ```sh
   XDG_RUNTIME_DIR=/run/user/0 systemctl --user mask --now hermes-gateway.service
   systemctl mask --now webtrade.service webtrade2.service
   ctl acquire
   ctl status
   ```

3. **Migrate clients, without enabling writes.** Use new units named `kam-socket-hermes-gateway.service` (user), `kam-socket-webtrade.service`, `kam-socket-webtrade2.service` (system); do not unmask the old units or run a second Telegram poller. Base them on the existing non-trading application configuration and session/authentication settings. Do not give frontends independent signing credentials or writable venue journals. Exact transport/entry-point override (`ROLE` = `telegram`, `webtrade` or `webtrade2`):

   ```ini
   [Service]
   UMask=0077
   Environment=TRADE_BACKEND_SOCKET=/run/kam-trade-backend/trade.sock
   Environment=TRADE_BACKEND_TOKEN=/run/kam-trade-backend/token
   ExecStart=
   ExecStart=__TRADE_PYTHON__ __TRADE_RELEASE_ROOT__/installer/run_trade_socket_frontend.py ROLE
   ```

   Start these new units, then exercise reads on both Telegram surfaces and both web frontends. The launcher pins only `plugins.trade`, not the rest of Hermes. `ctl origins` must verify process-emitted module paths, git blobs and actual function code against the manifest, unit MainPID, boot/process start identity, and the current backend epoch. HTTP health, configured paths and file hashes alone are insufficient. These examples assume the existing trusted local root service identity. Different identities require private access controls, **not** world-readable socket/token/state.
4. **Enablement.** `ctl enable-live`; `ctl status`. The operator command rechecks the fence and all frontend/backend origin evidence. It does not authorize an order. The single confirmation in the frontend still identifies an individual preview.
5. **Drain and rollback.** `ctl drain`; `ctl status`. A timeout is not rejection. Query `ctl reconcile OPERATION_ID` without resubmitting. Only with independent venue/journal evidence, use `ctl reconcile OPERATION_ID --outcome accepted --evidence CASE_REF` (or `rejected`). When evidence is insufficient, leave the write unresolved and keep legacy execution fenced. Require successful `ctl transfer` before restoring any legacy writer; do not unlink a lock or alter a journal to override refusal.

   ```sh
   set -eu  # any refusal stops rollback before a legacy unit is unmasked
   ctl drain
   ctl status
   receipt=$(ctl transfer)
   generation=$(printf '%s' "$receipt" | jq -er 'select(.mode == "transferred") | .legacy_generation | select(length == 32)')
   XDG_RUNTIME_DIR=/run/user/0 systemctl --user stop kam-socket-hermes-gateway.service
   systemctl stop kam-socket-webtrade.service kam-socket-webtrade2.service kam-trade-backend.service
   ctl verify-legacy "$generation"
   ctl restore-legacy "$generation"  # recheck under process + transition locks, then unmask and start only named units
   ```

The rehearsal deliberately loads WebTrade2's service from an alternate release inside a running frontend process. The constructor refuses the mixed origin, and enablement remains off until a matching process reports. Persistent previews accept only documented non-secret trading fields (`preview_fields.py`); unknown fields or credential containers are refused, not silently discarded. Live progress uses a bounded window of recent frames with an absolute cursor. A crash may lose intermediate display frames, not the durable admission or final receipt. A pre-remediation journal lacking complete immutable preview records is deliberately refused; never discard an old history to make the service ready.

A missing or invalid authoritative journal is not an invitation to reinitialize: keep legacy and backend writes fenced. For conflicting MEXC Spot ladder receipts, replay or a copy of the original receipt is not reconciliation evidence. The manual terminal outcomes are whole-operation acceptance and rejection. If external evidence establishes a mixed outcome that this command cannot represent, leave the operation unresolved and do not transfer ownership. For a stale Hyperliquid Spot ladder, obtain a new preview of the normalized prices; do not retry the old confirmation. The preview-bound path supports the reviewed Hyperliquid Python SDK 0.24.0 `Exchange`. It checks the serialized actions for **all** batches before the first submission; unsupported SDKs must refuse rather than falling back to unchecked bulk submission.

A fixture service manager can establish that these checks refuse unsafe inputs. It is not evidence that production units are masked, a production gateway loaded this code, or a venue accepted an order.
