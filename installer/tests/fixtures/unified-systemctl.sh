#!/bin/sh
# isolated unit fixture -- mounted only inside the disposable test namespace
set -eu
unit=
for arg in "$@"; do case "$arg" in *.service) unit=$arg ;; esac; done
for arg in "$@"; do case "$arg" in unmask|start) printf '%s %s\n' "$arg" "$unit" >> /run/fixture-mutations; exit 0;; esac; done
case "$unit" in
  kam-socket-hermes-gateway.service) role=telegram;;
  kam-socket-webtrade.service) role=webtrade;;
  kam-socket-webtrade2.service) role=webtrade2;;
  hermes-gateway.service|webtrade.service|webtrade2.service)
    if test -f /run/fixture-masked; then state=masked; else state=loaded; fi
    printf 'LoadState=%s\nActiveState=inactive\nSubState=dead\nMainPID=0\nControlGroup=\n' "$state"; exit 0;;
  *) exit 2;;
esac
read -r pid < "/run/fixture-$role" || test -n "$pid"
if ! kill -0 "$pid" 2>/dev/null; then printf 'LoadState=loaded\nActiveState=inactive\nSubState=dead\nMainPID=0\nControlGroup=\n'; exit 0; fi
printf 'LoadState=loaded\nActiveState=active\nSubState=running\nMainPID=%s\nControlGroup=\n' "$pid"
