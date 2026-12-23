"""Linux version: desktop files, folder permissions, one-click update. Except where noted, these tests also run on Windows
(the code under test only writes files in throwaway folders). The real package is tested by tests/linux-package.sh.
"""
import io
import os
import tarfile
import unittest
from pathlib import Path
from unittest import mock

import harness as h

from homecoin import db as dbm, linux, security, updater


class Result:
    def __init__(self, code=0, err=""):
        self.returncode, self.stdout, self.stderr = code, "", err


class Desktop(unittest.TestCase):
    def setUp(self):
        self.home = h.TMP / f"home-{self._testMethodName}"
        self.home.mkdir()
        self.base = self.home / "app"
        (self.base / "python" / "bin").mkdir(parents=True)
        (self.base / "python" / "bin" / "python3").write_bytes(b"")
        self.calls = []
        env = {"HOME": str(self.home), "USERPROFILE": str(self.home), "XDG_DATA_HOME": "", "XDG_CONFIG_HOME": "relative/ignored"}
        for p in (mock.patch.dict(os.environ, env), mock.patch.object(linux, "_tool", lambda *a: self.calls.append(a))):
            p.start()
            self.addCleanup(p.stop)

    def test_install_choices_and_uninstall(self):
        f = linux.files()
        self.assertTrue(all(self.home in p.parents for p in f.values()), f)  # a relative XDG folder is ignored
        linux.install(base=self.base)
        self.assertEqual({k for k, p in f.items() if p.exists()}, {"menu", "link", "command"})  # no autostart unless asked
        linux.install(True, base=self.base)
        self.assertIn('"--background"', f["autostart"].read_text("utf-8"))
        linux.install(base=self.base)  # an update keeps the choice
        self.assertTrue(f["autostart"].exists())
        linux.install(False, base=self.base)
        self.assertFalse(f["autostart"].exists())
        linux.uninstall()
        self.assertFalse(any(p.exists() for p in f.values()))
        linux.uninstall()  # nothing left: not an error

    def test_someone_elses_command_is_kept(self):
        cmd = linux.files()["command"]
        cmd.parent.mkdir(parents=True)
        cmd.write_text("#!/bin/sh\necho mine\n")
        linux.install(base=self.base)
        linux.uninstall()
        self.assertEqual(cmd.read_text(), "#!/bin/sh\necho mine\n")

    def test_link_never_receives_its_text(self):
        linux.register_link(base=self.base)
        text = linux.files()["link"].read_text("utf-8")
        exec_ = next(x for x in text.splitlines() if x.startswith("Exec="))
        self.assertIn("MimeType=x-scheme-handler/homecoin;", text)
        self.assertIn('"--no-browser"', exec_)
        self.assertNotIn("%", exec_)  # no field code: a page can only start HomeCoin
        self.assertNotIn("--port", exec_)
        n = len(self.calls)
        linux.register_link(base=self.base)  # unchanged: the desktop tools are not run at every start
        self.assertEqual(len(self.calls), n)
        linux.register_link(8799, base=self.base)
        self.assertIn('"--port" "8799"', linux.files()["link"].read_text("utf-8"))

    def test_exec_quoting(self):
        self.assertEqual(linux.exec_line(["/a b/100%", 'q"$`']), r'"/a b/100%%" "q\\"\\$\\`"')
        self.assertRaises(ValueError, linux.exec_line, ["/a\nExec=evil"])

    def test_bundled_python_ignores_the_users_environment(self):
        self.assertEqual(linux.python_args(self.base)[1:], ["-E", "-s"])
        self.assertEqual(len(linux.python_args(self.home)), 1)  # a source copy: the Python that is running


@unittest.skipIf(os.name == "nt", "Linux only")
class Permissions(unittest.TestCase):
    def test_data_folder(self):
        d = h.TMP / "mode-test"
        d.mkdir()
        d.chmod(0o755)
        self.assertEqual(len(security.data_dir_access(d)), 1)
        self.assertEqual(security.restrict_data_dir(d), [])
        self.assertEqual(d.stat().st_mode & 0o777, 0o700)
        self.assertEqual(security.data_dir_access(d), [])
        self.assertIsNone(security.data_dir_access(d / "missing"))


class Update(unittest.TestCase):
    def setUp(self):
        self.root = h.TMP / f"upd-{self._testMethodName}"
        self.base = self.root / "app"
        for rel, text in {"run.py": "# old", "homecoin/app.py": 'VERSION = "1.0.0"', "homecoin/gone.py": "#",
                          "python/bin/python3": "", updater.LINUX_MARK: ""}.items():
            f = self.base / rel
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(text)

    def package(self, extra=(), skip=()):
        f = self.root / "p.tar.gz"
        with tarfile.open(f, "w:gz") as t:
            for name in ("run.py", "homecoin/app.py", "python/bin/python3"):
                if name not in skip:
                    self.add(t, f"HomeCoin/{name}", b'VERSION = "9.9.9"')
            for ti, d in extra:
                t.addfile(ti, io.BytesIO(d))
        return f

    @staticmethod
    def add(t, name, data):
        ti = tarfile.TarInfo(name)
        ti.size, ti.mode = len(data), 0o755
        t.addfile(ti, io.BytesIO(data))

    def untouched(self):
        self.assertEqual((self.base / "homecoin" / "app.py").read_text(), 'VERSION = "1.0.0"')
        self.assertTrue((self.base / "homecoin" / "gone.py").exists())
        self.assertFalse(self.base.with_name("app.new").exists())  # nothing left behind

    def test_kind(self):
        self.assertEqual(updater.install_kind(self.base), "linux")
        (self.base / updater.LINUX_MARK).unlink()  # only extracted, not installed: a folder that is not ours to replace
        self.assertEqual(updater.install_kind(self.base), "unknown")

    def test_swap(self):
        ran = []
        previous = updater.apply_linux(self.package(), base=self.base, run=lambda cmd, **k: ran.append((cmd, k)) or Result())
        self.assertEqual((self.base / "homecoin" / "app.py").read_text(), 'VERSION = "9.9.9"')
        self.assertFalse((self.base / "homecoin" / "gone.py").exists())
        self.assertEqual((previous / "homecoin" / "app.py").read_text(), 'VERSION = "1.0.0"')
        self.assertEqual(updater.install_kind(self.base), "linux")  # it can update itself again
        self.assertFalse(self.base.with_name("app.new").exists())
        cmd, k = ran[0]
        self.assertIn("app.new", cmd[0])  # the new version is tried before the swap…
        self.assertNotEqual(Path(k["env"]["HOMECOIN_DATA_DIR"]), dbm.DATA_DIR)  # …never on the real data

    def test_new_version_that_does_not_start(self):
        for run in (lambda *a, **k: Result(1, "GLIBC_2.99 not found"), mock.Mock(side_effect=OSError("no exec"))):
            with self.assertRaises(updater.UpdateError):
                updater.apply_linux(self.package(), base=self.base, run=run)
            self.untouched()

    def test_failed_swap_is_undone(self):
        real, new = os.replace, self.base.with_name("app.new")

        def replace(a, b):
            if new in Path(a).parents:
                raise OSError("disk error")
            real(a, b)
        with mock.patch.object(updater.os, "replace", replace), self.assertRaises(updater.UpdateError):
            updater.apply_linux(self.package(), base=self.base, run=lambda *a, **k: Result())
        self.untouched()

    def test_bad_packages_refused(self):
        def link(name, target, kind=tarfile.SYMTYPE):
            ti = tarfile.TarInfo(name)
            ti.type, ti.linkname = kind, target
            return ti, b""
        for extra in ([(tarfile.TarInfo("evil.py"), b"")], [(tarfile.TarInfo("HomeCoin/../evil.py"), b"")],
                      [(tarfile.TarInfo("/etc/evil"), b"")], [(tarfile.TarInfo("HomeCoin/data/homecoin.db"), b"")],
                      [link("HomeCoin/out", "../../../outside")], [link("HomeCoin/hard", "HomeCoin/run.py", tarfile.LNKTYPE)]):
            with self.assertRaises(updater.UpdateError, msg=extra[0][0].name):
                updater.apply_linux(self.package(extra), base=self.base, run=lambda *a, **k: Result())
            self.untouched()
        with self.assertRaises(updater.UpdateError):
            updater.apply_linux(self.package(skip=("run.py",)), base=self.base, run=lambda *a, **k: Result())
        f = self.root / "broken.tar.gz"
        f.write_bytes(self.package().read_bytes()[:60])
        with self.assertRaises(updater.UpdateError):
            updater.apply_linux(f, base=self.base, run=lambda *a, **k: Result())
        self.untouched()

    def test_data_inside_the_program_is_never_swapped_away(self):
        with mock.patch.object(dbm, "DATA_DIR", self.base / "mydata"), self.assertRaises(updater.UpdateError) as e:
            updater.apply_linux(self.package(), base=self.base, run=lambda *a, **k: Result())
        self.assertIn("inside the program folder", str(e.exception))
        self.untouched()

    def test_right_file_for_each_installation(self):
        files = {k: {"name": f"f-{k}", "size": 1, "sha256": "0" * 64} for k in ("installer", "zip", "linux")}
        asked = []
        with mock.patch.object(updater, "_get", lambda url, *a, **k: asked.append(url.rsplit("/", 1)[1]) or (None, 0, "")):
            for kind in files:
                self.assertRaises(updater.UpdateError, updater.download, {"version": "9.9.9", "files": files}, kind)
            self.assertEqual(asked, ["f-installer", "f-zip", "f-linux"])
            files.pop("linux")  # a release without the Linux package: never another system's file
            self.assertRaises(updater.UpdateError, updater.download, {"version": "9.9.9", "files": files}, "linux")
            self.assertEqual(len(asked), 3)
