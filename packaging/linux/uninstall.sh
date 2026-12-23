#!/bin/sh
# Removes HomeCoin for the current user. Your encrypted data and backups stay where they are.
set -eu

main() {
    case ${XDG_DATA_HOME:-} in /*) share=$XDG_DATA_HOME ;; *) share=$HOME/.local/share ;; esac
    base=$share/HomeCoin
    app=$base/app
    [ -f "$app/.installed" ] || { echo "HomeCoin is not installed for this user ($app)." >&2; exit 1; }
    if command -v pgrep >/dev/null 2>&1 && pgrep -u "$(id -u)" -f -- "$app/run.py" >/dev/null 2>&1; then
        echo "HomeCoin is running: close it first (⋯ → Close HomeCoin), then run uninstall.sh again." >&2
        exit 1
    fi
    case ${HOMECOIN_DATA_DIR:-} in
        "$app"|"$app"/*) echo "Your data folder is inside the program folder ($HOMECOIN_DATA_DIR): move it out first." >&2; exit 1 ;;
    esac
    (cd "$app" && python/bin/python3 -E -s -m homecoin.linux uninstall)
    cd /
    rm -rf "$app" "$app.previous" "$app.new" "$base/updates"
    printf 'HomeCoin has been removed.\n'
    [ ! -d "$base/data" ] || printf 'Your encrypted data was kept in:\n  %s\nDelete that folder only if you no longer need it.\n' "$base/data"
}

main "$@"
exit
