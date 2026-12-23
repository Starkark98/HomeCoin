"""HomeCoin regression tests: security, validation, guards against data corruption, calculations.

Made-up data only, on a throwaway installation (see harness.py). Run with run_tests.py.
"""
import datetime as dt
import io
import json
import os
import unittest

import harness as h
from harness import TODAY, days

from homecoin import db as dbm, security, services, util


def month_start():
    return TODAY.replace(day=1).isoformat()


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app, cls.c, cls.recovery = h.fresh()

    def status(self, r, *codes):
        self.assertIn(r.status_code, codes, r.get_data(as_text=True)[:300])
        return r.get_json(silent=True)

    def tearDown(self):
        errors, h.SERVER_ERRORS[:] = list(h.SERVER_ERRORS), []
        self.assertEqual(errors, [], "unhandled server errors:\n" + "\n".join(errors))


# ======================================================================= parsers

class Parsers(unittest.TestCase):
    def test_parse_number(self):
        for text, value in [("1.234,5", 1234.5), ("1234,5", 1234.5), ("1,234.5", 1234.5), ("9.014", 9.014),
                            ("1.234.567", 1234567), ("1,234,567", 1234567), ("€ 12", 12), ("−3,5", -3.5), (7, 7.0)]:
            self.assertAlmostEqual(util.parse_number(text), value, msg=text)
        self.assertIsNone(util.parse_number(""))
        self.assertIsNone(util.parse_number(True))
        for bad in ("abc", "nan", "inf", "1,2,3.4.5x"):
            with self.assertRaises(ValueError, msg=bad):
                util.parse_number(bad)

    def test_parse_amount(self):
        for text, cents in [("1.500", 150000), ("1.234,56 €", 123456), ("-1,234.56", -123456), ("(12,50)", -1250),
                            ("12,50-", -1250), ("+3", 300), ("0,1", 10), (12.345, 1234), ("EUR 1'000", 100000)]:
            self.assertEqual(util.parse_amount(text), cents, text)
        for bad in ("", None, True, "NaN", "inf", "abc", float("nan")):
            self.assertIsNone(util.parse_amount(bad), bad)

    def test_parse_date(self):
        for text, iso in [("31/12/2025", "2025-12-31"), ("2025-12-31", "2025-12-31"), ("20251231", "2025-12-31"),
                          ("31.12.25", "2025-12-31"), ("2025-12-31T10:00:00", "2025-12-31"), (45000, "2023-03-15")]:
            self.assertEqual(util.parse_date(text).isoformat(), iso, text)
        for bad in ("2025-13-01", "31/02/2025", "", None, "yesterday"):
            self.assertIsNone(util.parse_date(bad), bad)

    def test_parse_date_month_first(self):
        for text, iso in [("12/31/2025", "2025-12-31"), ("03/04/2026", "2026-03-04"), ("2025-12-31", "2025-12-31"),
                          ("1/5/26", "2026-01-05"), (45000, "2023-03-15")]:
            self.assertEqual(util.parse_date(text, "mdy").isoformat(), iso, text)
        self.assertEqual(util.parse_date("03/04/2026").isoformat(), "2026-04-03")  # day first stays the default
        self.assertIsNone(util.parse_date("31/12/2025", "mdy"))

    def test_detect_date_order(self):
        from homecoin import importer
        rows = lambda *v: [[x, "d", "1"] for x in v]
        self.assertEqual(importer.detect_date_order(rows("03/04/2026", "12/31/2026"), 0), ("mdy", "file"))
        self.assertEqual(importer.detect_date_order(rows("03/04/2026", "31/12/2026"), 0), ("dmy", "file"))
        self.assertEqual(importer.detect_date_order(rows("03/04/2026", "05/06/2026"), 0), ("dmy", "default"))
        self.assertEqual(importer.detect_date_order(rows("03/04/2026"), 0, "mdy"), ("mdy", "default"))
        self.assertEqual(importer.detect_date_order(rows("2026-12-31", "2026-01-13"), 0, "mdy"), ("mdy", "default"))
        self.assertEqual(importer.detect_date_order(rows("13/01/2026", "12/31/2026", "14/02/2026"), 0), ("dmy", "file"))
        self.assertEqual(importer.detect_date_order(rows("x"), None), ("dmy", "default"))
        self.assertEqual(importer.detect_date_order([[dt.date(2026, 1, 2)], [None], []], 0), ("dmy", "default"))

    def test_constant_principal_schedule(self):
        from homecoin import tools
        plan = tools.amortization(1200000, 6, 12, TODAY, method="constant")
        self.assertEqual(len(plan), 12)
        self.assertTrue(all(abs(r["capital"] - 100000) < 1e-6 for r in plan))
        self.assertAlmostEqual(plan[0]["interest"], 6000)       # 0.5% a month on the whole principal
        self.assertAlmostEqual(plan[-1]["interest"], 500)       # on the last share only
        self.assertTrue(all(a["installment"] > b["installment"] for a, b in zip(plan, plan[1:])))
        self.assertAlmostEqual(plan[-1]["residual"], 0)
        zero = tools.amortization(1000, 0, 3, TODAY, method="constant")  # 0% and a principal that does not divide evenly
        self.assertAlmostEqual(sum(r["capital"] for r in zero), 1000)
        mixed = tools.amortization(1200000, lambda k: 2 if k < 6 else 4, 12, TODAY, method="constant")
        self.assertAlmostEqual(mixed[6]["interest"], 600000 * 4 / 1200)
        short = tools.amortization(600000, 6, 12, TODAY, method="constant", capital=100000)  # prepayment: same share
        self.assertEqual(len(short), 6)
        french = tools.amortization(1200000, 6, 12, TODAY)
        self.assertGreater(sum(r["interest"] for r in french), sum(r["interest"] for r in plan))

    def test_payee_key_ignores_month_and_year(self):
        from homecoin import forecast
        self.assertEqual(forecast.payee_key("Salary - September 2026"), forecast.payee_key("Salary - October 2026"))
        self.assertEqual(forecast.clean_name("Home loan - 49/300"), "Home loan")

    def test_rule_matches(self):
        self.assertTrue(util.rule_matches("super", "POS SUPERMARKET 12"))
        self.assertFalse(util.rule_matches("market", "POS SUPERMARKET 12"))  # must start a word
        self.assertFalse(util.rule_matches("bar", "barber shop"))          # short = whole word
        self.assertTrue(util.rule_matches("bar", "Bar Sport"))


# ====================================================================== security

class Guard(Base):
    def test_host_check(self):
        self.status(self.c.get("/api/meta", headers={"Host": "evil.example"}), 403)

    def test_writes_need_custom_header_and_local_origin(self):
        raw = self.c.c
        self.status(raw.post("/api/accounts", json={"name": "No header"}, headers={"X-Portfolio": str(self.c.space)}), 403)
        self.status(self.c.post("/api/accounts", {"name": "Evil origin"}, headers={"Origin": "http://evil.example"}), 403)
        self.status(self.c.post("/api/accounts", {"name": "Localhost origin"}, headers={"Origin": "http://localhost:8765"}), 201)

    def test_fetch_metadata_cross_site(self):
        self.status(self.c.get("/api/meta", headers={"Sec-Fetch-Site": "cross-site"}), 403)
        self.status(self.c.get("/api/meta", headers={"Sec-Fetch-Site": "same-origin"}), 200)

    def test_security_headers(self):
        r = self.c.get("/api/meta")
        self.assertIn("default-src 'self'", r.headers["Content-Security-Policy"])
        self.assertEqual(r.headers["X-Frame-Options"], "DENY")
        self.assertEqual(r.headers["Server"], "HomeCoin")
        self.assertEqual(r.headers["Cache-Control"], "no-store")
        self.assertIn("camera=()", r.headers["Permissions-Policy"])
        r = self.c.get("/")
        self.assertEqual(r.status_code, 200)
        self.assertIn("frame-ancestors 'none'", r.headers["Content-Security-Policy"])
        r.close()

    def test_static_path_traversal(self):
        for p in ("/static/../homecoin/app.py", "/static/..%2fhomecoin%2fapp.py", "/static/%2e%2e/run.py"):
            self.assertNotEqual(self.c.get(p).status_code, 200, p)

    def test_locked_without_session(self):
        anon = h.Client(self.app)
        r = anon.get("/api/meta")
        self.assertEqual(r.status_code, 401)
        self.assertTrue(r.get_json()["locked"])
        self.status(anon.get("/api/auth/status"), 200)
        self.status(anon.get("/api/backup"), 401)

    def test_data_encrypted_at_rest(self):
        self.assertTrue(dbm.is_encrypted(dbm.DB_PATH))
        self.c.ok("POST", "/api/import/bundle", {"accounts": [{"key": "a", "name": "Bundle at rest"}]})  # makes a backup
        backups = list(dbm.BACKUP_DIR.glob("homecoin-*.db"))
        self.assertTrue(backups)
        self.assertTrue(all(dbm.is_encrypted(b) for b in backups))
        rep = self.c.ok("GET", "/api/auth/integrity")
        self.assertEqual(rep["pages_tampered"], 0)
        self.assertEqual(rep["structure"], ["ok"])
        self.assertEqual(rep["foreign_key_errors"], 0)
        self.assertEqual(rep["plaintext_files"], [])
        ks = security.read_keystore()
        self.assertNotIn(h.PASSWORD, json.dumps(ks))


class Auth(Base):
    def test_password_rules(self):
        wipe_app = h.make_app()
        h.wipe_data()
        c = h.Client(wipe_app)
        for pw in ("short", "password123", "aaaaaaaaaa", " leading-space-pw", "trailing-space-pw "):
            self.status(c.post("/api/auth/setup", {"password": pw}), 400)
        self.status(c.post("/api/auth/setup", {"password": h.PASSWORD}), 200)
        self.status(c.post("/api/auth/setup", {"password": h.PASSWORD}), 409)
        type(self).app, type(self).c = wipe_app, c
        c.space = c.meta()["portfolio"]["id"]

    def test_recover_change_password_and_single_session(self):
        app, c, recovery = h.fresh()
        self.status(c.post("/api/auth/password", {"current": "wrong-password-1", "password": "New-pass-Wombat-7"}), 401)
        self.status(c.post("/api/auth/password", {"current": h.PASSWORD, "password": "12345678"}), 400)
        self.status(c.post("/api/auth/password", {"current": h.PASSWORD, "password": "New-pass-Wombat-7"}), 200)
        c.ok("POST", "/api/auth/logout", {})
        self.status(c.post("/api/auth/login", {"password": h.PASSWORD}), 401)
        self.status(c.post("/api/auth/recover", {"recovery_key": "AAAAA-BBBBB-CCCCC-DDDDD-EEEEE-FFFFF",
                                                 "password": "Third-pass-Koala-9"}), 401)
        r = c.ok("POST", "/api/auth/recover", {"recovery_key": recovery.lower().replace("-", " "), "password": "Third-pass-Koala-9"})
        self.assertNotEqual(r["recovery_key"], recovery)
        self.status(c.get("/api/meta"), 200)
        # a new sign-in closes the other session
        other = h.Client(app, c.space)
        self.status(other.post("/api/auth/login", {"password": "Third-pass-Koala-9"}), 200)
        self.status(other.get("/api/meta"), 200)
        self.status(c.get("/api/meta"), 401)
        self.status(h.Client(app).get("/api/meta"), 401)

    def test_kdf_upgrade_on_login(self):
        app, c, _ = h.fresh()
        self.assertEqual(security.read_keystore()["password"]["n"], h.FAST_SCRYPT["n"])
        security.SCRYPT["n"] = 2 ** 15
        try:
            c.ok("POST", "/api/auth/logout", {})
            c.ok("POST", "/api/auth/login", {"password": h.PASSWORD})
            self.assertEqual(security.read_keystore()["password"]["n"], 2 ** 15)
            c.ok("POST", "/api/auth/logout", {})
            c.ok("POST", "/api/auth/login", {"password": h.PASSWORD})
        finally:
            security.SCRYPT["n"] = h.FAST_SCRYPT["n"]

    def test_auto_lock(self):
        app, c, _ = h.fresh()
        self.status(c.put("/api/auth/settings", {"auto_lock": 7}), 400)
        self.status(c.put("/api/auth/settings", {"auto_lock": 5}), 200)
        token = c.ok("POST", "/api/auth/import-token", {"minutes": 15})["token"]
        v = h.vault_of(app)
        v.last_activity -= 6 * 60
        r = c.get("/api/meta")
        self.assertEqual(r.status_code, 401)
        self.assertIsNone(v.dek)
        self.status(h.Client(app).get("/api/meta", headers={"X-HomeCoin-Token": token}), 401)  # lock revokes the code

    def test_keystore_concurrent_reads_and_writes(self):
        # Windows refuses os.replace while another thread reads the file: was a rare 500 at sign-in (1.2.0)
        import threading
        h.fresh()
        stop, errors = [], []

        def reader():
            while not stop:
                try:
                    security.read_keystore()
                except Exception as e:
                    errors.append(repr(e))
        threads = [threading.Thread(target=reader) for _ in range(4)]
        for t in threads:
            t.start()
        try:
            for i in range(300):
                ks = security.read_keystore()
                ks["probe"] = i
                security.write_keystore(ks)
        finally:
            stop.append(1)
            for t in threads:
                t.join()
        self.assertEqual(errors, [])
        self.assertEqual(security.read_keystore()["probe"], 299)

    def test_old_vault_does_not_lock_another(self):
        old_app, _, _ = h.fresh()
        old = h.vault_of(old_app)
        app, c, _ = h.fresh()
        old.dek = b"x" * 32  # an earlier instance still "unlocked" with another key, then auto-locked
        old.lock_now()
        self.assertEqual(c.get("/api/meta").status_code, 200)

    @unittest.skipUnless(__import__("os").name == "nt", "Windows only")
    def test_data_folder_permissions(self):
        # with icacls and whoami, not PowerShell: it must work also where PowerShell is in constrained language mode
        import subprocess
        d = h.TMP / "acl-test"
        d.mkdir(exist_ok=True)
        (d / "keystore.json").write_text("{}")
        self.assertEqual(security.data_dir_access(d), [])  # a new folder in the user's temp: only you, SYSTEM, admins
        subprocess.run(["icacls", str(d), "/grant", "*S-1-5-32-545:(OI)(CI)R", "/Q"], check=True, capture_output=True)
        self.assertEqual(security.data_dir_access(d), ["Users"])
        self.assertEqual(security.restrict_data_dir(d), [])
        self.assertEqual((d / "keystore.json").read_text(), "{}")  # still readable
        self.assertEqual(security.data_dir_access(d), [])
        self.assertIsNone(security.data_dir_access(h.TMP / "does-not-exist"))  # cannot be checked: None, not an error

    def test_throttle_persists_across_restart(self):
        app, c, _ = h.fresh()
        c.ok("POST", "/api/auth/logout", {})
        for _ in range(security.FREE_ATTEMPTS + 1):
            self.status(c.post("/api/auth/login", {"password": "wrong-password-x"}), 401)
        self.status(c.post("/api/auth/login", {"password": h.PASSWORD}), 429)  # even the right one must wait
        restarted = h.Client(h.make_app())
        st = restarted.ok("GET", "/api/auth/status")
        self.assertGreater(st["retry_after"], 0)
        self.status(restarted.post("/api/auth/login", {"password": h.PASSWORD}), 429)

    def test_import_token_scope(self):
        app, c, _ = h.fresh()
        self.status(c.post("/api/auth/import-token", {"minutes": 3}), 400)
        token = c.ok("POST", "/api/auth/import-token", {"minutes": 15})["token"]
        script = h.Client(app, c.space)
        tok = {"X-HomeCoin-Token": token}
        self.status(script.get("/api/meta", headers=tok), 200)
        aid = self.status(script.post("/api/accounts", {"name": "Script account"}, headers=tok), 201)["id"]
        for method, path in (("GET", "/api/backup"), ("POST", "/api/restore"), ("GET", "/api/export/transactions"),
                             ("GET", "/api/export/report"), ("POST", "/api/auth/password"), ("POST", "/api/auth/import-token"),
                             ("GET", "/api/auth/integrity"), ("POST", "/api/backups/compare"), ("POST", "/api/backups/put-back"),
                             ("POST", "/api/backups/restore-all"), ("GET", "/api/backup-settings"),
                             ("POST", f"/api/accounts/{aid}/compare-backup")):  # 2.4.3: also the per-account comparison
            self.status(script.req(method, path, json={} if method == "POST" else None, headers=tok), 401)
        self.status(script.get("/api/meta", headers={"X-HomeCoin-Token": token + "x"}), 401)
        audit = c.ok("GET", "/api/audit")["items"]
        self.assertTrue(any("temporary code" in a["detail"] for a in audit if a["action"] == "Account created"))
        c.ok("DELETE", "/api/auth/import-token")
        self.status(script.get("/api/meta", headers=tok), 401)

    def test_quit_and_backup_reminder(self):
        import time
        app, c, _ = h.fresh()
        exited = []
        app.config["HC_EXIT"] = lambda: exited.append(True)  # instead of os._exit: the test process goes on
        self.assertIsNone(c.meta()["last_backup"])
        c.get("/api/backup")
        self.assertEqual(c.meta()["last_backup"], days(0))
        self.assertIsInstance(c.meta()["legacy_copies"], list)  # (depends on the real program folder: not inspected)
        token = c.ok("POST", "/api/auth/import-token", {"minutes": 15})["token"]
        script = h.Client(app, c.space)
        self.status(script.post("/api/auth/quit", {}, headers={"X-HomeCoin-Token": token}), 401)  # never with the import code
        self.status(h.Client(app).post("/api/auth/quit", {}), 401)
        self.status(c.c.post("/api/auth/quit", json={}, headers={"X-Portfolio": str(c.space)}), 403)  # CSRF header needed
        self.assertEqual(exited, [])
        r = c.post("/api/auth/quit", {})
        self.status(r, 200)
        time.sleep(0.8)
        self.assertEqual(exited, [True])
        self.status(c.get("/api/meta"), 401)  # locked
        c.ok("POST", "/api/auth/login", {"password": h.PASSWORD})
        self.assertEqual(c.ok("GET", "/api/audit")["items"][1]["action"], "HomeCoin closed")

    def test_audit_log(self):
        app, c, _ = h.fresh()
        c.ok("POST", "/api/auth/logout", {})
        self.status(c.post("/api/auth/login", {"password": "wrong-password-y"}), 401)
        c.ok("POST", "/api/auth/login", {"password": h.PASSWORD})
        items = c.ok("GET", "/api/audit")["items"]
        self.assertEqual(items[0]["kind"], "security")
        self.assertIn("after 1 failed attempt", items[0]["detail"])  # singular since 2.1
        self.assertNotIn("attempts", items[0]["detail"])
        self.status(c.get("/api/audit?kind=bogus"), 400)
        n = c.ok("GET", "/api/audit")["total"]
        c.ok("POST", "/api/import/bundle", {"dry_run": True, "accounts": [{"key": "a", "name": "Dry"}]})
        self.assertEqual(c.ok("GET", "/api/audit")["total"], n)  # a dry run is not logged

    def test_audit_logs_every_setting_once(self):
        """2.4.4: settings and configuration of every tab are logged; nothing when nothing changes; a setting saved
        while typing (budget, fair split) is one row per subject, with the value before the first change."""
        app, c, _ = h.fresh()
        actions = lambda: [(a["action"], a["detail"]) for a in c.ok("GET", "/api/audit?limit=50")["items"]]  # noqa: E731
        count = lambda: c.ok("GET", "/api/audit")["total"]  # noqa: E731
        c.ok("PUT", "/api/update/settings", {"auto": False})
        self.assertEqual(actions()[0][0], "Automatic update check changed")
        n = count()
        c.ok("PUT", "/api/update/settings", {"auto": False})  # unchanged: no row
        self.assertEqual(count(), n)
        cat = c.category("Audit food")
        n = count()
        c.ok("PUT", f"/api/categories/{cat}/budget", {"budget": 10000})
        c.ok("PUT", f"/api/categories/{cat}/budget", {"budget": 15000})
        c.ok("PUT", f"/api/categories/{cat}/budget", {"budget": 20000})
        self.assertEqual(count(), n + 1)  # three saves in a row = one row
        act, detail = actions()[0]
        self.assertEqual(act, "Budget changed")
        self.assertTrue(detail.startswith("Audit food · ") and "0" in detail.split(" → ")[0] and "200" in detail, detail)
        c.ok("PUT", "/api/tools/emergency", {"target_months": 9})
        c.ok("POST", "/api/rules", {"pattern": "auditshop", "category_id": cat})
        rid = next(r["id"] for r in c.meta()["rules"] if r["pattern"] == "auditshop")
        c.ok("POST", "/api/rules", {"pattern": "auditshop", "category_id": cat})  # already there: no row
        c.ok("DELETE", f"/api/rules/{rid}")
        c.ok("DELETE", f"/api/rules/{rid}")  # nothing left to delete: no row
        gid = c.ok("POST", "/api/goals", {"name": "Audit goal", "target": 1000})["id"]
        c.ok("PUT", f"/api/goals/{gid}", {"name": "Audit goal", "target": 2000})
        got = [a for a, _ in actions()]
        for a in ("Emergency fund target changed (months)", "Rule created", "Rule deleted", "Goal created", "Goal edited"):
            self.assertEqual(got.count(a), 1, a)
        fam = next(x["id"] for x in c.meta()["portfolios"] if x["type"] == "family")
        f = c.as_space(fam)
        n = count()
        f.ok("PUT", "/api/split", {"people": [{"name": "Ann", "income": 100}]})
        f.ok("PUT", "/api/split", {"settings": {"split_margin": "5"}})
        f.ok("PUT", "/api/split", {"settings": {"split_margin": "5"}})  # unchanged
        self.assertEqual(count(), n + 1)
        self.assertEqual(actions()[0], ("Fair split settings changed", "people, settings"))
        n = count()
        f.ok("POST", "/api/investments/rebalance", {"mode": "class"})  # a calculation: not logged
        self.assertEqual(count(), n)
        from homecoin import audit as auditm, i18n as i18nm
        self.assertTrue(set(auditm.OTHER_ACTIONS) <= set(i18nm.DYNAMIC_TEXTS))  # translated like the other actions


# ======================================================================== spaces

class Spaces(Base):
    def test_create_validate_archive_delete(self):
        c = self.c
        self.status(c.post("/api/portfolios", {"name": "X", "type": "bogus"}), 400)
        self.status(c.post("/api/portfolios", {"name": "X", "type": "personal", "features": ["nope"]}), 400)
        self.status(c.post("/api/portfolios", {"name": "X", "type": "personal", "features": "budget"}), 400)
        pid = c.new_space("Personal test")
        p = c.as_space(pid)
        meta = p.meta()
        self.assertEqual(meta["portfolio"]["id"], pid)
        self.assertIn("investimenti", meta["portfolio"]["features"])
        self.assertIn(("Salary", "income"), {(x["name"], x["kind"]) for x in meta["categories"]})
        # hiding a tab and changing type do not delete data
        p.account("Personal current", initial=1000)
        c.ok("PUT", f"/api/portfolios/{pid}", {"name": "Personal test", "type": "family", "features": ["budget"]})
        self.assertEqual(len(p.meta()["accounts"]), 1)
        self.status(c.delete(f"/api/portfolios/{pid}"), 409)  # contains accounts
        c.ok("PUT", f"/api/portfolios/{pid}", {"name": "Personal test", "type": "family", "archived": True})
        first = c.space
        self.status(c.put(f"/api/portfolios/{first}", {"name": "Family", "type": "family", "archived": True}), 400)
        c.ok("PUT", f"/api/portfolios/{pid}", {"name": "Personal test", "type": "family", "archived": False})
        empty = c.new_space("Empty space")
        c.ok("DELETE", f"/api/portfolios/{empty}")
        self.assertNotIn(empty, [x["id"] for x in c.ok("GET", "/api/portfolios")])

    def test_cannot_delete_only_space(self):
        app, c, _ = h.fresh()
        type(self).app, type(self).c = app, c
        aid = c.meta()["accounts"][0]["id"]
        c.ok("DELETE", f"/api/accounts/{aid}")
        self.status(c.delete(f"/api/portfolios/{c.space}"), 400)

    def test_space_isolation(self):
        c = self.c
        other = c.as_space(c.new_space("Isolated"))
        mine = c.account("Isolation A")
        theirs = other.account("Isolation B")
        cat_other = other.category("Other income", "income")
        self.status(c.put(f"/api/accounts/{theirs}", {"name": "Hijack"}), 400)
        self.status(c.delete(f"/api/accounts/{theirs}"), 400)
        self.status(c.post("/api/transactions", {"kind": "expense", "amount": 100, "account_id": theirs, "date": days(0)}), 400)
        self.status(c.post("/api/transactions", {"kind": "income", "amount": 100, "account_id": mine, "date": days(0),
                                                 "category_id": cat_other}), 400)
        self.status(c.delete(f"/api/categories/{cat_other}"), 404)
        self.status(c.put(f"/api/categories/{cat_other}/budget", {"budget": 100}), 404)
        self.status(c.post("/api/goals", {"name": "G", "target": 100, "account_id": theirs}), 400)
        self.assertNotIn(theirs, c.balances())


# ================================================================ accounts/categories

class AccountsCategories(Base):
    def test_names_unique_and_trimmed(self):
        c = self.c
        aid = c.account("  Spaced    name  ")
        self.assertEqual(next(a["name"] for a in c.meta()["accounts"] if a["id"] == aid), "Spaced name")
        self.status(c.post("/api/accounts", {"name": "spaced NAME"}), 409)
        self.status(c.post("/api/accounts", {"name": "   "}), 400)
        c.category("Unique cat")
        self.status(c.post("/api/categories", {"name": "UNIQUE cat", "kind": "expense"}), 409)
        self.status(c.post("/api/categories", {"name": "Unique cat", "kind": "income"}), 201)  # other kind: allowed
        self.status(c.post("/api/categories", {"name": "Bad kind", "kind": "transfer"}), 400)

    def test_opening_balance_formats(self):
        c = self.c
        for value in (True, 1.5, "1.500", 10 ** 14, "abc"):
            self.status(c.post("/api/accounts", {"name": f"Bal {value!r}", "initial_balance": value}), 400)
        aid = c.account("Bal ok", initial=-2500)
        self.assertEqual(c.balances()[aid], -2500)

    def test_delete_and_archive_guards(self):
        c = self.c
        a, b = c.account("Guard A"), c.account("Guard B")
        c.tx("expense", 500, a)
        self.status(c.delete(f"/api/accounts/{a}"), 409)
        rid = c.ok("POST", "/api/recurring", {"name": "Guard rent", "kind": "expense", "amount": 1000, "account_id": b,
                                             "frequency": "monthly", "start_date": days(5)})["id"]
        self.status(c.put(f"/api/accounts/{b}", {"name": "Guard B", "archived": True}), 409)
        c.ok("DELETE", f"/api/recurring/{rid}")
        c.ok("PUT", f"/api/accounts/{b}", {"name": "Guard B", "archived": True})
        self.status(c.post("/api/transactions", {"kind": "expense", "amount": 100, "account_id": b, "date": days(0)}), 409)
        self.status(c.post("/api/transactions", {"kind": "transfer", "amount": 100, "account_id": a, "to_account_id": b,
                                                 "date": days(0)}), 409)
        c.ok("DELETE", f"/api/accounts/{b}")

    def test_system_categories(self):
        c = self.c
        cid = c.category("Balance adjustment")
        self.status(c.put(f"/api/categories/{cid}", {"name": "Renamed", "kind": "expense"}), 409)
        self.status(c.delete(f"/api/categories/{cid}"), 409)
        c.ok("PUT", f"/api/categories/{cid}", {"name": "Balance adjustment", "kind": "expense", "color": "#123456"})
        self.status(c.put(f"/api/categories/{cid}", {"name": "Balance adjustment", "kind": "income"}), 400)

    def test_delete_category_in_use(self):
        c = self.c
        a, cid = c.account("Cat use acc"), c.category("Cat in use")
        tid = c.tx("expense", 700, a, category_id=cid)
        r = c.delete(f"/api/categories/{cid}")
        self.assertEqual(self.status(r, 409)["transactions"], 1)
        c.ok("DELETE", f"/api/categories/{cid}?force=1")
        t = c.ok("GET", f"/api/transactions?account_id={a}")["items"][0]
        self.assertEqual((t["id"], t["category_id"]), (tid, None))

    def test_contribution_category_flow(self):
        c = self.c
        cid = c.category("Contributions to household")
        cat = next(x for x in c.meta()["categories"] if x["id"] == cid)
        self.assertEqual(cat["flow"], "other")


# ================================================================== transactions

class Transactions(Base):
    def test_validation(self):
        c = self.c
        a, b = c.account("Val A"), c.account("Val B")
        inc = c.category("Val income", "income")
        base = {"kind": "expense", "amount": 100, "account_id": a, "date": days(0), "force": True}
        for patch in ({"amount": True}, {"amount": 1.5}, {"amount": 0}, {"amount": -5}, {"amount": 10 ** 14},
                      {"amount": "abc"}, {"amount": None}, {"date": "1989-12-31"}, {"date": days(400)},
                      {"date": "31/02/2026"}, {"kind": "gift"}, {"account_id": 999999}, {"category_id": inc},
                      {"kind": "transfer"}, {"kind": "transfer", "to_account_id": a}, {"kind": "transfer", "to_account_id": 999999}):
            self.status(c.post("/api/transactions", {**base, **patch}), 400)
        self.status(c.post("/api/transactions", {**base, "date": days(366)}), 201)
        self.status(c.post("/api/transactions", {**base, "kind": "transfer", "to_account_id": b, "category_id": inc}), 201)

    def test_balances(self):
        c = self.c
        a, b = c.account("Bal A", initial=100000), c.account("Bal B", initial=5000)
        c.tx("income", 30000, a)
        c.tx("expense", 4550, a)
        c.tx("transfer", 10000, a, to_account_id=b)
        c.tx("expense", 1000, a, excluded=True)  # excluded from reports, still in the balance
        bal = c.balances()
        self.assertEqual(bal[a], 100000 + 30000 - 4550 - 10000 - 1000)
        self.assertEqual(bal[b], 15000)

    def test_duplicate_warning(self):
        c = self.c
        a = c.account("Dup acc")
        body = {"kind": "expense", "amount": 1234, "account_id": a, "date": days(-10), "description": "Dup"}
        self.status(c.post("/api/transactions", body), 201)
        for shift in (-10, -12, -7):
            r = self.status(c.post("/api/transactions", {**body, "date": days(shift)}), 409)
            self.assertEqual(r["duplicate"]["description"], "Dup")
        self.status(c.post("/api/transactions", {**body, "date": days(-4)}), 201)
        self.status(c.post("/api/transactions", {**body, "force": True}), 201)
        self.status(c.post("/api/transactions", {**body, "kind": "income"}), 201)

    def test_incoming_transfer_read_only(self):
        c = self.c
        other = c.as_space(c.new_space("Sender"))
        mine, theirs = c.account("Receiver acc"), other.account("Sender acc")
        tid = other.tx("transfer", 2500, theirs, to_account_id=mine)
        listed = c.ok("GET", "/api/transactions")["items"]
        self.assertIn(tid, [t["id"] for t in listed])
        body = {"kind": "transfer", "amount": 1, "account_id": theirs, "to_account_id": mine, "date": days(0)}
        self.status(c.put(f"/api/transactions/{tid}", body), 409)
        self.status(c.delete(f"/api/transactions/{tid}"), 409)
        self.status(c.post("/api/transactions/bulk", {"ids": [tid], "action": "delete"}), 400)
        self.assertEqual(c.balances()[mine], 2500)
        self.status(other.delete(f"/api/transactions/{tid}"), 200)

    def test_bulk(self):
        c = self.c
        a = c.account("Bulk acc")
        exp_cat, inc_cat = c.category("Bulk exp"), c.category("Bulk inc", "income")
        e, i = c.tx("expense", 300, a, description="Bulk one"), c.tx("income", 400, a, description="Bulk two")
        self.status(c.post("/api/transactions/bulk", {"ids": "1,2", "action": "delete"}), 400)
        self.status(c.post("/api/transactions/bulk", {"ids": [e], "action": "explode"}), 400)
        c.ok("POST", "/api/transactions/bulk", {"ids": [e, i], "action": "category", "category_id": exp_cat})
        items = {t["id"]: t for t in c.ok("GET", f"/api/transactions?account_id={a}")["items"]}
        self.assertEqual((items[e]["category_id"], items[i]["category_id"]), (exp_cat, None))  # only matching kind
        c.ok("POST", "/api/transactions/bulk", {"ids": [i], "action": "category", "category_id": inc_cat})
        c.ok("POST", "/api/transactions/bulk", {"ids": [e, i], "action": "exclude"})
        lst = c.ok("GET", f"/api/transactions?account_id={a}")
        self.assertEqual((lst["income"], lst["expense"], lst["excluded"]), (0, 0, 2))
        self.assertEqual(c.balances()[a], 100)
        c.ok("POST", "/api/transactions/bulk", {"ids": [e, i], "action": "delete"})
        self.assertEqual(c.ok("GET", f"/api/transactions?account_id={a}")["total"], 0)

    def test_filters(self):
        c = self.c
        a = c.account("Filter acc")
        cat = c.category("Filter cat")
        c.tx("expense", 100, a, description="Needle in haystack", category_id=cat)
        c.tx("expense", 200, a, description="Plain")
        c.tx("income", 300, a, description="Plain income")
        q = f"/api/transactions?account_id={a}"
        self.assertEqual(c.ok("GET", q + "&q=needle")["total"], 1)
        self.assertEqual(c.ok("GET", q + "&category_id=none")["total"], 2)
        self.assertEqual(c.ok("GET", q + f"&category_id={cat}")["total"], 1)
        self.assertEqual(c.ok("GET", q + "&kind=income")["total"], 1)
        self.assertEqual(c.ok("GET", q + "&limit=1")["items"].__len__(), 1)
        self.status(c.get(q + "&limit=0"), 400)
        self.status(c.get(q + "&from=notadate"), 400)

    def test_expenses_turned_into_transfers_to_another_space(self):
        # contributions recorded as expenses in a personal space become transfers to the household account: they appear
        # in both spaces, the same income already in the household account is replaced (not doubled), recurring items follow
        c = self.c
        home = c.as_space(c.new_space("Conv home", "family"))
        mine, joint = c.account("Conv personal acc"), home.account("Conv joint acc")
        cat = c.category("Conv contributions")
        for d in (-60, -30, -2):
            c.tx("expense", 50000, mine, date=days(d), category_id=cat, description="To the household")
        home.tx("income", 50000, joint, date=days(-29), description="From the personal account")   # same money: merged
        home.tx("income", 50000, joint, date=days(-45), description="Other income")                # 15 days away: kept
        rid = c.ok("POST", "/api/recurring", {"name": "Conv monthly", "kind": "expense", "amount": 50000, "account_id": mine,
                                              "category_id": cat, "frequency": "monthly", "start_date": days(25)})["id"]
        hrid = home.ok("POST", "/api/recurring", {"name": "Conv household income", "kind": "income", "amount": 50000,
                                                  "account_id": joint, "frequency": "monthly", "start_date": days(25)})["id"]
        before_mine = c.balances()[mine]
        # wrong uses
        self.status(c.post(f"/api/categories/{cat}/to-transfers", {"to_account_id": mine}), 400)   # same space
        inc = c.category("Conv income cat", "income")
        self.status(c.post(f"/api/categories/{inc}/to-transfers", {"to_account_id": joint}), 400)  # not an expense category
        self.status(home.post(f"/api/categories/{cat}/to-transfers", {"to_account_id": joint}), 404)  # category of another space
        # preview changes nothing
        p = c.ok("POST", f"/api/categories/{cat}/to-transfers", {"to_account_id": joint, "dry_run": True})
        self.assertEqual((p["transactions"], p["total"], p["merged"], p["recurring"]), (3, 150000, 1, 0))
        # recurring items are only proposed (none chosen by default), with what looks like the same money elsewhere
        self.assertEqual([{k: x[k] for k in ("id", "name", "chosen", "planned", "dest_income", "to_account_id")}
                          for x in p["recurring_items"]],
                         [{"id": rid, "name": "Conv monthly", "chosen": False, "planned": [],
                           "dest_income": ["Conv household income"], "to_account_id": joint}])
        self.assertEqual(home.balances()[joint], 100000)
        # conversion, with the recurring item the user ticked
        r = c.ok("POST", f"/api/categories/{cat}/to-transfers", {"to_account_id": joint, "recurring_ids": [rid]})
        self.assertEqual(r["converted_recurring"], [rid])
        self.assertFalse(r["dry_run"])
        self.assertEqual(c.balances()[mine], before_mine)                 # the money still leaves the personal account
        self.assertEqual(home.balances()[joint], 50000 * 3 + 50000)       # 3 transfers + the income that was not the same
        seen = [t for t in home.ok("GET", "/api/transactions")["items"] if t["kind"] == "transfer"]
        self.assertEqual(len(seen), 3)                                     # visible in the household space too
        self.assertTrue(all(t["to_account_id"] == joint and t["category_id"] is None for t in seen))
        rec = next(x for x in c.ok("GET", "/api/recurring") if x["id"] == rid)
        self.assertEqual((rec["kind"], rec["to_account_id"], rec["category_id"]), ("transfer", joint, None))
        # no other recurring item is ever changed by the conversion: the household's recurring income is still there
        # (only reported; the user can merge it with /reconcile), and the recurring transfer is shown there read-only
        hrecs = {x["id"]: x for x in home.ok("GET", "/api/recurring")}
        self.assertTrue(hrecs[hrid]["active"])
        self.assertEqual((hrecs[rid]["incoming"], hrecs[rid]["from_space"]), (True, c.ok("GET", "/api/meta")["portfolio"]["name"]))
        self.status(home.put(f"/api/recurring/{rid}", {**hrecs[rid], "amount": 1}), 404)   # changed only where it was created
        self.assertIn("Expenses turned into transfers to another space",
                      [x["action"] for x in c.ok("GET", "/api/audit")["items"]])
        # nothing left to convert
        self.assertEqual(c.ok("POST", f"/api/categories/{cat}/to-transfers", {"to_account_id": joint, "dry_run": True})["transactions"], 0)

    def test_turn_into_transfers_never_counts_money_twice(self):
        # the same money already recorded in a compatible form (same amount, same or close date) is recognized:
        #   a transfer to the destination account already there → the expense is a duplicate, deleted;
        #   an income in the destination account → replaced, the same date winning over a close one;
        # and the reports of both spaces stay coherent (saved = income + from others − spending − to others)
        c = self.c
        P = c.as_space(c.new_space("Dup personal"))
        H = c.as_space(c.new_space("Dup home", "family"))
        mine, joint, second = P.account("Dup mine", initial=500000), H.account("Dup joint"), H.account("Dup second")
        cat = P.category("Dup contributions")
        for d in (-40, -20, -5):
            P.tx("expense", 30000, mine, date=days(d), category_id=cat, description=f"Household {d}")
        P.tx("transfer", 30000, mine, to_account_id=joint, date=days(-40), description="Household transfer")  # same money
        H.tx("income", 30000, joint, date=days(-23), description="Close date")    # a close date loses to the same date
        H.tx("income", 30000, joint, date=days(-20), description="Same date")
        H.tx("income", 30000, second, date=days(-5), description="Elsewhere")    # another account: only a warning
        P.ok("POST", "/api/recurring", {"name": "Dup monthly", "kind": "expense", "amount": 30000, "account_id": mine,
                                        "category_id": cat, "frequency": "monthly", "start_date": days(20)})
        P.ok("POST", "/api/recurring", {"name": "Dup planned transfer", "kind": "transfer", "amount": 30000,
                                        "account_id": mine, "to_account_id": joint, "frequency": "monthly",
                                        "start_date": days(20)})
        q = f"from={days(-60)}&to={days(0)}"
        keys = ("income", "expense", "transfers_out", "transfers_in", "saved", "balance_now")
        before = {s: {k: X.ok("GET", f"/api/stats?{q}")[k] for k in keys} for s, X in (("P", P), ("H", H))}
        url = f"/api/categories/{cat}/to-transfers"
        # without the recognition nothing is matched
        p0 = P.ok("POST", url, {"to_account_id": joint, "dry_run": True, "merge": False})
        self.assertEqual((p0["converted"], p0["merged"], p0["duplicates"]), (3, 0, 0))
        p = P.ok("POST", url, {"to_account_id": joint, "dry_run": True})
        self.assertEqual([(i["date"], i["action"], i["match_date"]) for i in p["items"]],
                         [(days(-40), "duplicate", days(-40)), (days(-20), "merge", days(-20)), (days(-5), "convert", None)])
        self.assertEqual((p["converted"], p["merged"], p["duplicates"], p["elsewhere"]), (1, 1, 1, 1))
        self.assertEqual((p["recurring"], p["to_space"]), (0, "Dup home"))
        self.assertEqual([(x["name"], x["planned"]) for x in p["recurring_items"]], [("Dup monthly", ["Dup planned transfer"])])
        self.assertEqual(p["effect"], {"spending": -90000, "to_others": 60000, "source_balance": 30000,
                                       "dest_income": -30000, "dest_from_others": 60000, "dest_balance": 30000})
        P.ok("POST", url, {"to_account_id": joint})
        after = {s: {k: X.ok("GET", f"/api/stats?{q}")[k] for k in keys} for s, X in (("P", P), ("H", H))}
        delta = {s: {k: after[s][k] - before[s][k] for k in keys} for s in before}
        # the preview said exactly what happened to the reports
        self.assertEqual(delta["P"], {"income": 0, "expense": -90000, "transfers_out": 60000, "transfers_in": 0,
                                      "saved": 30000, "balance_now": 30000})
        self.assertEqual(delta["H"], {"income": -30000, "expense": 0, "transfers_out": 0, "transfers_in": 60000,
                                      "saved": 30000, "balance_now": 30000})
        # one transfer per real movement of money: the old one, the merged one, the converted one
        tr = [t for t in P.ok("GET", "/api/transactions")["items"] if t["kind"] == "transfer" and t["to_account_id"] == joint]
        self.assertEqual(sorted(t["date"] for t in tr), sorted([days(-40), days(-20), days(-5)]))
        left = [t["description"] for t in H.ok("GET", "/api/transactions")["items"] if t["kind"] == "income"]
        self.assertEqual(sorted(left), ["Close date", "Elsewhere"])
        recs = {x["name"]: x for x in P.ok("GET", "/api/recurring")}
        self.assertEqual((recs["Dup monthly"]["kind"], recs["Dup monthly"]["active"]), ("expense", True))  # not chosen: untouched
        self.assertEqual((recs["Dup planned transfer"]["kind"], recs["Dup planned transfer"]["active"]), ("transfer", True))
        # running it again finds nothing left to change
        self.assertEqual(P.ok("POST", url, {"to_account_id": joint, "dry_run": True})["transactions"], 0)

    def test_turn_into_transfers_pairs_similar_repeated_money(self):
        # similar amounts and close dates, repeated in the same period: the best overall pairing, never the first
        # that comes (which would leave one expense unpaired and count its money twice); a pairing can be undone
        c = self.c
        P = c.as_space(c.new_space("Sim personal"))
        H = c.as_space(c.new_space("Sim home", "family"))
        mine, joint = P.account("Sim mine", initial=500000), H.account("Sim joint")
        cat = P.category("Sim share")
        for d in (-20, -16, -40):
            P.tx("expense", 10000, mine, date=days(d), category_id=cat, description=f"Share {d}")
        # -20 → -17 (3 days) and -16 → -12 (4 days): taking the closest first (-16 ↔ -17) would leave -20 alone
        H.tx("income", 9950, joint, date=days(-17), description="In A")    # 0.5% less: similar
        H.tx("income", 10000, joint, date=days(-12), description="In B")
        H.tx("income", 11500, joint, date=days(-40), description="In C")   # 15% more: not the same money
        wid = P.ok("POST", "/api/recurring", {"name": "Sim weekly", "kind": "expense", "amount": 10000, "account_id": mine,
                                              "category_id": cat, "frequency": "weekly", "start_date": days(3)})["id"]
        H.ok("POST", "/api/recurring", {"name": "Sim weekly in", "kind": "income", "amount": 9900, "account_id": joint,
                                        "frequency": "weekly", "start_date": days(4)})       # same flow, 1% and 1 day apart
        H.ok("POST", "/api/recurring", {"name": "Sim monthly in", "kind": "income", "amount": 10000, "account_id": joint,
                                        "frequency": "monthly", "start_date": days(3)})      # another frequency: kept
        url, base = f"/api/categories/{cat}/to-transfers", {"to_account_id": joint, "days": 4, "recurring_ids": [wid]}
        for bad in ({"days": 32}, {"days": True}, {"tolerance": 101}, {"tolerance": "2"}, {"unmatch": ["x"]}, {"unmatch": 3},
                    {"recurring_ids": "1"}):
            self.status(P.post(url, {**base, "dry_run": True, **bad}), 400)
        p = P.ok("POST", url, {**base, "dry_run": True})
        got = {i["description"]: (i["action"], i["match_date"], i["match_amount"]) for i in p["items"]}
        self.assertEqual(got, {"Share -20": ("merge", days(-17), 9950), "Share -16": ("merge", days(-12), 10000),
                               "Share -40": ("convert", None, None)})
        self.assertEqual(p["recurring"], 1)
        self.assertEqual(p["recurring_items"][0]["dest_income"], ["Sim weekly in"])  # similar: 1% and 1 day apart
        # the transfer keeps the expense's amount: the household balance moves by the 50 of difference + the converted
        self.assertEqual(p["effect"]["dest_balance"], 10000 + (10000 - 9950))
        self.assertEqual(p["effect"]["dest_income"], -(9950 + 10000))
        # tolerance 0: only equal amounts
        p0 = P.ok("POST", url, {**base, "dry_run": True, "tolerance": 0})
        self.assertEqual(sorted(i["action"] for i in p0["items"]), ["convert", "convert", "merge"])
        # the user says the first pairing is not the same money: that expense is only converted, its income stays
        first = next(i["id"] for i in p["items"] if i["description"] == "Share -20")
        p1 = P.ok("POST", url, {**base, "dry_run": True, "unmatch": [first]})
        self.assertEqual(next(i for i in p1["items"] if i["id"] == first)["action"], "convert")
        self.assertTrue(next(i for i in p1["items"] if i["id"] == first)["unmatched"])
        q = f"from={days(-60)}&to={days(0)}"
        before = H.ok("GET", f"/api/stats?{q}")
        r = P.ok("POST", url, {**base, "unmatch": [first]})
        after = H.ok("GET", f"/api/stats?{q}")
        self.assertEqual(after["balance_now"] - before["balance_now"], r["effect"]["dest_balance"])
        self.assertEqual(after["saved"] - before["saved"], r["effect"]["dest_balance"])
        left = sorted(t["description"] for t in H.ok("GET", "/api/transactions")["items"] if t["kind"] == "income")
        self.assertEqual(left, ["In B", "In C"])  # "In A" is now the pair of -16, the closest; "In B" stays
        names = [x["name"] for x in H.ok("GET", "/api/recurring") if not x["incoming"]]
        self.assertEqual(sorted(names), ["Sim monthly in", "Sim weekly in"])  # never removed by the conversion
        rec = next(x for x in P.ok("GET", "/api/recurring") if x["name"] == "Sim weekly")
        self.assertEqual((rec["kind"], rec["to_account_id"]), ("transfer", joint))
        # the user then merges the household's recurring income for the same money (the reconciliation proposes it)
        rc = P.ok("POST", f"/api/recurring/{wid}/reconcile", {"dry_run": True, "days": 4})
        self.assertEqual([(x["name"], x["on"]) for x in rc["recurring"]], [("Sim weekly in", True)])
        P.ok("POST", f"/api/recurring/{wid}/reconcile", {"days": 4})
        names = [x["name"] for x in H.ok("GET", "/api/recurring") if not x["incoming"]]
        self.assertEqual(names, ["Sim monthly in"])

    def test_turn_into_transfers_to_several_accounts(self):
        # money from one account (A) reaching two accounts of the other space (B, C): each expense goes to the account
        # where its money really arrived (found among all the chosen accounts), one expense matching two incomes is
        # split, the rest goes to the default account or stays an expense by choice; recurring items get the account
        # of their recurring income (or a split); the effect shown is what the reports do
        c = self.c
        L = c.as_space(c.new_space("Multi Leo"))
        H = c.as_space(c.new_space("Multi Casa", "family"))
        A = L.account("Multi A", initial=900000)
        B, C, D = H.account("Multi B"), H.account("Multi C"), H.account("Multi D")
        far = c.as_space(c.new_space("Multi far")).account("Multi far acc")
        cat = L.category("Multi share")
        e = {}
        for key, amount, d in (("e1", 30000, -40), ("e2", 20000, -40), ("e3", 50000, -10), ("e4", 15000, -5),
                               ("e5", 15100, -3), ("e6", 40000, -20), ("e7", 25000, -30)):
            e[key] = L.tx("expense", amount, A, date=days(d), category_id=cat, description=key)
        H.tx("income", 30000, B, date=days(-40), description="in e1")
        H.tx("income", 20000, C, date=days(-39), description="in e2")
        H.tx("income", 30000, B, date=days(-10), description="in e3 B")       # together 50000: e3 is split
        H.tx("income", 20000, C, date=days(-9), description="in e3 C")
        L.tx("transfer", 40000, A, to_account_id=B, date=days(-20), description="e6 already a transfer")
        H.tx("income", 25000, D, date=days(-30), description="in e7 on D")   # an account not chosen: a warning
        r1 = L.ok("POST", "/api/recurring", {"name": "Multi r1", "kind": "expense", "amount": 30000, "account_id": A,
                                             "category_id": cat, "frequency": "monthly", "start_date": days(10)})["id"]
        r2 = L.ok("POST", "/api/recurring", {"name": "Multi r2", "kind": "expense", "amount": 50000, "account_id": A,
                                             "category_id": cat, "frequency": "monthly", "start_date": days(12)})["id"]
        for name, acc, amount, start in (("Multi in r1", B, 30000, 10), ("Multi in r2 B", B, 30000, 12),
                                         ("Multi in r2 C", C, 20000, 12)):
            H.ok("POST", "/api/recurring", {"name": name, "kind": "income", "amount": amount, "account_id": acc,
                                            "frequency": "monthly", "start_date": days(start)})
        url = f"/api/categories/{cat}/to-transfers"
        base = {"to_account_ids": [B, C], "default_account_id": C, "assign": {str(e["e5"]): 0}}
        for bad in ({"to_account_ids": [B, far]}, {"default_account_id": D}, {"assign": {str(e["e4"]): D}},
                    {"recurring_accounts": {str(r1): "split"}}, {"recurring_accounts": {str(r2): D}}):
            self.status(L.post(url, {**base, "dry_run": True, **bad}), 400)
        p = L.ok("POST", url, {**base, "dry_run": True})
        got = {i["description"]: (i["action"], i["to_account_id"]) for i in p["items"]}
        self.assertEqual(got, {"e1": ("merge", B), "e2": ("merge", C), "e3": ("split", None), "e4": ("convert", C),
                               "e5": ("keep", None), "e6": ("duplicate", B), "e7": ("convert", C)})
        split = next(i for i in p["items"] if i["description"] == "e3")
        self.assertEqual(sorted((x["account_id"], x["amount"]) for x in split["parts"]), [(B, 30000), (C, 20000)])
        self.assertEqual((p["elsewhere"], p["split"], p["kept"]), (1, 1, 1))
        self.assertEqual(p["effect"], {"spending": -180000, "to_others": 140000, "source_balance": 40000,
                                       "dest_income": -100000, "dest_from_others": 140000, "dest_balance": 40000})
        self.assertEqual([(x["account_id"], x["delta"]) for x in p["dest_balances"]], [(C, 40000)])
        recs = {x["name"]: x for x in p["recurring_items"]}
        self.assertEqual((recs["Multi r1"]["to_account_id"], recs["Multi r1"]["chosen"]), (B, False))
        self.assertEqual(recs["Multi r2"]["to_account_id"], "split")
        self.assertEqual(sorted((x["account_id"], x["amount"]) for x in recs["Multi r2"]["parts"]), [(B, 30000), (C, 20000)])
        q = f"from={days(-60)}&to={days(0)}"
        keys = ("income", "expense", "transfers_out", "transfers_in", "saved", "balance_now")
        before = {s: {k: X.ok("GET", f"/api/stats?{q}")[k] for k in keys} for s, X in (("L", L), ("H", H))}
        hb = H.balances()
        r = L.ok("POST", url, {**base, "recurring_ids": [r1, r2]})
        after = {s: {k: X.ok("GET", f"/api/stats?{q}")[k] for k in keys} for s, X in (("L", L), ("H", H))}
        delta = {s: {k: after[s][k] - before[s][k] for k in keys} for s in before}
        ef = r["effect"]
        self.assertEqual(delta["L"], {"income": 0, "expense": ef["spending"], "transfers_out": ef["to_others"],
                                      "transfers_in": 0, "saved": ef["source_balance"], "balance_now": ef["source_balance"]})
        self.assertEqual(delta["H"], {"income": ef["dest_income"], "expense": 0, "transfers_out": 0,
                                      "transfers_in": ef["dest_from_others"], "saved": ef["dest_balance"],
                                      "balance_now": ef["dest_balance"]})
        ha = H.balances()
        self.assertEqual((ha[B] - hb[B], ha[C] - hb[C], ha[D] - hb[D]), (0, 40000, 0))  # per account, as shown
        tr = sorted((t["to_account_id"], t["amount"]) for t in L.ok("GET", "/api/transactions")["items"]
                    if t["kind"] == "transfer" and t["account_id"] == A)
        self.assertEqual(tr, sorted([(B, 30000), (C, 20000), (B, 30000), (C, 20000), (C, 15000), (B, 40000), (C, 25000)]))
        self.assertEqual([t["description"] for t in L.ok("GET", "/api/transactions")["items"] if t["kind"] == "expense"
                          and t["category_id"] == cat], ["e5"])                                    # left as an expense
        self.assertEqual([t["description"] for t in H.ok("GET", "/api/transactions")["items"] if t["kind"] == "income"],
                         ["in e7 on D"])
        self.assertEqual(len(r["converted_recurring"]), 3)                                          # r2 became two
        mine = sorted((x["to_account_id"], x["amount"]) for x in L.ok("GET", "/api/recurring") if x["kind"] == "transfer")
        self.assertEqual(mine, sorted([(B, 30000), (B, 30000), (C, 20000)]))
        self.assertEqual(len([x for x in H.ok("GET", "/api/recurring") if x["kind"] == "income"]), 3)  # never touched

    def test_filters_with_several_values(self):
        # account, category and type take several values (any of them), combined with the other filters
        c = self.c
        S = c.as_space(c.new_space("Mf space"))
        a1, a2, a3 = S.account("Mf a1"), S.account("Mf a2"), S.account("Mf a3")
        c1, c2, inc = S.category("Mf c1"), S.category("Mf c2"), S.category("Mf inc", "income")
        S.tx("expense", 100, a1, category_id=c1, description="mf1")
        S.tx("expense", 200, a2, category_id=c2, description="mf2")
        S.tx("expense", 300, a3, category_id=c1, description="mf3")
        S.tx("expense", 400, a1, description="mf4")                       # uncategorized
        S.tx("income", 500, a2, category_id=inc, description="mf5")
        got = lambda q: sorted(t["description"] for t in S.ok("GET", "/api/transactions?" + q)["items"])  # noqa: E731
        self.assertEqual(got(f"account_id={a1},{a2}"), ["mf1", "mf2", "mf4", "mf5"])
        self.assertEqual(got(f"category_id={c1},none"), ["mf1", "mf3", "mf4"])
        self.assertEqual(got("kind=income,expense"), ["mf1", "mf2", "mf3", "mf4", "mf5"])
        self.assertEqual(got(f"account_id={a1},{a2}&category_id={c1},{inc}"), ["mf1", "mf5"])
        self.assertEqual(got(f"account_id={a3}"), ["mf3"])                              # one value still works
        self.status(S.get(f"/api/transactions?account_id={a1},x"), 400)

    def test_money_recorded_twice_in_an_account(self):
        # an income and a transfer for the same money, the same import twice: pairs proposed, the transfer (seen in
        # both spaces) kept; different amounts only when ticked; the balance shown is the balance after
        c = self.c
        L = c.as_space(c.new_space("Dbl Leo"))
        H = c.as_space(c.new_space("Dbl Casa", "family"))
        A, N = L.account("Dbl A", initial=900000), H.account("Dbl N")
        H.tx("income", 40000, N, date=days(-10), description="Dbl from Leo (statement)")
        L.tx("transfer", 40000, A, to_account_id=N, date=days(-9), description="Dbl share")
        H.tx("income", 5000, N, date=days(-3), description="Dbl refund")
        H.tx("income", 5000, N, date=days(-3), description="Dbl refund")
        H.tx("income", 3000, N, date=days(-20), description="Dbl a")
        H.tx("income", 3100, N, date=days(-20), description="Dbl b")
        url = f"/api/accounts/{N}/doubles"
        self.status(L.post(url, {"dry_run": True}), 400)                  # only from the account's space
        p = H.ok("POST", url, {"dry_run": True})
        self.assertEqual(sorted((x["keep"]["kind"], x["drop"]["description"], x["on"]) for x in p["pairs"]),
                         [("income", "Dbl refund", True), ("transfer", "Dbl from Leo (statement)", True)])
        self.assertEqual(p["effect"], [{"account_id": N, "name": "Dbl N", "space": "Dbl Casa", "delta": -45000}])
        p5 = H.ok("POST", url, {"dry_run": True, "tolerance": 5})
        far = next(x for x in p5["pairs"] if x["drop"]["description"] in ("Dbl a", "Dbl b"))
        self.assertEqual((far["different"], far["on"]), (True, False))
        before = H.balances()[N]
        r = H.ok("POST", url, {})
        self.assertEqual(r["removed"], 2)
        self.assertEqual(H.balances()[N], before - 45000)
        left = sorted(t["description"] for t in H.ok("GET", "/api/transactions")["items"] if t["kind"] == "income")
        self.assertEqual(left, ["Dbl a", "Dbl b", "Dbl refund"])
        self.assertEqual(H.ok("POST", url, {"dry_run": True})["pairs"], [])

    def test_put_back_transactions_from_an_automatic_backup(self):
        # a real transaction deleted by mistake: the comparison with an automatic backup shows it, and it can be put back
        c = self.c
        S = c.as_space(c.new_space("Cb space"))
        a = S.account("Cb N", initial=10000)
        keep = S.tx("expense", 4000, a, date=days(-5), description="Cb real 40")
        S.tx("income", 700, a, date=days(-2), description="Cb same")
        S.tx("income", 700, a, date=days(-2), description="Cb same")
        S.ok("POST", f"/api/accounts/{a}/doubles", {})                    # saves a "pre-doubles" automatic backup
        name = next(x["name"] for x in S.ok("GET", "/api/auto-backups") if x["reason"] == "pre-doubles")
        self.status(S.delete(f"/api/transactions/{keep}"), 200)            # the mistake
        S.tx("income", 100, a, date=days(-1), description="Cb new")
        url = f"/api/accounts/{a}/compare-backup"
        self.status(S.post(url, {"backup": "../keystore.json", "dry_run": True}), 404)
        p = S.ok("POST", url, {"backup": name, "dry_run": True})
        # the backup was saved before the double was removed: both deletions show; the new one (which may even reuse
        # a deleted id) is "added", not "changed"
        self.assertEqual([(t["description"], t["effect"]) for t in p["deleted"]], [("Cb real 40", -4000), ("Cb same", 700)])
        self.assertEqual([t["description"] for t in p["added"]], ["Cb new"])
        self.assertEqual(p["changed"], [])
        self.assertEqual(p["difference"], 4000 - 700 + 100)
        before = S.balances()[a]
        r = S.ok("POST", url, {"backup": name, "restore_ids": [p["deleted"][0]["id"]]})
        self.assertEqual(r["restored"], 1)
        self.assertEqual(S.balances()[a], before - 4000)
        self.assertEqual([t["description"] for t in S.ok("POST", url, {"backup": name, "dry_run": True})["deleted"]], ["Cb same"])

    def test_variable_item_keeps_its_expected_date(self):
        # a variable income not arrived yet: the card shows its expected date (not today, which would move it by one day
        # every day), "late since" after a week; the real one, recorded with the keyword, is linked
        c = self.c
        S = c.as_space(c.new_space("Var space"))
        a = S.account("Var acc")
        start = days(-3)
        rid = S.ok("POST", "/api/recurring", {"name": "Var salary", "kind": "income", "amount": 150000, "account_id": a,
                                              "frequency": "monthly", "start_date": start, "expected": True})["id"]
        r = next(x for x in S.ok("GET", "/api/recurring") if x["id"] == rid)
        self.assertEqual((r["next_date"], r["late_since"]), (start, None))
        S.tx("income", 152000, a, date=days(-1), description="Var salary October")
        S.ok("POST", "/api/recurring/run", {})
        r = next(x for x in S.ok("GET", "/api/recurring") if x["id"] == rid)
        self.assertEqual((r["generated"], r["last_date"]), (1, days(-1)))
        self.assertGreater(r["next_date"], days(0))                            # next month

    def test_backups_in_the_users_hands(self):
        # where, when, how many, before which operations; by hand; compare with the current data; put back rows one
        # by one (deleted ones, and changed ones taken back to how they were); restore everything
        import tempfile
        c = self.c
        S = c.as_space(c.new_space("Bk space"))
        d = S.ok("GET", "/api/backup-settings")
        self.assertEqual((d["settings"]["on_start"], d["settings"]["every"], d["settings"]["keep"]), (True, "none", 15))
        for bad in ({"keep": 2}, {"keep": True}, {"every": "hourly"}, {"dir": "relative\\folder"}, {"triggers": {"x": True}}):
            self.status(S.put("/api/backup-settings", bad), 400)
        folder = tempfile.mkdtemp(prefix="hc-bk-")
        d = S.ok("PUT", "/api/backup-settings", {"dir": folder, "keep": 5, "every": "daily", "triggers": {"pre-doubles": False}})
        self.assertEqual((d["folder"], d["settings"]["keep"], d["fallback"]), (folder, 5, False))
        a = S.account("Bk acc", initial=10000)
        t1 = S.tx("expense", 1000, a, date=days(-3), description="Bk one")
        t2 = S.tx("expense", 2000, a, date=days(-2), description="Bk two")
        S.tx("income", 300, a, date=days(-1), description="Bk dup")
        S.tx("income", 300, a, date=days(-1), description="Bk dup")
        S.ok("POST", f"/api/accounts/{a}/doubles", {})                       # its backup is switched off
        self.assertFalse(any(x["reason"] == "pre-doubles" for x in S.ok("GET", "/api/backup-settings")["backups"]))
        name = S.ok("POST", "/api/backup-now", {})["name"]
        self.assertTrue(os.path.exists(os.path.join(folder, name)))           # in the chosen folder
        self.status(S.delete(f"/api/transactions/{t1}"), 200)
        S.ok("PUT", f"/api/transactions/{t2}", {"date": days(-2), "amount": 2500, "kind": "expense", "account_id": a,
                                                 "description": "Bk two changed", "force": True})
        S.tx("expense", 700, a, date=days(0), description="Bk new")
        self.status(S.post("/api/backups/compare", {"backup": "../../x.db"}), 404)
        cmp = S.ok("POST", "/api/backups/compare", {"backup": name})["tables"]["transactions"]
        self.assertEqual([x["label"] for x in cmp["deleted"]], ["Bk one"])
        self.assertEqual([(x["before"]["label"], x["after"]["label"]) for x in cmp["changed"]], [("Bk two", "Bk two changed")])
        self.assertEqual([x["label"] for x in cmp["added"]], ["Bk new"])
        self.status(S.post("/api/backups/put-back", {"backup": name}), 400)    # nothing ticked
        r = S.ok("POST", "/api/backups/put-back", {"backup": name, "put_back": {"transactions": [t1]},
                                                   "revert": {"transactions": [t2]}})
        self.assertEqual((r["done"], r["skipped"]), (2, 0))
        got = {t["description"]: t["amount"] for t in S.ok("GET", f"/api/transactions?account_id={a}")["items"]}
        self.assertEqual(got, {"Bk one": 1000, "Bk two": 2000, "Bk dup": 300, "Bk new": 700})
        S.ok("POST", "/api/backups/restore-all", {"backup": name})              # everything as in the backup
        got = sorted(t["description"] for t in S.ok("GET", f"/api/transactions?account_id={a}")["items"])
        self.assertEqual(got, ["Bk dup", "Bk one", "Bk two"])
        reasons = [x["reason"] for x in S.ok("GET", "/api/backup-settings")["backups"]]
        self.assertIn("pre-restore", reasons)                                  # never skipped
        self.assertIn("pre-restore-tx", reasons)
        S.ok("PUT", "/api/backup-settings", {"dir": "", "keep": 15, "every": "none", "triggers": {"pre-doubles": True}})

    def test_compare_with_an_older_backup_after_a_restore(self):
        # 2.6.2: after restoring a backup, comparing with an older one must show only what really differs, also when
        # the same transactions have new ids (deleted and imported again, or rebuilt): matched by their content
        c = self.c
        S = c.as_space(c.new_space("Bk older"))
        a = S.account("Bk older acc", initial=5000)
        cat = S.category("Bk older cat")
        ids = [S.tx("expense", 1000 + i, a, date=days(-10 + i), description=f"Bk old {i}", category_id=cat) for i in range(6)]
        old = S.ok("POST", "/api/backup-now", {})["name"]
        S.tx("expense", 4200, a, date=days(-1), description="Bk new one")
        S.ok("PUT", f"/api/transactions/{ids[0]}", {"date": days(-10), "amount": 1999, "kind": "expense", "account_id": a,
                                                     "description": "Bk old 0", "category_id": cat, "force": True})
        new = S.ok("POST", "/api/backup-now", {})["name"]
        S.ok("POST", "/api/backups/restore-all", {"backup": new})
        cmp = S.ok("POST", "/api/backups/compare", {"backup": old})["tables"]["transactions"]
        mine = lambda rows: sorted(x["label"] for x in rows if str(x["label"]).startswith("Bk "))  # noqa: E731
        self.assertEqual(mine(cmp["deleted"]), [])
        self.assertEqual(mine(cmp["added"]), ["Bk new one"])
        self.assertEqual([x["before"]["label"] for x in cmp["changed"] if x["before"]["label"].startswith("Bk old")], ["Bk old 0"])
        # the same transactions deleted and recorded again (new ids, new creation time): not "deleted + added"
        for t in ids[1:]:
            self.status(S.delete(f"/api/transactions/{t}"), 200)
        for i in range(1, 6):
            S.tx("expense", 1000 + i, a, date=days(-10 + i), description=f"Bk old {i}", category_id=cat)
        cmp = S.ok("POST", "/api/backups/compare", {"backup": old})["tables"]["transactions"]
        self.assertEqual(mine(cmp["deleted"]), [])
        self.assertEqual(mine(cmp["added"]), ["Bk new one"])
        # one of them recorded again with another category: "changed", and taking it back works on the new row
        t5 = next(t["id"] for t in S.ok("GET", f"/api/transactions?account_id={a}")["items"] if t["description"] == "Bk old 5")
        other = S.category("Bk older other")
        S.ok("PUT", f"/api/transactions/{t5}", {"date": days(-5), "amount": 1005, "kind": "expense", "account_id": a,
                                                 "description": "Bk old 5", "category_id": other, "force": True})
        cmp = S.ok("POST", "/api/backups/compare", {"backup": old})["tables"]["transactions"]
        ch = [x for x in cmp["changed"] if x["before"]["label"] == "Bk old 5"]
        self.assertEqual(len(ch), 1)
        self.assertEqual(mine(cmp["deleted"]), [])
        r = S.ok("POST", "/api/backups/put-back", {"backup": old, "revert": {"transactions": [ch[0]["before"]["id"]]}})
        self.assertEqual(r["done"], 1)
        got = [t for t in S.ok("GET", f"/api/transactions?account_id={a}")["items"] if t["description"] == "Bk old 5"]
        self.assertEqual([(t["id"], t["category_id"]) for t in got], [(t5, cat)])  # the current row, not a copy

    def test_very_different_amounts_are_paired_only_when_ticked(self):
        # 400 planned, 600 recorded: the percentage is of the smaller amount (600 is 50% more than 400), up to 100%;
        # a pairing beyond 2% is shown as different and applied only when the user ticks it
        c, today = self.c, dt.date.today()
        L = c.as_space(c.new_space("Far Leo"))
        H = c.as_space(c.new_space("Far Casa", "family"))
        A, B = L.account("Far A", initial=500000), H.account("Far B")
        cat = L.category("Far share")
        # due dates a month ago and yesterday: none today (a due date of today is recorded at once, 2.4.2)
        m1 = (util.add_months(today, -1) - dt.timedelta(days=1)).isoformat()
        L.tx("transfer", 60000, A, to_account_id=B, date=m1, description="Far recorded 600")
        rid = L.ok("POST", "/api/recurring", {"name": "Far 400", "kind": "transfer", "amount": 40000, "account_id": A,
                                              "to_account_id": B, "frequency": "monthly", "start_date": m1})["id"]
        url = f"/api/recurring/{rid}/reconcile"
        self.assertEqual(L.ok("POST", url, {"dry_run": True, "tolerance": 49})["rows"], [])
        p = L.ok("POST", url, {"dry_run": True, "tolerance": 50})
        self.assertEqual([(x["type"], x["different"], x["on"]) for x in p["rows"]], [("lnk", True, False)])
        self.assertEqual(p["amount"], 40000)
        key = p["rows"][0]["key"]
        L.ok("POST", url, {"tolerance": 50, "choices": {key: True}})
        self.assertEqual([t["amount"] for t in L.ok("GET", f"/api/transactions?recurring_id={rid}")["items"]], [60000])
        # the same in a category conversion: a suggestion until confirmed
        e = L.tx("expense", 60000, A, date=days(-3), category_id=cat, description="Far expense 600")
        H.tx("income", 40000, B, date=days(-3), description="Far income 400")
        url = f"/api/categories/{cat}/to-transfers"
        p = L.ok("POST", url, {"to_account_id": B, "tolerance": 60, "dry_run": True})
        i = p["items"][0]
        self.assertEqual((i["action"], i["suggestion"]["amount"], i["suggestion"]["action"]), ("convert", 40000, "merge"))
        p = L.ok("POST", url, {"to_account_id": B, "tolerance": 60, "dry_run": True, "confirm": [e]})
        self.assertEqual((p["items"][0]["action"], p["items"][0]["confirmed"]), ("merge", True))
        self.assertEqual(p["effect"]["dest_balance"], 60000 - 40000)

    def test_reconcile_converts_the_past_payments_of_a_recurring_item(self):
        # a recurring expense that becomes a transfer to another space: its past payments, still expenses, are proposed
        # (ticked) for conversion, so they leave spending and reach the other space too
        c = self.c
        L = c.as_space(c.new_space("Own Leo"))
        H = c.as_space(c.new_space("Own Casa", "family"))
        A, B = L.account("Own A", initial=500000), H.account("Own B")
        cat = L.category("Own share")
        rid = L.ok("POST", "/api/recurring", {"name": "Own monthly", "kind": "expense", "amount": 10000, "account_id": A,
                                              "category_id": cat, "frequency": "monthly", "post_past": True,
                                              "start_date": util.add_months(dt.date.today(), -2).isoformat()})["id"]
        self.assertEqual(len(L.ok("GET", f"/api/transactions?recurring_id={rid}")["items"]), 3)
        rec = next(x for x in L.ok("GET", "/api/recurring") if x["id"] == rid)
        L.ok("PUT", f"/api/recurring/{rid}", {**rec, "kind": "transfer", "to_account_id": B, "category_id": None})
        p = L.ok("POST", f"/api/recurring/{rid}/reconcile", {"dry_run": True})
        self.assertEqual([(x["type"], x["own"], x["on"]) for x in p["rows"]], [("cnv", True, True)] * 3)
        self.assertEqual(p["effect"]["spending"], -30000)
        L.ok("POST", f"/api/recurring/{rid}/reconcile", {})
        got = L.ok("GET", f"/api/transactions?recurring_id={rid}")["items"]
        self.assertTrue(all(t["kind"] == "transfer" and t["to_account_id"] == B for t in got))
        self.assertEqual(H.balances()[B], 30000)

    def test_recurring_transfer_reconciled_between_spaces(self):
        # one flow of money between two spaces = one recurring transfer: past movements recorded in other forms are
        # linked or converted, incomes recording the same money a second time are removed, recurring items for the
        # same money are merged; only what the user ticks; the effect shown is what the reports do
        c, TODAY_ = self.c, dt.date.today()
        P = c.as_space(c.new_space("Rc personal"))
        H = c.as_space(c.new_space("Rc home", "family"))
        mine, joint = P.account("Rc mine", initial=900000), H.account("Rc joint")
        share = P.category("Rc share")
        P.ok("PUT", f"/api/categories/{share}", {"name": "Rc share", "kind": "expense", "flow": "other"})
        food = P.category("Rc food")
        m2, m1 = util.add_months(TODAY_, -2).isoformat(), util.add_months(TODAY_, -1).isoformat()
        P.tx("expense", 30000, mine, date=m2, category_id=share, description="Share by expense")       # → converted
        H.tx("income", 30000, joint, date=(util.add_months(TODAY_, -2) + dt.timedelta(days=1)).isoformat(),
             description="In 1")                                                                     # → same money: deleted
        P.tx("transfer", 30000, mine, to_account_id=joint, date=m1, description="Share by transfer")  # → linked
        H.tx("income", 30000, joint, date=m1, description="In 2")                                     # → deleted
        H.tx("income", 30000, joint, date=days(0), description="In 3")                              # no transfer: stays
        P.tx("expense", 30000, mine, date=days(-15), category_id=food, description="Not a due date")   # not proposed
        H.ok("POST", "/api/recurring", {"name": "Rc income", "kind": "income", "amount": 30000, "account_id": joint,
                                        "frequency": "monthly", "start_date": util.add_months(TODAY_, 1).isoformat()})
        H.ok("POST", "/api/recurring", {"name": "Rc yearly", "kind": "income", "amount": 30000, "account_id": joint,
                                        "frequency": "yearly", "start_date": util.add_months(TODAY_, 1).isoformat()})
        P.ok("POST", "/api/recurring", {"name": "Rc expense", "kind": "expense", "amount": 30200, "account_id": mine,
                                        "category_id": share, "frequency": "monthly",
                                        "start_date": util.add_months(TODAY_, 1).isoformat()})
        # due dates one day before the records, the last one yesterday: none today (it would be recorded at once, 2.4.2)
        start = (util.add_months(TODAY_, -2) - dt.timedelta(days=1)).isoformat()
        rid = P.ok("POST", "/api/recurring", {"name": "Rc transfer", "kind": "transfer", "amount": 30000, "account_id": mine,
                                              "to_account_id": joint, "frequency": "monthly", "start_date": start})["id"]
        url = f"/api/recurring/{rid}/reconcile"
        self.status(H.post(url, {"dry_run": True}), 404)                    # only from the space that created it
        other = P.ok("POST", "/api/recurring", {"name": "Rc plain", "kind": "expense", "amount": 100, "account_id": mine,
                                                "frequency": "monthly", "start_date": days(5)})["id"]
        self.status(P.post(f"/api/recurring/{other}/reconcile", {"dry_run": True}), 400)  # not a transfer to another space
        self.status(P.post(url, {"dry_run": True, "choices": {"lnk:1": "yes"}}), 400)
        p = P.ok("POST", url, {"dry_run": True})
        got = [(x["type"], x["description"], x["on"]) for x in p["rows"]]
        self.assertEqual(got, [("cnv", "Share by expense", True), ("del", "In 1", True),
                               ("del", "In 2", True), ("lnk", "Share by transfer", True), ("inc", "In 3", False)])
        self.assertEqual(sorted((x["name"], x["on"]) for x in p["recurring"]), [("Rc expense", True), ("Rc income", True)])
        self.assertEqual(p["effect"], {"spending": 0, "to_others": 0, "source_balance": 0, "dest_income": -60000,
                                       "dest_from_others": 30000, "dest_balance": -30000})
        # the user also says "In 3" is that money (it left the personal account), and keeps "Rc expense"
        inc3 = next(x["key"] for x in p["rows"] if x["description"] == "In 3")
        rexp = next(x["key"] for x in p["recurring"] if x["name"] == "Rc expense")
        choices = {inc3: True, rexp: False}
        p2 = P.ok("POST", url, {"dry_run": True, "choices": choices})
        q = f"from={util.add_months(TODAY_, -3).isoformat()}&to={days(0)}"
        keys = ("income", "expense", "transfers_out", "transfers_in", "saved", "balance_now")
        before = {s: {k: X.ok("GET", f"/api/stats?{q}")[k] for k in keys} for s, X in (("P", P), ("H", H))}
        P.ok("POST", url, {"choices": choices})
        after = {s: {k: X.ok("GET", f"/api/stats?{q}")[k] for k in keys} for s, X in (("P", P), ("H", H))}
        e = p2["effect"]
        self.assertEqual(after["P"]["balance_now"] - before["P"]["balance_now"], e["source_balance"])
        self.assertEqual(after["P"]["transfers_out"] - before["P"]["transfers_out"], e["to_others"] - e["spending"] * 0)
        self.assertEqual(after["H"]["income"] - before["H"]["income"], e["dest_income"])
        self.assertEqual(after["H"]["transfers_in"] - before["H"]["transfers_in"], e["dest_from_others"])
        self.assertEqual(after["H"]["balance_now"] - before["H"]["balance_now"], e["dest_balance"])
        self.assertEqual(after["H"]["saved"] - before["H"]["saved"], e["dest_income"] + e["dest_from_others"])
        # one transfer per due date, all linked to the recurring transfer; no income left for that money
        tr = [t for t in P.ok("GET", f"/api/transactions?recurring_id={rid}")["items"]]
        self.assertEqual(len(tr), 3)
        self.assertTrue(all(t["kind"] == "transfer" and t["to_account_id"] == joint for t in tr))
        self.assertEqual([t["description"] for t in H.ok("GET", "/api/transactions")["items"] if t["kind"] == "income"], [])
        self.assertEqual(sorted(x["name"] for x in H.ok("GET", "/api/recurring") if not x["incoming"]), ["Rc yearly"])
        self.assertIn("Rc expense", [x["name"] for x in P.ok("GET", "/api/recurring")])   # unticked: kept
        self.assertIn("Recurring transfer reconciled between spaces", [x["action"] for x in P.ok("GET", "/api/audit")["items"]])
        # nothing left to propose
        p3 = P.ok("POST", url, {"dry_run": True})
        self.assertEqual(([x["type"] for x in p3["rows"]], [x["name"] for x in p3["recurring"]], p3["linked"]),
                         ([], ["Rc expense"], 3))

    def test_notes_suggested_from_the_description(self):
        # the Notes field proposes the notes used with the same (or a similar) description, newest first, one per text
        c = self.c
        a = c.account("Notes acc")
        c.tx("expense", 4200, a, date=days(-20), description="Supermarket Freshgo", notes="weekly shopping")
        c.tx("expense", 3100, a, date=days(-10), description="Supermarket Freshgo October", notes="with the party drinks")
        c.tx("expense", 4300, a, date=days(-5), description="Supermarket Freshgo", notes="weekly shopping")
        c.tx("expense", 900, a, date=days(-3), description="Pharmacy Central", notes="vitamins")
        got = c.ok("GET", "/api/notes?" + "description=Supermarket%20Freshgo%20November&kind=expense")
        self.assertEqual([g["notes"] for g in got], ["weekly shopping", "with the party drinks"])  # newest first
        self.assertEqual(got[0]["count"], 2)
        self.assertEqual([g["notes"] for g in c.ok("GET", "/api/notes?description=Freshgo%20bakery&q=PARTY")],
                         ["with the party drinks"])  # similar description (shared word) + filter on what is typed
        self.assertEqual(c.ok("GET", "/api/notes?description=Garage%20Rossi"), [])
        self.assertEqual(c.ok("GET", "/api/notes?description=ab"), [])  # too short
        self.assertEqual(c.ok("GET", "/api/notes?description=Supermarket%20Freshgo&kind=income"), [])
        other = c.as_space(c.new_space("Notes other space"))  # never the notes of another space
        self.assertEqual(other.ok("GET", "/api/notes?description=Supermarket%20Freshgo"), [])

    def test_rules_and_suggestions(self):
        c = self.c
        a, cat = c.account("Rules acc"), c.category("Rules groceries")
        self.status(c.post("/api/rules", {"pattern": "x", "category_id": cat}), 400)
        for n in range(3):
            c.tx("expense", 1000 + n, a, date=days(-n), description=f"POS FRESHMART {n}")
        sugg = c.ok("GET", "/api/rules/suggestions")
        self.assertTrue(any("freshmart" in s["pattern"] for s in sugg))
        c.ok("POST", "/api/rules", {"pattern": "Freshmart", "category_id": cat})
        self.assertEqual(c.ok("POST", "/api/rules/apply", {})["updated"], 3)
        s = c.ok("GET", "/api/suggest?kind=expense&description=pos%20freshmart%209")
        self.assertEqual((s["category_id"], s["source"]), (cat, "regola"))
        self.assertEqual(s["account_id"], a)
        c.tx("income", 200000, a, date=days(-40), description="Salary - September 2026")
        c.tx("income", 201000, a, date=days(-10), description="Salary - October 2026")
        self.assertEqual(c.ok("GET", "/api/descriptions?q=salary"), ["Salary - October 2026"])
        full = c.ok("GET", "/api/descriptions?q=salary&full=1")[0]
        self.assertEqual((full["name"], full["count"]), ("Salary", 2))
        self.assertEqual(c.ok("GET", "/api/descriptions?q=s"), [])


# ===================================================================== recurring

class Recurring(Base):
    def body(self, account, **extra):
        return {"name": "Rec item", "kind": "expense", "amount": 1500, "account_id": account, "frequency": "monthly",
                "start_date": util.add_months(TODAY, -3).isoformat(), **extra}

    def count(self, rid):
        return self.c.ok("GET", f"/api/transactions?recurring_id={rid}")["total"]

    def test_validation(self):
        c = self.c
        a = c.account("Rec val")
        for patch in ({"frequency": "daily"}, {"start_date": "0225-01-01"}, {"start_date": f"{TODAY.year + 11}-01-01"},
                      {"end_date": "2000-01-01"}, {"name": " "}, {"kind": "transfer"},
                      {"expected": True, "kind": "transfer", "to_account_id": c.account("Rec val 2")},
                      {"frequency": "quarterly", "installments": 10, "principal": 100000},
                      {"rate": 60, "installments": 10}, {"rate_type": "variable", "installments": 10},
                      {"rate_type": "variable", "spread": 1, "rate_index": "Libor"}, {"holding_id": 1}):
            self.status(c.post("/api/recurring", self.body(a, **patch)), 400)

    def test_no_backfill_unless_asked(self):
        c = self.c
        a = c.account("Rec past")
        r = c.ok("POST", "/api/recurring", self.body(a))
        # the past due dates are not recorded; today's (the start is 3 months ago, same day) is due like any other (2.4.2)
        self.assertEqual((r["created"], self.count(r["id"])), (1, 1))
        expected = services.count_past_occurrences({"start_date": self.body(a)["start_date"], "frequency": "monthly",
                                                    "installments": None, "end_date": None})
        r2 = c.ok("POST", "/api/recurring", self.body(a, name="Rec past 2", post_past=True))
        self.assertEqual(r2["created"], expected)
        self.assertEqual(c.ok("POST", "/api/recurring/run", {})["created"], 0)  # no duplicates
        self.assertEqual(self.count(r2["id"]), expected)

    def test_pause_resume_and_schedule_change_do_not_catch_up(self):
        c = self.c
        a = c.account("Rec pause")
        body = self.body(a, name="Rec pause", start_date=util.add_months(TODAY, -1).isoformat(), post_past=True)
        rid = c.ok("POST", "/api/recurring", body)["id"]
        n = self.count(rid)
        c.ok("PUT", f"/api/recurring/{rid}", {**body, "active": False})
        c.ok("PUT", f"/api/recurring/{rid}", {**body, "active": True})
        c.ok("PUT", f"/api/recurring/{rid}", {**body, "start_date": util.add_months(TODAY, -8).isoformat()})
        c.ok("PUT", f"/api/recurring/{rid}", {**body, "start_date": util.add_months(TODAY, -8).isoformat(), "frequency": "weekly"})
        self.assertEqual(self.count(rid), n)

    def test_delete_with_and_without_transactions(self):
        c = self.c
        a = c.account("Rec delete")
        r1 = c.ok("POST", "/api/recurring", self.body(a, name="Rec del 1", post_past=True))["id"]
        r2 = c.ok("POST", "/api/recurring", self.body(a, name="Rec del 2", post_past=True))["id"]
        n2 = self.count(r2)
        c.ok("DELETE", f"/api/recurring/{r1}?with_transactions=1")
        c.ok("DELETE", f"/api/recurring/{r2}")
        lst = c.ok("GET", f"/api/transactions?account_id={a}")
        self.assertEqual(lst["total"], n2)  # only the transactions of the second one are left

    def test_expected_item_never_deletes_real_transactions(self):
        c = self.c
        a, cat = c.account("Rec expected"), c.category("Rec exp salary", "income")
        tid = c.tx("income", 180000, a, date=days(-3), description="ACME payroll", category_id=cat)
        rid = c.ok("POST", "/api/recurring", {"name": "ACME payroll", "kind": "income", "amount": 180000, "account_id": a,
                                              "category_id": cat, "frequency": "monthly", "expected": True,
                                              "match_text": "acme", "start_date": days(-20)})["id"]
        c.ok("POST", f"/api/recurring/{rid}/link", {"transaction_ids": [tid]})
        item = next(x for x in c.ok("GET", "/api/recurring") if x["id"] == rid)
        self.assertEqual(item["expected_count"], 1)
        self.assertEqual(c.ok("POST", "/api/recurring/run", {})["created"], 0)  # expected items record nothing
        c.ok("DELETE", f"/api/recurring/{rid}?with_transactions=1")
        t = c.ok("GET", f"/api/transactions?account_id={a}")["items"]
        self.assertEqual([(x["id"], x["recurring_id"]) for x in t], [(tid, None)])

    def test_link_moves_start(self):
        c = self.c
        a = c.account("Rec link")
        first = (util.add_months(TODAY, -5) - dt.timedelta(days=1)).isoformat()  # the last due date is yesterday, not today
        old = c.tx("expense", 1500, a, date=first)
        rid = c.ok("POST", "/api/recurring", self.body(a, name="Rec link", start_date=days(3)))["id"]
        r = c.ok("POST", f"/api/recurring/{rid}/link", {"transaction_ids": [old], "start_date": first})
        self.assertEqual(r["linked"], 1)
        self.assertEqual(self.count(rid), 1)  # past due dates count as paid, nothing generated
        self.status(c.post(f"/api/recurring/{rid}/link", {"transaction_ids": [999999]}), 400)

    def test_recorded_counts_real_transactions(self):
        # user report (2026-11-13): a new item showed "1 recorded" with no transaction behind it
        c = self.c
        a = c.account("Rec count")
        rid = c.ok("POST", "/api/recurring", self.body(a, name="Rec count past", start_date=days(-40)))["id"]
        item = next(x for x in c.ok("GET", "/api/recurring") if x["id"] == rid)
        self.assertEqual((item["recorded"], self.count(rid)), (0, 0))  # its past due dates count as paid, nothing recorded
        self.assertGreater(item["next_date"], days(0))
        r = c.ok("POST", "/api/recurring", self.body(a, name="Rec count today", start_date=days(0)))
        item = next(x for x in c.ok("GET", "/api/recurring") if x["id"] == r["id"])
        self.assertEqual((r["created"], item["recorded"], self.count(r["id"])), (1, 1, 1))  # today's is due and recorded
        self.assertEqual(c.ok("POST", "/api/recurring/run", {})["created"], 0)
        # resuming on the due day records today's payment once (not skipped, not doubled)
        body = self.body(a, name="Rec count resume", start_date=days(0))
        rid = c.ok("POST", "/api/recurring", body)["id"]
        c.ok("PUT", f"/api/recurring/{rid}", {**body, "active": False})
        c.ok("PUT", f"/api/recurring/{rid}", {**body, "active": True})
        self.assertEqual(self.count(rid), 1)

    def test_move_next_due_date(self):
        # the next due date and the following ones move; recorded payments, installment number and paid count stay
        c = self.c
        a = c.account("Rec move")
        start = util.add_months(TODAY, -3).replace(day=10)
        body = self.body(a, name="Rec loan", start_date=start.isoformat(), installments=24, post_past=True)
        rid = c.ok("POST", "/api/recurring", body)["id"]
        before = next(x for x in c.ok("GET", "/api/recurring") if x["id"] == rid)
        n_tx = self.count(rid)
        target = util.add_months(dt.date.fromisoformat(before["next_date"]), 0).replace(day=14)
        if target < TODAY:
            target = util.add_months(target, 1)
        c.ok("PUT", f"/api/recurring/{rid}", {**body, "next_date": target.isoformat()})
        after = next(x for x in c.ok("GET", "/api/recurring") if x["id"] == rid)
        self.assertEqual(after["next_date"], target.isoformat())
        self.assertEqual((after["paid"], self.count(rid)), (before["paid"], n_tx))
        self.assertEqual(c.ok("POST", "/api/recurring/run", {})["created"], 1 if target == TODAY else 0)
        up = [x for x in c.ok("GET", "/api/upcoming?days=70") if x["recurring_id"] == rid]
        self.assertTrue(up and all(dt.date.fromisoformat(x["date"]).day == 14 for x in up))
        self.status(c.put(f"/api/recurring/{rid}", {**body, "next_date": days(-5)}), 400)  # not in the past

    def test_upcoming_shows_transfers_from_other_spaces(self):
        # user report (2026-11-13): the household space did not list the recurring transfers another space sends it
        c = self.c
        H = c.as_space(c.new_space("Up home", "family"))
        joint = H.account("Up joint")
        P = c.as_space(c.new_space("Up personal"))
        mine = P.account("Up current")
        rid = P.ok("POST", "/api/recurring", self.body(mine, name="Up share", kind="transfer", to_account_id=joint,
                                                       start_date=days(5)))["id"]
        here = [x for x in H.ok("GET", "/api/upcoming?days=60") if x["recurring_id"] == rid]
        self.assertTrue(here)
        self.assertTrue(all(x["incoming"] and x["to_account_name"] == "Up joint" for x in here))
        there = [x for x in P.ok("GET", "/api/upcoming?days=60") if x["recurring_id"] == rid]
        self.assertTrue(there and not any(x["incoming"] for x in there))
        self.assertTrue(any(x["id"] == rid and x["incoming"] for x in H.ok("GET", "/api/recurring")))
        other = c.as_space(c.new_space("Up unrelated"))
        self.assertFalse([x for x in other.ok("GET", "/api/upcoming?days=60") if x["recurring_id"] == rid])

    def test_link_existing_transactions(self):
        c = self.c
        a = c.account("Rec link2")
        other = c.account("Rec link2 other")
        manual = c.tx("expense", 1500, a, date=days(0), description="Gym by hand")
        older = c.tx("expense", 1500, a, date=util.add_months(TODAY, -1).isoformat(), description="Gym last month")
        odd = c.tx("expense", 1900, a, date=util.add_months(TODAY, -2).isoformat(), description="Gym promo")
        c.tx("expense", 1500, other, date=days(0), description="Other account")  # never proposed
        rec = c.ok("POST", "/api/recurring", self.body(a, name="Rec gym", start_date=days(0)))
        rid = rec["id"]
        self.assertEqual(rec["created"], 1)  # today's automatic one
        # preview from two months ago: three due dates, three candidates (one different), nothing ticked, nothing changed
        first = util.add_months(TODAY, -2).isoformat()
        p = c.ok("POST", f"/api/recurring/{rid}/link", {"dry_run": True, "start_date": first, "tolerance": 30})
        self.assertEqual(p["dues"], 3)
        by_id = {x["id"]: x for x in p["rows"]}
        self.assertEqual(set(by_id), {manual, older, odd})
        self.assertTrue(by_id[odd]["different"])
        self.assertIsNotNone(by_id[manual]["replaces"])  # the real one replaces today's automatic transaction
        self.assertEqual(self.count(rid), 1)
        res = c.ok("POST", f"/api/recurring/{rid}/link", {"start_date": first, "pairs": [
            {"transaction_id": manual, "due": by_id[manual]["due"]}, {"transaction_id": older, "due": by_id[older]["due"]}]})
        self.assertEqual((res["linked"], res["replaced"]), (2, 1))
        ids = {t["id"] for t in c.ok("GET", f"/api/transactions?recurring_id={rid}")["items"]}
        self.assertEqual(ids, {manual, older})
        self.assertEqual(c.ok("POST", "/api/recurring/run", {})["created"], 0)  # today is paid by the real one
        item = next(x for x in c.ok("GET", "/api/recurring") if x["id"] == rid)
        self.assertEqual((item["start_date"], item["recorded"]), (first, 2))
        self.assertGreater(item["next_date"], days(0))
        # a transaction of another recurring item cannot be taken
        rid2 = c.ok("POST", "/api/recurring", self.body(a, name="Rec gym 2", start_date=days(3)))["id"]
        self.status(c.post(f"/api/recurring/{rid2}/link", {"pairs": [{"transaction_id": manual, "due": days(0)}]}), 400)

    def test_upcoming_and_calendar(self):
        c = self.c
        a = c.account("Rec cal", initial=50000)
        c.ok("POST", "/api/recurring", self.body(a, name="Rec cal", start_date=days(2)))
        up = c.ok("GET", "/api/upcoming?days=40")
        self.assertTrue(any(x["name"] == "Rec cal" for x in up))
        cal = c.ok("GET", "/api/calendar?months=2")
        item = next(x for x in cal["items"] if x["name"] == "Rec cal")
        self.assertEqual(item["effect"], -1500)
        self.status(c.get("/api/upcoming?days=0"), 400)

    def test_mortgage(self):
        c = self.c
        a = c.account("Mortgage acc")
        rid = c.ok("POST", "/api/recurring", {"name": "Test mortgage", "kind": "expense", "amount": 110000, "account_id": a,
                                              "frequency": "monthly", "start_date": util.add_months(TODAY, -24).isoformat(),
                                              "installments": 240, "principal": 20000000, "rate_type": "mixed", "rate": "3,1",
                                              "fixed_years": 5, "rate_index": "Euribor 6M", "spread": 1.2,
                                              "index_value": "-0,2"})["id"]
        plan = next(p for p in c.ok("GET", "/api/tools/mortgage") if p["id"] == rid)
        self.assertEqual(plan["paid"], 25)
        self.assertLess(plan["residual"], 20000000)
        self.assertEqual(plan["rate_change"]["n"], 61)
        self.assertAlmostEqual(plan["rate_change"]["rate"], 1.0)
        self.assertAlmostEqual(sum(r["capital"] for r in plan["schedule"]), 20000000, delta=300)
        sim = c.ok("POST", "/api/tools/mortgage/simulate", {"recurring_id": rid, "extra": 2000000})
        self.assertGreater(sim["months_saved"], 0)
        self.assertGreater(sim["interest_saved"], 0)
        sim = c.ok("POST", "/api/tools/mortgage/simulate", {"recurring_id": rid, "extra": 2000000, "mode": "installment"})
        self.assertLess(sim["new_installment"], plan["installment"])
        closed = c.ok("POST", "/api/tools/mortgage/simulate", {"recurring_id": rid, "extra": 10 ** 12})
        self.assertTrue(closed["closed"])
        self.assertIn("enough to close", " ".join(n["text"] for n in closed["notes"]))
        self.assertEqual(sim["notes"], [])
        past = c.ok("POST", "/api/tools/mortgage/simulate", {"recurring_id": rid, "extra": 100000, "after_payment": 3})
        self.assertIn("already paid", " ".join(n["text"] for n in past["notes"]))
        self.status(c.post("/api/tools/mortgage/simulate", {"recurring_id": 999999, "extra": 1}), 400)

    def test_constant_principal_loan(self):
        c = self.c
        a = c.account("Constant acc")
        body = {"name": "Italian loan", "kind": "expense", "account_id": a, "frequency": "monthly",
                "start_date": util.add_months(TODAY, -3).isoformat(), "installments": 120, "principal": 12000000,
                "rate_type": "fixed", "rate": "3", "amortization": "constant", "post_past": True}
        rid = c.ok("POST", "/api/recurring", body)["id"]  # no amount: it comes from the schedule
        plan = next(p for p in c.ok("GET", "/api/tools/mortgage") if p["id"] == rid)
        self.assertEqual(plan["amortization"], "constant")
        self.assertEqual(plan["first_installment"], 100000 + 30000)  # share 100,000 + 0.25% of 12,000,000
        self.assertEqual(plan["last_installment"], 100000 + 250)
        self.assertTrue(all(r["capital"] == 100000 for r in plan["schedule"][:-1]))
        txs = sorted(c.ok("GET", f"/api/transactions?account_id={a}")["items"], key=lambda t: t["date"])
        self.assertEqual([t["amount"] for t in txs], [r["installment"] for r in plan["schedule"][:len(txs)]])
        self.assertEqual(len({t["amount"] for t in txs}), len(txs))  # every installment is different
        rec = next(r for r in c.ok("GET", "/api/recurring") if r["id"] == rid)
        self.assertEqual(rec["amount"], plan["schedule"][len(txs)]["installment"])  # the next one
        self.assertEqual(rec["total_amount"], sum(r["installment"] for r in plan["schedule"]))
        self.assertEqual(rec["interest"], round(sum(r["interest"] for r in plan["schedule"])), )
        up = [u for u in c.ok("GET", "/api/upcoming?days=70") if u["recurring_id"] == rid]
        self.assertGreaterEqual(len(up), 2)
        self.assertGreater(up[0]["amount"], up[1]["amount"])
        sim = c.ok("POST", "/api/tools/mortgage/simulate", {"recurring_id": rid, "extra": 2000000})
        self.assertEqual(sim["months_saved"], 20)  # 20,000 / 1,000 share
        self.assertGreater(sim["interest_saved"], 0)
        low = c.ok("POST", "/api/tools/mortgage/simulate", {"recurring_id": rid, "extra": 2000000, "mode": "installment"})
        self.assertEqual(low["months_saved"], 0)
        self.assertLess(low["new_installment"], rec["amount"])
        # edit: back to a constant installment, the amount entered by hand is used again
        c.ok("PUT", f"/api/recurring/{rid}", {**body, "amortization": "french", "amount": 115000})
        rec = next(r for r in c.ok("GET", "/api/recurring") if r["id"] == rid)
        self.assertEqual((rec["amount"], rec["amortization"]), (115000, None))
        for bad in ({"amortization": "german"}, {"principal": None}, {"installments": None}, {"kind": "income"}):
            self.status(c.post("/api/recurring", {**body, **bad}), 400)
        self.status(c.post("/api/recurring", {**body, "amortization": "french"}), 400)  # amount needed again
        c.ok("DELETE", f"/api/recurring/{rid}?with_transactions=1")

    def test_us_rate_indexes(self):
        c = self.c
        a = c.account("US mortgage acc")
        body = {"name": "US ARM", "kind": "expense", "amount": 150000, "account_id": a, "frequency": "monthly",
                "start_date": util.add_months(TODAY, -12).isoformat(), "installments": 360, "principal": 30000000,
                "rate_type": "mixed", "rate": "6.1", "fixed_years": 5, "spread": "2.75", "index_value": "4.3"}
        for idx in ("SOFR 30-day average", "Term SOFR 3M", "US Treasury 1Y (CMT)", "US Prime Rate"):
            rid = c.ok("POST", "/api/recurring", {**body, "rate_index": idx})["id"]
            plan = next(p for p in c.ok("GET", "/api/tools/mortgage") if p["id"] == rid)
            self.assertEqual(plan["rate_index"], idx)
            self.assertAlmostEqual(plan["rate_change"]["rate"], 4.3 + 2.75)
            self.assertIn(idx, plan["rate_label"])
            c.ok("DELETE", f"/api/recurring/{rid}")
        for bad in ("LIBOR 3M", ["Term SOFR 3M"]):
            self.status(c.post("/api/recurring", {**body, "rate_index": bad}), 400)
        rid = c.ok("POST", "/api/recurring", {**body, "rate_index": None})["id"]  # default follows the currency
        self.assertEqual(next(p for p in c.ok("GET", "/api/tools/mortgage") if p["id"] == rid)["rate_index"], "Euribor 3M")
        c.ok("DELETE", f"/api/recurring/{rid}")
        c.ok("PUT", "/api/settings/currency", {"currency": "USD", "confirm": True})
        try:
            rid = c.ok("POST", "/api/recurring", {**body, "rate_index": ""})["id"]
            plan = next(p for p in c.ok("GET", "/api/tools/mortgage") if p["id"] == rid)
            self.assertEqual(plan["rate_index"], "SOFR 30-day average")
            self.assertIn("6.1%", plan["rate_label"])
            c.ok("DELETE", f"/api/recurring/{rid}")
        finally:
            c.ok("PUT", "/api/settings/currency", {"currency": "EUR", "confirm": True})


# =================================================================== investments

class Investments(Base):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.p = cls.c.as_space(cls.c.new_space("Investor"))
        cls.cash = cls.p.account("Inv current", initial=1000000)
        cls.broker = cls.p.account("Inv broker", "investimenti")

    def holding(self, ticker, cls_="azioni"):
        return self.p.ok("POST", f"/api/investments/{self.broker}/holdings",
                         {"ticker": ticker, "name": f"{ticker} fund", "asset_class": cls_})["id"]

    def trade(self, kind, hid=None, status=(201,), **extra):
        r = self.p.post(f"/api/investments/{self.broker}/trades", {"kind": kind, "holding_id": hid, "date": days(0), **extra})
        return self.status(r, *status)

    def test_holdings_need_investment_account(self):
        self.status(self.p.post(f"/api/investments/{self.cash}/holdings", {"ticker": "X", "asset_class": "azioni"}), 400)
        self.status(self.p.post(f"/api/investments/{self.broker}/holdings", {"ticker": " ", "asset_class": "azioni"}), 400)
        self.status(self.p.post(f"/api/investments/{self.broker}/holdings", {"ticker": "Q", "quantity": "-1"}), 400)

    def test_positions_average_cost_and_guards(self):
        p = self.p
        hid = self.holding("AVG.TEST")
        self.trade("buy", hid, quantity="10", price="10", fees=100, date=days(-30))
        self.trade("buy", hid, quantity=10, price="20,00", date=days(-20))
        self.trade("sell", hid, quantity=5, price=30, fees=50, date=days(-10))
        self.trade("sell", hid, status=(409,), quantity=100, price=30)  # units not owned
        self.trade("sell", hid, status=(400,), quantity=1, price=0.01, fees=500)  # fees exceed proceeds
        self.trade("buy", hid, status=(400,), quantity=0, price=10)
        self.trade("dividend", hid, amount=1234, date=days(-5))
        self.trade("fee", None, amount=300, date=days(-5))
        h_ = next(x for x in p.ok("GET", "/api/investments")["accounts"][0]["holdings"] if x["id"] == hid)
        self.assertAlmostEqual(h_["quantity"], 15)
        self.assertEqual(h_["cost"], round((10100 + 20000) * 15 / 20))
        self.assertEqual(h_["realized"], round(15000 - 50 - (10100 + 20000) * 5 / 20))
        self.assertEqual(h_["income"], 1234)
        self.status(p.delete(f"/api/holdings/{hid}"), 409)
        self.status(p.put(f"/api/accounts/{self.broker}", {"name": "Inv broker", "type": "corrente"}), 409)
        self.status(p.delete(f"/api/accounts/{self.broker}"), 409)
        trades = p.ok("GET", f"/api/investments/{self.broker}/trades")
        first_buy = next(t for t in trades if t["kind"] == "buy" and t["quantity"] == 10 and t["price"] == 10)
        self.status(p.delete(f"/api/trades/{first_buy['id']}"), 200)  # 10 left bought, 5 sold: still fine
        second = next(t for t in trades if t["kind"] == "buy" and t["price"] == 20)
        self.status(p.delete(f"/api/trades/{second['id']}"), 409)  # the sale would be uncovered
        self.status(p.put(f"/api/trades/{second['id']}", {"kind": "buy", "holding_id": hid, "quantity": 1, "price": 20,
                                                          "date": days(-20)}), 409)

    def test_investment_plan_purchase_follows_deposit(self):
        p = self.p
        hid = self.holding("PLAN.TEST")
        self.trade("buy", hid, quantity=1, price=100, date=days(-10))
        r = p.ok("POST", "/api/recurring", {"name": "Plan test", "kind": "transfer", "amount": 10000, "account_id": self.cash,
                                            "to_account_id": self.broker, "holding_id": hid, "frequency": "monthly",
                                            "start_date": days(0), "post_past": True})
        self.assertEqual(r["created"], 1)
        pac = [t for t in p.ok("GET", f"/api/investments/{self.broker}/trades") if t["source"] == "recurring"]
        self.assertEqual(len(pac), 1)
        self.assertEqual(pac[0]["external_id"], f"pac:{r['id']}:{days(0)}")
        self.assertAlmostEqual(pac[0]["quantity"], 1)
        self.assertIn("estimated price", pac[0]["notes"])
        # a sale that needs the plan units: deleting the deposit is blocked
        self.trade("sell", hid, quantity=1.5, price=100)
        dep = p.ok("GET", f"/api/transactions?recurring_id={r['id']}")["items"][0]
        self.status(p.delete(f"/api/transactions/{dep['id']}"), 409)
        self.assertEqual(len(p.ok("GET", f"/api/transactions?recurring_id={r['id']}")["items"]), 1)
        sell = next(t for t in p.ok("GET", f"/api/investments/{self.broker}/trades") if t["kind"] == "sell" and t["holding_id"] == hid)
        p.ok("DELETE", f"/api/trades/{sell['id']}")
        self.assertEqual(p.ok("DELETE", f"/api/transactions/{dep['id']}")["pac_deleted"], 1)
        self.assertFalse([t for t in p.ok("GET", f"/api/investments/{self.broker}/trades") if t["source"] == "recurring"])
        # editing the plan purchase marks the price as verified
        p.ok("DELETE", f"/api/recurring/{r['id']}")

    def test_valuations_and_market_value(self):
        p = self.p
        acc = p.account("Valued fund", "investimenti")
        p.tx("transfer", 50000, self.cash, to_account_id=acc, date=days(-20))
        p.ok("POST", f"/api/investments/{acc}/valuations", {"date": days(-1), "value": 55000})
        p.ok("POST", f"/api/investments/{acc}/valuations", {"date": days(-1), "value": 56000})  # same date: replaced
        self.status(p.post(f"/api/investments/{self.cash}/valuations", {"date": days(-1), "value": 1}), 400)
        a = next(x for x in p.ok("GET", "/api/investments")["accounts"] if x["id"] == acc)
        self.assertEqual((a["invested"], a["value"], a["gain"]), (50000, 56000, 6000))
        self.assertEqual(len(a["valuations"]), 1)
        self.assertEqual(next(x for x in p.meta()["accounts"] if x["id"] == acc)["market_value"], 56000)

    def test_opening_balance_counts_as_invested(self):
        # money already in an investment account when it was added is capital put in, not gain (2.4.0)
        p = self.p
        acc = p.account("Pension with history", "investimenti", initial=1000000)
        p.tx("transfer", 20000, self.cash, to_account_id=acc, date=days(-200))
        p.ok("POST", f"/api/investments/{acc}/valuations", {"date": days(-1), "value": 1050000})
        d = p.ok("GET", "/api/investments")
        a = next(x for x in d["accounts"] if x["id"] == acc)
        self.assertEqual((a["invested"], a["value"], a["gain"]), (1020000, 1050000, 30000))
        self.assertLess(a["xirr"], 0.1)  # about 3% over 200 days, not hundreds of percent
        self.assertGreater(a["xirr"], 0)
        self.assertGreaterEqual(d["series"][-1]["invested"], 1020000)

    def test_bundle_import(self):
        p = self.p
        bundle = {"accounts": [{"key": "b", "name": "Bundle broker", "type": "investimenti"}],
                  "categories": [{"key": "c", "name": "Bundle income", "kind": "income"}],
                  "holdings": [{"key": "h", "account": "b", "ticker": "bnd.test", "name": "Bundle ETF", "asset_class": "azioni"}],
                  "transactions": [{"kind": "income", "account": "b", "category": "c", "amount": 5000, "date": days(-3)}],
                  "trades": [{"account": "b", "holding": "h", "date": days(-2), "kind": "buy", "quantity": 2, "price": 10,
                              "amount": -2000, "external_id": "brk-1"}],
                  "valuations": []}
        dry = p.ok("POST", "/api/import/bundle", {**bundle, "dry_run": True})
        self.assertEqual(dry["created"]["trades"], 1)
        self.assertEqual(dry["balances"], {"Bundle broker": 3000})
        self.assertEqual(dry["positions"]["BND.TEST"]["quantity"], 2)
        self.assertNotIn("Bundle broker", [a["name"] for a in p.meta()["accounts"]])
        p.ok("POST", "/api/import/bundle", bundle)
        again = p.ok("POST", "/api/import/bundle", bundle)
        self.assertEqual((again["created"]["accounts"], again["created"]["trades"], again["created"]["holdings"]), (0, 0, 0))
        n_acc = len(p.meta()["accounts"])
        bad = {"accounts": [{"key": "z", "name": "Should not exist"}],
               "transactions": [{"kind": "expense", "account": "nope", "amount": 1, "date": days(0)}]}
        self.status(p.post("/api/import/bundle", bad), 400)
        short = {"accounts": [{"key": "z", "name": "Short seller", "type": "investimenti"}],
                 "holdings": [{"key": "h", "account": "z", "ticker": "SHORT", "asset_class": "azioni"}],
                 "trades": [{"account": "z", "holding": "h", "date": days(0), "kind": "sell", "quantity": -1, "price": 1,
                             "amount": 100}]}
        self.status(p.post("/api/import/bundle", short), 400)
        self.assertEqual(len(p.meta()["accounts"]), n_acc)  # rolled back

    def test_only_network_call_is_yahoo_with_tickers(self):
        p = self.p
        h.NET_ATTEMPTS.clear()
        hid = p.ok("POST", f"/api/investments/{self.broker}/holdings", {"ticker": "NET.TEST", "name": "Net bond fund",
                                                                        "quantity": 3})["id"]
        hold = next(x for x in p.ok("GET", "/api/investments")["accounts"][0]["holdings"] if x["id"] == hid)
        self.assertEqual(hold["asset_class"], "obbligazioni")  # offline: suggested from the name
        self.status(p.get("/api/investments/lookup?ticker=NET.TEST"), 404)
        r = p.ok("POST", "/api/investments/refresh", {})
        self.assertTrue(r["errors"])
        self.assertTrue(h.NET_ATTEMPTS)
        for url in h.NET_ATTEMPTS:
            self.assertTrue(url.startswith("https://query1.finance.yahoo.com/"), url)
            self.assertNotIn("Inv", url)
        p.ok("DELETE", f"/api/holdings/{hid}")


class SavingsNetWorth(Base):
    def test_savings_and_net_worth(self):
        p = self.c.as_space(self.c.new_space("Saver"))
        cur, brk = p.account("Saver cur", initial=100000), p.account("Saver brk", "investimenti")
        mm = p.ok("POST", f"/api/investments/{brk}/holdings", {"ticker": "MM", "asset_class": "monetario"})["id"]
        eq = p.ok("POST", f"/api/investments/{brk}/holdings", {"ticker": "EQ", "asset_class": "azioni"})["id"]
        p.tx("income", 300000, cur, category_id=p.category("Salary", "income"))
        p.tx("expense", 50000, cur, category_id=p.category("Groceries"))
        p.tx("transfer", 100000, cur, to_account_id=brk)
        p.ok("POST", f"/api/investments/{brk}/trades", {"kind": "buy", "holding_id": eq, "quantity": 4, "price": 100, "date": days(0)})
        p.ok("POST", f"/api/investments/{brk}/trades", {"kind": "buy", "holding_id": mm, "quantity": 2, "price": 100, "date": days(0)})
        p.ok("POST", f"/api/investments/{brk}/trades", {"kind": "interest", "amount": 500, "date": days(0)})
        s = p.ok("GET", "/api/tools/savings?months=1")["savings"]["months"][-1]
        self.assertEqual((s["income"], s["expense"], s["to_others"], s["invested"]), (300500, 50000, 0, 40000))
        self.assertEqual(s["saved"], 250500)
        self.assertEqual(s["money_market"], 20000)  # 2.4.4: money market buys shown apart, never in "invested"
        self.assertEqual(p.ok("GET", "/api/tools/savings?months=1")["savings"]["total"]["money_market"], 20000)
        nw = p.ok("GET", "/api/tools/savings?months=1")["net_worth"]["now"]
        self.assertEqual(nw["liquidity"], 100000 + 300000 - 50000 - 100000)
        self.assertEqual(nw["investments"], 100000 - 60000 + 500 + 60000)
        em = p.ok("GET", "/api/tools/emergency")
        self.assertEqual(em["broker_cash"], 100000 - 60000 + 500 + 20000)  # uninvested cash + money market


# ============================================================== new in 2.7.0

class NewIn270(Base):
    def test_balance_check_against_the_statement(self):
        p = self.c.as_space(self.c.new_space("Chk"))
        a = p.account("Chk acc", initial=100000)
        p.tx("expense", 2500, a, date=days(-3), description="Chk shop")
        p.tx("income", 1000, a, date=days(-2), description="Chk refund")
        p.tx("expense", 700, a, date=days(1), description="Chk tomorrow")  # after the date checked
        url = f"/api/accounts/{a}/check-balance"
        book = 100000 - 2500 + 1000
        r = p.ok("POST", url, {"date": days(0), "balance": book})
        self.assertEqual((r["book"], r["difference"], r["causes"], r["last_checked"]), (book, 0, [], days(0)))
        acc = next(x for x in p.meta()["accounts"] if x["id"] == a)
        self.assertEqual(acc["checked_until"], days(0))  # shown on the account card
        types = lambda r: {c["type"]: [i["description"] for i in c["items"]] for c in r["causes"]}  # noqa: E731
        r = p.ok("POST", url, {"date": days(0), "balance": book + 2500})  # the bank does not have the shop expense
        self.assertEqual(r["difference"], 2500)
        self.assertEqual(types(r)["twice"], ["Chk shop"])
        r = p.ok("POST", url, {"date": days(0), "balance": book - 2000})  # the refund was really an expense
        self.assertEqual(types(r)["sign"], ["Chk refund"])
        r = p.ok("POST", url, {"date": days(0), "balance": book - 700})  # the bank already booked tomorrow's
        self.assertEqual(types(r)["later"], ["Chk tomorrow"])
        self.assertEqual(p.ok("POST", url, {"date": days(0), "balance": -5000})["statement"], -5000)  # overdraft: allowed
        for bad in ({"date": days(0)}, {"date": "x", "balance": 1}, {"date": days(0), "balance": 1.5}, {"date": days(0), "balance": True}):
            self.status(p.post(url, bad), 400)
        self.assertEqual(p.ok("GET", f"/api/transactions?account_id={a}")["total"], 3)  # nothing recorded

    def test_budget_carry_over(self):
        p = self.c.as_space(self.c.new_space("Roll"))
        a = p.account("Roll acc", initial=500000)
        cat = p.category("Roll food")
        p.ok("PUT", f"/api/categories/{cat}/budget", {"budget": 10000})
        this = TODAY.replace(day=1)
        m1, m2 = util.add_months(this, -2), util.add_months(this, -1)
        p.tx("expense", 3000, a, date=m1.isoformat(), category_id=cat)    # 70 left
        p.tx("expense", 12000, a, date=m2.isoformat(), category_id=cat)   # 20 over
        row = lambda: next(c for c in p.ok("GET", "/api/budget")["categories"] if c["id"] == cat)  # noqa: E731
        self.assertEqual((row()["carry"], row()["available"]), (0, 10000))  # off
        self.status(p.put(f"/api/categories/{cat}/rollover", {"on": "yes"}), 400)
        self.status(p.put("/api/categories/999999/rollover", {"on": True}), 404)
        r = p.ok("PUT", f"/api/categories/{cat}/rollover", {"on": True})
        self.assertEqual(r["rollover"], this.strftime("%Y-%m"))  # from this month: nothing carried yet
        self.assertEqual(row()["carry"], 0)
        db = dbm.connect()  # as if it had been turned on two months ago
        db.execute("UPDATE categories SET rollover = ? WHERE id = ?", (m1.strftime("%Y-%m"), cat))
        db.commit(); db.close()
        self.assertEqual((row()["carry"], row()["available"]), (7000 - 2000, 15000))
        past = next(c for c in p.ok("GET", f"/api/budget?month={m2.strftime('%Y-%m')}")["categories"] if c["id"] == cat)
        self.assertEqual(past["carry"], 7000)  # in the second month only the first one is carried
        p.ok("PUT", f"/api/categories/{cat}/rollover", {"on": False})
        self.assertEqual(row()["carry"], 0)

    def test_calendar_minimum_cash(self):
        p = self.c.as_space(self.c.new_space("Floor"))
        p.account("Floor acc", initial=1000)
        self.assertIsNone(p.ok("GET", "/api/calendar")["cash_floor"])
        p.ok("PUT", "/api/calendar/floor", {"amount": 50000})
        self.assertEqual(p.ok("GET", "/api/calendar")["cash_floor"], 50000)
        self.status(p.put("/api/calendar/floor", {"amount": -1}), 400)
        self.status(p.put("/api/calendar/floor", {"amount": "x"}), 400)
        p.ok("PUT", "/api/calendar/floor", {"amount": ""})
        self.assertIsNone(p.ok("GET", "/api/calendar")["cash_floor"])

    def test_goal_pace_and_emergency_history(self):
        p = self.c.as_space(self.c.new_space("Pace"))
        a = p.account("Pace savings", "risparmio")
        base = util.add_months(TODAY, -6)
        p.tx("income", 60000, a, date=(base - dt.timedelta(days=5)).isoformat())   # before the 6 months
        for i in range(1, 7):
            p.tx("income", 10000, a, date=util.add_months(base, i).replace(day=1).isoformat() if i < 6 else days(-1))
        gid = p.ok("POST", "/api/goals", {"name": "Pace goal", "target": 300000, "account_id": a,
                                          "target_date": util.add_months(TODAY, 12).isoformat()})["id"]
        g = next(x for x in p.ok("GET", "/api/goals") if x["id"] == gid)
        self.assertEqual(g["current"], 120000)
        self.assertEqual(g["pace"], 10000)              # +600 € in 6 months
        self.assertEqual(g["eta"], util.add_months(TODAY.replace(day=1), 18).strftime("%Y-%m"))  # 1.800 € to go
        self.assertTrue(g["late"])
        manual = p.ok("POST", "/api/goals", {"name": "Pace manual", "target": 1000, "saved": 10})["id"]
        self.assertIsNone(next(x for x in p.ok("GET", "/api/goals") if x["id"] == manual)["pace"])
        em = p.ok("GET", "/api/tools/emergency")
        self.assertEqual(len(em["history"]), 13)
        self.assertEqual(em["history"][-1]["reserve"], em["liquidity"])
        self.assertEqual([x["month"] for x in em["history"]][-1], TODAY.strftime("%Y-%m"))

    def test_income_and_gains(self):
        p = self.c.as_space(self.c.new_space("Gains"))
        cur, brk = p.account("Gains cur", initial=1000000), p.account("Gains brk", "investimenti")
        eq = p.ok("POST", f"/api/investments/{brk}/holdings", {"ticker": "GEQ", "asset_class": "azioni"})["id"]
        p.tx("transfer", 500000, cur, to_account_id=brk, date=days(-400))
        trade = lambda **b: p.ok("POST", f"/api/investments/{brk}/trades", b)  # noqa: E731
        trade(kind="buy", holding_id=eq, quantity=10, price=100, fees=500, date=days(-390))   # 1.000 + 5 commission
        trade(kind="buy", holding_id=eq, quantity=10, price=120, date=days(-200))             # 1.200 → avg 110 without fees
        trade(kind="sell", holding_id=eq, quantity=5, price=130, fees=300, date=days(-30))    # 650 − 550 = 100; 3 commission
        trade(kind="dividend", holding_id=eq, amount=2000, date=days(-20))
        trade(kind="dividend", holding_id=eq, amount=1500, date=days(-380))                  # more than a year ago
        trade(kind="interest", amount=300, date=days(-10))
        trade(kind="fee", amount=400, date=days(-5))
        d = p.ok("GET", "/api/portfolio/income")
        pa = d["parts"]
        # commissions of buys and sales are costs of their own (2.7.0), not hidden in the average cost
        self.assertEqual(pa["realized"], 10000)
        self.assertEqual((pa["dividends"], pa["interest"], pa["fees"]), (3500, 300, -400 - 500 - 300))
        self.assertEqual(pa["unrealized"], 15 * 130 * 100 - 15 * 11000)
        self.assertEqual(sum(pa.values()), d["total_gain"])   # the parts add up to the total gain
        self.assertEqual(pa["other"], 0)                      # an account with trades only: fully explained
        self.assertEqual(d["income_last_year"], 2300)         # dividend and interest of the last 12 months
        self.assertEqual(sum(y["total"] for y in d["years"]), pa["realized"] + 3500 + 300 - 1200)
        s = d["securities"][0]
        self.assertEqual((s["realized"], s["dividends"], s["last_year"], s["fees"]), (10000, 3500, 2000, -800))
        inv = p.ok("GET", "/api/investments")
        # the Investments page keeps the commissions in the cost: its realized gain is lower by the sale's commission
        # and by the buy commission of the units sold (5 of 20 → 1,25)
        self.assertEqual(sum(a["realized"] for a in inv["accounts"]), pa["realized"] - 300 - 125)
        # Costs: the commissions paid, the same amount as the fees part above
        cm = p.ok("GET", "/api/portfolio/costs")["commissions"]
        self.assertEqual((cm["total"], cm["count"], cm["last_year"]), (1200, 3, 700))
        self.assertEqual(cm["total"], -pa["fees"])
        self.assertEqual(sum(y["total"] for y in cm["years"]), 1200)

    def test_risk_measures(self):
        from homecoin import portfolio
        self.assertEqual(portfolio.risk([0.01] * 5, ["m"] * 5, 0.1)["volatility"], None)   # too few months
        months = [f"2025-{i:02d}" for i in range(1, 13)]
        rets = [0.02, -0.01] * 6
        r = portfolio.risk(rets, months, 0.06)
        mean = sum(rets) / 12
        sd = (sum((x - mean) ** 2 for x in rets) / 11) ** 0.5
        self.assertAlmostEqual(r["volatility"], sd * 12 ** 0.5)
        self.assertEqual((r["best"]["r"], r["worst"]["r"], r["worst"]["month"]), (0.02, -0.01, "2025-02"))
        self.assertAlmostEqual(r["ratio"], 0.06 / r["volatility"])
        self.assertIsNone(portfolio.risk(rets, months, None)["ratio"])
        self.assertEqual(portfolio.risk([None, *rets[1:]], months, 0.06)["best"]["month"], "2025-03")  # gaps skipped


# ============================================================== import and export

def csv_bytes(rows):
    return ("Data operazione;Descrizione;Importo\n" + "\n".join(";".join(r) for r in rows)).encode("utf-8")


def dmy(d):
    return dt.date.fromisoformat(d).strftime("%d/%m/%Y")


class ImportExport(Base):
    def upload(self, data, name="statement.csv"):
        return self.c.req("POST", "/api/import/upload", data={"file": (io.BytesIO(data), name)},
                          content_type="multipart/form-data")

    def test_csv_import_with_duplicates_once_only(self):
        c = self.c
        a, b = c.account("Imp acc"), c.account("Imp other")
        cat_inc = c.category("Imp inc", "income")
        c.tx("expense", 1250, a, date=days(-5), description="Already there")
        c.tx("transfer", 3000, a, to_account_id=b, date=days(-4))
        data = csv_bytes([[dmy(days(-5)), "SUPERMARKET TEST", "-12,50"], [dmy(days(-3)), "To savings", "-30,00"],
                          [dmy(days(-2)), "ACME refund", "1.234,56"], [dmy(days(-1)), "Coffee", "-2,10"],
                          ["01/01/1980", "Too old", "-1,00"], ["Total", "", ""]])
        up = self.status(self.upload(data), 200)
        self.assertEqual(up["mapping"]["date"], 0)
        self.assertEqual(up["mapping"]["description"], 1)
        self.assertEqual(up["mapping"]["amount"], 2)
        an = c.ok("POST", "/api/import/analyze", {"token": up["token"], "account_id": a, "mapping": up["mapping"]})
        rows = an["rows"]
        self.assertEqual([r["duplicate"] for r in rows[:4]], [True, True, False, False])
        self.assertEqual(rows[2]["amount"], 123456)
        self.assertEqual(rows[2]["kind"], "income")
        rows[3]["category_id"] = cat_inc  # wrong kind: dropped, not stored
        new = [r for r in rows if not r["duplicate"]]
        self.assertEqual(c.ok("POST", "/api/import/commit", {"token": up["token"], "account_id": a, "rows": new})["imported"], 2)
        self.status(c.post("/api/import/commit", {"token": up["token"], "account_id": a, "rows": new}), 409)
        items = c.ok("GET", f"/api/transactions?account_id={a}&q=Coffee")["items"]
        self.assertEqual((len(items), items[0]["category_id"]), (1, None))

    def test_us_statement_month_first(self):
        c = self.c
        a = c.account("US imp acc")
        d1, d2 = TODAY - dt.timedelta(days=40), TODAY - dt.timedelta(days=2)
        us = lambda d: f"{d.month:02d}/{d.day:02d}/{d.year}"
        fixed = dt.date(TODAY.year - 1, 12, 31)  # day 31: shows the order
        data = csv_bytes([[us(d1), "Grocery", "-10.00"], [us(d2), "Pay", "1,000.00"], [us(fixed), "Year end", "-1.00"]])
        up = self.status(self.upload(data), 200)
        self.assertEqual((up["date_order"], up["date_order_source"]), ("mdy", "file"))
        an = c.ok("POST", "/api/import/analyze", {"token": up["token"], "account_id": a, "mapping": up["mapping"],
                                                   "date_order": up["date_order"]})
        self.assertEqual([r["date"] for r in an["rows"]], [d1.isoformat(), d2.isoformat(), fixed.isoformat()])
        self.assertEqual(an["rows"][1]["amount"], 100000)
        # read the wrong way round, the day-31 row is invalid
        wrong = c.ok("POST", "/api/import/analyze", {"token": up["token"], "account_id": a, "mapping": up["mapping"],
                                                      "date_order": "dmy"})
        self.assertEqual(wrong["rows"][2]["error"], "Invalid date")
        self.status(c.post("/api/import/analyze", {"token": up["token"], "account_id": a, "mapping": up["mapping"],
                                                   "date_order": "ydm"}), 400)
        # a file whose dates fit both orders: the currency's country decides
        amb = csv_bytes([["03/04/2026", "A", "-1,00"], ["05/06/2026", "B", "-2,00"]])
        up = self.status(self.upload(amb), 200)
        self.assertEqual((up["date_order"], up["date_order_source"]), ("dmy", "default"))
        c.ok("PUT", "/api/settings/currency", {"currency": "USD", "confirm": True})
        try:
            up = self.status(self.upload(amb), 200)
            self.assertEqual((up["date_order"], up["date_order_source"]), ("mdy", "default"))
            r = c.ok("POST", "/api/import/date-order", {"token": up["token"], "column": 1})  # not a date column
            self.assertEqual(r["date_order_source"], "default")
            self.status(c.post("/api/import/date-order", {"token": "expired", "column": 0}), 400)
        finally:
            c.ok("PUT", "/api/settings/currency", {"currency": "EUR", "confirm": True})

    def test_xlsx_and_bad_files(self):
        import openpyxl
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(["Booking date", "Details", "Money out", "Money in"])
        ws.append([dt.datetime.combine(TODAY, dt.time()), "Shop", 12.5, None])
        ws.append([dt.datetime.combine(TODAY, dt.time()), "Refund", None, 3])
        buf = io.BytesIO()
        wb.save(buf)
        up = self.status(self.upload(buf.getvalue(), "s.xlsx"), 200)
        self.assertEqual((up["mapping"]["date"], up["mapping"]["debit"], up["mapping"]["credit"], up["total"]), (0, 2, 3, 2))
        an = self.c.ok("POST", "/api/import/analyze", {"token": up["token"], "account_id": self.c.meta()["accounts"][0]["id"],
                                                        "mapping": up["mapping"]})
        self.assertEqual([(r["kind"], r["amount"]) for r in an["rows"]], [("expense", 1250), ("income", 300)])
        self.status(self.upload(b"x", "old.xls"), 400)
        self.status(self.upload(b"", "empty.csv"), 400)
        self.status(self.upload(b"PK\x03\x04garbage", "broken.xlsx"), 400)
        self.status(self.upload(b"\xff\xfe\x00", "a.pdf"), 400)
        self.status(self.c.req("POST", "/api/import/upload", data={}, content_type="multipart/form-data"), 400)
        self.status(self.c.post("/api/import/analyze", {"token": "expired", "account_id": 1}), 400)

    def test_exports_have_no_active_formulas(self):
        import openpyxl
        c = self.c
        a = c.account("Export acc")
        for d in ("=HYPERLINK(\"http://x\")", "+cmd", "-2+3", "@SUM(A1)", "Normal"):
            c.tx("expense", 100, a, description=d)
        csv_text = c.get(f"/api/export/transactions?account_id={a}").get_data(as_text=True)
        for d in ("'=HYPERLINK", "'+cmd", "'-2+3", "'@SUM", ";Normal;"):
            self.assertIn(d, csv_text)
        r = c.get(f"/api/export/transactions?account_id={a}&format=xlsx")
        ws = openpyxl.load_workbook(io.BytesIO(r.data)).active
        cells = [ws.cell(row, 3) for row in range(2, ws.max_row + 1)]
        self.assertTrue(all(cell.data_type == "s" for cell in cells))
        r = c.get("/api/export/report?from=1990-01-01&to=" + days(0))
        wb = openpyxl.load_workbook(io.BytesIO(r.data))
        self.assertEqual(wb.sheetnames, ["Expenses", "Income", "Summary"])
        self.assertLessEqual(wb["Expenses"].max_column, 122)


# ================================================================ backup/restore

class BackupRestore(Base):
    def restore(self, c, data, password=None):
        form = {"file": (io.BytesIO(data), "b.hcbackup")}
        if password is not None:
            form["password"] = password
        return c.req("POST", "/api/restore", data=form, content_type="multipart/form-data")

    def test_round_trip(self):
        c = self.c
        a = c.account("Backup acc", initial=777)
        c.tx("expense", 123, a, description="Before backup")
        backup = c.get("/api/backup").data
        self.assertNotIn(b"Before backup", backup)
        self.assertEqual(json.loads(backup)["format"], "hcbackup-1")
        c.account("After backup")
        self.status(self.restore(c, b"not a backup"), 400)
        self.status(self.restore(c, json.dumps({"app": "HomeCoin"}).encode()), 400)
        self.assertIn("After backup", [x["name"] for x in c.meta()["accounts"]])  # unchanged after a failed restore
        self.status(self.restore(c, backup), 200)
        names = [x["name"] for x in c.meta()["accounts"]]
        self.assertIn("Backup acc", names)
        self.assertNotIn("After backup", names)
        self.assertEqual(c.balances()[a], 777 - 123)
        self.assertTrue(c.ok("GET", "/api/auth/integrity")["foreign_key_errors"] == 0)

    def test_inconsistent_backup_rejected(self):
        c = self.c
        before = len(c.meta()["accounts"])
        plain = {"app": "HomeCoin", "accounts": [], "categories": [], "recurring": [], "rules": [],
                 "transactions": [{"id": 1, "date": days(0), "amount": 1, "kind": "expense", "account_id": 424242}]}
        self.status(self.restore(c, json.dumps(plain).encode()), 400)
        self.assertEqual(len(c.meta()["accounts"]), before)

    def test_backup_from_another_installation(self):
        _, a, _ = h.fresh("First-install-Pass-1")
        a.account("From install one")
        data = a.get("/api/backup").data
        app, b, _ = h.fresh("Second-install-Pass-2")
        self.status(self.restore(b, data), 422)
        self.status(self.restore(b, data, "Wrong-password-zz"), 422)
        self.status(self.restore(b, data, "First-install-Pass-1"), 200)
        self.assertIn("From install one", [x["name"] for x in b.meta()["accounts"]])
        b.ok("POST", "/api/auth/logout", {})
        b.ok("POST", "/api/auth/login", {"password": "Second-install-Pass-2"})  # the keystore stays this installation's
        type(self).app, type(self).c = app, b

    def test_damaged_backup_never_breaks_or_stalls(self):
        """2.4.3: a damaged or crafted .hcbackup (keys of the wrong type, impossible scrypt parameters) is refused
        with a clear message and quickly, never a server error or a key derivation that runs for minutes."""
        import time
        _, a, _ = h.fresh("Damaged-install-Pass-1")
        good = json.loads(a.get("/api/backup").data)
        app, b, _ = h.fresh("Damaged-other-Pass-2")
        huge = dict(good["keys"]["password"], n=2 ** 30, p=10 ** 6)
        variants = [dict(good, keys="text"), dict(good, keys=[1, 2]), dict(good, keys={"password": "x", "recovery": 5}),
                    dict(good, keys={"password": huge}), dict(good, nonce=123), dict(good, data=["x"]),
                    dict(good, keys={"password": dict(good["keys"]["password"], salt=7)})]
        for v in variants:
            t0 = time.time()
            self.status(self.restore(b, json.dumps(v).encode(), "Damaged-install-Pass-1"), 400, 422, 429)
            self.assertLess(time.time() - t0, 5)
        self.assertIsNone(security.unwrap(b"x", huge))
        self.assertIsNone(security.unseal(os.urandom(32), {"nonce": 1, "data": None}))
        type(self).app, type(self).c = app, b  # fresh() replaced the class installation

    def test_two_backups_in_the_same_second_both_kept(self):
        c = self.c
        first, second = dbm.backup_now("manual", force=True), dbm.backup_now("manual", force=True)
        self.assertNotEqual(first, second)
        self.assertTrue(first.exists() and second.exists())
        names = [x["name"] for x in c.ok("GET", "/api/backups/auto")]
        self.assertIn(first.name, names)
        self.assertIn(second.name, names)


# ======================================================================== statistics

class Statistics(Base):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        c = cls.c
        cls.a_space = c.new_space("Stats A")
        cls.b_space = c.new_space("Stats B")
        A, B = c.as_space(cls.a_space), c.as_space(cls.b_space)
        cls.A, cls.B = A, B
        cls.acc = A.account("Stats acc", initial=100000)
        cls.other = B.account("Stats other")
        A.tx("income", 300000, cls.acc, category_id=A.category("Salary", "income"))
        A.tx("expense", 50000, cls.acc, category_id=A.category("Groceries"))
        A.tx("expense", 20000, cls.acc, category_id=A.category("Groceries"), excluded=True)
        A.tx("expense", 5000, cls.acc, category_id=A.category("Contributions to household"))
        A.tx("transfer", 10000, cls.acc, to_account_id=cls.other)
        cls.q = f"from={month_start()}&to={days(0)}"

    def test_dashboard(self):
        s = self.A.ok("GET", f"/api/stats?{self.q}")
        self.assertEqual((s["income"], s["expense"], s["excluded"]), (300000, 50000, 1))
        self.assertEqual((s["other_categories"], s["transfers_out"], s["transfers_in"]), (5000, 15000, 0))
        self.assertEqual(s["saved"], 300000 - 50000 - 5000 - 10000)
        self.assertEqual(s["balance_now"], 100000 + 300000 - 50000 - 20000 - 5000 - 10000)
        b = self.B.ok("GET", f"/api/stats?{self.q}")
        self.assertEqual((b["transfers_in"], b["saved"], b["balance_now"]), (10000, 10000, 10000))
        acc = self.A.ok("GET", f"/api/stats?{self.q}&account_id={self.acc}")
        self.assertEqual(acc["balance_now"], s["balance_now"])
        self.status(self.A.get(f"/api/stats?account_id={self.other}"), 400)

    def test_report_matches_dashboard(self):
        r = self.A.ok("GET", f"/api/report?{self.q}")
        self.assertEqual((r["income"]["total"], r["expense"]["total"], r["other"]["total"]), (300000, 50000, 15000))
        self.assertTrue(any(row.get("transfer") and row["name"] == "Transfers to Stats B" for row in r["other"]["rows"]))
        self.assertEqual(self.B.ok("GET", f"/api/report?{self.q}")["transfers_in"], 10000)
        long = self.A.ok("GET", f"/api/report?from=1990-01-01&to={days(0)}")
        self.assertLessEqual(len(long["months"]), 120)
        self.assertGreater(len(self.A.ok("GET", "/api/report?all=1")["months"]), 0)
        self.status(self.A.get("/api/report?year=20x5"), 400)
        self.status(self.A.get(f"/api/report?from={days(0)}&to=2000-01-01"), 400)

    def test_savings_tool_matches(self):
        s = self.A.ok("GET", "/api/tools/savings?months=1")["savings"]["months"][-1]
        self.assertEqual((s["income"], s["expense"], s["to_others"], s["saved"]), (300000, 50000, 15000, 235000))

    def test_budget(self):
        A = self.A
        g = A.category("Groceries")
        self.status(A.put(f"/api/categories/{g}/budget", {"budget": -1}), 400)
        A.ok("PUT", f"/api/categories/{g}/budget", {"budget": 40000})
        b = A.ok("GET", "/api/budget?avg=all")
        row = next(x for x in b["categories"] if x["id"] == g)
        self.assertEqual((row["budget"], row["spent"]), (40000, 50000))
        self.assertNotIn("Contributions to household", [x["name"] for x in b["categories"]])
        self.status(A.get("/api/budget?month=2026-1"), 400)

    def test_goals_and_emergency(self):
        A = self.A
        self.status(A.post("/api/goals", {"name": "G", "target": 0}), 400)
        self.status(A.post("/api/goals", {"name": "", "target": 10}), 400)
        gid = A.ok("POST", "/api/goals", {"name": "Car", "target": 1000000, "account_id": self.acc,
                                          "target_date": util.add_months(TODAY, 10).isoformat()})["id"]
        g = next(x for x in A.ok("GET", "/api/goals") if x["id"] == gid)
        self.assertEqual(g["current"], 315000)
        self.assertEqual(g["monthly_needed"], round((1000000 - 315000) / g["months_left"]))
        A.ok("PUT", f"/api/goals/{gid}", {"name": "Car", "target": 1000000, "saved": 1000})
        self.assertEqual(next(x for x in A.ok("GET", "/api/goals") if x["id"] == gid)["current"], 1000)
        A.ok("DELETE", f"/api/goals/{gid}")
        for v in (0, 37, "x", None):
            self.status(A.put("/api/tools/emergency", {"target_months": v}), 400)
        self.assertEqual(A.ok("PUT", "/api/tools/emergency", {"target_months": "4,5"})["target_months"], 4.5)

    def test_goal_and_emergency_notes(self):
        A = self.A
        g1 = A.ok("POST", "/api/goals", {"name": "Late goal", "target": 10 ** 8, "account_id": self.acc,
                                         "target_date": util.add_months(TODAY, -2).isoformat()})["id"]
        g2 = A.ok("POST", "/api/goals", {"name": "Same account", "target": 1000, "account_id": self.acc})["id"]
        goals = {g["id"]: g for g in A.ok("GET", "/api/goals")}
        late = " ".join(n["text"] for n in goals[g1]["notes"])
        self.assertTrue(goals[g1]["overdue"])
        self.assertIn("target date has passed", late)
        self.assertIn("Same account", late)  # the same balance counted twice
        self.assertIn("Late goal", " ".join(n["text"] for n in goals[g2]["notes"]))
        A.ok("DELETE", f"/api/goals/{g1}"); A.ok("DELETE", f"/api/goals/{g2}")
        em = A.ok("GET", "/api/tools/emergency")  # this space has expenses of this month only: average too low
        self.assertTrue(any("month" in n["text"] and n["level"] == "warn" for n in em["notes"]) or
                        any("No expenses" in n["text"] for n in em["notes"]), em["notes"])


# ========================================================================= split

class Split(Base):
    def test_split_settings_and_apply(self):
        c = self.c
        main = c.meta()["accounts"][0]["id"]
        st = c.ok("PUT", "/api/split", {"people": [{"name": "Alex", "income": 200000, "keyword": "alex"},
                                                   {"name": "Sam", "income": 100000}]})
        people = {p["name"]: p["id"] for p in st["people"]}
        for bad in ({"split_months": "7"}, {"split_margin": "-1"}, {"split_margin": "abc"}, {"split_round": "nan"},
                    {"split_base": "bogus"}):
            self.status(c.put("/api/split", {"settings": bad}), 400)
        self.status(c.put("/api/split", {"rules": {"1": "half"}}), 400)
        self.status(c.put("/api/split", {"people": [{"name": f"P{i}"} for i in range(11)]}), 400)
        self.status(c.put("/api/split", {"people": [{"name": ""}]}), 400)
        c.ok("PUT", "/api/split", {"settings": {"split_months": "all", "split_base": "manual",
                                                "split_manual": [{"name": "Rent", "account_id": main, "amount": 90000},
                                                                 {"name": "Bad", "account_id": 999, "amount": 1}]}})
        st = c.ok("GET", "/api/split")
        self.assertEqual(json.loads(st["settings"]["split_manual"]), [{"name": "Rent", "account_id": main, "amount": 90000, "rule": "prop"}])
        r = c.ok("POST", "/api/split/apply", {"deposits": [{"person_id": people["Alex"], "account_id": main, "amount": 60000}]})
        self.assertEqual((r["created"], r["updated"]), (1, 0))
        r = c.ok("POST", "/api/split/apply", {"deposits": [{"person_id": people["Alex"], "account_id": main, "amount": 61000}]})
        self.assertEqual((r["created"], r["updated"]), (0, 1))
        # Sam pays with a recurring transfer from a personal space: that transfer is updated, no extra income here
        sam = c.as_space(c.new_space("Sam space"))
        src = sam.account("Sam current")
        rid = sam.ok("POST", "/api/recurring", {"name": "Sam to household", "kind": "transfer", "amount": 20000,
                                                "account_id": src, "to_account_id": main, "frequency": "monthly",
                                                "start_date": days(10)})["id"]
        r = c.ok("POST", "/api/split/apply", {"deposits": [{"person_id": people["Sam"], "account_id": main, "amount": 30000}]})
        self.assertEqual((r["created"], r["updated"], len(r["transfers"])), (0, 1, 1))
        self.assertEqual(next(x for x in sam.ok("GET", "/api/recurring") if x["id"] == rid)["amount"], 30000)
        self.status(c.post("/api/split/apply", {"deposits": "x"}), 400)
        self.status(c.post("/api/split/apply", {"deposits": [{"person_id": 999, "account_id": main, "amount": 1}]}), 400)

    def test_split_follows_the_spaces(self):
        # user report (2026-11-13): one person pays in with transfers from their own space, the other with incomes
        # (no space): both must count; a card topped up from the joint account is paid with the joint account's money
        c = self.c
        H = c.as_space(c.new_space("Fs home", "family"))
        joint, card = H.account("Fs joint", initial=100000), H.account("Fs card", "prepagata")
        L = c.as_space(c.new_space("Fs Leo space"))
        lc = L.account("Leo current", initial=900000)
        contrib = next(x["id"] for x in H.meta()["categories"] if x.get("code") == "contributions")
        groceries = H.category("Fs groceries")
        m1 = util.add_months(TODAY.replace(day=1), -1).replace(day=10).isoformat()  # in the last full month
        L.tx("transfer", 60000, lc, to_account_id=joint, date=m1, description="Monthly share")    # no name in it
        H.tx("income", 40000, joint, date=m1, category_id=contrib, description="Transfer from MIA ROSSI")
        H.tx("income", 5000, joint, date=m1, description="Mia extra")         # her name: counted although uncategorized
        H.tx("income", 700, joint, date=m1, description="Bank interest")      # nobody's: not counted
        H.tx("transfer", 30000, joint, to_account_id=card, date=m1, description="Card top-up")
        H.tx("expense", 30000, card, date=m1, category_id=groceries)
        H.tx("expense", 20000, joint, date=m1, category_id=groceries)
        self.status(H.put("/api/split", {"people": [{"name": "X", "space_id": H.space}]}), 400)     # not this space
        self.status(H.put("/api/split", {"people": [{"name": "X", "space_id": L.space},
                                                    {"name": "Y", "space_id": L.space}]}), 400)   # one space, one person
        st = H.ok("PUT", "/api/split", {"settings": {"split_months": "1"}, "people": [
            {"name": "Leo", "income": 300000, "space_id": L.space}, {"name": "Mia", "income": 200000}]})
        ids = {p["name"]: p["id"] for p in st["people"]}
        r = st["result"]
        paid = lambda res: {p["name"]: p["paid_total"] for p in res["people"]}  # noqa: E731
        self.assertEqual(paid(r), {"Leo": 60000, "Mia": 45000})
        self.assertEqual(r["unassigned_total"], 0)
        self.assertEqual(r["total"], 50000)
        self.assertEqual({d["account_id"] for d in r["deposits"]}, {joint})  # the card's expenses go to the joint account
        why = {x["description"]: (x["reason"], x["counted"]) for x in r["contributions"]}
        self.assertEqual(why["Monthly share"], ("space", True))
        self.assertEqual(why["Transfer from MIA ROSSI"], ("keyword", True))
        self.assertEqual(why["Bank interest"], ("none", False))
        self.assertNotIn("Card top-up", why)  # money moved inside the space is nobody's contribution
        # the user's choice always wins, and can be undone
        tid = next(x["id"] for x in r["contributions"] if x["description"] == "Mia extra")
        r = H.ok("PUT", "/api/split/attribution", {"transaction_id": tid, "off": True})["result"]
        self.assertEqual(paid(r)["Mia"], 40000)
        r = H.ok("PUT", "/api/split/attribution", {"transaction_id": tid, "person_id": ids["Leo"]})["result"]
        self.assertEqual(paid(r), {"Leo": 65000, "Mia": 40000})
        r = H.ok("PUT", "/api/split/attribution", {"transaction_id": tid})["result"]
        self.assertEqual(paid(r), {"Leo": 60000, "Mia": 45000})
        self.status(H.put("/api/split/attribution", {"transaction_id": tid, "person_id": 99999}), 400)
        # apply: Leo pays with a recurring transfer from his own space (created from the account he pays from), Mia with
        # a recurring contribution income here; a second time both are updated
        deps = [{"person_id": ids["Leo"], "account_id": joint, "amount": 30000},
                {"person_id": ids["Mia"], "account_id": joint, "amount": 20000}]
        res = H.ok("POST", "/api/split/apply", {"deposits": deps})
        self.assertEqual((res["created"], res["updated"]), (2, 0))
        mine = [x for x in L.ok("GET", "/api/recurring") if x["kind"] == "transfer" and x["to_account_id"] == joint]
        self.assertEqual([(x["account_id"], x["amount"]) for x in mine], [(lc, 30000)])
        here = [x for x in H.ok("GET", "/api/recurring") if x["kind"] == "income" and x["account_id"] == joint]
        self.assertEqual([x["amount"] for x in here], [20000])
        res = H.ok("POST", "/api/split/apply", {"deposits": [{**d, "amount": d["amount"] + 1000} for d in deps]})
        self.assertEqual((res["created"], res["updated"]), (0, 2))


# ===================================================================== currency (1.1.0)

class Currency(Base):
    def test_format_and_parse(self):
        self.assertEqual(util.fmt_money(123456, "EUR"), "1.234,56 €")
        self.assertEqual(util.fmt_money(-123456, "USD"), "−$1,234.56")
        for text, cents in [("$1,234.56", 123456), ("USD 12.50", 1250), ("US$ 3", 300), ("-$5", -500)]:
            self.assertEqual(util.parse_amount(text), cents, text)
        self.assertEqual(util.parse_number("$ 9.5"), 9.5)

    def test_all_currencies_formats(self):
        # the number format of each currency's country (2.0/2.1: the main currency of each interface language)
        expected = {"EUR": "1.234.567,89 €", "USD": "$1,234,567.89", "GBP": "£1,234,567.89", "CHF": "CHF 1'234'567.89",
                    "CAD": "$1,234,567.89", "AUD": "$1,234,567.89", "MXN": "$1,234,567.89", "BRL": "R$ 1.234.567,89",
                    "PLN": "1\u00a0234\u00a0567,89 zł", "JPY": "¥1,234,568",
                    "COP": "$ 1.234.568", "CLP": "$1.234.568", "ZAR": "R 1 234 567,89", "NZD": "$1,234,567.89",
                    "SGD": "$1,234,567.89", "HKD": "HK$1,234,567.89", "PHP": "₱1,234,567.89", "INR": "₹12,34,567.89",
                    "AED": "AED 1,234,567.89", "MYR": "RM 1,234,567.89", "SEK": "1\u00a0234\u00a0567,89 kr",
                    "NOK": "1\u00a0234\u00a0567,89 kr", "DKK": "1.234.567,89 kr.",
                    "ILS": "₪1,234,567.89", "CZK": "1\u00a0234\u00a0567,89 Kč", "TWD": "$1,234,567.89", "KRW": "₩1,234,568"}
        self.assertEqual(util.fmt_money(12345678901, "INR"), "₹12,34,56,789.01")  # crore
        self.assertEqual(util.fmt_money(99999, "INR"), "₹999.99")
        self.assertEqual(set(util.CURRENCIES), set(expected))
        for code, text in expected.items():
            self.assertEqual(util.fmt_money(123456789, code), text, code)
        self.assertEqual(util.fmt_money(-5, "BRL"), "−R$ 0,05")
        self.assertEqual(util.fmt_money(-0, "BRL"), "R$ 0,00")  # no "−0"
        self.assertEqual(util.fmt_money(-5, "JPY"), "¥0")       # no decimals: rounds to zero, no "−0"
        self.assertEqual(util.fmt_money(-150, "JPY"), "−¥2")     # half away from zero, like Intl
        self.assertEqual(util.fmt_money(-123456, "PLN"), "−1\u00a0234,56 zł")
        self.assertEqual(util.fmt_decimal(3.25, "PLN"), "3,25")
        self.assertEqual(util.fmt_decimal(3.25, "JPY"), "3.25")
        self.assertEqual(util.fmt_decimal(3.25, "EUR"), "3,25")
        self.assertEqual(util.fmt_decimal(3.25, "BRL"), "3,25")
        self.assertEqual(util.fmt_decimal(3.25, "MXN"), "3.25")
        self.assertEqual(util.fmt_decimal(3.25, "CHF"), "3.25")
        for text, cents in [("£1,234.56", 123456), ("CHF 1’234.50", 123450), ("CHF 1'234.50", 123450), ("C$ 12.50", 1250),
                            ("A$1,000", 100000), ("GBP 7", 700), ("-£3.20", -320), ("R$ 1.234,56", 123456),
                            ("R$1.500", 150000), ("BRL 12,50", 1250), ("MX$ 1,234.56", 123456), ("MXN 250", 25000),
                            ("-R$ 3,20", -320), ("₹12,34,567.89", 123456789), ("Rs. 1,23,456", 12345600), ("HK$ 12.50", 1250),
                            ("₱1,234.56", 123456), ("S$ 10", 1000), ("AED 1,250.00", 125000), ("RM 12.50", 1250), ("1 234,56 kr", 123456),
                            ("1.234,56 kr.", 123456), ("−250,00 kr", -25000), ("₪1,234.56", 123456), ("1 234,56 Kč", 123456),
                            ("NT$1,234", 123400), ("₩12,345", 1234500), ("12,345원", 1234500), ("1 234,56 zł", 123456), ("1\u00a0234,56 zł", 123456),
                            ("PLN 12,50", 1250), ("-12,50 zł", -1250), ("¥1,234", 123400), ("1,234円", 123400),
                            ("￥500", 50000), ("JPY 300", 30000), ("−2,500円", -250000)]:
            self.assertEqual(util.parse_amount(text), cents, text)
        self.assertEqual(util.parse_number("CHF 1’234.5"), 1234.5)
        # each currency has its own loan indexes, the first is the default; all stay valid in saved loans
        from homecoin import tools
        self.assertEqual(set(tools.RATE_INDEX_GROUPS), set(util.CURRENCIES))
        self.assertEqual(len(tools.RATE_INDEXES), len(set(tools.RATE_INDEXES)))
        self.assertEqual(set(util.DATE_EXCEL), set(util.CURRENCIES))

    def test_new_currencies_end_to_end(self):
        c = self.c
        a = c.account("Multi cur acc", initial=100000)
        for code in ("PLN", "JPY", "GBP", "CHF", "CAD", "AUD", "MXN", "BRL"):  # BRL last: its default index below
            c.ok("PUT", "/api/settings/currency", {"currency": code, "confirm": True})
            self.assertEqual(c.meta()["currency"], code)
            self.assertEqual(c.balances()[a], 100000)  # never converted
        for gone in ("CNY", "XYZ"):  # never offered
            self.status(c.put("/api/settings/currency", {"currency": gone, "confirm": True}), 400)
        # a variable loan without an index gets the default of the current currency (BRL: TR)
        body = {"name": "Cur loan", "kind": "expense", "amount": 50000, "account_id": a, "frequency": "monthly",
                "start_date": days(-40), "installments": 120, "principal": 3000000, "rate_type": "variable", "spread": "2",
                "index_value": "6,5"}
        rid = c.ok("POST", "/api/recurring", body)["id"]
        plan = next(p for p in c.ok("GET", "/api/tools/mortgage") if p["id"] == rid)
        self.assertIn("TR +", plan["rate_label"])
        self.assertIn("2%", plan["rate_label"])
        # switching currency keeps the loan's index (an index of another currency stays valid, also an old one)
        c.ok("PUT", "/api/settings/currency", {"currency": "MXN", "confirm": True})
        c.ok("PUT", f"/api/recurring/{rid}", {**body, "rate_index": "IPCA"})
        c.ok("PUT", f"/api/recurring/{rid}", {**body, "rate_index": "TIIE 28"})
        c.ok("PUT", f"/api/recurring/{rid}", {**body, "rate_index": "RBI repo rate"})  # saved by 1.3.x
        c.ok("PUT", f"/api/recurring/{rid}", {**body, "rate_index": "TONA"})           # yen again from 2.1
        c.ok("PUT", f"/api/recurring/{rid}", {**body, "rate_index": "POLSTR 1M (compounded)"})
        self.status(c.put(f"/api/recurring/{rid}", {**body, "rate_index": "Made-up index"}), 400)
        import openpyxl
        import csv as csvm
        c.ok("PUT", "/api/settings/currency", {"currency": "BRL", "confirm": True})
        c.tx("expense", 100, a)
        ws = openpyxl.load_workbook(io.BytesIO(c.get(f"/api/export/transactions?format=xlsx&account_id={a}").data)).active
        fmts = {ws.cell(r, 7).number_format for r in range(2, ws.max_row + 1)}
        self.assertTrue(all('"R$ "' in f and ".00" in f for f in fmts), fmts)  # real: symbol first with a space
        self.assertEqual(ws.cell(2, 1).number_format, "DD/MM/YYYY")

        def csv_amount(sep):
            text = c.get(f"/api/export/transactions?format=csv&account_id={a}").get_data(as_text=True).lstrip("﻿")
            return list(csvm.reader(io.StringIO(text), delimiter=sep))[1][6]
        self.assertEqual(csv_amount(";"), "-1,00")      # real: comma decimals, ";" between columns
        c.ok("PUT", "/api/settings/currency", {"currency": "MXN", "confirm": True})
        self.assertEqual(csv_amount(","), "-1.00")      # peso: dot decimals, "," between columns
        c.ok("PUT", "/api/settings/currency", {"currency": "CHF", "confirm": True})
        ws = openpyxl.load_workbook(io.BytesIO(c.get(f"/api/export/transactions?format=xlsx&account_id={a}").data)).active
        self.assertIn('"CHF "', ws.cell(2, 7).number_format)
        self.assertEqual(csv_amount(","), "-1.00")
        c.ok("PUT", "/api/settings/currency", {"currency": "PLN", "confirm": True})
        self.assertEqual(csv_amount(";"), "-1,00")      # złoty: comma decimals
        ws = openpyxl.load_workbook(io.BytesIO(c.get(f"/api/export/transactions?format=xlsx&account_id={a}").data)).active
        self.assertEqual(ws.cell(2, 1).number_format, "DD.MM.YYYY")
        c.ok("PUT", "/api/settings/currency", {"currency": "JPY", "confirm": True})
        self.assertEqual(csv_amount(","), "-1")         # yen: no decimals
        ws = openpyxl.load_workbook(io.BytesIO(c.get(f"/api/export/transactions?format=xlsx&account_id={a}").data)).active
        self.assertEqual(ws.cell(2, 1).number_format, "YYYY/MM/DD")
        self.assertNotIn(".00", ws.cell(2, 7).number_format)
        # a variable loan in yen gets the Japanese default index
        rid2 = c.ok("POST", "/api/recurring", {**body, "name": "Yen loan"})["id"]
        plan = next(p for p in c.ok("GET", "/api/tools/mortgage") if p["id"] == rid2)
        self.assertIn("Short-term prime rate (Japan)", plan["rate_label"])
        c.ok("DELETE", f"/api/recurring/{rid2}?with_transactions=1")
        c.ok("PUT", "/api/settings/currency", {"currency": "EUR", "confirm": True})
        self.assertEqual(csv_amount(";"), "-1,00")      # euro: comma decimals, ";" between columns
        c.ok("DELETE", f"/api/recurring/{rid}?with_transactions=1")

    def test_every_currency_reads_back_what_it_writes(self):
        # what HomeCoin writes in a currency (activity log, CSV) is read back by the import as the same amount
        for code, c in util.CURRENCIES.items():
            for cents in (5, 150, 99999, 123456789, -123456789, 100000000000):
                want = cents if c.digits else round(cents / 100) * 100
                if c.digits == 0 and abs(cents) < 50:
                    continue  # rounds to zero: nothing to read back
                text = util.fmt_money(cents, code)
                self.assertEqual(util.parse_amount(text), want, (code, text))
                self.assertEqual(util.parse_amount(util.fmt_number(cents / 100, code)), want, (code, "number"))

    def test_suggested_currency_by_country(self):
        # each country suggests one currency only; the dollarized countries get the US dollar (2.1.1 fix)
        regions = [r for c in util.CURRENCIES.values() for r in c.regions]
        self.assertEqual(len(regions), len(set(regions)))
        by = {r: code for code, c in util.CURRENCIES.items() for r in c.regions}
        for country, code in {"EC": "USD", "SV": "USD", "PA": "USD", "PR": "USD", "CO": "COP", "CL": "CLP", "AR": "MXN",
                              "ZA": "ZAR", "NZ": "NZD", "PL": "PLN", "JP": "JPY", "BR": "BRL", "MX": "MXN", "CH": "CHF",
                              "AT": "EUR", "BE": "EUR", "GB": "GBP", "CA": "CAD", "AU": "AUD", "SG": "SGD", "HK": "HKD",
                              "PH": "PHP", "IN": "INR", "AE": "AED", "MY": "MYR", "SE": "SEK", "NO": "NOK", "DK": "DKK", "FI": "EUR", "IL": "ILS", "CZ": "CZK", "TW": "TWD", "KR": "KRW",
                              "SK": "EUR"}.items():
            self.assertEqual(by.get(country), code, country)
        for code, c in util.CURRENCIES.items():  # every currency is complete
            self.assertTrue(c.indexes and c.regions and c.steps and c.short and c.date_excel, code)
            self.assertIn(c.digits, (0, 2), code)

    def test_csv_export_import_in_every_currency(self):
        c = self.c
        a = c.account("Cur roundtrip acc")
        c.tx("expense", 123456, a, date=days(-2), description="Cur roundtrip")
        try:
            for code, cur in util.CURRENCIES.items():
                c.ok("PUT", "/api/settings/currency", {"currency": code, "confirm": True})
                data = c.get(f"/api/export/transactions?account_id={a}").data
                up = self.status(c.req("POST", "/api/import/upload", data={"file": (io.BytesIO(data), "x.csv")},
                                       content_type="multipart/form-data"), 200)
                row = c.ok("POST", "/api/import/analyze", {"token": up["token"], "account_id": a, "mapping": up["mapping"],
                                                            "date_order": up["date_order"]})["rows"][0]
                want = 123456 if cur.digits else 123500  # no decimals: 1234,56 is exported as 1235
                self.assertEqual((row["date"], row["amount"], row["kind"]), (days(-2), want, "expense"), code)
        finally:
            c.ok("PUT", "/api/settings/currency", {"currency": "EUR", "confirm": True})

    def test_currency_no_longer_offered(self):
        # a database whose saved currency is not offered (e.g. written by another program): euro, and Settings says so
        c = self.c
        conn = dbm.connect()
        conn.execute("INSERT INTO settings(key, value) VALUES ('currency', 'CNY') "
                     "ON CONFLICT(key) DO UPDATE SET value = excluded.value")
        conn.commit()
        conn.close()
        try:
            m = c.meta()
            self.assertEqual((m["currency"], m["currency_unavailable"]), ("EUR", "CNY"))
            c.ok("GET", "/api/tools/mortgage")
            c.ok("GET", "/api/stats")
            c.ok("PUT", "/api/settings/currency", {"currency": "USD", "confirm": True})
            self.assertIsNone(c.meta()["currency_unavailable"])
        finally:
            c.ok("PUT", "/api/settings/currency", {"currency": "EUR", "confirm": True})

    def test_change_needs_confirmation_and_converts_nothing(self):
        c = self.c
        self.assertEqual(c.meta()["currency"], "EUR")
        a = c.account("Cur acc", initial=100000)
        tid = c.tx("expense", 2550, a, description="Cur expense")
        self.status(c.put("/api/settings/currency", {"currency": "XYZ", "confirm": True}), 400)
        self.status(c.put("/api/settings/currency", {"currency": ["USD"], "confirm": True}), 400)
        self.status(c.put("/api/settings/currency", {"currency": "USD"}), 409)
        self.status(c.put("/api/settings/currency", {"currency": "USD", "confirm": "yes"}), 409)
        self.assertEqual(c.meta()["currency"], "EUR")
        n = c.ok("GET", "/api/audit")["total"]
        self.assertEqual(c.ok("PUT", "/api/settings/currency", {"currency": "EUR"})["prices_cleared"], 0)  # same: no-op
        self.assertEqual(c.ok("GET", "/api/audit")["total"], n)
        c.ok("PUT", "/api/settings/currency", {"currency": "USD", "confirm": True})
        self.assertEqual(c.meta()["currency"], "USD")
        self.assertEqual(c.balances()[a], 100000 - 2550)  # not converted
        c.ok("DELETE", f"/api/transactions/{tid}")
        items = c.ok("GET", "/api/audit")["items"]
        self.assertIn("$25.50", items[0]["detail"])
        self.assertEqual(items[1]["action"], "Reference currency changed")
        import openpyxl
        c.tx("expense", 100, a)
        ws = openpyxl.load_workbook(io.BytesIO(c.get(f"/api/export/transactions?format=xlsx&account_id={a}").data)).active
        self.assertIn('"$"', ws.cell(2, 7).number_format)
        c.ok("PUT", "/api/settings/currency", {"currency": "EUR", "confirm": True})

    def test_prices_follow_the_reference_currency(self):
        from homecoin import tools
        c = self.c
        p = c.as_space(c.new_space("Cur investor"))
        b = p.account("Cur broker", "investimenti")
        hid = p.ok("POST", f"/api/investments/{b}/holdings", {"ticker": "EUETF", "asset_class": "azioni", "quantity": 10})["id"]
        conn = dbm.connect()
        conn.execute("UPDATE holdings SET price_eur = 50, price_date = ? WHERE id = ?", (days(0), hid))
        conn.execute("INSERT INTO price_history(holding_id, month, price_eur) VALUES (?, '2026-01', 40)", (hid,))
        conn.commit()
        conn.close()
        r = c.ok("PUT", "/api/settings/currency", {"currency": "USD", "confirm": True})
        self.assertEqual(r["prices_cleared"], 2)
        conn = dbm.connect()
        self.assertIsNone(conn.execute("SELECT price_eur FROM holdings WHERE id = ?", (hid,)).fetchone()[0])
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM price_history").fetchone()[0], 0)
        conn.close()
        asked = []

        def quote(ticker, timeout=12):
            asked.append(ticker)
            return {"EUETF": (100.0, "EUR"), "USDEUR=X": (0.8, "EUR")}[ticker]
        old_q, old_h = tools.fetch_quote, tools.fetch_history
        tools.fetch_quote, tools.fetch_history = quote, lambda t, timeout=15: (_ for _ in ()).throw(ValueError("offline"))
        try:
            p.ok("POST", "/api/investments/refresh", {})
        finally:
            tools.fetch_quote, tools.fetch_history = old_q, old_h
        self.assertEqual(asked, ["EUETF", "USDEUR=X"])  # 1 USD = 0.8 EUR → 100 EUR = 125 USD
        conn = dbm.connect()
        self.assertAlmostEqual(conn.execute("SELECT price_eur FROM holdings WHERE id = ?", (hid,)).fetchone()[0], 125.0)
        conn.close()
        c.ok("PUT", "/api/settings/currency", {"currency": "EUR", "confirm": True})

    def test_restore_brings_its_currency(self):
        c = self.c
        c.ok("PUT", "/api/settings/currency", {"currency": "USD", "confirm": True})
        backup = c.get("/api/backup").data
        c.ok("PUT", "/api/settings/currency", {"currency": "EUR", "confirm": True})
        r = c.req("POST", "/api/restore", data={"file": (io.BytesIO(backup), "b.hcbackup")}, content_type="multipart/form-data")
        self.status(r, 200)
        self.assertEqual(c.meta()["currency"], "USD")
        self.assertEqual(util.CURRENCY["code"], "USD")
        c.ok("PUT", "/api/settings/currency", {"currency": "EUR", "confirm": True})


# ================================================================== rebalancing (1.1.0)

class Rebalance(Base):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.p = p = cls.c.as_space(cls.c.new_space("Rebalancer"))
        cur = p.account("Rb current", initial=10 ** 7)
        cls.b, cls.f = p.account("Rb broker", "investimenti"), p.account("Rb fund", "investimenti")
        p.tx("transfer", 1000000, cur, to_account_id=cls.b, date=days(-10))
        cls.eq = p.ok("POST", f"/api/investments/{cls.b}/holdings", {"ticker": "RB.EQ", "asset_class": "azioni"})["id"]
        cls.bd = p.ok("POST", f"/api/investments/{cls.b}/holdings", {"ticker": "RB.BD", "asset_class": "obbligazioni"})["id"]
        p.ok("POST", f"/api/investments/{cls.b}/trades", {"kind": "buy", "holding_id": cls.eq, "quantity": 70, "price": 100, "date": days(-5)})
        p.ok("POST", f"/api/investments/{cls.b}/trades", {"kind": "buy", "holding_id": cls.bd, "quantity": 20, "price": 100, "date": days(-5)})
        p.ok("POST", f"/api/investments/{cls.f}/valuations", {"date": days(-1), "value": 500000})

    def calc(self, **body):
        return self.p.ok("POST", "/api/investments/rebalance", body)["result"]

    def rows(self, res):
        return {r["key"]: r for r in res["rows"]}

    def test_buys_only_with_new_money(self):
        base = dict(accounts=[self.b], mode="class", sells=False, targets={"class": {"azioni": 60, "obbligazioni": 30, "liquidità": 10}})
        res = self.calc(**base, contribution=200000)
        r = self.rows(res)
        self.assertEqual((res["total"], res["total_after"], res["sum_targets"]), (1000000, 1200000, 100.0))
        self.assertEqual((r["azioni"]["trade"], r["obbligazioni"]["trade"], r["liquidità"]["trade"]), (20000, 160000, 20000))
        self.assertTrue(res["needs_rebalance"])
        self.assertTrue(r["azioni"]["off"] and r["obbligazioni"]["off"] and not r["liquidità"]["off"])
        self.assertEqual([(x["ticker"], x["trade"], x["units"]) for x in r["obbligazioni"]["holdings"]], [("RB.BD", 160000, 16.0)])
        self.assertEqual(sum(x["trade"] for x in res["rows"]), 200000)
        # too little new money: it goes where the gap is, in proportion, never a sell
        res = self.calc(**base, contribution=10000)
        self.assertTrue(all(x["trade"] >= 0 for x in res["rows"]))
        self.assertEqual(sum(x["trade"] for x in res["rows"]), 10000)
        self.assertEqual(self.rows(res)["azioni"]["trade"], 0)

    def test_buys_and_sells(self):
        res = self.calc(accounts=[self.b], mode="class", sells=True, contribution=0,
                        targets={"class": {"azioni": 50, "obbligazioni": 50}})
        r = self.rows(res)
        self.assertEqual((r["azioni"]["trade"], r["obbligazioni"]["trade"], r["liquidità"]["trade"]), (-200000, 300000, -100000))
        self.assertEqual(sum(x["trade"] for x in res["rows"]), 0)
        self.assertAlmostEqual(r["azioni"]["after_pct"], 50)
        self.assertEqual(r["azioni"]["holdings"][0]["units"], -20)

    def test_security_mode_and_account_choice(self):
        base = dict(mode="security", sells=True, contribution=0,
                    targets={"security": {f"h:{self.eq}": 40, f"h:{self.bd}": 20, f"acc:{self.f}": 30, "cash": 10}})
        res = self.calc(accounts=None, **base)
        r = self.rows(res)
        self.assertEqual(res["total"], 1500000)
        self.assertEqual(r[f"acc:{self.f}"]["kind"], "account")
        self.assertEqual(r[f"h:{self.eq}"]["trade"], 600000 - 700000)
        self.assertEqual(r[f"h:{self.eq}"]["units"], -10)
        res = self.calc(accounts=[self.b], **base)  # the fund is no longer counted: its target is listed apart, not used
        self.assertEqual([m["label"] for m in res["missing"]], ["Rb fund"])
        self.assertFalse(res["has_targets"])
        self.assertTrue(all(x["trade"] == 0 for x in res["rows"]))
        self.assertEqual([a["included"] for a in res["accounts"]], [True, False])

    def test_thresholds(self):
        base = dict(accounts=[self.b], mode="class", sells=False, contribution=0, targets={"class": {"azioni": 66, "obbligazioni": 24, "liquidità": 10}})
        r = self.rows(self.calc(**base, drift_abs=5, drift_rel=None))
        self.assertFalse(r["azioni"]["off"])       # 70 vs 66: 4 points
        r = self.rows(self.calc(**base, drift_abs=None, drift_rel=10))
        self.assertTrue(r["obbligazioni"]["off"])  # 20 vs 24: 16.7% of the target
        self.assertFalse(r["azioni"]["off"])       # 6.1% of the target
        r = self.rows(self.calc(**base, drift_abs=None, drift_rel=None))
        self.assertTrue(r["azioni"]["off"])        # no threshold: any visible drift
        res = self.p.ok("POST", "/api/investments/rebalance", {**base, "drift_abs": 0, "drift_rel": "10"})
        self.assertEqual((res["config"]["drift_abs"], res["config"]["drift_rel"]), (None, 10.0))  # 0 = not used

    def test_exclusions(self):
        base = dict(accounts=None, mode="class", sells=True, contribution=0,
                    targets={"class": {"azioni": 50, "obbligazioni": 50}})
        res = self.calc(**base, excluded={"class": ["liquidità", "non specificato"], "security": []})
        self.assertEqual(res["total"], 900000)  # 700000 + 200000: cash and the fund valued as a whole left out
        self.assertEqual(res["excluded_total"], 600000)
        self.assertEqual(sorted(x["key"] for x in res["excluded"]), ["liquidità", "non specificato"])
        r = self.rows(res)
        self.assertNotIn("liquidità", r)
        self.assertEqual((r["azioni"]["trade"], r["obbligazioni"]["trade"]), (-250000, 250000))
        # a security excluded "by security" is also out of its class
        res = self.calc(**base, excluded={"class": ["liquidità", "non specificato"], "security": [f"h:{self.eq}"]})
        self.assertEqual(res["total"], 200000)
        self.assertEqual([x["via"] for x in res["excluded"] if x["key"] == f"h:{self.eq}"], ["security"])
        self.assertNotIn("azioni", {k for k, v in self.rows(res).items() if v["value"]})
        # by security: its targets of excluded rows are ignored, not "missing"
        res = self.calc(mode="security", sells=True, contribution=0, accounts=None,
                        targets={"security": {f"h:{self.bd}": 100, f"h:{self.eq}": 30}},
                        excluded={"security": [f"h:{self.eq}", "cash", f"acc:{self.f}"], "class": []})
        self.assertEqual((res["total"], res["sum_targets"], res["missing"]), (200000, 100.0, []))
        self.assertFalse(self.rows(res)[f"h:{self.bd}"]["off"])
        saved = self.p.ok("POST", "/api/investments/rebalance", {"save": True, "excluded": {"class": ["crypto"]}})
        self.assertEqual(saved["config"]["excluded"]["class"], ["crypto"])
        self.p.ok("POST", "/api/investments/rebalance", {"save": True, "excluded": {"class": [], "security": []}})

    def test_warnings(self):
        text = lambda res: " | ".join(w["text"] for w in res["warnings"])
        base = dict(accounts=[self.b], mode="class", sells=False, drift_abs=5, drift_rel=None)
        res = self.calc(**base, contribution=10000, targets={"class": {"azioni": 60, "obbligazioni": 30, "liquidità": 10}})
        self.assertIn("not enough to reach every target", text(res))
        self.assertIn("price", text(res))  # prices taken from the trades: no market price yet
        res = self.calc(**base, contribution=0, targets={"class": {"azioni": 70}})
        self.assertIn("assign another 30%", text(res))
        res = self.calc(**base, contribution=0, targets={"class": {"azioni": 90, "obbligazioni": 30}})
        self.assertIn("remove 20%", text(res))
        res = self.calc(accounts=None, mode="class", sells=True, contribution=0, drift_abs=None, drift_rel=None,
                        targets={"class": {"azioni": 40, "obbligazioni": 40, "non specificato": 20}},
                        excluded={"class": ["liquidità"], "security": []})
        t = text(res)
        self.assertIn("only an indication", t)       # the fund valued as a whole cannot be traded
        self.assertIn("taxes and fees", t)
        self.assertIn("No drift threshold", t)
        # a security without any price is not counted: said clearly, not silently
        hid = self.p.ok("POST", f"/api/investments/{self.b}/holdings", {"ticker": "RB.NOPRICE", "asset_class": "azioni", "quantity": "5"})["id"]
        try:
            self.assertIn("No price for RB.NOPRICE", text(self.calc(**base, contribution=0, targets={"class": {}})))
        finally:
            self.p.ok("DELETE", f"/api/holdings/{hid}")
        # negative cash on the broker (a missing transfer)
        tid = self.p.ok("POST", f"/api/investments/{self.b}/trades", {"kind": "buy", "holding_id": self.eq, "quantity": 200,
                                                                      "price": 100, "date": days(-1), "force": True})
        try:
            self.assertIn("negative cash", text(self.calc(**base, contribution=0, targets={"class": {}})))
        finally:
            self.p.ok("DELETE", f"/api/trades/{tid['id']}")

    def test_validation_and_saving(self):
        p = self.p
        for bad in ({"mode": "ticker"}, {"mode": ["class"]}, {"targets": {"class": {"azioni": 101}}}, {"targets": {"class": {"azioni": -1}}},
                    {"targets": {"class": {"azioni": "x"}}}, {"targets": {"class": {"azioni": True}}}, {"targets": {"weird": {}}},
                    {"targets": {"class": "60"}}, {"drift_abs": -1}, {"drift_abs": 101}, {"drift_rel": "abc"},
                    {"excluded": {"class": "azioni"}}, {"excluded": {"other": []}}, {"excluded": {"security": [5]}},
                    {"contribution": -1}, {"contribution": 1.5}, {"accounts": "all"}):
            self.status(p.post("/api/investments/rebalance", bad), 400)
        res = self.calc(targets={"class": {"azioni": 80}})
        self.assertFalse(res["has_targets"])
        self.assertEqual(res["sum_targets"], 80)
        p.ok("POST", "/api/investments/rebalance", {"save": True, "mode": "class", "drift_abs": "7,5",
                                                    "targets": {"class": {"azioni": "70,5", "obbligazioni": 29.5}}})
        cfg = p.ok("GET", "/api/investments/rebalance")["config"]
        self.assertEqual((cfg["drift_abs"], cfg["targets"]["class"]), (7.5, {"azioni": 70.5, "obbligazioni": 29.5}))
        other = self.c.ok("GET", "/api/investments/rebalance")["config"]  # another space: its own settings
        self.assertEqual(other["targets"]["class"], {})
        alloc = {x["name"]: x["value"] for x in p.ok("GET", "/api/investments")["allocation"]}
        rows = {r["key"]: r["value"] for r in p.ok("GET", "/api/investments/rebalance")["result"]["rows"] if r["value"]}
        self.assertEqual(rows, alloc)  # same values as the Allocation chart


# ======================================================= data folder move (1.2.0)
# Only on made-up folders inside the test temp folder: migrate_data_folder is ALWAYS called with explicit src and dst.

class DataFolder(unittest.TestCase):
    def setUp(self):
        import tempfile
        from pathlib import Path
        self.root = Path(tempfile.mkdtemp(dir=h.TMP)).resolve()
        self.src, self.dst = self.root / "prog" / "data", self.root / "local" / "HomeCoin" / "data"
        (self.src / "backups").mkdir(parents=True)
        self.files = {"keystore.json": b'{"made": "up"}', "homecoin.db": bytes(range(256)) * 300,
                      "backups/homecoin-20260101-000000-startup.db": b"x" * 5000}
        for rel, data in self.files.items():
            (self.src / rel).write_bytes(data)

    def tearDown(self):
        import shutil
        shutil.rmtree(self.root, ignore_errors=True)

    def test_default_folder(self):
        import os
        from pathlib import Path
        base = "LOCALAPPDATA" if os.name == "nt" else "XDG_DATA_HOME"
        saved = {k: os.environ.get(k) for k in ("HOMECOIN_DATA_DIR", base)}
        try:
            os.environ.pop("HOMECOIN_DATA_DIR", None)
            os.environ[base] = str(self.root)
            self.assertEqual(dbm.default_data_dir(), self.root / "HomeCoin" / "data")
            self.assertNotIn("temp", str(dbm.default_data_dir().relative_to(self.root)).lower())
            if os.name != "nt":  # a relative folder would put the data inside the program
                os.environ[base] = "relative"
                self.assertEqual(dbm.default_data_dir(), Path.home() / ".local" / "share" / "HomeCoin" / "data")
            os.environ["HOMECOIN_DATA_DIR"] = str(self.root / "custom")
            self.assertEqual(dbm.default_data_dir(), Path(self.root / "custom"))
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        self.assertEqual(dbm.DATA_DIR.resolve().parent, h.TMP)  # the test run itself uses its temp folder

    def test_move_verified_once(self):
        r = dbm.migrate_data_folder(self.src, self.dst, now=dt.datetime(2026, 11, 2, 10, 0, 0))
        self.assertEqual((r["moved"], r["files"]), (True, 3))
        for rel, data in self.files.items():
            self.assertEqual((self.dst / rel).read_bytes(), data)
        old = self.src.with_name("data.migrated-20261102-100000")
        self.assertEqual(r["old"], str(old))
        self.assertFalse(self.src.exists())
        self.assertEqual((old / "homecoin.db").read_bytes(), self.files["homecoin.db"])  # kept, never deleted
        self.assertIn(str(self.dst), (old / "MOVED.txt").read_text("utf-8"))
        self.assertFalse(self.dst.with_name("data.migrating").exists())
        self.assertIsNone(dbm.migrate_data_folder(self.src, self.dst))  # nothing left to move

    def test_nothing_to_do(self):
        empty = self.root / "empty"
        empty.mkdir()
        self.assertIsNone(dbm.migrate_data_folder(empty, self.dst))
        self.assertIsNone(dbm.migrate_data_folder(self.root / "missing", self.dst))
        self.assertIsNone(dbm.migrate_data_folder(self.src, self.src))

    def test_new_folder_already_has_data(self):
        self.dst.mkdir(parents=True)
        (self.dst / "keystore.json").write_bytes(b"newer")
        r = dbm.migrate_data_folder(self.src, self.dst)
        self.assertEqual(r["moved"], False)
        self.assertEqual((self.dst / "keystore.json").read_bytes(), b"newer")
        self.assertTrue((self.src / "homecoin.db").exists())

    def assert_untouched(self):
        for rel, data in self.files.items():
            self.assertEqual((self.src / rel).read_bytes(), data)
        self.assertFalse(self.dst.with_name("data.migrating").exists())
        self.assertFalse((self.dst / "homecoin.db").exists())

    def test_database_in_use(self):
        (self.src / "homecoin.db-wal").write_bytes(b"open")
        with self.assertRaises(dbm.MigrationError):
            dbm.migrate_data_folder(self.src, self.dst)
        self.assert_untouched()

    def test_bad_copy_is_rolled_back(self):
        import shutil
        real = shutil.copytree

        from pathlib import Path

        def corrupt(a, b, *args, **kw):  # copytree also calls itself for subfolders (with str paths)
            out = real(a, b, *args, **kw)
            if (Path(b) / "homecoin.db").exists():
                with open(Path(b) / "homecoin.db", "r+b") as f:
                    f.write(b"\xff")
            return out
        shutil.copytree = corrupt
        try:
            with self.assertRaises(dbm.MigrationError) as e:
                dbm.migrate_data_folder(self.src, self.dst)
        finally:
            shutil.copytree = real
        self.assertIn("homecoin.db", str(e.exception))
        self.assert_untouched()

    def test_new_folder_not_empty(self):
        self.dst.mkdir(parents=True)
        (self.dst / "something.txt").write_text("not HomeCoin")
        with self.assertRaises(dbm.MigrationError):
            dbm.migrate_data_folder(self.src, self.dst)
        self.assert_untouched()
        self.assertTrue((self.dst / "something.txt").exists())

    def test_real_installation_moves_and_opens(self):
        import os
        import shutil
        import subprocess
        import sys
        shutil.rmtree(self.src)
        script = """
import os, sys, json
sys.path.insert(0, {project!r})
from homecoin import security
security.SCRYPT.update(n=2 ** 14)
from homecoin.app import create_app
app = create_app(8765); app.config["SERVER_NAME"] = "127.0.0.1:8765"
c = app.test_client()
h = {{"X-HomeCoin": "1", "Origin": "http://127.0.0.1:8765"}}
if {first}:
    assert c.post("/api/auth/setup", json={{"password": "Moved-pass-Otter-3"}}, headers=h).status_code == 200
    assert c.post("/api/accounts", json={{"name": "Moved account", "initial_balance": 4242}}, headers=h).status_code == 201
    c.post("/api/auth/logout", json={{}}, headers=h)
else:
    assert c.post("/api/auth/login", json={{"password": "Moved-pass-Otter-3"}}, headers=h).status_code == 200
    m = c.get("/api/meta", headers=h).get_json()
    rep = c.get("/api/auth/integrity", headers=h).get_json()
    print(json.dumps({{"accounts": {{a["name"]: a["balance"] for a in m["accounts"]}}, "ok": rep["structure"] == ["ok"]
                      and not rep["pages_tampered"] and not rep["plaintext_files"], "dir": m["data_dir"]}}))
"""

        def run(folder, first):
            env = {**os.environ, "HOMECOIN_DATA_DIR": str(folder), "PYTHONIOENCODING": "utf-8"}
            env.pop("HOMECOIN_DEMO", None)
            r = subprocess.run([sys.executable, "-c", script.format(project=str(h.PROJECT), first=first)], env=env,
                               capture_output=True, text=True, timeout=120)
            self.assertEqual(r.returncode, 0, r.stderr[-2000:])
            return r.stdout
        run(self.src, True)
        self.assertTrue(dbm.is_encrypted(self.src / "homecoin.db"))
        self.assertTrue(dbm.migrate_data_folder(self.src, self.dst)["moved"])
        out = json.loads(run(self.dst, False).strip().splitlines()[-1])
        self.assertEqual(out["accounts"].get("Moved account"), 4242)
        self.assertTrue(out["ok"])
        self.assertEqual(out["dir"], str(self.dst))

    def test_leftover_of_interrupted_copy(self):
        tmp = self.dst.with_name("data.migrating")
        tmp.mkdir(parents=True)
        (tmp / "homecoin.db").write_bytes(b"half")
        self.assertTrue(dbm.migrate_data_folder(self.src, self.dst)["moved"])
        self.assertEqual((self.dst / "homecoin.db").read_bytes(), self.files["homecoin.db"])


# ============================================================ bugs found by fuzzing
# Found on 2026-11-02 by test_fuzz.py and fixed in 1.0.1: each test fails if its bug comes back.

class FuzzFindings(Base):
    def upload(self, data, name):
        return self.c.req("POST", "/api/import/upload", data={"file": (io.BytesIO(data), name)},
                          content_type="multipart/form-data")

    def test_space_header_with_odd_digits(self):
        for raw in ("²", "١", str(2 ** 70)):
            self.status(self.c.get("/api/meta", headers={"X-Portfolio": raw}), 200)

    def test_implausible_years_never_break_investments_or_recurring(self):
        """2.4.3 (fuzz seed 139685): a valuation dated 9999 made the annual return divide by zero and Investments
        answered 500; link and next due date accepted years like 0001 or 9999."""
        from homecoin import tools
        c = self.c
        p = c.as_space(c.new_space("Fuzz years"))
        cash, inv = p.account("Years cash"), p.account("Years fund", "investimenti")
        p.tx("transfer", 10000, cash, to_account_id=inv, date=days(-30))
        for bad in ("9999-12-31", "0001-01-01", "1899-06-30"):
            self.status(p.post(f"/api/investments/{inv}/valuations", {"date": bad, "value": 12000}), 400)
        self.status(p.get("/api/investments"), 200)
        self.assertIsNone(tools.xirr([(dt.date(1990, 1, 1), -100), (dt.date(9999, 12, 31), 100)]))
        rid = p.ok("POST", "/api/recurring", {"name": "Years rec", "kind": "expense", "amount": 500, "account_id": cash,
                                              "frequency": "monthly", "start_date": days(-10)})["id"]
        self.status(p.post(f"/api/recurring/{rid}/link", {"dry_run": True, "start_date": "0001-01-01"}), 400)
        rec = {"name": "Years rec", "kind": "expense", "amount": 500, "account_id": cash, "frequency": "monthly",
               "start_date": days(-10), "next_date": "9999-01-15"}
        self.status(p.put(f"/api/recurring/{rid}", rec), 400)

    def test_csv_with_old_mac_line_endings(self):
        data = f"Data;Descrizione;Importo\r{dmy(days(-1))};Shop;-1,00\r{dmy(days(0))};Refund;2,00\r".encode()
        up = self.status(self.upload(data, "mac.csv"), 200)
        self.assertEqual(up["total"], 2)

    def test_huge_amounts_in_statements(self):
        import openpyxl
        aid = self.c.meta()["accounts"][0]["id"]
        wb = openpyxl.Workbook()
        wb.active.append(["Date", "Description", "Amount"])
        wb.active.append([dt.datetime.combine(TODAY, dt.time()), "Huge", 1e308])
        buf = io.BytesIO()
        wb.save(buf)
        csv_data = f"Data;Descrizione;Importo\n{dmy(days(0))};Huge;9e999999\n{dmy(days(0))};Ok;-1,00\n".encode()
        for data, name in ((csv_data, "huge.csv"), (buf.getvalue(), "huge.xlsx")):
            up = self.status(self.upload(data, name), 200)
            self.status(self.c.post("/api/import/analyze", {"token": up["token"], "account_id": aid, "mapping": up["mapping"]}), 200)
        self.assertIsNone(util.parse_amount("9e999999"))
        self.assertIsNone(util.parse_amount(1e308))

    def test_trade_amounts_bounded(self):
        p = self.c.as_space(self.c.new_space("Huge trades"))
        b = p.account("Huge broker", "investimenti")
        hid = p.ok("POST", f"/api/investments/{b}/holdings", {"ticker": "HUGE", "asset_class": "azioni"})["id"]
        for q, price in (("1e10", "1e10"), ("1e200", "1e200"), ("1e9", "1e5")):
            self.status(p.post(f"/api/investments/{b}/trades", {"kind": "buy", "holding_id": hid, "quantity": q,
                                                                "price": price, "date": days(0)}), 400)
        self.assertEqual(p.balances()[b], 0)

    def test_quantities_not_a_number(self):
        p = self.c.as_space(self.c.new_space("NaN holdings"))
        b = p.account("NaN broker", "investimenti")
        for q in (float("nan"), float("inf"), float("-inf")):
            self.status(p.post(f"/api/investments/{b}/holdings", {"ticker": "NAN", "asset_class": "azioni", "quantity": q}), 400)
        self.assertEqual(p.ok("GET", "/api/investments")["accounts"][0]["holdings"], [])

    def test_trade_with_holding_zero(self):
        p = self.c.as_space(self.c.new_space("Zero holding"))
        b = p.account("Zero broker", "investimenti")
        for kind in ("buy", "dividend"):
            self.status(p.post(f"/api/investments/{b}/trades", {"kind": kind, "holding_id": 0, "quantity": 1, "price": 1,
                                                                "amount": 100, "date": days(0)}), 400)

    def test_bundle_category_must_match_kind(self):
        bundle = {"accounts": [{"key": "a", "name": "Bundle kind acc"}],
                  "categories": [{"key": "c", "name": "Bundle kind inc", "kind": "income"}],
                  "transactions": [{"kind": "expense", "account": "a", "category": "c", "amount": 100, "date": days(0)}]}
        self.status(self.c.post("/api/import/bundle", bundle), 400)

    def test_malformed_request_shapes(self):
        c = self.c
        token = self.status(self.upload(f"Data;Descrizione;Importo\n{dmy(days(0))};x;-1,00\n".encode(), "s.csv"), 200)["token"]
        aid = c.meta()["accounts"][0]["id"]
        for method, path, body in (("PUT", "/api/split", {"settings": "x"}), ("PUT", "/api/split", {"rules": [1]}),
                                   ("PUT", "/api/split", {"people": ["x"]}),
                                   ("PUT", "/api/split", {"settings": {"split_manual": 5}}),
                                   ("POST", "/api/recurring", {"kind": "expense", "frequency": ["monthly"]}),
                                   ("POST", "/api/investments/1/trades", {"kind": ["buy"]}),
                                   ("POST", "/api/transactions/bulk", {"ids": [1], "action": {"a": 1}}),
                                   ("POST", "/api/import/analyze", {"token": ["x"]}),
                                   ("POST", "/api/import/analyze", {"token": token, "account_id": aid, "mapping": ["x"]}),
                                   ("POST", "/api/import/analyze", {"token": token, "account_id": aid, "mapping": {"date": "x"}}),
                                   ("POST", "/api/import/commit", {"token": token, "account_id": aid, "rows": ["x"]}),
                                   ("POST", "/api/auth/import-token", [15])):
            r = c.req(method, path, json=body)
            self.assertLess(r.status_code, 500, f"{method} {path} {body}")
            h.SERVER_ERRORS.clear()


# ======================================================================== encryption audit (1.2.1)

class EncryptionAudit(Base):
    """Nothing readable on disk: database, its journal, automatic backups and downloaded backups open only in HomeCoin
    with the password (or the recovery key)."""
    MARK = "Zebra-Marker-7f3a"

    def assert_unreadable(self, path):
        import sqlite3
        import sqlcipher3
        raw = path.read_bytes()
        self.assertNotIn(self.MARK.encode(), raw, path.name)
        self.assertNotIn(self.MARK.encode("utf-16-le"), raw, path.name)
        if path.suffix == ".db":
            self.assertNotEqual(raw[:16], dbm.PLAIN_HEADER, path.name)
            for conn in (sqlite3.connect(str(path)), sqlcipher3.connect(str(path))):
                with self.assertRaises(Exception, msg=path.name):  # no key / plain SQLite: "file is not a database"
                    conn.execute("SELECT COUNT(*) FROM transactions").fetchone()
                conn.close()
            wrong = sqlcipher3.connect(str(path))
            wrong.execute(f"PRAGMA key = \"x'{'00' * 32}'\"")
            with self.assertRaises(Exception, msg=path.name):
                wrong.execute("SELECT COUNT(*) FROM transactions").fetchone()
            wrong.close()

    def test_nothing_readable_on_disk(self):
        _, c, recovery = h.fresh("Audit-install-Pass-1")
        a = c.account(f"{self.MARK} account", initial=4242)
        c.tx("expense", 1234, a, description=f"{self.MARK} payment", notes=f"{self.MARK} note")
        dbm.backup_now("audit")
        backup = c.get("/api/backup").data
        files = [p for p in dbm.DATA_DIR.rglob("*") if p.is_file()]
        self.assertTrue(any(p.suffix == ".db" and p.parent == dbm.BACKUP_DIR for p in files))
        for p in files:  # homecoin.db, -wal/-shm while open, backups/*.db, keystore.json
            self.assert_unreadable(p)
        ks = (dbm.DATA_DIR / "keystore.json").read_text("utf-8")
        self.assertNotIn("Audit-install-Pass-1", ks)
        self.assertNotIn(security.norm_recovery(recovery), ks.replace("-", ""))
        # downloaded backup: AES-256-GCM with the data key; only the key wrapped by password / recovery key travels with it
        bk = json.loads(backup)
        self.assertNotIn(self.MARK, backup.decode())
        self.assertEqual(set(bk) - {"nonce", "data"}, {"app", "format", "version", "exported_at", "keys"})
        self.assertIsNone(security.unseal(b"\x01" * 32, bk))
        # on another installation it opens only with that installation's password or recovery key
        _, other, _ = h.fresh("Other-install-Pass-2")
        restore = BackupRestore.restore
        self.status(restore(self, other, backup), 422)
        self.status(restore(self, other, backup, "Other-install-Pass-2"), 422)
        self.status(restore(self, other, backup, "Audit-install-Pass-1"), 200)
        self.assertIn(f"{self.MARK} account", [x["name"] for x in other.meta()["accounts"]])
        _, third, _ = h.fresh("Third-install-Pass-3")
        self.status(restore(self, third, backup, recovery), 200)
        # locked: no key in memory, no data through the API
        third.ok("POST", "/api/auth/logout", {})
        self.assertIsNone(dbm._key)
        self.assertEqual(third.get("/api/meta").status_code, 401)
        self.assertEqual(third.get("/api/backup").status_code, 401)
        type(self).app, type(self).c, _ = h.fresh()


# ======================================================================== updates (1.2.1)

class Updates(Base):
    """Signed updates from GitHub releases, with a fake GitHub and a test signing key (no network)."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        import base64
        import hashlib
        import tempfile
        import zipfile
        from pathlib import Path
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from homecoin import updater
        cls.u, cls.b64, cls.hashlib, cls.zipfile = updater, base64, hashlib, zipfile
        cls.key = Ed25519PrivateKey.generate()
        cls.pub = base64.b64encode(cls.key.public_key().public_bytes(serialization.Encoding.Raw,
                                                                       serialization.PublicFormat.Raw)).decode()
        cls.saved = (updater._get, updater.PUBLIC_KEY, updater.install_kind)
        updater.PUBLIC_KEY = cls.pub
        cls.work = Path(tempfile.mkdtemp(dir=h.TMP))

    @classmethod
    def tearDownClass(cls):
        cls.u._get, cls.u.PUBLIC_KEY, cls.u.install_kind = cls.saved

    def release(self, version="9.9.9", files=None, sign_key=None, manifest_version=None, extra_assets=None):
        """Fake GitHub: latest release `version` with its manifest, signature and files."""
        files = files or {"zip": (f"HomeCoin-v{version}.zip", self.program_zip())}
        m = {"app": "HomeCoin", "version": manifest_version or version, "tag": f"v{version}", "released": "2026-11-02",
             "files": {k: {"name": n, "size": len(d), "sha256": self.hashlib.sha256(d).hexdigest()} for k, (n, d) in files.items()}}
        data = json.dumps(m).encode()
        sig = self.b64.b64encode((sign_key or self.key).sign(data))
        pre = f"{self.u.DOWNLOAD_PREFIX}v{version}/"
        blobs = {pre + f"HomeCoin-{version}.manifest.json": data, pre + f"HomeCoin-{version}.manifest.sig": sig,
                 **{pre + n: d for n, d in files.values()}, **(extra_assets or {})}
        api = {"tag_name": f"v{version}", "body": "Release notes", "assets": [
            {"name": url.rsplit("/", 1)[1], "browser_download_url": url} for url in blobs]}
        blobs[self.u.API_LATEST] = json.dumps(api).encode()
        self.calls = []

        def fake_get(url, limit, accept="application/octet-stream", to_file=None, not_found="No published release found on GitHub"):
            self.calls.append(url)
            if url not in blobs:
                raise self.u.UpdateError(not_found)
            d = blobs[url]
            if len(d) > limit:
                raise self.u.UpdateError("The download is larger than expected")
            if to_file is None:
                return d, len(d), self.hashlib.sha256(d).hexdigest()
            to_file.write_bytes(d)
            return to_file, len(d), self.hashlib.sha256(d).hexdigest()
        self.u._get = fake_get
        return blobs

    def program_zip(self, version="9.9.9", extra=None):
        buf = io.BytesIO()
        with self.zipfile.ZipFile(buf, "w") as z:
            z.writestr("HomeCoin/run.py", "# run\n")
            z.writestr("HomeCoin/homecoin/app.py", f'VERSION = "{version}"\n')
            z.writestr("HomeCoin/static/js/app.js", "// new\n")
            for n, d in (extra or {}).items():
                z.writestr(n, d)
        return buf.getvalue()

    def fake_install(self, name):
        base = self.work / name
        (base / "homecoin").mkdir(parents=True)
        (base / ".venv").mkdir()
        (base / "run.py").write_text("# old run\n")
        (base / "homecoin" / "app.py").write_text('VERSION = "1.0.0"\n')
        (base / "homecoin" / "gone.py").write_text("# removed in the new version\n")
        (base / "keep.txt").write_text("not part of the program\n")
        return base

    def test_check_and_status(self):
        c = self.c
        self.release()
        st = c.ok("GET", "/api/update")
        self.assertFalse(st["available"])  # nothing asked to GitHub without check=1 / auto=1
        self.assertEqual(self.calls, [])
        st = c.ok("GET", "/api/update?check=1")
        self.assertTrue(st["available"], st)
        self.assertEqual((st["latest"], st["notes"], st["error"]), ("9.9.9", "Release notes", None))
        self.calls.clear()
        st = c.ok("GET", "/api/update?auto=1")  # checked less than 20 hours ago: no new request
        self.assertEqual(self.calls, [])
        self.assertTrue(st["available"])
        c.ok("PUT", "/api/update/settings", {"auto": False})
        self.status(c.put("/api/update/settings", {"auto": "yes"}), 400)
        db = dbm.connect()
        db.execute("UPDATE settings SET value = '2000-01-01T00:00:00' WHERE key = 'update_checked'")
        db.commit(); db.close()
        self.assertFalse(c.ok("GET", "/api/update?auto=1")["auto"])
        self.assertEqual(self.calls, [])  # automatic checks off
        c.ok("PUT", "/api/update/settings", {"auto": True})
        c.ok("GET", "/api/update?auto=1")
        self.assertIn(self.u.API_LATEST, self.calls)

    def test_same_or_older_version_not_offered(self):
        from homecoin.app import VERSION
        self.release(version=VERSION)
        st = self.c.ok("GET", "/api/update?check=1")
        self.assertFalse(st["available"])
        self.release(version="0.9.0")
        self.assertFalse(self.c.ok("GET", "/api/update?check=1")["available"])

    def test_bad_signatures_refused(self):
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        self.release(sign_key=Ed25519PrivateKey.generate())
        st = self.c.ok("GET", "/api/update?check=1")
        self.assertIn("signature", st["error"])
        self.release(manifest_version="9.9.8")
        self.assertIn("another version", self.c.ok("GET", "/api/update?check=1")["error"])
        blobs = self.release()
        url = next(u for u in blobs if u.endswith(".manifest.json"))
        blobs[url] = blobs[url].replace(b'"9.9.9"', b'"9.9.9" ')  # one byte changed after signing
        self.assertIn("signature", self.c.ok("GET", "/api/update?check=1")["error"])
        with self.assertRaises(self.u.UpdateError):
            self.u.verify_manifest(b"{}", "not base64!")

    def test_unsigned_release_not_installed(self):
        blobs = self.release()
        for u in [u for u in blobs if ".manifest." in u]:
            del blobs[u]
        api = json.loads(blobs[self.u.API_LATEST])
        api["assets"] = [a for a in api["assets"] if ".manifest." not in a["name"]]
        blobs[self.u.API_LATEST] = json.dumps(api).encode()
        self.assertIn("without a signature", self.c.ok("GET", "/api/update?check=1")["error"])

    def test_download_hash_checked(self):
        blobs = self.release()
        info = self.u.check("1.0.0")
        zurl = next(u for u in blobs if u.endswith(".zip"))
        good = blobs[zurl]
        blobs[zurl] = good[:-1] + bytes([good[-1] ^ 1])  # same size, different content
        with self.assertRaises(self.u.UpdateError) as e:
            self.u.download(info["manifest"], "zip")
        self.assertIn("SHA-256", str(e.exception))
        blobs[zurl] = good
        self.assertEqual(self.u.download(info["manifest"], "zip").read_bytes(), good)

    def test_missing_attachment_named(self):
        # signed manifest with installer and ZIP, but the installer was not attached to the release
        blobs = self.release(files={"installer": ("HomeCoin-Setup-9.9.9.exe", b"MZ fake installer"),
                                    "zip": ("HomeCoin-v9.9.9.zip", self.program_zip())})
        exe = next(u for u in blobs if u.endswith(".exe"))
        del blobs[exe]
        api = json.loads(blobs[self.u.API_LATEST])
        api["assets"] = [a for a in api["assets"] if not a["name"].endswith(".exe")]
        blobs[self.u.API_LATEST] = json.dumps(api).encode()
        info = self.u.check("1.0.0")
        with self.assertRaises(self.u.UpdateError) as e:
            self.u.download(info["manifest"], "installer", info["assets"])
        self.assertIn("HomeCoin-Setup-9.9.9.exe is not attached", str(e.exception))
        with self.assertRaises(self.u.UpdateError) as e:  # same, if the listing is not known: from the 404
            self.u.download(info["manifest"], "installer")
        self.assertIn("is not attached", str(e.exception))
        self.assertTrue(self.u.download(info["manifest"], "zip", info["assets"]).exists())  # the ZIP is there

    def test_redirects_only_to_github(self):
        h_ = self.u._Redirects()
        with self.assertRaises(self.u.UpdateError):
            h_.redirect_request(None, None, 302, "", {}, "https://evil.example/file.zip")
        with self.assertRaises(self.u.UpdateError):
            h_.redirect_request(None, None, 302, "", {}, "http://objects.githubusercontent.com/x")
        with self.assertRaises(self.u.UpdateError):
            self.saved[0]("https://evil.example/x", 10)

    def test_zip_paths_validated(self):
        for name in ("HomeCoin/../evil.py", "evil.py", "HomeCoin/data/homecoin.db", "HomeCoin/.venv/x", "/HomeCoin/x",
                     "HomeCoin/C:/x"):
            z = self.work / "bad.zip"
            z.write_bytes(self.program_zip(extra={name: "x"}))
            base = self.fake_install(f"bad-{abs(hash(name))}")
            with self.assertRaises(self.u.UpdateError, msg=name):
                self.u.apply_zip(z, base=base, run=lambda *a, **k: None)
            self.assertEqual((base / "homecoin" / "app.py").read_text(), 'VERSION = "1.0.0"\n', name)  # untouched

    def test_apply_zip_in_place(self):
        base = self.fake_install("zipinst")
        z = self.work / "ok.zip"
        z.write_bytes(self.program_zip(extra={"HomeCoin/requirements.lock": "flask==9 --hash=sha256:00\n"}))
        ran = []

        class R:
            returncode = 0
            stdout = stderr = ""
        rollback = self.u.apply_zip(z, base=base, run=lambda cmd, **k: ran.append(cmd) or R())
        self.assertEqual((base / "homecoin" / "app.py").read_text(), 'VERSION = "9.9.9"\n')
        self.assertFalse((base / "homecoin" / "gone.py").exists())
        self.assertTrue((base / "keep.txt").exists() and (base / ".venv").exists())  # not part of the program
        self.assertIn("--require-hashes", ran[0])
        self.assertEqual((rollback / "homecoin" / "app.py").read_text(), 'VERSION = "1.0.0"\n')

        class Fail(R):
            returncode = 1
            stderr = "no matching hash"
        base2 = self.fake_install("zipinst2")
        with self.assertRaises(self.u.UpdateError):
            self.u.apply_zip(z, base=base2, run=lambda cmd, **k: Fail())
        self.assertEqual((base2 / "homecoin" / "app.py").read_text(), 'VERSION = "1.0.0"\n')  # nothing changed

    def test_apply_endpoint(self):
        c = self.c
        self.status(c.post("/api/update/apply"), 400)  # tests run from a git working copy: never updated from here
        self.release()
        base = self.fake_install("endpoint")
        events = []
        self.u.install_kind = lambda base=None: "zip"
        saved_apply, saved_base = self.u.apply_zip, dbm.BASE_DIR
        self.u.apply_zip = lambda path, base=None, **k: saved_apply(path, base=base_dir, run=lambda *a, **kw: None)
        base_dir = base
        self.app.config["HC_RESTART"] = lambda port: events.append(("restart", port))
        self.app.config["HC_EXIT"] = lambda: events.append("exit")
        try:
            token = c.ok("POST", "/api/auth/import-token", {"minutes": 15})["token"]
            self.status(h.Client(self.app, c.space).post("/api/update/apply", headers={"X-HomeCoin-Token": token}), 401)
            backups_before = len(list(dbm.BACKUP_DIR.glob("*-update.db")))
            r = c.ok("POST", "/api/update/apply")
            self.assertEqual((r["version"], r["kind"]), ("9.9.9", "zip"))
            self.assertEqual((base / "homecoin" / "app.py").read_text(), 'VERSION = "9.9.9"\n')
            self.assertEqual(len(list(dbm.BACKUP_DIR.glob("*-update.db"))), backups_before + 1)
            self.assertIn(("restart", h.PORT), events)
            import time
            time.sleep(1.2)
            self.assertIn("exit", events)
            self.assertEqual(c.get("/api/meta").status_code, 401)  # locked
        finally:
            self.u.apply_zip, self.u.install_kind = saved_apply, self.saved[2]
            self.app.config.pop("HC_RESTART"); self.app.config.pop("HC_EXIT")
            type(self).app, type(self).c, _ = h.fresh()

    def test_install_kind(self):
        d = self.work / "kinds"
        (d / "python").mkdir(parents=True)
        self.assertEqual(self.saved[2](d), "unknown")
        (d / "python" / "pythonw.exe").write_bytes(b"")
        (d / "unins000.exe").write_bytes(b"")
        self.assertEqual(self.saved[2](d), "installer")
        (d / ".git").mkdir()
        self.assertEqual(self.saved[2](d), "dev")


# ================================================================= portfolio tools (2.5.0)

def _xlsx(rows, title="Sheet"):
    import openpyxl
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = title
    for r in rows:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


class PortfolioTools(Base):
    """Fund compositions are read from made-up issuer files (no network in the tests): every reader, the look-through
    composition, overlap, costs, income, the time-weighted return and the safety rules (switch off = nothing sent)."""

    ISIN_A = "IE00B4L5Y983"  # format-valid ISINs (public fund identifiers, no personal data)
    ISIN_B = "IE00BK5BQT80"

    def setUp(self):
        from homecoin import funds
        self.funds = funds
        self.saved_http = funds._http
        self.calls = []

    def tearDown(self):
        self.funds._http = self.saved_http
        super().tearDown()

    def fake(self, answers):
        """answers: {url substring: bytes or exception}; anything else is NotFound."""
        def http(url, body=None, headers=None):
            self.calls.append(url)
            for k, v in answers.items():
                if k in url:
                    if isinstance(v, Exception):
                        raise v
                    return v
            raise self.funds.NotFound()
        self.funds._http = http

    def test_isin_and_normalization(self):
        f = self.funds
        self.assertTrue(f.valid_isin(self.ISIN_A))
        self.assertFalse(f.valid_isin("IE00B4L5Y984"))
        self.assertFalse(f.valid_isin("not an isin"))
        self.assertEqual(f.sector_of("Information Technology"), "Information Technology")
        self.assertEqual(f.sector_of("Consumer Cyclical"), "Consumer Discretionary")
        self.assertEqual(f.sector_of("Cash and/or Derivatives"), "Cash and other")
        self.assertEqual(f.sector_of("Something else"), "")
        self.assertEqual(f.country_of("United States"), "US")
        self.assertEqual(f.country_of("Korea (South)"), "KR")
        self.assertEqual(f.country_of("us"), "US")
        self.assertEqual(f.region_of("JP"), "Asia-Pacific")  # five areas: no single countries among the areas
        self.assertEqual(f.region_of("GB"), "Europe")
        self.assertEqual(f.region_of("BR"), "Latin America")
        self.assertEqual(f.region_of("ZA"), "Middle East and Africa")
        self.assertEqual((f.market_of("US"), f.market_of("CN"), f.market_of("VN")), ("Developed", "Emerging", "Frontier and other"))
        self.assertAlmostEqual(sum(f.WORLD.values()), 100, delta=3)  # world weights add up to about 100%
        self.assertEqual(f.isin_country("US0378331005"), "US")
        self.assertEqual(f.isin_country("XS1234567890"), "")

    def test_each_issuer_reader(self):
        f = self.funds
        ishares_idx = json.dumps({"1": {"isin": {"r": self.ISIN_A, "d": "x"}, "portfolioId": {"r": 251882}, "fundName": "iShares Test",
                                        "seriesBaseCurrencyCode": "USD"}}).encode()
        ishares_h = json.dumps({"componentsByNameMap": {"holdings": {"containersByNameMap": {"all": {"dataPointsByNameMap": {
            "issueName": {"value": ["ALPHA CORP", "BETA AG"]}, "holdingPercent": {"value": [60, 40]},
            "isin": {"value": ["US0000000001", "DE0000000002"]}, "countryOfRisk": {"value": ["United States", "Germany"]},
            "sectorName": {"value": ["Information Technology", "Industrials"]}, "marketCurrencyCode": {"value": ["USD", "EUR"]},
            "assetClass": {"value": ["Equity", "Equity"]}, "asOfDate": {"value": 20261030}}}}}}}).encode()
        self.fake({"product-screener": ishares_idx, "get-product-data": ishares_h})
        r = f.fetch(self.ISIN_A, "iShares Test")
        self.assertEqual((r["issuer"], r["as_of"], len(r["holdings"])), ("iShares", "2026-10-30", 2))
        self.assertEqual(r["holdings"][0]["country"], "US")
        self.assertEqual(f.summary(r["holdings"])["region"], {"North America": 60, "Europe": 40})

        xt = _xlsx([["Constituents"], ["Name", "ISIN", "Country", "Currency", "Weighting", "Industry Classification", "Type of Security"],
                    ["GAMMA INC", "US0000000003", "United States", "USD", 0.7, "Health Care", "Equity"],
                    ["DELTA PLC", "GB0000000004", "United Kingdom", "GBP", 0.3, "Financials", "Equity"]], title="2026-11-01")
        self.fake({"etf.dws.com": xt})
        r = f.fetch(self.ISIN_A, "Xtrackers Test")
        self.assertEqual((r["issuer"], r["as_of"]), ("Xtrackers", "2026-11-01"))
        self.assertAlmostEqual(r["holdings"][0]["weight"], 70)

        am = json.dumps({"products": [{"characteristics": {"SHARE_MARKETING_NAME": "Amundi MSCI World Swap"},
                                       "currencies": {"BASE_CURRENCY": "EUR"}, "composition": {"compositionData": [
                                           {"compositionCharacteristics": {"name": "EPS", "isin": "NL0000000005", "weight": 1.0,
                                                                           "currency": "EUR", "sector": "Materials",
                                                                           "countryOfRisk": "Netherlands", "date": "2026-11-11"}}]}}]}).encode()
        self.fake({"amundietf": am})
        r = f.fetch(self.ISIN_A, "Amundi")
        self.assertEqual((r["issuer"], r["currency"]), ("Amundi", "EUR"))
        self.assertTrue(f.is_synthetic(r["fund_name"], r["holdings"]))  # a swap fund: its basket is not its exposure

        inv = json.dumps({"effectiveDate": "2026-11-13", "holdings": [{"name": "ALPHA &amp; CO", "isin": "US0000000001",
                                                                        "weight": 5, "currency": "USD"}]}).encode()
        self.fake({"dng-api.invesco.com": inv})
        r = f.fetch(self.ISIN_A, "Invesco")
        self.assertEqual((r["holdings"][0]["name"], r["holdings"][0]["country"]), ("ALPHA & CO", ""))  # no country from Invesco

        finder = json.dumps({"data": {"funds": {"etfs": {"datas": [{"fundTicker": "SPYY GY", "fundName": "SPDR Test",
                                                                     "documentPdf": [{"docs": [{"path": f"/x?isin={self.ISIN_A}"}]}]}]}}}}).encode()
        sp = _xlsx([["Fund Name:", "SPDR Test"], ["Holdings As Of:", "30-Oct-2026"], [],
                    ["ISIN", "Security Name", "Trade Country Name", "Sector Classification", "Currency", "Percent of Fund"],
                    ["US0000000001", "ALPHA CORP", "United States", "Information Technology", "USD", 100], ["Total", None]])
        self.fake({"fundfinder": finder, "holdings-daily-emea-en-spyy-gy.xlsx": sp})
        r = f.fetch(self.ISIN_A, "SPDR")
        self.assertEqual((r["issuer"], r["as_of"], len(r["holdings"])), ("SPDR", "2026-10-30", 1))

        page = b'<script id="serverApp-state" type="application/json">{"portIds":"9679,1234"}</script>'
        funds_q = json.dumps({"data": {"funds": [{"portId": "9679", "profile": {"identifiers": [{"altIdValue": self.ISIN_B}]}}]}}).encode()
        hold = json.dumps({"data": {"funds": [{"profile": {"fundFullName": "Vanguard Test", "fundCurrency": "USD"}}],
                                    "borHoldings": [{"holdings": {"items": [{"issuerName": "OMEGA", "marketValuePercentage": 100,
                                                                             "bloombergIsoCountry": "JP", "gicsSectorDescription": "Energy",
                                                                             "effectiveDate": "2026-10-31"}], "lastItemKey": None}}]}}).encode()
        answers = iter([funds_q, hold])
        self.fake({"anlageprodukte": page})
        base = self.funds._http
        self.funds._http = lambda url, body=None, headers=None: next(answers) if "graphql" in url else base(url, body, headers)
        r = f.fetch(self.ISIN_B, "Vanguard Test")
        self.assertEqual((r["issuer"], r["holdings"][0]["country"]), ("Vanguard", "JP"))
        self.assertEqual(f.summary(r["holdings"])["currency"], {"JPY": 100})  # estimated from the country
        self.assertEqual(f.summary(r["holdings"])["estimated_currency"], 100)

        self.fake({})
        with self.assertRaises(f.NotFound):
            f.fetch(self.ISIN_A)
        self.fake({"product-screener": f.Unavailable("HTTP 403")})
        with self.assertRaises(f.Unavailable):
            f.fetch(self.ISIN_A, "iShares")

    def test_only_issuer_hosts_over_https(self):
        f = self.funds
        f._http = self.saved_http
        for url in ("http://www.ishares.com/x", "https://evil.example/x", "https://www.ishares.com.evil.example/x"):
            with self.assertRaises(f.Unavailable):
                f._http(url)
        self.assertEqual(f.overlap([{"name": "A", "isin": "X1", "weight": 50}, {"name": "B", "isin": "X2", "weight": 50}],
                                   [{"name": "A", "isin": "X1", "weight": 30}, {"name": "C", "isin": "X3", "weight": 70}]), 30)

    def test_composition_costs_income_and_switch(self):
        c = self.c
        p = c.as_space(c.new_space("Look-through"))
        cash = p.account("LT cash", initial=1000000)
        brk = p.account("LT broker", "investimenti")
        p.tx("transfer", 500000, cash, to_account_id=brk)
        a = p.ok("POST", f"/api/investments/{brk}/holdings", {"ticker": "LTA", "name": "Invesco A", "asset_class": "azioni",
                                                              "isin": self.ISIN_A, "ter": "0,20", "instrument": "fund"})["id"]
        b = p.ok("POST", f"/api/investments/{brk}/holdings", {"ticker": "LTB", "name": "Invesco B", "asset_class": "azioni",
                                                              "isin": self.ISIN_B, "instrument": "fund"})["id"]
        for hid in (a, b):
            p.ok("POST", f"/api/investments/{brk}/trades", {"kind": "buy", "holding_id": hid, "quantity": 10, "price": 100, "date": days(-3)})
        p.ok("POST", f"/api/investments/{brk}/trades", {"kind": "dividend", "holding_id": b, "amount": 1000, "date": days(-2)})
        self.status(p.post(f"/api/investments/{brk}/holdings", {"ticker": "BAD", "isin": "IE00B4L5Y984"}), 400)
        self.status(p.put(f"/api/holdings/{a}", {"ticker": "LTA", "name": "Invesco A", "asset_class": "azioni", "ter": 9}), 400)
        # switched off: nothing is sent anywhere
        self.fake({})
        self.status(p.post("/api/portfolio/refresh", {}), 409)
        self.assertEqual(self.calls, [])
        p.ok("PUT", "/api/portfolio/online", {"on": True})
        one = lambda n1, n2: json.dumps({"holdings": [{"name": n1, "isin": "US0000000001", "weight": 50, "currency": "USD"},  # noqa: E731
                                                      {"name": n2, "isin": "FR0000000002", "weight": 50, "currency": "EUR"}]}).encode()
        self.fake({f"shareclasses/{self.ISIN_A}": one("ALPHA", "BETA"), f"shareclasses/{self.ISIN_B}": one("ALPHA", "BETA")})
        rep = p.ok("POST", "/api/portfolio/refresh", {})["report"]
        self.assertEqual([r["status"] for r in rep], ["ok", "ok"])
        self.assertTrue(all("ishares" in u or "invesco" in u or "dws" in u or "amundi" in u or "ssga" in u or "vanguard" in u
                            for u in self.calls))
        d = p.ok("GET", "/api/portfolio/composition")
        self.assertEqual(d["total"], 200000 + 300000 + 1000)  # two securities, broker cash (incl. the dividend)
        self.assertEqual({x["key"]: x["value"] for x in d["currencies"]}, {"USD": 100000, "EUR": 100000 + 301000})
        self.assertEqual(d["overlaps"][0]["overlap"], 100.0)  # identical funds
        self.assertEqual(d["top_holdings"][0]["funds"], ["Invesco A", "Invesco B"])  # the same company through two funds
        # Invesco gives no countries: reported, not guessed; the only "country" known is the broker cash (2.6.2)
        self.assertAlmostEqual(d["coverage"]["country"], 301000 / d["total"])
        self.assertEqual([x["key"] for x in d["countries"]], ["cash"])
        self.assertTrue(any(m["reason"] == "partial" for m in d["missing"]))
        costs = p.ok("GET", "/api/portfolio/costs")
        self.assertEqual((costs["yearly"], costs["missing"]), (200, ["Invesco B"]))  # 0,20% of 100.000 cents
        self.assertAlmostEqual(costs["weighted_ter"], 0.2)
        # TER and ISIN typed in the analysis page (inline), with the same checks as the security window
        p.ok("PUT", f"/api/holdings/{b}/details", {"ter": "0,10"})
        self.assertEqual(p.ok("GET", "/api/portfolio/costs")["missing"], [])
        self.status(p.put(f"/api/holdings/{b}/details", {"ter": 7}), 400)
        self.status(p.put(f"/api/holdings/{b}/details", {"isin": "IE00B4L5Y984"}), 400)
        self.status(p.put("/api/holdings/999999/details", {"ter": 1}), 404)
        # diversification: two identical funds of two companies → 2 effective companies, low level
        dv = d["diversification"]
        self.assertEqual((dv["companies"], dv["effective"], dv["level"]), (2, 2.0, "low"))
        self.assertAlmostEqual(dv["top10"], 1)
        # correlation: needs 12 months of prices; securities without them are listed apart
        cor = p.ok("GET", "/api/portfolio/correlation")
        self.assertEqual((cor["securities"], sorted(cor["without_history"])), ([], ["Invesco A", "Invesco B"]))
        db = dbm.connect()
        for i in range(14):  # 14 month-end prices = 13 monthly returns; B is always twice A: correlation 1
            m = f"2024-{i + 1:02d}" if i < 12 else f"2025-{i - 11:02d}"
            db.execute("INSERT INTO price_history(holding_id, month, price_eur) VALUES (?,?,?)", (a, m, 100 + i * (1 + i % 3)))
            db.execute("INSERT INTO price_history(holding_id, month, price_eur) VALUES (?,?,?)", (b, m, 200 + 2 * i * (1 + i % 3)))
        db.commit(); db.close()
        cor = p.ok("GET", "/api/portfolio/correlation")
        self.assertEqual((len(cor["securities"]), cor["months"], cor["without_history"]), (2, 13, []))
        self.assertAlmostEqual(cor["matrix"][0][1], 1.0)
        self.assertAlmostEqual(cor["average"], 1.0)
        audit = [x["action"] for x in c.ok("GET", "/api/audit")["items"]]
        self.assertIn("Security edited", audit)
        self.assertIn("Fund compositions downloaded", audit)
        self.assertIn("Download of fund compositions changed", audit)
        p.ok("PUT", "/api/portfolio/online", {"on": False})

    def test_diversification_score_rules(self):
        """Score 1..10 from the standard measures (HHI, UCITS 5/10/40, top 10, similarity to the world, sector HHI,
        asset classes, correlation); a criterion that cannot be measured is left out, never counted as zero."""
        from homecoin import funds, portfolio
        world = funds.WORLD
        tot = sum(world.values())
        secs = ["Information Technology", "Financials", "Industrials", "Consumer Discretionary", "Health Care",
                "Communication Services", "Consumer Staples", "Energy", "Materials", "Utilities", "Real Estate"]
        # a world-like portfolio: 400 equal companies, countries as the world market, sectors evenly spread
        under = {f"c{i}": {"name": f"C{i}", "equity": 1.0} for i in range(400)}
        eq_country = {c: v / tot * 400 for c, v in world.items()}
        sectors = {s: 400 / 11 for s in secs}
        d = portfolio._diversification(under, eq_country, sectors, 400, {"azioni": 60, "obbligazioni": 40}, 0.3)
        self.assertEqual((d["score"], d["level"], d["max_score"]), (10, "high", 10))
        self.assertAlmostEqual(d["similarity"], 1, places=6)
        self.assertAlmostEqual(d["world_coverage"], 1, places=1)  # countries under 0.1% are not "held"
        self.assertEqual(sum(c["max"] for c in d["criteria"]), 10)
        self.assertAlmostEqual(sum(r["portfolio"] for r in d["regions"]), 100, places=6)  # areas of the shares add up
        # the same world fund alone (one asset class, no correlation with one security): 8 of 9 points → 9 (the guide says so)
        self.assertEqual(portfolio._diversification(under, eq_country, sectors, 400, {"azioni": 100}, None)["score"], 9)
        # concentrated: three US tech companies, shares only, no correlation → low; correlation left out (9 points)
        under = {"a": {"name": "A", "equity": 50}, "b": {"name": "B", "equity": 30}, "c": {"name": "C", "equity": 20}}
        d = portfolio._diversification(under, {"US": 100}, {"Information Technology": 100}, 100, {"azioni": 100}, None)
        crit = {c["key"]: c for c in d["criteria"]}
        self.assertFalse(crit["correlation"]["available"])
        self.assertEqual(crit["issuer"]["points"], 0)  # 50% in one company: far beyond the 10% UCITS limit
        self.assertEqual(crit["countries"]["points"], 1)  # US only = about 64% similar to the world: half points
        self.assertEqual(sum(c["points"] for c in d["criteria"]), 1)
        self.assertEqual((d["score"], d["level"]), (1, "low"))  # 1 of 9 points → 1, never 0
        self.assertAlmostEqual(d["effective"], round(1 / (0.25 + 0.09 + 0.04), 1))
        # UCITS 5/10/40: 9 companies at 6% (54% above 5%) breaks the 40% limit even though none is above 10%
        under = {f"x{i}": {"name": f"X{i}", "equity": 6} for i in range(9)}
        under.update({f"y{i}": {"name": f"Y{i}", "equity": 1} for i in range(46)})
        d = portfolio._diversification(under, {"US": 100}, {}, 100, {}, None)
        crit = {c["key"]: c for c in d["criteria"]}
        self.assertEqual(crit["issuer"]["points"], 0)
        self.assertAlmostEqual(crit["issuer"]["extra"], 0.54)
        self.assertFalse(crit["sectors"]["available"])
        self.assertFalse(crit["classes"]["available"])
        self.assertIsNone(portfolio._diversification({}, {}, {}, 0))  # nothing known: no score at all

    def test_composition_every_asset_class(self):
        """A mixed portfolio (equity fund, bond fund with a supranational issuer, money market, gold without composition,
        a single stock without ISIN, broker cash, a pension fund valued as a whole): every weight adds up to 100% of its
        known part, what is not known is listed with its reason, values add up to the total."""
        from homecoin import funds
        c = self.c
        p = c.as_space(c.new_space("Mixed"))
        cash = p.account("MX cash", initial=10000000)
        brk = p.account("MX broker", "investimenti")
        pen = p.account("MX pension", "investimenti")
        p.tx("transfer", 5000000, cash, to_account_id=brk)
        p.ok("POST", f"/api/investments/{pen}/valuations", {"date": days(-1), "value": 300000})
        isin = lambda s: s + funds.isin_check_digit(s)  # noqa: E731
        spec = [("EQ", "azioni", isin("IE00TESTEQ0"), 1000000), ("BD", "obbligazioni", isin("IE00TESTBD0"), 500000),
                ("MM", "monetario", isin("IE00TESTMM0"), 300000), ("GLD", "materie prime", isin("IE00TESTGL0"), 200000),
                ("STK", "azioni", "", 100000)]
        ids = {}
        for tic, cls, code, value in spec:
            ids[tic] = p.ok("POST", f"/api/investments/{brk}/holdings", {"ticker": tic, "name": f"Test {tic}", "asset_class": cls,
                                                                        "isin": code, "instrument": "fund"})["id"]
            p.ok("POST", f"/api/investments/{brk}/trades", {"kind": "buy", "holding_id": ids[tic], "quantity": 10,
                                                            "price": value / 1000, "date": days(-3)})
        eq = [{"name": f"Co {i}", "isin": isin(f"US{i:09d}"), "weight": w, "country": cc, "sector": s, "currency": cur, "asset": "Equity"}
              for i, (w, cc, s, cur) in enumerate([(40, "US", "Information Technology", "USD"), (30, "JP", "Industrials", "JPY"),
                                                    (20, "DE", "Financials", "EUR"), (10, "CN", "Energy", "HKD")])]
        bd = [{"name": "EIB 2030", "isin": "", "weight": 25, "country": "XS", "sector": "", "currency": "EUR", "asset": "Fixed Income"},
              {"name": "Bund 2031", "isin": "", "weight": 75, "country": "DE", "sector": "", "currency": "EUR", "asset": "Fixed Income"}]
        mm = [{"name": "Deposits", "isin": "", "weight": 100, "country": "", "sector": "Cash and other", "currency": "EUR", "asset": "Cash"}]
        db = dbm.connect()
        for tic, rows in (("EQ", eq), ("BD", bd), ("MM", mm)):
            db.execute("INSERT INTO fund_data(isin, source, issuer, fund_name, currency, as_of, fetched_at, holdings) "
                       "VALUES (?, 'issuer', 'Test', ?, 'EUR', ?, ?, ?)",
                       (dict((t, s) for t, _, s, _ in spec)[tic], tic, days(-2), days(0), json.dumps(rows)))
        db.commit(); db.close()
        d = p.ok("GET", "/api/portfolio/composition")
        broker_cash = 5000000 - 2100000
        self.assertEqual(d["total"], 2100000 + broker_cash + 300000)
        self.assertEqual(sum(x["value"] for x in d["asset_classes"]), d["total"])
        self.assertAlmostEqual(sum(x["share"] for x in d["asset_classes"]), 1)
        for dim in ("regions", "countries", "markets", "sectors", "currencies"):
            self.assertAlmostEqual(sum(x["share"] for x in d[dim]), 1, msg=dim)  # weights of the known part
        regions = {x["key"]: x["value"] for x in d["regions"]}
        self.assertEqual(regions["Other"], 125000)  # the supranational bond: an area "Other", no country
        self.assertNotIn("XS", {x["key"] for x in d["countries"]})
        self.assertEqual({x["key"] for x in d["sectors"]}, {"Information Technology", "Industrials", "Financials", "Energy"})
        self.assertAlmostEqual(d["coverage"]["sector"], 1000000 / 1100000)  # sectors of the shares; the stock has none
        self.assertEqual({x["key"]: x["value"] for x in d["markets"]}["Emerging"], 100000)  # China
        currencies = {x["key"]: x["value"] for x in d["currencies"]}
        self.assertEqual(currencies["EUR"], 200000 + 500000 + 300000 + broker_cash)  # DE shares, bonds, money market, cash
        reasons = {x["name"]: x["reason"] for x in d["missing"]}
        self.assertEqual(reasons["Test GLD"], "not_loaded")
        self.assertEqual(reasons["Test STK"], "no_isin")
        self.assertEqual(reasons["MX pension"], "whole")
        # broker cash is known (2.6.2): its own "cash" line in countries, areas and markets, never under "What is not known"
        self.assertFalse(any(r == "cash" for r in reasons.values()))
        for dim in ("countries", "regions", "markets"):
            self.assertEqual({x["key"]: x["value"] for x in d[dim]}.get("cash"), broker_cash, msg=dim)
        # nothing listed with a weight that would read 0.00%
        for dim in ("regions", "countries", "markets", "sectors", "currencies"):
            self.assertTrue(all(x["value"] > 0 and x["share"] >= 0.00005 for x in d[dim]), msg=dim)
        self.assertLessEqual(len(d["top_holdings"]), 20)
        self.assertEqual([x["value"] for x in d["top_holdings"]], sorted((x["value"] for x in d["top_holdings"]), reverse=True))
        self.assertEqual(d["top_holdings"][0]["name"], "Co 0")
        dv = d["diversification"]
        self.assertTrue(1 <= dv["score"] <= 10)
        crit = {c["key"]: c for c in dv["criteria"]}
        self.assertEqual(crit["classes"]["value"], 3)  # shares, bonds, money market at 10% or more; gold 9.5%: not counted
        self.assertEqual(crit["issuer"]["points"], 0)  # 40% in one company
        self.assertAlmostEqual(dv["known_share"], 1000000 / 1100000)
        # the TER: a stock with 0, a bond fund with 0,07: weighted average and yearly cost in cents
        p.ok("PUT", f"/api/holdings/{ids['STK']}/details", {"ter": 0})
        p.ok("PUT", f"/api/holdings/{ids['BD']}/details", {"ter": "0,07"})
        costs = p.ok("GET", "/api/portfolio/costs")
        self.assertEqual(costs["yearly"], 350)  # 0,07% of 500.000 cents; the stock costs nothing
        self.assertAlmostEqual(costs["weighted_ter"], 0.07 * 500000 / 600000)
        self.assertEqual(sorted(costs["missing"]), ["Test EQ", "Test GLD", "Test MM"])
        self.status(p.put(f"/api/holdings/{ids['BD']}/details", {"ter": "abc"}), 400)
        self.status(p.put(f"/api/holdings/{ids['BD']}/details", {"ter": True}), 400)
        self.status(p.put(f"/api/holdings/{ids['BD']}/details", {"ter": -0.1}), 400)
        # the ISIN typed for the stock: valid only with its check digit, and it is then "not loaded" (no guess)
        self.status(p.put(f"/api/holdings/{ids['STK']}/details", {"isin": "US0378331006"}), 400)
        p.ok("PUT", f"/api/holdings/{ids['STK']}/details", {"isin": "us0378331005"})
        d = p.ok("GET", "/api/portfolio/composition")
        self.assertEqual({x["name"]: x["reason"] for x in d["missing"]}["Test STK"], "not_loaded")
        # another space cannot touch these securities
        other = c.as_space(c.new_space("Other MX"))
        self.status(other.put(f"/api/holdings/{ids['BD']}/details", {"ter": 1}), 400, 404)
        # accounts analyzed: the bar lists the investment accounts; every tool follows the choice
        accs = {a["name"]: a for a in p.ok("GET", "/api/portfolio/accounts")["accounts"]}
        self.assertEqual(set(accs), {"MX broker", "MX pension"})
        self.assertEqual(accs["MX pension"]["value"], 300000)
        only = p.ok("GET", f"/api/portfolio/composition?accounts={brk}")
        self.assertEqual(only["total"], 2100000 + broker_cash)
        self.assertNotIn("MX pension", {x["name"] for x in only["missing"]})
        self.assertEqual(p.ok("GET", f"/api/portfolio/composition?accounts={pen}")["total"], 300000)
        self.assertEqual(p.ok("GET", f"/api/portfolio/costs?accounts={pen}")["items"], [])
        self.assertEqual(p.ok("GET", f"/api/portfolio/correlation?accounts={pen}")["securities"], [])
        self.assertEqual(p.ok("GET", "/api/portfolio/composition?accounts=999999")["total"], 0)  # not of this space: nothing
        self.assertEqual(other.ok("GET", f"/api/portfolio/composition?accounts={brk}")["total"], 0)
        self.status(p.get("/api/portfolio/composition?accounts=abc"), 400)
        # by account: one row per account, weights of the analyzed total, the score of each account alone
        rows = {r["name"]: r for r in p.ok("GET", "/api/portfolio/composition?by_account=1")["by_account"]}
        self.assertAlmostEqual(sum(r["share"] for r in rows.values()), 1)
        self.assertEqual(rows["MX pension"]["main_class"], "non specificato")
        self.assertIsNone(rows["MX pension"]["score"])  # nothing known inside: no score, never a made-up one
        self.assertTrue(1 <= rows["MX broker"]["score"] <= 10)
        self.assertEqual(p.ok("GET", "/api/portfolio/composition")["by_account"], [])  # only when asked

    def test_reopen_link_only_starts_homecoin(self):
        """homecoin:// (Reopen HomeCoin after closing it): HKCU only, a fixed command that never gets the link's text,
        not in the demo."""
        import importlib.util
        import os
        import sys
        import types
        spec = importlib.util.spec_from_file_location("hc_run", h.PROJECT / "run.py")
        run = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(run)
        written = []
        fake = types.SimpleNamespace(HKEY_CURRENT_USER="HKCU", REG_SZ=1,
                                     SetValueEx=lambda k, name, _, kind, value: written.append((name, value)))

        class Key:
            def __init__(self, root, key):
                written.append(("key", f"{root}\\{key}"))

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False
        fake.CreateKey = Key
        saved_platform, saved_mod, saved_demo = sys.platform, sys.modules.get("winreg"), os.environ.pop("HOMECOIN_DEMO", None)
        sys.modules["winreg"] = fake
        try:
            sys.platform = "win32"
            run.register_link(8765)
            keys = [v for n, v in written if n == "key"]
            self.assertTrue(all(k.startswith("HKCU\\Software\\Classes\\homecoin") for k in keys))
            command = [v for n, v in written if n == ""][-1]
            self.assertIn("run.py", command)
            self.assertIn("--no-browser", command)
            self.assertNotIn("%1", command)  # the text after homecoin:// never reaches HomeCoin
            self.assertNotIn("--port", command)
            written.clear()
            run.register_link(8799)
            self.assertIn("--port 8799", [v for n, v in written if n == ""][-1])
            written.clear()
            os.environ["HOMECOIN_DEMO"] = "1"
            run.register_link(8766)
            self.assertEqual(written, [])  # the demo never registers anything
        finally:
            sys.platform = saved_platform
            os.environ.pop("HOMECOIN_DEMO", None)
            if saved_demo is not None:
                os.environ["HOMECOIN_DEMO"] = saved_demo
            if saved_mod is not None:
                sys.modules["winreg"] = saved_mod
            else:
                sys.modules.pop("winreg", None)

    def test_correlation_needs_consecutive_months(self):
        from homecoin import portfolio
        self.assertEqual(portfolio._next_month("2025-12"), "2026-01")
        self.assertEqual(portfolio._next_month("2026-01"), "2026-02")

    def test_time_weighted_return_and_drawdown(self):
        from homecoin import portfolio
        series = [{"month": "2026-01", "invested": 1000, "value": 1000}, {"month": "2026-02", "invested": 2000, "value": 2100},
                  {"month": "2026-03", "invested": 2000, "value": 1890}]
        r = portfolio.monthly_returns(series)
        self.assertAlmostEqual(r[0]["r"], 0.10)   # +1000 put in is not performance: (2100 − 1000) / 1000 − 1
        self.assertAlmostEqual(r[1]["r"], -0.10)
        self.assertAlmostEqual(portfolio.max_drawdown([x["r"] for x in r]), -0.10)
        self.status(self.c.get("/api/portfolio/benchmark?ticker=bad%20ticker!"), 400)


# ===================================================================== insights (2.6.0)

class Insights(Base):
    """Recurring items that cost more than before (signal only), unusual spending of a month, the year in brief."""

    def test_recurring_price_increase_is_only_a_signal(self):
        c = self.c
        p = c.as_space(c.new_space("Rises"))
        acc = p.account("Rise current", initial=1000000)
        cat = p.category("Rise bills")
        mk = lambda name, **x: p.ok("POST", "/api/recurring", {"name": name, "kind": "expense", "amount": 3000, "account_id": acc,  # noqa: E731
                                                              "category_id": cat, "frequency": "monthly", "start_date": days(20), **x})["id"]
        plain, steady, variable = mk("Rise internet"), mk("Rise phone"), mk("Rise water", expected=1, match_text="water")
        db = dbm.connect()
        for rid, amounts in ((plain, [3000, 3000, 2990, 3290]), (steady, [3000, 3010, 2990, 3020]), (variable, [3000, 2900, 3100, 4500])):
            for i, a in enumerate(amounts):  # oldest first, one a month
                db.execute("INSERT INTO transactions(date, amount, kind, account_id, category_id, description, recurring_id) "
                           "VALUES (?,?,?,?,?,?,?)", (days(-30 * (len(amounts) - i)), a, "expense", acc, cat, "bill", rid))
        db.commit(); db.close()
        items = {r["name"]: r for r in p.ok("GET", "/api/recurring")}
        inc = items["Rise internet"]["increase"]
        self.assertEqual((inc["before"], inc["now"], inc["per_year"]), (3000, 3290, 290 * 12))
        self.assertAlmostEqual(inc["pct"], 290 / 3000)
        self.assertIsNone(items["Rise phone"]["increase"])  # +0.7%: not an increase
        self.assertIsNone(items["Rise water"]["increase"])  # variable by nature: never flagged
        self.assertEqual(items["Rise internet"]["amount"], 3000)  # the item itself is never changed

    def test_unusual_spending_of_a_month(self):
        c = self.c
        p = c.as_space(c.new_space("Unusual"))
        acc = p.account("Unusual current", initial=10000000)
        home, food = p.category("Unusual home"), p.category("Unusual food")
        first = dt.date.today().replace(day=1)
        for back in range(1, 7):  # six normal months: 100 a month at home, 300 of food in 6 shopping trips
            m = first
            for _ in range(back):
                m = (m - dt.timedelta(days=1)).replace(day=1)
            p.tx("expense", 10000, acc, date=m.replace(day=5).isoformat(), category_id=home, description="Small fix")
            for k in range(6):
                p.tx("expense", 5000, acc, date=m.replace(day=3 + k).isoformat(), category_id=food, description="Market")
        today = dt.date.today()
        p.tx("expense", 90000, acc, date=today.isoformat(), category_id=home, description="New sofa")
        p.tx("expense", 5000, acc, date=today.isoformat(), category_id=food, description="Market")
        p.tx("expense", 70000, acc, date=today.isoformat(), description="Not categorized yet")
        u = p.ok("GET", "/api/insights/unusual")
        self.assertEqual(u["history_months"], 6)
        self.assertEqual([x["name"] for x in u["categories"]], ["Unusual home"])
        self.assertEqual((u["categories"][0]["average"], u["categories"][0]["extra"]), (10000, 80000))
        self.assertEqual([x["description"] for x in u["transactions"]], ["New sofa"])
        self.assertEqual(u["transactions"][0]["usual"], 10000)
        last = (first - dt.timedelta(days=1)).isoformat()[:7]
        self.assertEqual(p.ok("GET", f"/api/insights/unusual?month={last}")["categories"], [])  # a normal month
        self.status(p.get("/api/insights/unusual?month=2026-13"), 400)
        empty = c.as_space(c.new_space("Unusual empty"))
        self.assertEqual(empty.ok("GET", "/api/insights/unusual")["history_months"], 0)

    def test_year_in_brief_matches_the_monthly_balance(self):
        from homecoin import tools
        c = self.c
        p = c.as_space(c.new_space("Brief"))
        acc = p.account("Brief current", initial=500000)
        cat, sal = p.category("Brief shop"), p.category("Brief salary", "income")
        today = dt.date.today()
        for back in range(0, 15):
            m = today.replace(day=1)
            for _ in range(back):
                m = (m - dt.timedelta(days=1)).replace(day=1)
            p.tx("income", 200000, acc, date=m.replace(day=1).isoformat(), category_id=sal, description="Salary")
            p.tx("expense", 120000 + back * 1000, acc, date=m.replace(day=2).isoformat(), category_id=cat, description="Shop")
        b = p.ok("GET", f"/api/report/year?year={today.year}")
        rows = [r for r in tools.savings(dbm.connect(), p.space, 40)["months"] if r["month"].startswith(f"{today.year}-")]
        self.assertEqual(b["current"]["saved"], sum(r["saved"] for r in rows))
        self.assertEqual(b["current"]["months"], today.month)
        self.assertTrue(b["partial"])
        self.assertEqual(b["compared_months"], today.month)
        # the same months only (January to this month) of the year before; the data starts 14 months ago
        self.assertEqual(b["previous"]["months"], min(today.month, 15 - today.month - (1 if today.month < 12 else 0)))
        self.assertEqual(b["categories"][0]["name"], "Brief shop")
        self.assertIsNotNone(b["net_worth_end"])
        self.status(p.get(f"/api/report/year?year={today.year + 1}"), 400)
        self.status(p.get("/api/report/year?year=1800"), 400)


# ===================================================================== languages (2.0.0)

class Languages(Base):
    """Interface languages, fixed category codes, imports and exports in every language."""

    def tearDown(self):
        from homecoin import i18n
        try:
            self.c.req("PUT", "/api/auth/language", json={"language": "en"})
        finally:
            i18n.set_language("en")
        super().tearDown()

    def set_lang(self, code):
        self.c.ok("PUT", "/api/auth/language", {"language": code})

    def test_translation_files_complete(self):
        import sys
        sys.path.insert(0, str(h.PROJECT.parent / "dev" / "scripts"))
        try:
            import i18n_keys
        except ImportError:  # packaged copy without the dev tools: checked on the repository
            self.skipTest("dev/scripts not available")
        from homecoin import i18n
        keys = i18n_keys.keys(h.PROJECT)
        self.assertGreater(len(keys), 1500)
        for code in i18n.LANGUAGES:
            if code == "en":
                continue
            self.assertEqual(i18n_keys.check(h.PROJECT, code), [], code)

    def test_documents_list_every_language_and_currency(self):
        # README, CONTRIBUTING, CLAUDE.md, the Translation template and the version lines follow the program
        import subprocess
        import sys
        script = h.PROJECT.parent / "dev" / "scripts" / "docs_check.py"
        if not script.exists():
            self.skipTest("dev/scripts not available")
        r = subprocess.run([sys.executable, str(script), str(h.PROJECT)], capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_language_setting_and_messages(self):
        c = self.c
        from homecoin import i18n
        self.status(c.put("/api/auth/language", {"language": "xx"}), 400)
        self.status(c.put("/api/auth/language", {"language": ["it"]}), 400)
        self.set_lang("it")
        self.assertEqual(c.ok("GET", "/api/auth/status")["language"], "it")
        self.assertEqual(security.read_keystore()["language"], "it")  # readable before sign-in
        js = c.get("/i18n.js").get_data(as_text=True)
        self.assertIn('"lang": "it"', js)
        self.assertIn('"Transactions": "Movimenti"', js)
        self.assertNotIn("</script", js.lower())
        r = c.put("/api/settings/currency", {"currency": "XYZ", "confirm": True})
        self.assertEqual(self.status(r, 400)["error"], "Valuta non valida")
        r = c.post("/api/recurring", {"name": "x"})
        self.assertIn("non valido", self.status(r, 400)["error"])
        self.assertEqual(c.ok("GET", "/api/audit")["items"][0]["action"], "Interface language changed")  # stored in English
        self.assertEqual(i18n.t("Invalid currency", "fr"), "Devise non valide")
        self.assertEqual(i18n.tn("{n} account", "{n} accounts", 0, "fr"), "0 compte")  # French: singular for 0
        self.assertEqual(i18n.tn("{n} account", "{n} accounts", 0, "it"), "0 conti")
        self.assertEqual(i18n.best_match("pt-PT,pt;q=0.9"), "pt-BR")
        self.assertEqual(i18n.best_match("de-CH,de;q=0.9,en;q=0.8"), "de")
        self.assertEqual(i18n.best_match("ja-JP"), "ja")
        self.assertEqual(i18n.best_match("pl-PL,pl;q=0.9"), "pl")
        self.assertEqual(i18n.best_match("nl-BE"), "nl")
        self.assertEqual(i18n.best_match("ru-RU"), "en")      # not offered: English
        self.assertEqual(i18n.best_match("zh-HK"), "zh-TW")   # Hong Kong reads Traditional Chinese
        self.assertEqual(i18n.best_match("ko-KR"), "ko")

    def test_new_space_in_the_language(self):
        c = self.c
        self.set_lang("es")
        pid = c.new_space("Espacio ES")
        cats = {x["code"]: x["name"] for x in c.as_space(pid).meta()["categories"]}
        self.assertEqual(cats["groceries"], "Supermercado")
        self.assertEqual(cats["salary"], "Sueldo")
        self.set_lang("de")
        pid = c.new_space("", "family")
        m = c.as_space(pid).meta()
        self.assertEqual(m["portfolio"]["name"], "Familie")
        self.assertEqual({x["code"]: x["name"] for x in m["categories"]}["contributions"], "Beiträge zum Haushalt")
        self.set_lang("en")  # changing language never renames existing categories
        self.assertEqual({x["code"]: x["name"] for x in c.as_space(pid).meta()["categories"]}["mortgage"], "Kredite & Darlehen")

    def test_system_categories_by_code(self):
        c = self.c
        p = c.as_space(c.new_space("Codes"))
        acc = p.account("Codes inv", "investimenti")
        cid = p.category("Ajuste de saldo", "income")  # a system name in another language gets the code
        self.assertEqual({x["id"]: x["code"] for x in p.meta()["categories"]}[cid], "balance_adjustment")
        self.status(p.put(f"/api/categories/{cid}", {"name": "Renamed", "kind": "income"}), 409)
        self.status(p.delete(f"/api/categories/{cid}"), 409)
        other = p.category("Autres placements (exclus)", "expense")
        p.tx("income", 5000, acc, category_id=cid, excluded=True)  # system rows come excluded: neither income nor invested
        p.tx("expense", 7000, acc, category_id=other, excluded=True)  # trades on securities not imported: invested
        month = p.ok("GET", "/api/tools/savings?months=1")["savings"]["months"][-1]
        self.assertEqual((month["income"], month["invested"]), (0, 7000))
        # an older database: the codes are given back from the names (any language, also the Italian of 1.x)
        conn = dbm.connect()
        try:
            conn.execute("UPDATE categories SET code = NULL WHERE portfolio_id = ?", (p.space,))
            conn.execute("UPDATE categories SET name = 'Rettifica saldo' WHERE id = ?", (cid,))
            dbm.assign_category_codes(conn)
            codes = dict(conn.execute("SELECT name, code FROM categories WHERE portfolio_id = ?", (p.space,)).fetchall())
        finally:
            conn.commit()
            conn.close()
        self.assertEqual(codes["Rettifica saldo"], "balance_adjustment")
        self.assertEqual(codes["Autres placements (exclus)"], "other_investments")
        self.assertEqual(codes["Groceries"], "groceries")

    def test_import_headers_in_every_language(self):
        c = self.c
        a = c.account("Lang imp acc")
        d = days(-3)
        dd = f"{d[8:10]}/{d[5:7]}/{d[:4]}"
        for head, amount in [("Buchungstag;Verwendungszweck;Betrag;Währung", "-12,50"),
                             ("Fecha operación;Concepto;Importe;Divisa", "-12,50"),
                             ("Date d'opération;Libellé;Montant;Devise", "-12,50"),
                             ("Data do lançamento;Histórico;Valor;Moeda", "-12,50"),
                             ("DESCRIPCION;FECHA;IMPORTE", None)]:
            if amount is None:
                data = f"{head}\nTienda;{dd};-12,50\n".encode("utf-8")
            else:
                data = f"{head}\n{dd};Shop test;{amount};EUR\n".encode("utf-8")
            up = self.status(c.req("POST", "/api/import/upload", data={"file": (io.BytesIO(data), "s.csv")},
                                   content_type="multipart/form-data"), 200)
            m = up["mapping"]
            self.assertIsNotNone(m["date"], head)
            self.assertIsNotNone(m["amount"], head)
            an = c.ok("POST", "/api/import/analyze", {"token": up["token"], "account_id": a, "mapping": m,
                                                       "date_order": up["date_order"]})
            self.assertEqual((an["rows"][0]["amount"], an["rows"][0]["date"]), (1250, d), head)

    def test_export_in_the_language(self):
        import openpyxl
        c = self.c
        a = c.account("Lang exp acc")
        c.tx("expense", 100, a)
        self.set_lang("de")
        ws = openpyxl.load_workbook(io.BytesIO(c.get(f"/api/export/transactions?format=xlsx&account_id={a}").data)).active
        self.assertEqual((ws.title, ws.cell(1, 1).value, ws.cell(2, 2).value), ("Buchungen", "Datum", "Ausgabe"))
        text = c.get(f"/api/export/transactions?account_id={a}").get_data(as_text=True)
        self.assertIn("Datum;Typ;Beschreibung", text)
        wb = openpyxl.load_workbook(io.BytesIO(c.get("/api/export/report?from=1990-01-01&to=" + days(0)).data))
        self.assertEqual(wb.sheetnames, ["Ausgaben", "Einnahmen", "Übersicht"])

    def test_export_then_import_in_every_language(self):
        # a CSV exported in any language is read back by the import: same date, amount and description
        from homecoin import i18n
        c = self.c
        a = c.account("Roundtrip acc")
        c.tx("expense", 4321, a, date=days(-2), description="Roundtrip shop")
        for lang in i18n.LANGUAGES:
            self.set_lang(lang)
            data = c.get(f"/api/export/transactions?account_id={a}").data
            up = self.status(c.req("POST", "/api/import/upload", data={"file": (io.BytesIO(data), "x.csv")},
                                   content_type="multipart/form-data"), 200)
            m = up["mapping"]
            row = c.ok("POST", "/api/import/analyze", {"token": up["token"], "account_id": a, "mapping": m,
                                                        "date_order": up["date_order"]})["rows"][0]
            self.assertEqual((row["date"], row["amount"], row["kind"], row["description"]),
                             (days(-2), 4321, "expense", "Roundtrip shop"), lang)

    def test_fair_split_contributions_in_another_language(self):
        # the contributions category is found by its code: "Contributi alla casa", "Beiträge zum Haushalt"…
        c = self.c
        for lang in ("it", "de", "pl", "ja"):
            self.set_lang(lang)
            p = c.as_space(c.new_space(f"Split {lang}", "family"))
            main = p.account(f"Joint {lang}")
            st = p.ok("PUT", "/api/split", {"people": [{"name": "Alex", "income": 200000, "keyword": "alex"}]})
            pid = st["people"][0]["id"]
            r = p.ok("POST", "/api/split/apply", {"deposits": [{"person_id": pid, "account_id": main, "amount": 50000}]})
            self.assertEqual(r["created"], 1, lang)
            rec = next(x for x in p.ok("GET", "/api/recurring") if x["account_id"] == main)
            cats = {x["id"]: x["code"] for x in p.meta()["categories"]}
            self.assertEqual(cats[rec["category_id"]], "contributions", lang)

    def test_investment_plan_note_in_any_language(self):
        from homecoin import i18n, tools
        c = self.c
        p = c.as_space(c.new_space("Plan lang"))
        b = p.account("Plan lang broker", "investimenti")
        hid = p.ok("POST", f"/api/investments/{b}/holdings", {"ticker": "PLANX", "asset_class": "azioni"})["id"]
        conn = dbm.connect()
        try:
            for lang in ("fr", "de", "it", "pl", "nl", "ja"):
                note = i18n.t("Automatic purchase «{name}» · {estimated} {price}: replace it with the real one", lang,
                              name="X", estimated=i18n.t("estimated price", lang), price="1.0000 €")
                conn.execute("INSERT INTO trades(account_id, holding_id, date, kind, quantity, price, amount, fees, notes, "
                             "source) VALUES (?,?,?, 'buy', 1, 1, -100, 0, ?, 'recurring')", (b, hid, days(-60), note))
            conn.commit()
            self.assertEqual(len(tools.pac_unverified(conn, p.space)), 6)
        finally:
            conn.close()

    def test_plural_rules(self):
        # CLDR plural categories, server and the same rules in app.js (pluralCategory)
        from homecoin import i18n
        cat = i18n.plural_category
        self.assertEqual([cat(n, "en") for n in (0, 1, 2, 1.5)], ["other", "one", "other", "other"])
        self.assertEqual([cat(n, "fr") for n in (0, 1, 1.5, 2)], ["one", "one", "one", "other"])
        self.assertEqual([cat(n, "pl") for n in (1, 2, 4, 5, 12, 14, 21, 22, 25, 102, 112, 1.5)],
                         ["one", "few", "few", "many", "many", "many", "many", "few", "many", "few", "many", "other"])
        self.assertEqual({cat(n, "ja") for n in (0, 1, 2)}, {"other"})
        js = (h.PROJECT / "static" / "js" / "app.js").read_text(encoding="utf-8")
        for rule in ("'none'", "'zero_one'", "'pl'", "[12, 13, 14]"):
            self.assertIn(rule, js)
        # Polish: three different forms; Japanese: one form, also for 1
        forms = {i18n.tn("{n} transaction", "{n} transactions", n, "pl") for n in (1, 2, 5)}
        self.assertEqual(len(forms), 3, forms)
        self.assertEqual(i18n.tn("{n} transaction", "{n} transactions", 22, "pl"),
                         i18n.tn("{n} transaction", "{n} transactions", 2, "pl").replace("2", "22"))
        self.assertIn("1", i18n.tn("{n} transaction", "{n} transactions", 1, "ja"))
        same = i18n.tn("{n} selected", "{n} selected", 1, "pl")  # singular and plural share the English text
        self.assertNotEqual(same, i18n.tn("{n} selected", "{n} selected", 5, "pl"))
        for lang in i18n.LANGUAGES:  # never a raw object or a missing placeholder
            for n in (0, 1, 2, 5, 1.5):
                out = i18n.tn("{n} transaction", "{n} transactions", n, lang)
                self.assertIsInstance(out, str)
                self.assertNotIn("{", out, (lang, n))

    def test_language_files_and_currencies_to_the_browser(self):
        from homecoin import i18n
        self.assertEqual(set(i18n.LANGUAGES), {"en", "es", "pt-BR", "de", "fr", "it", "pl", "nl", "ja", "zh-TW", "ko"})
        self.assertEqual(list(i18n.LANGUAGES)[0], "de")  # alphabetical by the language's own name
        self.set_lang("pl")
        js = self.c.get("/i18n.js").get_data(as_text=True)
        data = json.loads(js[js.index("{"):js.rindex("}") + 1])
        self.assertEqual((data["lang"], data["plural"], data["currency"]), ("pl", "pl", "PLN"))
        self.assertEqual(len(data["months"]), 12)
        self.assertEqual(set(data["currencies"]), set(util.CURRENCIES))
        self.assertEqual(data["currencies"]["JPY"]["indexes"][0], "Short-term prime rate (Japan)")
        self.assertIn("PL", data["currencies"]["PLN"]["regions"])
        self.assertIsInstance(data["t"]["{n} transactions"], dict)  # Polish plural forms reach the browser

    def test_new_space_in_polish_dutch_japanese(self):
        from homecoin import i18n
        c = self.c
        for lang in ("pl", "nl", "ja", "zh-TW", "ko"):
            self.set_lang(lang)
            m = c.as_space(c.new_space("", "family")).meta()
            self.assertEqual(m["portfolio"]["name"], i18n.space_name("family", lang))
            names = {x["code"]: x["name"] for x in m["categories"]}
            self.assertEqual(names["groceries"], i18n.category_name("groceries", lang))
            self.assertEqual(i18n.code_of_name(names["mortgage"]), "mortgage")
            self.assertEqual(i18n.code_of_name(i18n.category_name("balance_adjustment", lang)), "balance_adjustment")

    def test_import_polish_japanese_dutch_german_files(self):
        c = self.c
        a = c.account("Intl imp acc")
        d = days(-3)
        y, mo, dy = d[:4], d[5:7], d[8:10]
        cases = [
            # language, file bytes, expected (amount, description start)
            ("pl", f"Data operacji;Data waluty;Opis transakcji;Kwota;Waluta\n{dy}.{mo}.{y};{dy}.{mo}.{y};"
                   f"PŁATNOŚĆ KARTĄ ŻABKA ŁÓDŹ;-1 234,56;PLN\n".encode("cp1250"), (123456, "PŁATNOŚĆ KARTĄ ŻABKA")),
            ("ja", f"取引日,摘要,支払い金額,預かり金額,差引残高\n{y}/{mo}/{dy},セブンイレブン,\"1,234\",,\"98,766\"\n"
                   .encode("cp932"), (123400, "セブンイレブン")),
            ("ja", f"取引日,内容,入出金(円),取引後残高(円)\n{y}年{mo}月{dy}日,ﾛｰｿﾝ,-500,1000\n".encode("cp932"),
             (50000, "ﾛｰｿﾝ")),
            ("nl", f'"Datum","Naam / Omschrijving","Rekening","Tegenrekening","Code","Af Bij","Bedrag (EUR)",'
                   f'"Mutatiesoort","Mededelingen"\n"{y}{mo}{dy}","Albert Heijn 1234","NL00INGB0000000001","","BA","Af",'
                   f'"12,50","Betaalautomaat","Pasvolgnr: 001"\n'.encode("cp1252"), (1250, "Albert Heijn")),
            ("de", f"Buchungstag;Verwendungszweck;Umsatz;Soll/Haben\n{dy}.{mo}.{y};Bäckerei Müller;7,80;S\n"
                   .encode("cp1252"), (780, "Bäckerei Müller")),
            ("zh-TW", f"交易日期,摘要,支出金額,存入金額,餘額\n{y}/{mo}/{dy},全聯福利中心,\"1,250\",,\"8,750\"\n"
                      .encode("cp950"), (125000, "全聯福利中心")),
            ("ko", f"거래일시,적요,출금액,입금액,잔액\n{y}.{mo}.{dy} 13:45:22,이마트 성수점,\"52,000\",0,\"948,000\"\n"
                   .encode("cp949"), (5200000, "이마트 성수점")),
        ]
        for lang, data, (amount, desc) in cases:
            self.set_lang(lang)
            up = self.status(c.req("POST", "/api/import/upload", data={"file": (io.BytesIO(data), "s.csv")},
                                   content_type="multipart/form-data"), 200)
            m = up["mapping"]
            row = c.ok("POST", "/api/import/analyze", {"token": up["token"], "account_id": a, "mapping": m,
                                                        "date_order": up["date_order"]})["rows"][0]
            self.assertEqual((row["date"], row["amount"], row["kind"]), (d, amount, "expense"), (lang, m))
            self.assertTrue(row["description"].startswith(desc), (lang, row["description"]))
        # the "Af/Bij" direction column: "Bij" is money in
        self.set_lang("nl")
        data = (f'"Datum","Naam / Omschrijving","Af Bij","Bedrag (EUR)"\n"{y}{mo}{dy}","Salaris","Bij","2500,00"\n'
                .encode("cp1252"))
        up = self.status(c.req("POST", "/api/import/upload", data={"file": (io.BytesIO(data), "s.csv")},
                               content_type="multipart/form-data"), 200)
        row = c.ok("POST", "/api/import/analyze", {"token": up["token"], "account_id": a, "mapping": up["mapping"],
                                                    "date_order": up["date_order"]})["rows"][0]
        self.assertEqual((row["amount"], row["kind"]), (250000, "income"))

    def test_demo_statement_in_every_language(self):
        # the demo's sample bank statement, in the format of each language's banks, is read by the import without errors
        # (and the demo can read back its own dates: 2.1 fix for "2026/11/07")
        import datetime as dtm
        from homecoin import demo, i18n
        c = self.c
        a = c.account("Demo stmt acc")
        for lang in i18n.LANGUAGES:
            self.set_lang(lang)
            text = demo.sample_statement()
            first = text.splitlines()[1].split(";")[0]
            dtm.datetime.strptime(first, i18n.statement().get("date", "%d/%m/%Y"))
            data = text.encode("utf-8")
            up = self.status(c.req("POST", "/api/import/upload", data={"file": (io.BytesIO(data), "demo.csv")},
                                   content_type="multipart/form-data"), 200)
            rows = c.ok("POST", "/api/import/analyze", {"token": up["token"], "account_id": a, "mapping": up["mapping"],
                                                         "date_order": up["date_order"]})["rows"]
            self.assertEqual(len(rows), 14, lang)
            self.assertEqual([r["error"] for r in rows if r["error"]], [], lang)
            self.assertTrue(all(r["description"] and r["amount"] for r in rows), lang)

    def test_every_language_with_every_kind_of_currency(self):
        # pages and exports in each language, with currencies of every format (comma/dot decimals, no decimals,
        # symbol after, no-break spaces): no server error, and the Excel files open
        import openpyxl
        from homecoin import i18n
        c = self.c
        a = c.account("Mix acc")
        c.tx("expense", 98765, a, date=days(-40), description="Mix shop")
        c.tx("income", 250000, a, date=days(-10), description="Mix salary")
        currencies = ["EUR", "JPY", "PLN", "CLP", "ZAR", "CHF", "USD"]
        try:
            for i, lang in enumerate(i18n.LANGUAGES):
                self.set_lang(lang)
                c.ok("PUT", "/api/settings/currency", {"currency": currencies[i % len(currencies)], "confirm": True})
                for path in ("/api/stats", "/api/tools/mortgage", "/api/tools/savings?months=3", "/api/budget",
                             "/api/calendar?months=3", "/api/split", "/api/audit", "/api/investments", "/api/meta"):
                    self.status(c.get(path), 200)
                for path in (f"/api/export/transactions?format=xlsx&account_id={a}",
                             "/api/export/report?from=1990-01-01&to=" + days(0)):
                    r = c.get(path)
                    self.assertEqual(r.status_code, 200, (lang, path))
                    wb = openpyxl.load_workbook(io.BytesIO(r.data))
                    self.assertTrue(wb.sheetnames, (lang, path))
                text = c.get(f"/api/export/transactions?account_id={a}").get_data(as_text=True)
                self.assertIn("Mix shop", text, lang)
                js = c.get("/i18n.js").get_data(as_text=True)
                self.assertIn(f'"lang": "{lang}"', js)
        finally:
            c.ok("PUT", "/api/settings/currency", {"currency": "EUR", "confirm": True})

    def test_payers_in_any_alphabet(self):
        from homecoin import forecast
        self.assertEqual(util.normalize_desc("ŻABKA Łódź 12"), "żabka łódź")
        self.assertEqual(forecast.payee_key("セブンイレブン 11月"), forecast.payee_key("セブンイレブン 12月"))
        self.assertEqual(util.normalize_desc("ﾛｰｿﾝ"), util.normalize_desc("ローソン"))  # half-width = full-width
        self.assertEqual(forecast.payee_key("월급 11월"), forecast.payee_key("월급 12월"))
        self.assertEqual(forecast.payee_key("薪資 11月"), forecast.payee_key("薪資 12月"))
        self.assertEqual(forecast.payee_key("Salaris januari 2026"), forecast.payee_key("Salaris februari 2026"))
        self.assertEqual(forecast.payee_key("Wynagrodzenie za marzec"), forecast.payee_key("Wynagrodzenie za kwiecień"))
        self.assertEqual(util.normalize_desc("PAGAMENTO POS SUPERMERCATO 123"), "supermercato")  # unchanged for Latin


if __name__ == "__main__":
    unittest.main()
