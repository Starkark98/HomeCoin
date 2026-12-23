# HomeCoin tests

The suite runs **only on made-up data**, in a temporary folder deleted at the end. It refuses to start if the data folder is a real one, and the network is blocked: every attempt to connect is recorded and checked.

Only the standard library (`unittest`) and HomeCoin's own packages are needed. From the project folder:

```powershell
.venv\Scripts\python.exe tests\run_tests.py              # everything, one process per module
.venv\Scripts\python.exe tests\run_tests.py --quick      # shorter fuzz (500 requests)
.venv\Scripts\python.exe tests\run_tests.py regression   # one module: regression, fuzz, upgrade or linux
```

| File | What it checks |
|---|---|
| `harness.py` | the throwaway installation: temporary data folder, blocked network, faster key derivation (same code), test client, collection of server errors |
| `test_regression.py` | security, input validation, guards against data corruption, calculations, import and export, backups, signed updates, languages and currencies |
| `test_fuzz.py` | thousands of random and malformed requests and files: no server error is allowed, and the database must stay consistent |
| `test_upgrade.py` | data created by the code of earlier releases (from the git tags) opens in this version with the same rows and balances, twice, and matches the backup made by the old version |
| `test_linux.py` | Linux desktop files, folder permissions and one-click update; most of it also runs on Windows |
| `linux-package.sh` | the real Linux package: install, start, update, uninstall. Only for containers and GitHub Actions: it installs into the current `HOME` |

GitHub Actions runs all of this on Windows and Linux at every push (`.github/workflows/tests.yml`), and tries the Linux package on several distributions.
