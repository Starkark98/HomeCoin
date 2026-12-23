"""Builds HomeCoin-<version>-linux-x86_64.tar.gz: the program, its own Python and the libraries. Runs on Windows and Linux.

    python packaging/linux/build.py --out dist                  # from the working copy
    python packaging/linux/build.py --ref v2.8.0 --out dist     # from a tag (releases)

Nothing is compiled: the program files come from git, Python from python-build-standalone (pinned by SHA-256), the
libraries from requirements.lock (wheels only, with their hashes). The .tar inside is the same byte for byte wherever it
is built (printed as "tar SHA-256"), so the published package can be compared with the one tested by GitHub Actions.
"""
import argparse
import gzip
import hashlib
import io
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PY_VERSION, PY_RELEASE = "3.14.11", "20261215"
PY_NAME = f"cpython-{PY_VERSION}+{PY_RELEASE}-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz"
PY_URL = f"https://github.com/astral-sh/python-build-standalone/releases/download/{PY_RELEASE}/{PY_NAME.replace('+', '%2B')}"
PY_SHA256 = "af8720bd1e0d71d84f3da6cbf0d8ac93fc1bc381e868f173c880a3f134bd0b19"
PLATFORMS = ("manylinux_2_28_x86_64", "manylinux_2_17_x86_64", "manylinux2014_x86_64")
TOP = "HomeCoin"
# versioned files that the package does not need: GitHub and Windows files, tests, this folder (its scripts go to the top)
EXCLUDE = re.compile(r"(\.github/|tests/|packaging/|\.git\w+$|CLAUDE\.md$|requirements\.txt$|[^/]+\.(cmd|ps1)$)")
NEVER = re.compile(r"(^|/)(data(\.[^/]*)?|\.venv|demo-data|__pycache__)/|\.(db|hcbackup|csv|xlsx)$|(^|/)(keystore|WORKLOG-|STORIA-)")
TEXT = re.compile(r"\.(py|js|css|html|json|md|txt|svg|sh|lock)$|(^|/)LICENSE$")
# parts of Python that HomeCoin never uses (headers, tests, Tk, IDLE, pip, the library for embedding Python in C programs)
PY_SKIP = re.compile(r"python/(include/|share/|lib/(libpython|pkgconfig/|tcl|tk|itcl|thread|libtcl|libtk)|lib/python3\.\d+/(test|idlelib|"
                     r"turtledemo|tkinter|ensurepip|site-packages|config-[^/]*|lib-dynload/_tkinter[^/]*)(/|$)|bin/(pip|idle|pydoc|python3?[\d.]*-config))")


def git(*args):
    exe = shutil.which("git")
    if not exe:  # Windows without git on PATH: the one of GitHub Desktop
        import os
        found = sorted(Path(os.environ.get("LOCALAPPDATA", "")).glob("GitHubDesktop/app-*/resources/app/git/cmd/git.exe"))
        exe = str(found[-1]) if found else sys.exit("git not found")
    return subprocess.run([exe, "--no-pager", "-C", str(ROOT), "-c", "core.autocrlf=false", *args], check=True,
                          capture_output=True).stdout


def program_files(ref):
    """{path: bytes} of the versioned files (of the tag, or as they are now), text files with Linux line endings."""
    if ref:
        with tarfile.open(fileobj=io.BytesIO(git("archive", "--format=tar", ref))) as t:
            files = {m.name: t.extractfile(m).read() for m in t if m.isfile()}
    else:
        names = git("ls-files", "-z", "--cached", "--others", "--exclude-standard").decode().split("\0")
        files = {n: (ROOT / n).read_bytes() for n in names if n and (ROOT / n).is_file()}
    files = {n: d.replace(b"\r\n", b"\n") if TEXT.search(n) else d for n, d in files.items()}
    out = {n: d for n, d in files.items() if not EXCLUDE.match(n)}
    for s in ("install.sh", "uninstall.sh"):
        out[s] = files[f"packaging/linux/{s}"]
    bad = [n for n in out if NEVER.search(n)]
    if bad:
        sys.exit(f"files that must not be published: {bad}")
    return out


def python_archive(cache):
    cache.mkdir(parents=True, exist_ok=True)
    f = cache / PY_NAME
    if not f.exists():
        print("downloading", PY_URL)
        with urllib.request.urlopen(PY_URL, timeout=120) as r:
            data = r.read()
        if hashlib.sha256(data).hexdigest() != PY_SHA256:
            sys.exit("Python archive: SHA-256 does not match")
        f.write_bytes(data)
    if hashlib.sha256(f.read_bytes()).hexdigest() != PY_SHA256:
        sys.exit(f"Python archive: SHA-256 does not match ({f})")
    return f


def wheels(lock, folder):
    """Downloads the wheels of requirements.lock for Linux: pip refuses any file whose hash is not in the lock."""
    (folder / "requirements.lock").write_bytes(lock)
    subprocess.run([sys.executable, "-m", "pip", "download", "--quiet", "--disable-pip-version-check", "--no-deps",
                    "--require-hashes", "--only-binary=:all:", *(x for p in PLATFORMS for x in ("--platform", p)),
                    "--python-version", ".".join(PY_VERSION.split(".")[:2]), "--implementation", "cp",
                    "-d", str(folder), "-r", str(folder / "requirements.lock")], check=True)
    return sorted(folder.glob("*.whl"))


def build(ref, out, cache):
    items = {}  # path in the package → (bytes, executable) or a link target
    for n, d in program_files(ref).items():
        items[n] = (d, n.endswith(".sh"))
    version = re.search(rb'^VERSION = "([\d.]+)"', items["homecoin/app.py"][0], re.M).group(1).decode()
    if ref and ref != f"v{version}":
        sys.exit(f"{ref}, but VERSION in the code is {version}")
    with tarfile.open(python_archive(cache)) as t:
        for m in t:
            if m.isdir() or PY_SKIP.match(m.name):
                continue
            if m.issym():
                items[m.name] = m.linkname
            elif m.isfile() or m.islnk():
                items[m.name] = (t.extractfile(m).read(), bool(m.mode & 0o100))
            else:
                sys.exit(f"unexpected entry in the Python archive: {m.name}")
    links = [n for n, v in items.items() if isinstance(v, str)]
    for n in links:  # links to parts left out go too
        if str((Path(n).parent / items[n]).as_posix()) not in items:
            del items[n]
    site = f"python/lib/python{'.'.join(PY_VERSION.split('.')[:2])}/site-packages/"
    with tempfile.TemporaryDirectory(prefix="homecoin-wheels-") as td:
        found = wheels(items["requirements.lock"][0], Path(td))
        for w in found:
            with zipfile.ZipFile(w) as z:
                for i in z.infolist():
                    top = i.filename.split("/")[0]
                    if top.endswith(".data"):
                        sys.exit(f"{w.name}: installation scheme not handled ({i.filename})")
                    if not i.is_dir():
                        items[site + i.filename] = (z.read(i), False)
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.GNU_FORMAT) as t:
        for n in sorted(items):
            v, ti = items[n], tarfile.TarInfo(f"{TOP}/{n}")
            ti.mtime = 1577836800  # fixed (2020-01-01): the result depends only on the content
            if isinstance(v, str):
                ti.type, ti.linkname, ti.mode = tarfile.SYMTYPE, v, 0o777
                t.addfile(ti)
            else:
                ti.size, ti.mode = len(v[0]), 0o755 if v[1] else 0o644
                t.addfile(ti, io.BytesIO(v[0]))
    out.mkdir(parents=True, exist_ok=True)
    target = out / f"HomeCoin-{version}-linux-x86_64.tar.gz"
    with open(target, "wb") as f, gzip.GzipFile(filename="", fileobj=f, mode="wb", compresslevel=9, mtime=0) as g:
        g.write(raw.getvalue())
    print(f"package: {target} ({target.stat().st_size / 1e6:.1f} MB, {len(items)} files, {len(found)} libraries)")
    print("tar SHA-256:", hashlib.sha256(raw.getvalue()).hexdigest())
    print("SHA-256:", hashlib.sha256(target.read_bytes()).hexdigest())
    return target


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--ref", help="tag to build (default: the working copy)")
    p.add_argument("--out", type=Path, default=ROOT / "dist")
    p.add_argument("--cache", type=Path, default=ROOT / "dist" / "cache", help="where the Python archive is kept")
    a = p.parse_args()
    build(a.ref, a.out, a.cache)
