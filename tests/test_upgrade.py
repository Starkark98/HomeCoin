"""Upgrade test: data created by a released version must open, unchanged, in the current code.

Since 2026-11-18 HomeCoin has real users. For each version under test (default: the previous published release and
v1.2.2, the oldest release that updates itself with signed manifests; override with HC_UPGRADE_FROM="v2.6.1,v2.0.0"):
  1. the code of that tag is extracted from the local repository (git archive) into the throwaway folder;
  2. a separate Python process runs THAT code: new installation with a password, the sample data of its own demo
     builder, a forced backup, a snapshot (row counts, account balances seen by its API), then lock;
  3. the current code opens the same data folder: sign in (migrations run), then sign out and in again (they must be
     idempotent), and checks schema version, integrity, row counts, the same balances, every page of every space
     without errors, and that a comparison with the backup made by the old version finds no difference.
Only made-up data, in the harness's temporary folder. Network blocked in both processes.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import unittest
from pathlib import Path

import harness as h
from harness import Client, dbm, appm

REPO = Path(__file__).resolve().parents[1]  # tags always come from this repository
# user data: these tables must keep exactly the same rows across an update
CORE = ("portfolios", "accounts", "categories", "transactions", "recurring", "rules", "holdings", "trades",
        "goals", "people", "valuations")
GETS = ["/api/meta", "/api/portfolios", "/api/transactions", "/api/recurring", "/api/upcoming", "/api/calendar",
        "/api/stats", "/api/report", "/api/report?all=1", "/api/split", "/api/budget", "/api/tools/mortgage",
        "/api/tools/emergency", "/api/goals", "/api/investments", "/api/tools/savings", "/api/audit",
        "/api/investments/rebalance", "/api/rules/suggestions", "/api/portfolio/composition",
        "/api/portfolio/costs", "/api/portfolio/correlation", "/api/portfolio/income", "/api/auto-backups",
        "/api/export/transactions?format=xlsx"]

OLD_SIDE = r'''
import json, os, socket, sys, urllib.request
old, data, password = sys.argv[1], sys.argv[2], sys.argv[3]
os.environ["HOMECOIN_DATA_DIR"] = data
os.environ.pop("HOMECOIN_DEMO", None)
sys.path.insert(0, old)
def blocked(*a, **k):
    raise OSError("network disabled in tests")
urllib.request.urlopen = blocked
socket.create_connection = blocked
from homecoin import db as dbm, security, demo
assert str(dbm.DATA_DIR) == data, "old version ignores HOMECOIN_DATA_DIR"
if hasattr(security, "SCRYPT"):
    security.SCRYPT.update({"n": 2 ** 14, "r": 8, "p": 1})
dbm.DATA_DIR.mkdir(parents=True, exist_ok=True)
vault = security.Vault()
try:
    vault.setup(password, "en")
except TypeError:
    vault.setup(password)
demo.build()
conn = dbm.connect()
tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
counts = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tables}
schema = conn.execute("PRAGMA user_version").fetchone()[0]
conn.close()
vault.lock_now()
from homecoin import app as appm
app = appm.create_app(8765)
app.config["SERVER_NAME"] = "127.0.0.1:8765"
c = app.test_client()
H = {"X-HomeCoin": "1", "Origin": "http://127.0.0.1:8765"}
r = c.post("/api/auth/login", json={"password": password}, headers=H)
assert r.status_code == 200, r.get_data(as_text=True)
balances = {}
for p in c.get("/api/portfolios", headers=H).get_json():
    pid = p["id"] if isinstance(p, dict) else p
    meta = c.get("/api/meta", headers={**H, "X-Portfolio": str(pid)}).get_json()
    balances[str(pid)] = {a["name"]: a["balance"] for a in meta["accounts"]}
backup = dbm.backup_now("manual", True) if "force" in dbm.backup_now.__code__.co_varnames else dbm.backup_now("manual")
c.post("/api/auth/logout", headers=H)
print("@@" + json.dumps({"counts": counts, "schema": schema, "balances": balances,
                         "backup": Path(backup).name if backup else None}, default=str))
'''.replace("import json, os,", "from pathlib import Path\nimport json, os,")


def git():
    base = Path(os.environ.get("LOCALAPPDATA", "")) / "GitHubDesktop"
    found = sorted(base.glob("app-*/resources/app/git/cmd/git.exe"))
    return str(found[-1]) if found else shutil.which("git")


def vkey(tag):
    return tuple(int(x) for x in re.findall(r"\d+", tag)[:3])


def versions_to_test(g):
    if os.environ.get("HC_UPGRADE_FROM"):
        return [t.strip() for t in os.environ["HC_UPGRADE_FROM"].split(",") if t.strip()]
    out = subprocess.run([g, "--no-pager", "-C", str(REPO), "tag", "--list", "v*"], capture_output=True, text=True,
                         check=True).stdout.split()
    tags = sorted((t for t in out if re.fullmatch(r"v\d+\.\d+\.\d+", t)), key=vkey)
    older = [t for t in tags if vkey(t) < vkey(appm.VERSION)]
    picks = [older[-1]] if older else []
    if "v1.2.2" in tags and "v1.2.2" not in picks:
        picks.append("v1.2.2")
    return picks


class Upgrade(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.git = git()
        if not cls.git or not (REPO / ".git").exists():
            raise unittest.SkipTest("git or the local repository not available: upgrade test skipped")
        cls.tags = versions_to_test(cls.git)

    def old_data(self, tag):
        """Runs the code of `tag` in its own process on a new data folder; returns (folder, snapshot)."""
        root = h.TMP / f"upgrade-{tag}"
        shutil.rmtree(root, ignore_errors=True)
        (root / "code").mkdir(parents=True)
        tar = root / "code.tar"
        subprocess.run([self.git, "--no-pager", "-C", str(REPO), "archive", "--format=tar", "-o", str(tar), tag],
                       check=True, capture_output=True)
        with tarfile.open(tar) as t:
            t.extractall(root / "code", filter="data")
        script = root / "old_side.py"
        script.write_text(OLD_SIDE, encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if k not in ("HOMECOIN_DATA_DIR", "HOMECOIN_DEMO", "PYTHONPATH")}
        env["PYTHONIOENCODING"] = "utf-8"
        r = subprocess.run([sys.executable, "-I", str(script), str(root / "code"), str(root / "data"), h.PASSWORD],
                           capture_output=True, text=True, encoding="utf-8", env=env, cwd=str(root), timeout=600)
        line = next((x for x in r.stdout.splitlines() if x.startswith("@@")), None)
        self.assertTrue(r.returncode == 0 and line, f"{tag} could not create its data:\n{r.stderr[-3000:]}")
        return root / "data", json.loads(line[2:])

    def test_upgrade_keeps_data_and_opens_cleanly(self):
        self.assertTrue(self.tags, "no earlier release found")
        for tag in self.tags:
            with self.subTest(upgrade_from=tag):
                self.check(tag)

    def check(self, tag):
        src, old = self.old_data(tag)
        # the check is worth something only if the old version really produced data and a backup
        self.assertGreater(old["counts"].get("transactions", 0), 100, f"{tag}: sample data missing")
        self.assertTrue(any(old["balances"].values()), f"{tag}: no balances read")
        self.assertTrue(old["backup"], f"{tag}: the old version made no backup")
        print(f"\n  {tag} (schema {old['schema']}) → {appm.VERSION} (schema {dbm.SCHEMA_VERSION}): "
              f"{old['counts']['transactions']} transactions, {sum(map(len, old['balances'].values()))} accounts")
        h.wipe_data()
        shutil.copytree(src, dbm.DATA_DIR)
        del h.SERVER_ERRORS[:]
        app = h.make_app()
        c = Client(app)
        for round_ in (1, 2):  # second sign-in: migrations must be idempotent
            c.ok("POST", "/api/auth/login", {"password": h.PASSWORD})
            conn = dbm.connect()
            try:
                self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], dbm.SCHEMA_VERSION)
                self.assertEqual([r[0] for r in conn.execute("PRAGMA integrity_check")], ["ok"])
                self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [], f"{tag}: foreign keys")
                for t in CORE:
                    if t in old["counts"]:
                        n = conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                        self.assertEqual(n, old["counts"][t], f"{tag} → {appm.VERSION}: rows of {t} changed")
            finally:
                conn.close()
            if round_ == 1:
                c.ok("POST", "/api/auth/logout")
        spaces = [p["id"] for p in c.ok("GET", "/api/portfolios")]
        for pid in spaces:
            s = c.as_space(pid)
            if str(pid) in old["balances"]:
                now = {a["name"]: a["balance"] for a in s.meta()["accounts"]}
                for name, bal in old["balances"][str(pid)].items():
                    self.assertEqual(now.get(name), bal, f"{tag}: balance of account {name!r} (space {pid}) changed")
            for path in GETS:
                r = s.get(path)
                if r.status_code != 200:
                    self.fail(f"{tag}: space {pid} {path} -> {r.status_code} {r.data[:200].decode('utf-8', 'replace')}")
                r.close()
        rep = c.ok("GET", "/api/auth/integrity")
        self.assertEqual((rep["pages_tampered"], rep["structure"], rep["foreign_key_errors"]), (0, ["ok"], 0))
        if old["backup"]:  # the old version's backup must be readable and equal to the migrated data
            cmp_ = c.ok("POST", "/api/backups/compare", {"backup": old["backup"]})
            for t, d in cmp_["tables"].items():
                self.assertEqual((len(d["deleted"]), len(d["changed"]), len(d["added"])), (0, 0, 0),
                                 f"{tag}: backup comparison finds differences in {t}: "
                                 f"{json.dumps({k: d[k][:3] for k in ('deleted', 'changed', 'added')})[:600]}")
        self.assertEqual(h.SERVER_ERRORS, [], f"{tag}: server errors")
        c.ok("POST", "/api/auth/logout")
