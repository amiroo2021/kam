# Install or update the pinned release (isolated guest only)

This procedure installs TradeCore **0.1.0a6** (`tradecore-0.1.0a6-py3-none-any.whl`, SHA-256 `f80187704a0306ce367d7f4265df6e60e582bd7adfe8aca3ebe210ca10bb68e7`) with its product dependencies, separate Apex worker and signer libraries. It does not fetch from a branch, configure a production host, grant write authority or license any artifacts. Never run it over a live installation.

## Supply the offline inputs

Use an independently authorized clean local checkout and the full 40-character SHA supplied by your reviewer; do not derive the approval from the checkout itself. The base system is a disposable Linux x86-64 VM with systemd PID 1, a root user manager, delegated cgroup v2, `/usr/bin/python3` (CPython 3.11 with `venv`), git and util-linux. Use root-owned absolute paths with no symlinks or group/other write permission in any parent. Require the guest-specific disposable marker described in [the lifecycle contract](PRIVATE-RELEASE.md). No host sockets, shared profiles, credentials or venue connectivity.

Obtain these **separately under rights you already have**, from an independently approved offline artifact provider. No signing key or exchange credential is needed. This repo is not a source of SDK, gateway, OS or bootstrap redistribution rights.

| Cache | Required files |
|---|---|
| Product | Every basename in `installer/release-lock/product.filenames`, hashes in `product.lock`, including the wheel above and native signer wheels |
| Worker | Every basename in `installer/release-lock/worker.filenames`, hashes in `worker.lock`; never merge its environment with product |
| Gateway | `gateway.tar.gz` with the reviewed digest and contents from `installer/release-lock/gateway.json`; not an arbitrary Hermes checkout |
| Bootstrap | `pip-24.0-py3-none-any.whl` SHA-256 `ba0d021a166865d2265246961bec0152ff124de910c5cc39f1156ce3fa7c69dc` |

Set `REV` to that approved SHA and `CACHE` to the absolute directory containing the four flat caches. `HOUSE` must be an unused absolute directory name below an existing trusted directory; allow space for the copied artifacts and the two installed environments. The install/update command prepares this house, then staging independently rechecks its exact membership and hashes. No manual pip step. Never merge with or overwrite a prior house. If using an already prepared exact house, omit `--cache`.

Before executing checkout code as root, verify the trusted checkout externally (including ignored files):

```sh
head=$(git rev-parse HEAD) && test "$head" = "$REV" || exit 1
changes=$(git status --porcelain --untracked-files=all --ignored) && test -z "$changes" || exit 1
```

## Fresh guest

With all writers independently inventoried and fenced, run in the verified checkout:

```sh
./release install --revision "$REV" --cache "$CACHE" --wheelhouse "$HOUSE" --frontends none \
  --initialize-pristine --confirm-writers-fenced
./release verify
```

`install` stages automatically; optional `./release stage --revision "$REV" --wheelhouse "$HOUSE"` builds and seals without starting services. The installer verifies the two hash locks, creates separate private venvs, runs pinned pip offline and `pip check`, measures installed files, checks the worker's ready handshake, loads the native signer ABI and verifies a **published** Ed25519 test vector. It does not sign a message or call an exchange in these checks. The installed TradeCore file inventory and 24 desk registrations must match. `none` selects no frontend (UniTrade still has its read-only backend). Optional frontends require isolated synthetic profiles as described in the lifecycle contract. Do not start competing products or grant execution authority.

## Update without replacing custody

Use a separate clean checkout at the independently approved **new** revision. Set `REV` to its approved SHA, `CACHE` to its approved offline inputs and `HOUSE` to a new unused path. Set `KEY` to the separate existing admin-owned 0600 32-byte rehearsal backup key and `ARCHIVE` to an unused file in the private archive directory. Never place these in a source checkout. After quiescing and fencing all writers:

```sh
: "${KEY:?set the offline backup key path}" "${ARCHIVE:?set a new private archive filename}"
./release update --revision "$REV" --cache "$CACHE" --wheelhouse "$HOUSE" \
  --key-file "$KEY" --archive "$ARCHIVE" --confirm-writers-fenced
./release verify
```

Omit `--frontends` to retain the current selection. Do **not** pass `--initialize-pristine` on update. Changed custody ABI, unresolved state, an unsealed release, or failed ownership checks refuse the transition; no forced migration, automatic rollback, or permission to resume signing follows. The [lifecycle contract](PRIVATE-RELEASE.md) covers stopped/partial state and recovery. These commands are not production qualification or permission to deploy.
