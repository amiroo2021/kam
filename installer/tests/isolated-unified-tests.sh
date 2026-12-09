#!/bin/sh
# Read-only source mount; no host /etc, /run, home, DBus, service manager or credentials.
set -eu
if [ "$#" -lt 3 ]; then printf '%s\n' 'usage: isolated-unified-tests.sh PYTHON_PREFIX SITE_PACKAGES SOURCE_TREE [pytest options]' >&2; exit 2; fi
py=$(realpath "$1"); packages=$(realpath "$2"); source=$(realpath "$3"); shift 3
fixture=$(realpath "$(dirname "$0")/fixtures/unified-systemctl.sh")
test -x "$py/bin/python3" && test -d "$packages/pytest" && test -e "$source/plugins/trade/canonical.py" && test -x "$fixture"
# Make the Node executable (not its host home/config) available for browser-handler fixtures.
node_bin=$(command -v node || true)
if [ -n "$node_bin" ]; then set -- --dir /fixture-bin --ro-bind "$(realpath "$node_bin")" /fixture-bin/node -- /py/bin/python3 -B -m pytest -p no:cacheprovider "$@"; else set -- -- /py/bin/python3 -B -m pytest -p no:cacheprovider "$@"; fi
exec unshare -n env -i PATH=/usr/bin:/bin /bin/sh -ec '
 /usr/sbin/ip link set lo up
 exec /usr/bin/bwrap "$@"
' sandbox --die-with-parent --unshare-pid --unshare-cgroup --new-session \
 --ro-bind /usr/bin /usr/bin --ro-bind /usr/lib /usr/lib --ro-bind /usr/lib64 /usr/lib64 \
 --symlink usr/lib /lib --symlink usr/lib64 /lib64 --symlink usr/bin /bin \
 --ro-bind "$py" /py --ro-bind "$packages" /packages --ro-bind "$source" /src \
 --ro-bind "$fixture" /usr/bin/systemctl --ro-bind "$fixture" /unified-rehearsal-fixture \
 --dev /dev --proc /proc --tmpfs /etc --tmpfs /run --tmpfs /tmp --tmpfs /t --tmpfs /var --dir /var/lib \
 --dir /home/test/hermes --dir /root --symlink /src /root/kam-wt-lighter --chdir /src \
 --setenv PATH /fixture-bin:/py/bin:/usr/bin:/bin --setenv HOME /home/test --setenv TMPDIR /t --setenv HERMES_HOME /home/test/hermes \
 --setenv PYTHONPATH /src:/packages --setenv PYTHONDONTWRITEBYTECODE 1 --setenv PYTEST_DISABLE_PLUGIN_AUTOLOAD 1 \
 "$@"