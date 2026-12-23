"""Linux desktop integration, for the current user only (never root): applications menu, start at login, the `homecoin`
command and the homecoin:// link. Called by install.sh / uninstall.sh (python -m homecoin.linux …) and by run.py.

Only small text files in the user's own folders (freedesktop.org standards), all listed in files(); nothing here reads or
touches the data folder.
"""
import argparse
import os
import subprocess
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
MARK = "# HomeCoin launcher (created by install.sh, removed by uninstall.sh)"


def _home(var, *default):
    """An XDG base folder: the variable only if it is an absolute path (as the standard asks), else the default."""
    v = os.environ.get(var) or ""
    return Path(v) if os.path.isabs(v) else Path.home().joinpath(*default)


def files():
    apps = _home("XDG_DATA_HOME", ".local", "share") / "applications"
    return {"menu": apps / "homecoin.desktop", "link": apps / "homecoin-link.desktop",
            "autostart": _home("XDG_CONFIG_HOME", ".config") / "autostart" / "homecoin.desktop",
            "command": Path.home() / ".local" / "bin" / "homecoin"}


def python_args(base=None):
    """The interpreter that runs this copy. The bundled Python ignores PYTHON* variables and the user's own packages."""
    own = Path(base or BASE_DIR) / "python" / "bin" / "python3"
    return [str(own), "-E", "-s"] if own.exists() else [sys.executable]


def exec_line(args):
    """Exec= value: every argument quoted as the Desktop Entry standard asks. No field code (%u): a homecoin:// link
    starts HomeCoin and its text never reaches the command."""
    out = []
    for a in map(str, args):
        if "\n" in a or "\r" in a:
            raise ValueError("line break in a path")
        for ch in '\\"`$':
            a = a.replace(ch, "\\" + ch)
        out.append('"' + a.replace("\\", "\\\\").replace("%", "%%") + '"')  # second escape: any string value of the file
    return " ".join(out)


def entry(args, base, **extra):
    icon = str(Path(base) / "icon" / "HomeCoin-256.png").replace("\\", "\\\\")
    lines = {"Type": "Application", "Name": "HomeCoin", "Comment": "Your household finances, encrypted on your PC",
             "Exec": exec_line(args), "Icon": icon, "Terminal": "false", **extra}
    return "[Desktop Entry]\n" + "".join(f"{k}={v}\n" for k, v in lines.items())


def _write(path, text, mode=0o644):
    """True if the file changed."""
    try:
        if path.read_text("utf-8") == text:
            return False
    except (OSError, UnicodeDecodeError):
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, "utf-8", newline="\n")
    path.chmod(mode)
    return True


def _tool(*args):
    """A desktop tool, if there is one: a missing or failing tool never stops HomeCoin."""
    try:
        subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
    except (OSError, subprocess.SubprocessError):
        pass


def register_link(port=8765, base=None):
    """homecoin:// for the current user (the "Reopen HomeCoin" button): a hidden entry with a fixed command."""
    base = Path(base or BASE_DIR)
    args = [*python_args(base), base / "run.py", "--no-browser"] + (["--port", port] if port != 8765 else [])
    f = files()["link"]
    if _write(f, entry(args, base, NoDisplay="true", MimeType="x-scheme-handler/homecoin;")):
        _tool("update-desktop-database", str(f.parent))
        _tool("xdg-mime", "default", f.name, "x-scheme-handler/homecoin")


def install(autostart=None, base=None):
    """Menu entry, command and link. autostart: True / False, or None = as it is now (an update keeps the choice)."""
    base, f = Path(base or BASE_DIR), files()
    run = [*python_args(base), base / "run.py"]
    _write(f["menu"], entry(run, base, Categories="Office;Finance;", Keywords="budget;money;finance;expenses;",
                            StartupNotify="false"))
    if autostart or (autostart is None and f["autostart"].exists()):
        _write(f["autostart"], entry([*run, "--background"], base))
    elif autostart is False:
        f["autostart"].unlink(missing_ok=True)
    if not f["command"].exists() or _ours(f["command"]):  # never replace someone else's "homecoin"
        quoted = " ".join("'" + str(a).replace("'", "'\\''") + "'" for a in run)
        _write(f["command"], f'#!/bin/sh\n{MARK}\nexec {quoted} "$@"\n', 0o755)
    register_link(base=base)
    _tool("update-desktop-database", str(f["menu"].parent))


def _ours(path):
    try:
        return MARK in path.read_text("utf-8")
    except (OSError, UnicodeDecodeError):
        return False


def uninstall():
    f = files()
    for k in ("menu", "link", "autostart"):
        f[k].unlink(missing_ok=True)
    if _ours(f["command"]):
        f["command"].unlink()
    _tool("update-desktop-database", str(f["menu"].parent))


def notify(text):
    """An error when HomeCoin was started from the menu, where nobody sees the terminal output."""
    _tool("notify-send", "--app-name=HomeCoin", "HomeCoin", text)


def main(argv=None):
    p = argparse.ArgumentParser(prog="homecoin.linux")
    p.add_argument("action", choices=("install", "uninstall"))
    g = p.add_mutually_exclusive_group()
    g.add_argument("--autostart", dest="autostart", action="store_true", default=None)
    g.add_argument("--no-autostart", dest="autostart", action="store_false")
    a = p.parse_args(argv)
    install(a.autostart) if a.action == "install" else uninstall()


if __name__ == "__main__":
    main()
