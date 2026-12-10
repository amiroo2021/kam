# KAM

Telegram, WebTrade and WebTrade2 use the direct execution provider. KAM does not install a trading backend. Installation does not grant live execution. This installer adapts [the lightweight August KAM installer](https://github.com/amiroo2021/kam/tree/4cc0d126199b2f89bb8a8f82f7fa249d2ccefabc); the trading payload is from the current product, not that historical release. Choose **one** trading product on a host. This is not an automatic migration of a different deployment or existing custody.

## First install

Use an independent root terminal on the existing Hermes server. A normal install asks you to type `RESTART` before it restarts the selected gateway to load its plugin; it does not start another bot. WebTrade and WebTrade2 are included by default. Before installing, privately edit the selected Hermes profile's `.env` to provide `WEB_PASSWORD`, `WEB_SESSION_SECRET`, `WEBTRADE2_PASSWORD` and `WEBTRADE2_SESSION_SECRET`. Choose strong passwords and stable, random session secrets; do not paste them into shell history. Keep the existing Telegram credentials. The installer does not rewrite `.env`.

```sh
cd /root
git clone --branch v0.1.0a8 --single-branch https://github.com/amiroo2021/kam.git kam-v0.1.0a8
cd kam-v0.1.0a8
./install.sh
./verify.sh
```

The two web frontends default to `http://SERVER_IP:9001` and `http://SERVER_IP:9009`. Password authentication does not encrypt HTTP: restrict reachability with a firewall/VPN or put HTTPS in front before using them over an untrusted network. In Telegram use `/trade` and `/tradespot` in the existing bot. For Telegram only, select `--frontends telegram` at first installation.

`./install.sh --dry-run` checks the selected Telegram host layout before installing anything. Native registration is preferred. On supported older stock Hermes the plugin attaches at verified application-build points, including retry, without editing Hermes files. Unknown layouts and conflicting trade routes are refused before dependency provisioning. On hosts whose authorization API cannot check topic scope, topic-scoped requests are denied; use an authorized DM.

An install automatically looks for an intact product **and** Apex worker pair in this product's prior release directories. Both must pass the pinned package, interpreter, integrity and worker checks. A reused pair stays in place: keep its original directory. To nominate an existing pair explicitly, use `--reuse-from /opt/kam/envs/NAME` (or an eligible release directory). If no eligible pair survives a previous failed install, normal provisioning is necessary.

`--dry-run` prints a plan without installing. `--no-restart` stages a pending first installation without changing service state; rerun without it to activate. It is not a live hot-update switch. Use `--hermes-root PATH`, `--hermes-home PATH` or `--gateway-scope system|root-user` if discovery needs disambiguation. See `./install.sh --help` for the exact options.

## Updates and failure handling

From the operator checkout run `./update.sh`, then `./verify.sh`. Update selects a compatible tagged revision; it preserves the installed frontend selection. The product source and isolated product/worker environments live under `/opt/kam/releases/`. TradeCore is installed at the published pin in `RELEASE.json`. Neither installer requires a separate manual TradeCore installation.

If activation fails, the installer attempts to restore the files it changed and the prior service state. If restoration reports a conflict, retain the private backup and inspect the failure rather than forcing a retry. Never delete, restore over, or replay trading journals to repair installation. Existing unrelated plugins, Backtest data, memory and scheduled tasks are not installation targets.

See [rights and third-party notices](RIGHTS.md) and [LICENSE](LICENSE).
