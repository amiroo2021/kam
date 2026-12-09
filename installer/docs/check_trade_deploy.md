# Trade deployment consistency check

Read-only comparison of the git commit, the runtime trees the services actually load, and whether those processes started before the files were written.

The checker never copies files, edits configuration, restarts services, or places orders. It does not read `.env` files, journals, caches, or credentials.

`--commit` compares blobs. It is not the deployed commit. If `/root/.config/hermes/trade-deploy-expected.json` is missing, the expected deployed commit is `unknown`. A file on disk is not treated as a loaded module.

The gateway pin is `installer/pin_trade_src.py`. It redirects only `plugins.trade` when that unit starts it. Other Hermes imports stay on the install tree.

## Run

From the repository root:

```bash
python3 installer/check_trade_deploy.py
python3 installer/check_trade_deploy.py --json
```

`--commit` defaults to `origin/main`. `--overrides` defaults to `installer/trade_deploy_overrides.json`. An override is a path that may differ from git on purpose. It is reported, not treated as a failure.

Exit 0 means no missing files, hash mismatches, unexpected files, tree differences, or restart-pending files. Exit 1 means at least one of those findings. Documented overrides alone do not fail the check.

## What it covers

It discovers Telegram gateway, WebTrade, and WebTrade2 from systemd and `/proc/<pid>/environ`. `HERMES_PYTHON_SRC_ROOT` wins over `PYTHONPATH`. It does not assume `/usr/local/lib/hermes-agent`.

Compared files are tracked `plugins/trade/**/*.py` except tests. Reports are split into missing, modified, unexpected, tree differences, GitHub updates not deployed, restart pending, and intentional overrides.
