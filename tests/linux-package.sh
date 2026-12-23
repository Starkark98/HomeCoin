#!/bin/sh
# Real life of the Linux package on this system: install, start, create data, one-click update, install again, uninstall.
#   sh tests/linux-package.sh <package.tar.gz> <folder where it was extracted>
# WARNING: installs into the current HOME. Meant for GitHub Actions and containers (throwaway HOME), not for your own PC.
set -eu
tarball=$1 src=$2
app=$HOME/.local/share/HomeCoin/app
data=$HOME/.local/share/HomeCoin/data
cmd=$HOME/.local/bin/homecoin
py="$app/python/bin/python3 -E -s"
[ ! -e "$HOME/.local/share/HomeCoin" ] || { echo "HomeCoin is already in this HOME: refusing to touch it"; exit 1; }

check() { "$@" || { echo "FAILED: $*"; exit 1; }; }  # ("a && b" would not stop the script when a fails)
step() { printf '\n== %s\n' "$1"; }
api() {  # method path [json]: prints the answer; fails on an HTTP error
    # shellcheck disable=SC2086
    $py - "$@" <<'EOF'
import http.cookiejar, os, sys, urllib.request
jar = http.cookiejar.LWPCookieJar(os.path.expanduser("~/cookies.txt"))
if os.path.exists(jar.filename):
    jar.load(ignore_discard=True)
req = urllib.request.Request("http://127.0.0.1:8765" + sys.argv[2], method=sys.argv[1], data=sys.argv[3].encode() if len(sys.argv) > 3 else None,
                             headers={"X-HomeCoin": "1", "Origin": "http://127.0.0.1:8765", "Content-Type": "application/json"})
print(urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar)).open(req, timeout=30).read().decode()[:2000])
jar.save(ignore_discard=True)
EOF
}
wait_up() { for _ in $(seq 60); do api GET /api/auth/status >/dev/null 2>&1 && return 0; sleep 0.5; done; echo "HomeCoin did not start"; cat "$HOME/log.txt"; exit 1; }
wait_down() { for _ in $(seq 60); do api GET /api/auth/status >/dev/null 2>&1 || return 0; sleep 0.5; done; echo "HomeCoin did not stop"; exit 1; }
start() { "$cmd" --no-browser >"$HOME/log.txt" 2>&1 & wait_up; }

step "install"
sh "$src/install.sh" --autostart
for f in "$HOME/.local/share/applications/homecoin.desktop" "$HOME/.local/share/applications/homecoin-link.desktop" \
         "$HOME/.config/autostart/homecoin.desktop" "$cmd" "$app/.installed"; do [ -f "$f" ] || { echo "missing $f"; exit 1; }; done

step "start, set up, folder readable only by the user"
start
api POST /api/auth/setup '{"password": "Made-up-Quokka-42"}' >/dev/null
api GET /api/auth/folder | grep -q '"folder_others":\[\]' || { echo "data folder open to others"; ls -ld "$data"; exit 1; }
check [ "$(stat -c %a "$data")" = 700 ]
check [ "$(stat -c %a "$data/homecoin.db")" = 600 ]
api GET /api/update | grep -q '"kind":"linux"'

step "install.sh refuses while HomeCoin is running"
if command -v pgrep >/dev/null 2>&1; then
    if sh "$src/install.sh" --no-autostart 2>/dev/null; then echo "it did not refuse"; exit 1; fi
fi

step "update with the real package, restart as the app does"
# shellcheck disable=SC2086
(cd "$app" && $py -c "
import sys
from pathlib import Path
from homecoin import updater
print('previous version kept in', updater.apply_linux(Path(sys.argv[1])))
updater.restart(port=8765)" "$tarball")
check [ -f "$app/.installed" ]
check [ -d "$app.previous" ]
check [ ! -e "$app.new" ]
api POST /api/auth/quit '{}' >/dev/null   # the new one is waiting for the port
sleep 2
wait_up
api POST /api/auth/login '{"password": "Made-up-Quokka-42"}' >/dev/null
api GET /api/meta >/dev/null
api POST /api/auth/quit '{}' >/dev/null
wait_down

step "install over the installed version, then uninstall: the data stays"
sh "$src/install.sh" --no-autostart
check [ ! -e "$HOME/.config/autostart/homecoin.desktop" ]
sh "$app/uninstall.sh"
check [ ! -e "$app" ]
check [ ! -e "$app.previous" ]
check [ ! -e "$cmd" ]
check [ ! -e "$HOME/.local/share/applications/homecoin.desktop" ]
check [ -f "$data/homecoin.db" ]
printf '\nOK\n'
