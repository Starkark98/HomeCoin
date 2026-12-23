"""Runs the HomeCoin test suite on throwaway installations, then deletes them. With the project's Python environment:

    python tests/run_tests.py                 # everything (fuzz: 3000 requests, random seed), one process per module
    python tests/run_tests.py --quick         # fuzz with 500 requests
    python tests/run_tests.py fuzz --seed 42 --rounds 10000
    python tests/run_tests.py upgrade --upgrade-from v2.6.1,v2.0.0
    python tests/run_tests.py regression      # only one module (regression | fuzz | upgrade | linux)
"""
import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
MODULES = ("regression", "fuzz", "upgrade", "linux")


def run_all(args):
    """One process per module, at the same time: each has its own temporary data folder. Output printed in order."""
    started = time.time()
    procs = [(m, subprocess.Popen([sys.executable, str(Path(__file__).resolve()), m, *args], stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT, env={**os.environ, "PYTHONIOENCODING": "utf-8"})) for m in MODULES]
    failed = []
    for m, p in procs:
        out = p.communicate()[0].decode("utf-8", "replace")
        print(f"==== {m}\n{out}", flush=True)
        if p.returncode:
            failed.append(m)
    print(f"{'FAILED: ' + ', '.join(failed) if failed else 'All modules OK'} ({time.time() - started:.0f} s)")
    return 1 if failed else 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("only", nargs="?", choices=MODULES)
    ap.add_argument("--upgrade-from", help="tags to upgrade from, e.g. v2.6.1,v2.0.0 (default: previous release + v1.2.2)")
    ap.add_argument("--quick", action="store_true")
    ap.add_argument("--seed", type=int)
    ap.add_argument("--rounds", type=int)
    a = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    # leftovers of interrupted runs (made-up data only)
    for old in Path(tempfile.gettempdir()).glob("homecoin-test-*"):
        if time.time() - old.stat().st_mtime > 3600:
            shutil.rmtree(old, ignore_errors=True)
    if not a.only:
        return run_all(sys.argv[1:])
    if a.seed is not None:
        os.environ["HC_FUZZ_SEED"] = str(a.seed)
    if a.upgrade_from:
        os.environ["HC_UPGRADE_FROM"] = a.upgrade_from
    if a.rounds or a.quick:
        os.environ["HC_FUZZ_ROUNDS"] = str(a.rounds or 500)
    sys.path.insert(0, str(HERE))
    suite = unittest.defaultTestLoader.loadTestsFromNames([f"test_{a.only}"])
    started = time.time()
    result = unittest.TextTestRunner(verbosity=1).run(suite)
    if os.environ.get("GITHUB_ACTIONS"):  # shown on the page of the run, readable without signing in (the logs are not)
        for test, trace in (result.failures + result.errors)[:8]:
            text = trace.strip()[-1500:].replace("%", "%25").replace("\r", "").replace("\n", "%0A")
            print(f"\n::error title={str(test).split(' ')[0]}::{text}", flush=True)
    print(f"\n{result.testsRun} tests, {len(result.failures)} failed, {len(result.errors)} errors, "
          f"{len(result.skipped)} skipped, {time.time() - started:.0f} s")
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
