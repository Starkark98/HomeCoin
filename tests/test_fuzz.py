"""HomeCoin fuzz tests: random and malformed input on every API endpoint and on the parsers.

Checks: never an unhandled error (HTTP 500), and after the storm the database is still consistent (integrity, links,
plausible dates, kinds, positions) and every page still loads. Made-up data only, on a throwaway installation.

Environment: HC_FUZZ_SEED (default random, printed), HC_FUZZ_ROUNDS (API requests, default 3000).
"""
import io
import json
import os
import random
import string
import traceback
import unittest
from collections import Counter

import harness as h
from harness import TODAY, days

from homecoin import db as dbm, forecast, importer, tools, util

SEED = int(os.environ.get("HC_FUZZ_SEED") or random.randrange(10 ** 6))
ROUNDS = int(os.environ.get("HC_FUZZ_ROUNDS") or 3000)
print(f"fuzz seed {SEED}, {ROUNDS} rounds (repeat with HC_FUZZ_SEED={SEED})")

WEIRD_STRINGS = [
    "", " ", "  a  b  ", "0", "-1", "1.234,56", "1,234.56", "9.014", "1e400", "-1e400", "NaN", "Infinity", "1_000",
    "²", "١٢٣", "１２", "½", "0x10", "1/2", "∞", "−5", "+-3", "(12,50)", "12,50-", "€", "EUR 1'000", "true", "null",
    "2026-02-30", "2026-13-01", "0001-01-01", "9999-12-31", "0225-01-01", "31/12/2025", "20250101", "2025-1-1",
    "T", "--", "%", "_", "%_%", "'; DROP TABLE accounts;--", "\" OR 1=1 --", "<script>alert(1)</script>", "=1+2", "@x",
    "\x00", "\t\r\n", "‮", "🏠💶", "é", "A" * 5000, "€" * 300, "pac:1:2026-01-01", "pac:", "a@b", "../../x",
    "monthly", "weekly", "transfer", "expense", "income", "buy", "sell", "split", "fee", "investimenti", "monetario",
    "family", "personal", "Euribor 3M", "variable", "mixed", "fixed", "all", "manual", "deposits", "expenses", "prop",
]


def weird_value(rnd, pool_ids):
    k = rnd.random()
    if k < 0.18:
        return rnd.choice(WEIRD_STRINGS)
    if k < 0.30:
        return rnd.choice([None, True, False, 0, 1, -1, 2, 7, 12, 100, 10 ** 13, 10 ** 13 + 1, 10 ** 14, 2 ** 63, -2 ** 63,
                           2 ** 64, -(10 ** 13)])
    if k < 0.38:
        return rnd.choice([0.5, 1.5, -0.0, 1e308, -1e308, 1e-300, 3.0, float("nan"), float("inf"), float("-inf")])
    if k < 0.46:
        return rnd.choice([[], [1, 2], [None], ["x"], [{}], {}, {"a": 1}, {"id": 1}, [[1]], list(range(50))])
    if k < 0.70 and pool_ids:
        return rnd.choice(pool_ids)
    if k < 0.80:
        return days(rnd.randint(-15000, 15000))
    if k < 0.90:
        return rnd.randint(-10 ** 6, 10 ** 7)
    return "".join(rnd.choice(string.printable + "àèéìòù€£¥") for _ in range(rnd.randint(1, 40)))


class Fuzz(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rnd = random.Random(SEED)
        cls.app, cls.c, _ = h.fresh()
        c = cls.c
        cls.fam = c.space
        cls.per = c.new_space("Fuzz personal")
        P = c.as_space(cls.per)
        main = c.meta()["accounts"][0]["id"]
        cur, brk = P.account("Fuzz current", initial=500000), P.account("Fuzz broker", "investimenti")
        hid = P.ok("POST", f"/api/investments/{brk}/holdings", {"ticker": "FZ.ETF", "asset_class": "azioni"})["id"]
        P.ok("POST", f"/api/investments/{brk}/trades", {"kind": "buy", "holding_id": hid, "quantity": 10, "price": 50,
                                                        "date": days(-60)})
        P.ok("POST", f"/api/investments/{brk}/valuations", {"date": days(-1), "value": 1000})
        for i in range(30):
            P.tx(cls.rnd.choice(["expense", "income"]), cls.rnd.randint(100, 90000), cur, date=days(-cls.rnd.randint(0, 500)),
                 description=cls.rnd.choice(["Shop", "Salary - May 2026", "POS BAR", "Rent"]))
        P.tx("transfer", 20000, cur, to_account_id=main)
        P.ok("POST", "/api/recurring", {"name": "Fuzz plan", "kind": "transfer", "amount": 5000, "account_id": cur,
                                        "to_account_id": brk, "holding_id": hid, "frequency": "monthly",
                                        "start_date": days(-90), "post_past": True})
        c.ok("POST", "/api/recurring", {"name": "Fuzz loan", "kind": "expense", "amount": 50000, "account_id": main,
                                        "frequency": "monthly", "start_date": days(-400), "installments": 120,
                                        "principal": 5000000, "rate": 2.5})
        c.ok("POST", "/api/recurring", {"name": "Fuzz constant loan", "kind": "expense", "account_id": main,
                                        "frequency": "monthly", "start_date": days(-200), "installments": 60,
                                        "principal": 3000000, "rate_type": "variable", "rate_index": "Euribor 3M",
                                        "spread": 1, "index_value": 2.1, "amortization": "constant", "post_past": True})
        c.ok("PUT", "/api/split", {"people": [{"name": "Ann", "income": 100}, {"name": "Ben", "income": 200}]})
        c.ok("POST", "/api/goals", {"name": "Fuzz goal", "target": 100000})
        cls.failures = Counter()
        cls.examples = {}

    # ------------------------------------------------------------------ helpers

    def ids(self):
        conn = dbm.connect()
        try:
            q = lambda sql: [r[0] for r in conn.execute(sql)]
            return {"pid": q("SELECT id FROM portfolios"), "aid": q("SELECT id FROM accounts"),
                    "inv": q("SELECT id FROM accounts WHERE type = 'investimenti'"), "cid": q("SELECT id FROM categories"),
                    "tid": q("SELECT id FROM transactions ORDER BY random() LIMIT 50"), "rid": q("SELECT id FROM recurring"),
                    "gid": q("SELECT id FROM goals"), "hid": q("SELECT id FROM holdings"), "trid": q("SELECT id FROM trades"),
                    "vid": q("SELECT id FROM valuations"), "person": q("SELECT id FROM people")}
        finally:
            conn.close()

    def pick(self, ids, key):
        rnd = self.rnd
        lst = ids.get(key) or []
        return rnd.choice(lst) if lst and rnd.random() < 0.85 else rnd.choice([0, 999999, -1])

    def templates(self, ids):
        """(method, path, valid-looking body) for every endpoint that fuzzing may hit."""
        p = lambda k: self.pick(ids, k)
        d = days(-self.rnd.randint(0, 400))
        tx = {"kind": "expense", "amount": 1234, "account_id": p("aid"), "to_account_id": p("aid"), "category_id": p("cid"),
              "date": d, "description": "Fuzz", "notes": "n", "excluded": False, "force": True}
        rec = {"name": "Fuzz rec", "kind": "income", "amount": 999, "account_id": p("aid"), "to_account_id": p("aid"),
               "category_id": p("cid"), "frequency": "monthly", "start_date": d, "end_date": None, "installments": None,
               "principal": None, "rate": None, "rate_type": None, "fixed_years": None, "rate_index": None, "spread": None,
               "index_value": None, "holding_id": None, "expected": False, "amount_fixed": False, "match_text": "",
               "active": True, "post_past": False}
        if self.rnd.random() < 0.3:  # a constant-principal loan, valid or not
            rec.update(kind="expense", installments=self.rnd.choice([None, 1, 36, 400]), amortization="constant",
                       principal=self.rnd.choice([None, 0, 100, 25000000]), amount=self.rnd.choice([None, 0, 999]),
                       rate=self.rnd.choice([None, "0", "4,5"]), rate_type=self.rnd.choice([None, "fixed"]))
        trade = {"kind": "buy", "holding_id": p("hid"), "date": d, "quantity": "1,5", "price": "10", "fees": 0, "total": None,
                 "amount": 100, "notes": "", "external_id": ""}
        bundle = {"dry_run": self.rnd.random() < 0.5,
                  "accounts": [{"key": "a", "name": "Fz bundle", "type": "investimenti", "initial_balance": 0}],
                  "categories": [{"key": "c", "name": "Fz cat", "kind": "income"}],
                  "holdings": [{"key": "h", "account": "a", "ticker": "FZB", "isin": "", "asset_class": "azioni"}],
                  "transactions": [{"kind": "expense", "account": "a", "category": "c", "amount": 100, "date": d}],
                  "trades": [{"account": "a", "holding": "h", "date": d, "kind": "buy", "quantity": 1, "price": 1,
                              "amount": -100, "fees": 0, "external_id": "fz"}],
                  "valuations": [{"account": "a", "date": d, "value": 100}]}
        return [
            ("POST", "/api/portfolios", {"name": "Fz space", "type": "personal", "color": "#123456", "icon": "x", "features": ["budget"]}),
            ("PUT", f"/api/portfolios/{p('pid')}", {"name": "Fz", "type": "family", "archived": False, "features": ["mutuo"]}),
            ("DELETE", f"/api/portfolios/{p('pid')}", None),
            ("POST", "/api/accounts", {"name": "Fz acc", "type": "corrente", "initial_balance": 100, "archived": False}),
            ("PUT", f"/api/accounts/{p('aid')}", {"name": "Fz acc2", "type": "investimenti", "initial_balance": 0, "archived": False}),
            ("DELETE", f"/api/accounts/{p('aid')}", None),
            ("POST", "/api/categories", {"name": "Fz cat", "kind": "expense", "budget": 0, "flow": ""}),
            ("PUT", f"/api/categories/{p('cid')}", {"name": "Fz cat2", "kind": "expense", "budget": 10, "flow": "other"}),
            ("DELETE", f"/api/categories/{p('cid')}?force={self.rnd.choice(['0', '1'])}", None),
            ("PUT", f"/api/categories/{p('cid')}/budget", {"budget": 100}),
            ("POST", f"/api/categories/{p('cid')}/to-transfers", {"to_account_id": p("aid"), "dry_run": self.rnd.random() < 0.7,
                                                                 "merge": self.rnd.random() < 0.5, "recurring_ids": [self.rnd.randint(0, 20)],
                                                                 "to_account_ids": [p("aid"), self.rnd.randint(0, 30)][:self.rnd.randint(0, 2)],
                                                                 "default_account_id": self.rnd.choice([None, p("aid"), 0]),
                                                                 "split": self.rnd.random() < 0.5,
                                                                 "assign": {str(self.rnd.randint(0, 50)): self.rnd.choice([0, p("aid")])},
                                                                 "recurring_accounts": {str(self.rnd.randint(0, 20)): self.rnd.choice(["split", p("aid")])},
                                                                 "days": self.rnd.randint(0, 15), "tolerance": self.rnd.choice([0, 0.5, 2, 10]),
                                                                 "unmatch": [self.rnd.randint(0, 50)]}),
            ("POST", f"/api/accounts/{p('aid')}/doubles", {"dry_run": self.rnd.random() < 0.7, "days": self.rnd.randint(0, 31),
                                                           "tolerance": self.rnd.choice([0, 2, 50]), "choices": {f"dbl:{self.rnd.randint(0, 50)}:1": True}}),
            ("POST", f"/api/accounts/{p('aid')}/compare-backup", {"backup": self.rnd.choice(["x.db", "../a", ""]), "dry_run": True}),
            ("POST", "/api/backups/compare", {"backup": self.rnd.choice(["x.db", "..\\keystore.json", None])}),
            ("POST", "/api/backups/put-back", {"backup": "x.db", "put_back": {self.rnd.choice(["transactions", "nope"]): [1]}}),
            ("PUT", "/api/backup-settings", {"keep": self.rnd.choice([1, 15, 999, "a"]), "every": self.rnd.choice(["none", "daily", "x"])}),
            ("GET", f"/api/transactions?account_id={p('aid')},{self.rnd.randint(0, 9)}&kind=income,expense&category_id=none,{self.rnd.randint(0, 9)}", None),
            ("POST", f"/api/recurring/{self.rnd.randint(0, 20)}/reconcile",
             {"dry_run": self.rnd.random() < 0.6, "days": self.rnd.randint(0, 15), "tolerance": self.rnd.choice([0, 2, 10]),
              "choices": {f"{self.rnd.choice(['lnk', 'cnv', 'del', 'inc', 'rec'])}:{self.rnd.randint(0, 50)}": self.rnd.random() < 0.5}}),
            ("POST", "/api/rules", {"pattern": "fuzz", "category_id": p("cid")}),
            ("DELETE", f"/api/rules/{self.rnd.randint(0, 20)}", None),
            ("POST", "/api/rules/apply", {}),
            ("POST", "/api/transactions", tx),
            ("PUT", f"/api/transactions/{p('tid')}", tx),
            ("DELETE", f"/api/transactions/{p('tid')}", None),
            ("POST", "/api/transactions/bulk", {"ids": [p("tid"), p("tid")], "action": "category", "category_id": p("cid")}),
            ("POST", "/api/recurring", rec),
            ("PUT", f"/api/recurring/{p('rid')}", rec),
            ("DELETE", f"/api/recurring/{p('rid')}?with_transactions={self.rnd.choice(['0', '1'])}", None),
            ("POST", f"/api/recurring/{p('rid')}/link", {"transaction_ids": [p("tid")], "start_date": d}),
            ("POST", "/api/recurring/run", {}),
            ("PUT", "/api/auth/language", {"language": self.rnd.choice(["en", "es", "pt-BR", "de", "fr", "it", "pl", "nl", "ja", "zh-TW", "ko", "xx"])}),
            ("PUT", "/api/split", {"people": [{"id": p("person"), "name": "Ann", "income": 100, "keyword": "ann"}],
                                   "settings": {"split_months": "6", "split_margin": "1", "split_base": "manual",
                                                "split_manual": [{"name": "x", "account_id": p("aid"), "amount": 5}]},
                                   "rules": {str(p("cid")): "equal"}}),
            ("POST", "/api/split/apply", {"deposits": [{"person_id": p("person"), "account_id": p("aid"), "amount": 100}]}),
            ("POST", "/api/tools/mortgage/simulate", {"recurring_id": p("rid"), "extra": 1000, "after_payment": 3, "mode": "installment"}),
            ("PUT", "/api/tools/emergency", {"target_months": 6}),
            ("POST", "/api/goals", {"name": "Fz goal", "target": 100, "target_date": d, "account_id": p("aid"), "saved": 1}),
            ("PUT", f"/api/goals/{p('gid')}", {"name": "Fz goal", "target": 100, "saved": 1}),
            ("DELETE", f"/api/goals/{p('gid')}", None),
            ("POST", f"/api/investments/{p('inv')}/valuations", {"date": d, "value": 100}),
            ("DELETE", f"/api/valuations/{p('vid')}", None),
            ("POST", f"/api/investments/{p('inv')}/holdings", {"ticker": "FZ", "name": "Fz", "quantity": "1", "asset_class": "azioni"}),
            ("PUT", f"/api/holdings/{p('hid')}", {"ticker": "FZ2", "name": "Fz", "quantity": "2", "asset_class": "obbligazioni"}),
            ("DELETE", f"/api/holdings/{p('hid')}", None),
            ("POST", f"/api/investments/{p('inv')}/trades", trade),
            ("PUT", f"/api/trades/{p('trid')}", trade),
            ("DELETE", f"/api/trades/{p('trid')}", None),
            ("POST", "/api/import/bundle", bundle),
            ("POST", "/api/import/analyze", {"token": "x", "account_id": p("aid"), "mapping": {"date": 0, "amount": 1}, "invert": False}),
            ("POST", "/api/import/commit", {"token": "x", "account_id": p("aid"),
                                            "rows": [{"kind": "expense", "date": d, "amount": 100, "category_id": p("cid"),
                                                      "description": "x"}]}),
            ("POST", "/api/investments/rebalance", {"accounts": [p("inv")], "mode": self.rnd.choice(["class", "security"]),
                                                   "targets": {"class": {"azioni": 60, "obbligazioni": 30, "liquidità": 10},
                                                               "security": {f"h:{p('hid')}": 70, "cash": 30}},
                                                   "drift_abs": 5, "drift_rel": 25, "contribution": 100000,
                                                   "sells": self.rnd.random() < 0.5, "save": self.rnd.random() < 0.3}),
            ("PUT", "/api/settings/currency", {"currency": self.rnd.choice(["EUR", "USD", "JPY", "PLN", "BRL", "COP", "CLP", "ZAR", "NZD", "CHF", "INR", "PHP", "HKD", "SGD", "AED", "MYR", "SEK", "NOK", "DKK", "ILS", "CZK", "TWD", "KRW"]), "confirm": True}),
            ("PUT", "/api/auth/settings", {"auto_lock": 120}),
            ("POST", "/api/auth/import-token", {"minutes": 15}),
            ("POST", "/api/auth/ping", {}),
            ("PUT", "/api/update/settings", {"auto": self.rnd.random() < 0.5}),
            # 2.5.0 portfolio analysis (refresh stays off: the switch is off and the tests have no network)
            ("PUT", f"/api/holdings/{p('hid')}/details", {"ter": self.rnd.choice(["0,2", 0, 5, "", None]),
                                                         "isin": self.rnd.choice(["IE00BK5BQT80", "", "us0378331005"]),
                                                         "instrument": self.rnd.choice(["fund", "stock", None])}),
            ("PUT", "/api/portfolio/online", {"on": False}),
            ("POST", "/api/portfolio/refresh", {}),
        ]

    GETS = [
        ("/api/meta", {}), ("/api/portfolios", {}),
        ("/api/transactions", {"from": "d", "to": "d", "account_id": "aid", "category_id": "cid", "kind": "k", "excluded": "x",
                               "recurring_id": "rid", "q": "s", "limit": "n", "offset": "n"}),
        ("/api/suggest", {"kind": "k", "description": "s"}), ("/api/descriptions", {"q": "s", "kind": "k", "full": "x"}),
        ("/api/rules/suggestions", {}), ("/api/recurring", {}), ("/api/upcoming", {"days": "n"}),
        ("/api/calendar", {"months": "n"}), ("/api/stats", {"account_id": "aid", "from": "d", "to": "d"}),
        ("/api/report", {"year": "s", "from": "d", "to": "d", "all": "x"}), ("/api/split", {}),
        ("/api/budget", {"month": "s", "avg": "s"}), ("/api/tools/mortgage", {}), ("/api/tools/emergency", {}),
        ("/api/goals", {}), ("/api/investments", {"months": "s"}), ("/api/tools/savings", {"months": "s"}),
        ("/api/audit", {"kind": "s", "limit": "n", "offset": "n"}), ("/api/investments/{inv}/trades", {}),
        ("/api/export/transactions", {"format": "s", "from": "d", "to": "d", "q": "s"}),
        ("/api/export/report", {"year": "s", "from": "d", "to": "d"}), ("/api/investments/lookup", {"ticker": "s"}),
        ("/api/investments/rebalance", {}), ("/api/update", {}),
        ("/api/portfolio/composition", {"accounts": "s"}), ("/api/portfolio/costs", {}),
        ("/api/portfolio/correlation", {"months": "n"}),  # (the benchmark needs Yahoo: tested in PortfolioTools)
    ]

    def mutate(self, body, ids):
        rnd = self.rnd
        pool = [i for v in ids.values() for i in v[:10]]
        r = rnd.random()
        if r < 0.05:
            return rnd.choice([[], "x", 5, None, [body]])
        body = json.loads(json.dumps(body))
        keys = list(body) or ["x"]
        for _ in range(rnd.randint(1, 4)):
            k = rnd.choice(keys + ["unexpected"])
            if rnd.random() < 0.15:
                body.pop(k, None)
                continue
            target = body.get(k)
            if isinstance(target, list) and target and isinstance(target[0], dict) and rnd.random() < 0.7:
                item = target[rnd.randrange(len(target))]
                ik = rnd.choice(list(item) + ["extra"])
                item[ik] = weird_value(rnd, pool)
            elif isinstance(target, dict) and target and rnd.random() < 0.7:
                target[rnd.choice(list(target))] = weird_value(rnd, pool)
            else:
                body[k] = weird_value(rnd, pool)
        return body

    def check(self, method, path, r, payload):
        errors = list(h.SERVER_ERRORS)
        h.SERVER_ERRORS.clear()
        if r.status_code >= 500 or errors:
            tb = errors[0] if errors else r.get_data(as_text=True)[:300]
            last = [ln for ln in tb.strip().splitlines() if ln.strip()][-1]
            where = next((ln.strip() for ln in reversed(tb.splitlines()) if "homecoin" in ln and "File" in ln), "")
            key = f"{where} | {last}"  # one entry per root cause, with the first request that hit it
            self.failures[key] += 1
            self.examples.setdefault(key, f"{method} {path} {json.dumps(payload, default=str)[:400]}\n{tb[-1500:]}")

    def send(self, method, path, body=None, headers=None, **kw):
        try:
            if body is not None and not isinstance(body, (bytes,)):
                kw["data"] = json.dumps(body, allow_nan=True)
                kw["content_type"] = "application/json"
            elif isinstance(body, bytes):
                kw["data"] = body
                kw["content_type"] = "application/json"
            r = self.c.c.open(path, method=method, headers=headers, **kw)
        except Exception:  # an exception escaping the app (should never happen)
            h.SERVER_ERRORS.append(f"{method} {path}\n" + traceback.format_exc())
            r = self.app.response_class(status=599)
        self.check(method, path, r, body)
        r.close()
        return r

    def headers(self, ids):
        rnd = self.rnd
        hdr = {"X-HomeCoin": "1", "Origin": h.ORIGIN}
        x = rnd.random()
        if x < 0.8:
            hdr["X-Portfolio"] = str(rnd.choice(ids["pid"] or [1]))
        elif x < 0.95:
            hdr["X-Portfolio"] = rnd.choice(["0", "-1", "abc", "99999", "1.5", "²", "١", "", " 1", "1e3", str(2 ** 70)])
        return hdr

    # -------------------------------------------------------------------- tests

    def test_1_api_storm(self):
        rnd = self.rnd
        ids = self.ids()
        for i in range(ROUNDS):
            if i % 50 == 0:
                ids = self.ids()
            hdr = self.headers(ids)
            if rnd.random() < 0.3:
                path, params = rnd.choice(self.GETS)
                path = path.replace("{inv}", str(self.pick(ids, "inv")))
                qs = {}
                for k, kind in params.items():
                    if rnd.random() < 0.5:
                        qs[k] = {"d": days(rnd.randint(-20000, 20000)), "aid": self.pick(ids, "aid"), "cid": self.pick(ids, "cid"),
                                 "rid": self.pick(ids, "rid"), "n": rnd.choice([-1, 0, 1, 5, 50, 10 ** 6, "x", "1.5", "²"])}.get(kind)
                        if qs[k] is None or rnd.random() < 0.3:
                            qs[k] = weird_value(rnd, [])
                        qs[k] = str(qs[k])[:300]
                self.send("GET", path, headers=hdr, query_string=qs)
                continue
            method, path, body = rnd.choice(self.templates(ids))
            if rnd.random() < 0.03:
                self.send(method, path, b"{not json", headers=hdr)
                continue
            if body is not None and rnd.random() < 0.85:
                body = self.mutate(body, ids)
            self.send(method, path, body, headers=hdr)
        # file uploads: random bytes and names, then analyze/commit with the token received
        for i in range(max(30, ROUNDS // 40)):
            name = rnd.choice(["a.csv", "b.txt", "c.xlsx", "d.tsv", "e.xls", "f", "g.CSV", "h.xlsm"])
            data = self.random_file(name)
            hdr = self.headers(ids)
            r = self.c.c.post("/api/import/upload", headers=hdr, data={"file": (io.BytesIO(data), name)},
                              content_type="multipart/form-data")
            self.check("POST", "/api/import/upload", r, name)
            if r.status_code == 200:
                up = r.get_json()
                if rnd.random() < 0.3:
                    self.send("POST", "/api/import/date-order", self.mutate({"token": up["token"], "column": 0}, ids), headers=hdr)
                body = self.mutate({"token": up["token"], "account_id": self.pick(ids, "aid"), "mapping": up["mapping"],
                                    "invert": rnd.random() < 0.5, "date_order": up["date_order"]}, ids) if rnd.random() < 0.5 else \
                    {"token": up["token"], "account_id": self.pick(ids, "aid"), "mapping": up["mapping"],
                     "date_order": rnd.choice(["dmy", "mdy", up["date_order"]])}
                an = self.send("POST", "/api/import/analyze", body, headers=hdr)
                if an.status_code == 200:
                    rows = an.get_json()["rows"]
                    if rnd.random() < 0.5:
                        m = self.mutate({"rows": rows}, ids)  # may drop "rows" or replace the whole body
                        rows = m.get("rows") if isinstance(m, dict) else m
                    self.send("POST", "/api/import/commit", {"token": up["token"], "account_id": body.get("account_id")
                                                             if isinstance(body, dict) else None, "rows": rows}, headers=hdr)
            if rnd.random() < 0.2:
                self.send("POST", "/api/restore", headers=hdr, data={"file": (io.BytesIO(data), "x.hcbackup")},
                          content_type="multipart/form-data")
        report = "\n\n".join(f"[{n}x] {k}\n{self.examples[k]}" for k, n in self.failures.most_common())
        if self.failures:
            self.fail(f"{len(self.failures)} kinds of unhandled errors (seed {SEED}):\n{report}")

    def random_file(self, name):
        rnd = self.rnd
        if name.endswith(("xlsx", "xlsm")) and rnd.random() < 0.6:
            import openpyxl
            from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
            wb = openpyxl.Workbook()
            ws = wb.active
            for _ in range(rnd.randint(0, 12)):
                cells = [weird_value(rnd, []) for _ in range(rnd.randint(1, 6))]
                cells = [str(v) if isinstance(v, (list, dict)) or (isinstance(v, int) and abs(v) > 2 ** 53) else v for v in cells]
                ws.append([ILLEGAL_CHARACTERS_RE.sub("", v) if isinstance(v, str) else v for v in cells])
            buf = io.BytesIO()
            wb.save(buf)
            return buf.getvalue()
        if rnd.random() < 0.6:
            sep = rnd.choice([";", ",", "\t", "|"])
            head = rnd.choice([["Data", "Descrizione", "Importo"], ["Date", "Details", "Money out", "Money in"], ["a", "b"], []])
            lines = [sep.join(head)] if head else []
            for _ in range(rnd.randint(0, 25)):
                lines.append(sep.join(str(weird_value(rnd, []))[:50].replace("\n", " ") for _ in range(rnd.randint(1, 5))))
            text = "\n".join(lines)
            return text.encode(rnd.choice(["utf-8", "utf-8-sig", "cp1252", "utf-16"]), errors="replace")
        return bytes(rnd.randrange(256) for _ in range(rnd.randint(0, 3000)))

    def test_2_invariants(self):
        conn = dbm.connect()
        try:
            self.assertEqual([r[0] for r in conn.execute("PRAGMA integrity_check")], ["ok"])
            self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
            top = days(366)
            bad = conn.execute("SELECT id, date, source FROM transactions WHERE date < '1990-01-01' OR date > ? "
                               "OR date(date) IS NULL OR date(date) != date", (top,)).fetchall()
            self.assertEqual([tuple(r) for r in bad], [], "transactions with implausible dates")
            bad = conn.execute("SELECT id, date FROM trades WHERE date < '1990-01-01' OR date > ? OR date(date) IS NULL",
                               (top,)).fetchall()
            self.assertEqual([tuple(r) for r in bad], [], "trades with implausible dates")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM transactions WHERE amount <= 0 OR amount > ?",
                                          (10 ** 13,)).fetchone()[0], 0)
            bad = conn.execute("""SELECT id FROM transactions WHERE (kind = 'transfer' AND (to_account_id IS NULL
                                  OR to_account_id = account_id OR category_id IS NOT NULL))
                                  OR (kind != 'transfer' AND to_account_id IS NOT NULL)""").fetchall()
            self.assertEqual([r[0] for r in bad], [], "inconsistent transfers")
            bad = conn.execute("""SELECT t.id, t.source, t.kind, c.kind FROM transactions t JOIN categories c ON c.id = t.category_id
                                  JOIN accounts a ON a.id = t.account_id
                                  WHERE c.kind != t.kind OR c.portfolio_id != a.portfolio_id""").fetchall()
            self.assertEqual([tuple(r) for r in bad], [], "category of another kind or space")
            bad = conn.execute("""SELECT recurring_id, date, COUNT(*) FROM transactions WHERE source = 'recurring'
                                  GROUP BY recurring_id, date HAVING COUNT(*) > 1""").fetchall()
            self.assertEqual([tuple(r) for r in bad], [], "recurring due date recorded twice")
            for (aid,) in conn.execute("SELECT id FROM accounts WHERE type = 'investimenti'").fetchall():
                self.assertIsNone(tools.negative_position(conn, aid), f"units sold but not owned on account {aid}")
            dup = conn.execute("""SELECT portfolio_id, lower(name), COUNT(*) FROM accounts GROUP BY 1, 2 HAVING COUNT(*) > 1""").fetchall()
            self.assertEqual([tuple(r) for r in dup], [], "duplicate account names")
            dup = conn.execute("""SELECT portfolio_id, lower(name), kind FROM categories GROUP BY 1, 2, 3 HAVING COUNT(*) > 1""").fetchall()
            self.assertEqual([tuple(r) for r in dup], [], "duplicate category names")
            self.assertGreater(conn.execute("SELECT COUNT(*) FROM portfolios WHERE NOT archived").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM holdings WHERE quantity < 0").fetchone()[0], 0)
            spaces = [r[0] for r in conn.execute("SELECT id FROM portfolios")]
        finally:
            conn.close()
        for pid in spaces:
            c = self.c.as_space(pid)
            for path, _ in self.GETS:
                if "{inv}" in path or "lookup" in path:
                    continue
                r = c.get(path)
                if r.status_code != 200:
                    self.fail(f"space {pid}: {path} -> {r.status_code} {r.data[:200].decode('utf-8', 'replace')}")
                r.close()
            for q in ("?all=1", f"?from=1990-01-01&to={days(0)}"):
                self.assertEqual(c.get("/api/report" + q).status_code, 200)
            self.assertEqual(c.get("/api/export/transactions?format=xlsx").status_code, 200)
        rep = self.c.ok("GET", "/api/auth/integrity")
        self.assertEqual((rep["pages_tampered"], rep["structure"], rep["foreign_key_errors"]), (0, ["ok"], 0))
        self.assertEqual(h.SERVER_ERRORS, [])


class ParserFuzz(unittest.TestCase):
    def test_parsers_never_crash(self):
        rnd = random.Random(SEED + 1)
        alphabet = "0123456789.,-+()€ '−eE/:Tx" + "²١½∞"
        for _ in range(20000):
            s = "".join(rnd.choice(alphabet) for _ in range(rnd.randint(0, 14)))
            try:
                v = util.parse_number(s)
                self.assertTrue(v is None or v == v and abs(v) != float("inf"), s)
            except ValueError:
                pass
            a = util.parse_amount(s)
            self.assertTrue(a is None or isinstance(a, int), s)
            util.parse_date(s)
            for fn in (util.normalize_desc, forecast.payee_key, forecast.clean_name):
                self.assertIsInstance(fn(s), str)
            util.rule_matches(s, s + " x")
        for v in (None, True, 0, -1, 1e308, float("nan"), [], {}, 45000, 20000.5, 79999):
            util.parse_amount(v)
            util.parse_date(v)

    def test_importer_never_crashes(self):
        rnd = random.Random(SEED + 2)
        for i in range(400):
            name = rnd.choice(["a.csv", "a.txt", "a.tsv", "a.xlsx", "a.bin"])
            data = bytes(rnd.randrange(256) for _ in range(rnd.randint(0, 600))) if i % 2 else \
                "\n".join(";".join(rnd.choice(WEIRD_STRINGS)[:30] for _ in range(rnd.randint(1, 5)))
                          for _ in range(rnd.randint(1, 20))).encode("utf-8", "replace")
            try:
                rows = importer.read_table(name, data)
            except ValueError:
                continue
            hdr = importer.detect_header(rows)
            mapping = importer.guess_mapping([str(x) for x in rows[hdr]]) if hdr >= 0 else {k: None for k in importer.FIELD_KEYWORDS}
            mapping = importer.guess_mapping_from_data(rows[hdr + 1:] or rows, mapping)
            if mapping["date"] is not None:
                for r in importer.parse_rows(rows, hdr, mapping, bool(i % 3)):
                    self.assertGreaterEqual(r["amount"], 0)


if __name__ == "__main__":
    unittest.main()
