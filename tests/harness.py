"""Test harness for HomeCoin: throwaway data folder, no network, Flask test client with the security headers.

Never touches the real data: HOMECOIN_DATA_DIR points to a new temporary folder BEFORE homecoin is imported, and the
harness refuses to run if the resolved data folder is the project's data/ folder. Only made-up data is used.
"""
import atexit
import datetime as dt
import os
import shutil
import sys
import tempfile
import time
import traceback
from pathlib import Path

# HC_PROJECT: the program files to test (default: this repository; the installer's build points it to the packaged copy)
PROJECT = Path(os.environ.get("HC_PROJECT") or Path(__file__).resolve().parents[1]).resolve()
REAL_DATA = (PROJECT / "data").resolve()
TMP = Path(tempfile.mkdtemp(prefix="homecoin-test-")).resolve()


def _cleanup():
    for _ in range(10):
        shutil.rmtree(TMP, ignore_errors=True)
        if not TMP.exists():
            return
        time.sleep(0.3)


atexit.register(_cleanup)
os.environ["HOMECOIN_DATA_DIR"] = str(TMP / "data")
os.environ.pop("HOMECOIN_DEMO", None)
sys.path.insert(0, str(PROJECT))
if os.name != "nt":
    os.umask(0o077)  # as run.py does

# ------------------------------------------------------------- no network
# The app may contact only Yahoo Finance (tickers only). In the tests every connection is blocked and recorded.
import socket  # noqa: E402
import urllib.request  # noqa: E402

NET_ATTEMPTS = []


def _blocked_urlopen(req, *a, **k):
    NET_ATTEMPTS.append(req.full_url if hasattr(req, "full_url") else str(req))
    raise OSError("network disabled in tests")


def _blocked_connect(*a, **k):
    NET_ATTEMPTS.append(f"socket {a[:1]}")
    raise OSError("network disabled in tests")


urllib.request.urlopen = _blocked_urlopen
socket.create_connection = _blocked_connect

from homecoin import db as dbm, security  # noqa: E402

assert dbm.DATA_DIR.resolve() != REAL_DATA and TMP in dbm.DATA_DIR.resolve().parents, "refusing to use the real data folder"
assert security.KEYSTORE.resolve().parent == dbm.DATA_DIR.resolve()

from homecoin import app as appm  # noqa: E402
from homecoin import tools  # noqa: E402

tools.urllib.request.urlopen = _blocked_urlopen

FAST_SCRYPT = {"n": 2 ** 14, "r": 8, "p": 1}  # real value 2^17: same code path, ~10x faster
security.SCRYPT.update(FAST_SCRYPT)

PORT = 8765
ORIGIN = f"http://127.0.0.1:{PORT}"
PASSWORD = "test-pass-Quokka-42"
TODAY = dt.date.today()
SERVER_ERRORS = []  # tracebacks of unhandled exceptions (HTTP 500)


def days(n):
    return (TODAY + dt.timedelta(days=n)).isoformat()


def wipe_data():
    d = dbm.DATA_DIR
    for _ in range(10):
        shutil.rmtree(d, ignore_errors=True)
        if not d.exists():
            break
        time.sleep(0.3)
    dbm.set_key(None)


class Client:
    """Test client of one HomeCoin instance: JSON helpers with X-HomeCoin, local Origin and the active space."""

    def __init__(self, app, space=None):
        self.app = app
        self.c = app.test_client()
        self.space = space

    def headers(self, extra=None):
        h = {"X-HomeCoin": "1", "Origin": ORIGIN}
        if self.space is not None:
            h["X-Portfolio"] = str(self.space)
        h.update(extra or {})
        return h

    def req(self, method, path, json=None, headers=None, **kw):
        if json is not None:
            kw["json"] = json
        return self.c.open(path, method=method, headers=self.headers(headers), **kw)

    def get(self, path, **kw):
        return self.req("GET", path, **kw)

    def post(self, path, json=None, **kw):
        return self.req("POST", path, json=json if json is not None else {}, **kw)

    def put(self, path, json=None, **kw):
        return self.req("PUT", path, json=json if json is not None else {}, **kw)

    def delete(self, path, **kw):
        return self.req("DELETE", path, **kw)

    def ok(self, method, path, json=None, status=(200, 201), **kw):
        """Request that must succeed: returns the JSON body."""
        r = self.req(method, path, json=json, **kw)
        assert r.status_code in (status if isinstance(status, tuple) else (status,)), \
            f"{method} {path} -> {r.status_code}: {r.get_data(as_text=True)[:300]}"
        return r.get_json()

    # shortcuts for building made-up data
    def meta(self):
        return self.ok("GET", "/api/meta")

    def account(self, name, type_="corrente", initial=0, **extra):
        return self.ok("POST", "/api/accounts", {"name": name, "type": type_, "initial_balance": initial, **extra})["id"]

    def category(self, name, kind="expense"):
        cats = {(c["name"], c["kind"]): c["id"] for c in self.meta()["categories"]}
        if (name, kind) in cats:
            return cats[(name, kind)]
        return self.ok("POST", "/api/categories", {"name": name, "kind": kind})["id"]

    def tx(self, kind, amount, account_id, date=None, **extra):
        body = {"kind": kind, "amount": amount, "account_id": account_id, "date": date or TODAY.isoformat(),
                "force": True, **extra}
        return self.ok("POST", "/api/transactions", body)["id"]

    def balances(self):
        return {a["id"]: a["balance"] for a in self.meta()["accounts"]}

    def new_space(self, name, type_="personal"):
        return self.ok("POST", "/api/portfolios", {"name": name, "type": type_})["id"]

    def as_space(self, space):
        """Same session, another active space."""
        other = Client.__new__(Client)
        other.app, other.c, other.space = self.app, self.c, space
        return other


def make_app():
    app = appm.create_app(PORT)
    app.config["SERVER_NAME"] = f"127.0.0.1:{PORT}"
    app.config["PROPAGATE_EXCEPTIONS"] = False
    app.logger.disabled = True  # tracebacks are collected in SERVER_ERRORS and reported by the tests

    from flask import got_request_exception

    def record(sender, exception, **extra):
        from flask import request
        SERVER_ERRORS.append(f"{request.method} {request.path} {request.get_data(as_text=True)[:300]!r}\n"
                             + "".join(traceback.format_exception(exception)))
    got_request_exception.connect(record, app, weak=False)
    return app


def fresh(password=PASSWORD):
    """New, empty, unlocked installation: returns (app, client on the first space, recovery key)."""
    wipe_data()
    app = make_app()
    c = Client(app)
    r = c.post("/api/auth/setup", {"password": password})
    assert r.status_code == 200, r.get_data(as_text=True)
    c.space = c.meta()["portfolio"]["id"]
    return app, c, r.get_json()["recovery_key"]


def vault_of(app):
    """The Vault inside create_app (closure of the guard), for tests that need to simulate time."""
    fn = app.before_request_funcs[None][0]
    for cell in fn.__closure__ or ():
        if isinstance(cell.cell_contents, security.Vault):
            return cell.cell_contents
    raise LookupError("vault not found")
