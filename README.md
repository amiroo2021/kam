# KAM Classic

The direct-execution product: its frontends share an execution profile, authority lock and deny-by-default write policy. No UniTrade backend is installed. Switch between Telegram `/trade`, WebTrade and WebTrade2 without restarting services, cancelling ladders or resubmitting unfinished operations. Installation and update do not grant live writes.

## Install after publication

Use a dedicated Debian 12 x86-64 host with Linux 6.12, systemd, the full initial PID/cgroup v2 hierarchy, working system and root user managers, CPython 3.11 with venv, Git, bubblewrap, util-linux and CA certificates. Enable the persistent root user manager (`loginctl enable-linger root`) when provisioning the OS. Run from a root terminal in a root-controlled parent directory. Do not install on top of a different trading deployment. Historical observer-based UniTrade and Giant migration are excluded.

```sh
git clone --branch v0.1.0a6 --single-branch https://github.com/amiroo2021/kam.git
cd kam
./install.sh
# Later, in this checkout:
./update.sh
```

Choose `telegram`, `webtrade`, `webtrade2`, a comma-separated combination, or `all`. The installer selects a compatible tag from the public Git repository (existing SSH or anonymous HTTPS), verifies exact upstream inputs and the TradeCore wheel, and sets up two isolated environments (product and Apex worker) and the selected services. No manual cache, wheelhouse or TradeCore installation. Missing tagged inputs or mismatched hashes are a refusal, not permission to install latest.

## Configure locally

Profiles: `/var/lib/kam-classic-profiles/execution/`. The selected direct frontends read the same `.env`. Use the venue’s existing account names, e.g. `HYPERLIQUID_<ALIAS>_WALLET` and `HYPERLIQUID_<ALIAS>_SECRET`. The bot needs `TELEGRAM_BOT_TOKEN` and one numeric `TELEGRAM_ALLOWED_USERS`. Use the wizard or a private editor: directory 0700, file 0600, literal `NAME=value`, never shell-source it. Existing secrets are not replaced.

WebTrade requires `WEB_PASSWORD` and `WEB_SESSION_SECRET`; WebTrade2 uses `WEBTRADE2_PASSWORD` and `WEBTRADE2_SESSION_SECRET` (existing `TRADE_WEB_` and `WEB_` auth fallbacks remain). Keep session secrets stable. Listeners default to **0.0.0.0:9001** and **0.0.0.0:9009**. Override with `WEBTRADE_HOST` / `WEBTRADE_PORT` and `WEBTRADE2_HOST` / `WEBTRADE2_PORT` in the respective profile. Browse to `http://HOST:9001` or `http://HOST:9009`. Plain HTTP does not encrypt passwords, session cookies or trading requests. HTTPS, a VPN or a firewall are optional; authentication is required.

## Operate and recover

`./release status` shows the installed revision and pending changes; `./release verify` checks selected services and origins. Inspect selected units with `systemctl status kam-classic-telegram.service kam-classic-webtrade.service kam-classic-webtrade2.service`. Do not restart a writer to change interfaces.

Before updating, independently inventory and fence external writers, resolve unfinished or ambiguous operations, and establish an empty direct write grant. The confirmation does not replace local ownership and journal checks. Authenticated encrypted backups are under `/var/backups/kam-release/`; protect a separate copy of `/etc/kam-release-keys/backup.key`. `./update.sh --rollback` can select the authenticated prior compatible revision when ownership and deployment still match. It never rolls economic state backwards. After any refusal or interruption keep journals, key and archives; inspect status rather than replaying operations.

See [advanced offline installation](installer/OFFLINE-INSTALL.md), [lifecycle contract](installer/PRIVATE-RELEASE.md) and [rights](RIGHTS.md). See LICENSE for the scoped first-party MIT grant. Vendor redistribution rights are not granted here.
