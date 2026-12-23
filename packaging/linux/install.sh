#!/bin/sh
# Installs (or updates) HomeCoin for the current user: no root, no system files, no internet connection.
#   sh install.sh [--autostart | --no-autostart]
# Program: ~/.local/share/HomeCoin/app · your encrypted data: ~/.local/share/HomeCoin/data (never touched from here)
set -eu

fail() { printf '\n%s\n' "$1" >&2; exit 1; }

main() {
    [ "$(id -u)" != 0 ] || fail "Run this as your normal user, without sudo: HomeCoin is installed only for you."
    [ "$(uname -s)-$(uname -m)" = "Linux-x86_64" ] || fail "This package is for 64-bit Linux PCs (x86_64). This one is: $(uname -s) $(uname -m)"

    here=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd -P)
    [ -f "$here/run.py" ] && [ -x "$here/python/bin/python3" ] || fail "Extract the whole HomeCoin archive first, then run install.sh from its folder."

    auto=ask
    for a in "$@"; do
        case $a in
            --autostart|--no-autostart) auto=$a ;;
            *) fail "Usage: sh install.sh [--autostart | --no-autostart]" ;;
        esac
    done

    # the libraries need glibc 2.28 or newer: say it now, before changing anything
    (cd "$here" && python/bin/python3 -E -s -B -c 'import sqlcipher3, cryptography, flask, waitress, openpyxl') ||
        fail "HomeCoin cannot run on this system (see above). It needs glibc 2.28 or newer: Debian 10+, Ubuntu 20.04+, Fedora, Mint 20+ and similar. Alpine and other musl systems are not supported."

    # XDG_DATA_HOME counts only if it is an absolute path, as in the program
    case ${XDG_DATA_HOME:-} in /*) share=$XDG_DATA_HOME ;; *) share=$HOME/.local/share ;; esac
    base=$share/HomeCoin
    app=$base/app

    if command -v pgrep >/dev/null 2>&1 && pgrep -u "$(id -u)" -f -- "$app/run.py" >/dev/null 2>&1; then
        fail "HomeCoin is running: close it first (⋯ → Close HomeCoin), then run install.sh again."
    fi

    if [ "$auto" = ask ]; then
        auto=
        if [ -t 0 ] && [ ! -d "$app" ]; then
            printf 'Start HomeCoin when you log in (locked, without opening the browser)? [y/N] '
            read -r answer || answer=
            case $answer in [yY]*) auto=--autostart ;; esac
        fi
    fi

    if [ "$here" != "$app" ]; then
        mkdir -p "$base"
        chmod 700 "$base"
        rm -rf "$app.new"
        cp -R "$here/." "$app.new"
        : > "$app.new/.installed"
        rm -rf "$app.previous"
        [ ! -d "$app" ] || mv "$app" "$app.previous"
        mv "$app.new" "$app" || { [ ! -d "$app.previous" ] || mv "$app.previous" "$app"; fail "Installation failed: nothing was changed."; }
        rm -rf "$app.previous"
    fi
    # shellcheck disable=SC2086  # empty = no argument
    (cd "$app" && python/bin/python3 -E -s -m homecoin.linux install $auto)

    printf '\nHomeCoin is installed. Open it from the applications menu, or with:\n  %s\n' "$HOME/.local/bin/homecoin"
    printf 'You can delete the folder you extracted. To remove HomeCoin:\n  sh "%s/uninstall.sh"\n' "$app"
}

main "$@"
exit
