# KAM Classic — offline release candidate

Classic is the direct-execution product. A fresh rehearsal installs with an empty direct grant.

[Offline install and update](installer/OFFLINE-INSTALL.md) gives the exact artifact, cache preparation, fresh install and update commands for a disposable, credential-free systemd guest. The installer verifies both dependency closures and stages an isolated worker and signer libraries; it never fetches the latest branch.

See the [private lifecycle contract](installer/PRIVATE-RELEASE.md) for safety gates, role selection and interrupted changes. This snapshot grants no publication, deployment, execution or redistribution authority.

Release scope: pinned TradeCore 0.1.0a5; Telegram /trade, WebTrade and WebTrade2 release entrypoints. This source review does not package a Hermes distribution, MT5 bridge, secondary standalone web apps or historical research datasets. Optional external components must not be assumed available. For immutable-source identity use the full approved product commit, not a branch name or the plugin API version. See RIGHTS.md.
