"""storage_audit and verify_copy: config loading, path rules, scan -> index -> dupes on a temp tree."""
import contextlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

_STORAGE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _STORAGE not in sys.path:
    sys.path.insert(0, _STORAGE)

import storage_audit as sa  # noqa: E402
import storage_audit_ui as ui  # noqa: E402
import verify_copy as vc  # noqa: E402


def write(path, data=b"", mtime=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)
    if mtime is not None:
        os.utime(path, (mtime, mtime))


class TempDirTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name

    def config(self, roots, **extra):
        path = os.path.join(self.tmp, "config.json")
        with open(path, "w") as f:
            json.dump({"db_path": os.path.join(self.tmp, "db", "catalogue.sqlite"), "roots": roots, **extra}, f)
        return path


class ConfigTests(TempDirTest):
    def test_defaults_and_expansion(self):
        cfg = sa.load_config(self.config({"Home": "~/x"}))
        self.assertEqual(cfg["roots"]["Home"], os.path.expanduser("~/x"))
        self.assertEqual(cfg["report_dir"], os.path.join(self.tmp, "reports"))
        self.assertEqual(cfg["exclude_names"], sa.DEFAULT_EXCLUDE)
        self.assertEqual(cfg["carve_out"], [])
        self.assertEqual(cfg["min_dupe_bytes"], 1_000_000)

    def test_example_config_loads(self):
        cfg = sa.load_config(os.path.join(_STORAGE, "config.example.json"))
        self.assertIn("Macintosh-HD", cfg["roots"])

    def test_pointer_is_followed_once(self):
        real = self.config({"A": "/a"})
        ptr = os.path.join(self.tmp, "ptr.json")
        with open(ptr, "w") as f:
            json.dump({"config_file": "config.json"}, f)  # relative to the pointer's folder
        self.assertEqual(sa.load_config(ptr)["roots"], {"A": "/a"})
        chained = os.path.join(self.tmp, "chained.json")
        with open(chained, "w") as f:
            json.dump({"config_file": ptr}, f)
        with self.assertRaises(SystemExit):
            sa.load_config(chained)
        self.assertTrue(os.path.exists(real))

    def test_missing_config_exits(self):
        with self.assertRaises(SystemExit):
            sa.load_config(os.path.join(self.tmp, "nope.json"))

    def test_env_var_wins(self):
        with mock.patch.dict(os.environ, {"STORAGE_AUDIT_CONFIG": "/some/where.json"}):
            self.assertEqual(sa.default_config_path(), "/some/where.json")


class PathRuleTests(unittest.TestCase):
    def cfg(self, roots, **extra):
        return {"roots": roots, "exclude_paths": [], "carve_out": [], **extra}

    def test_whole_disk_skips_volumes_but_a_drive_does_not(self):
        self.assertIn("/Volumes", sa.excluded_paths(self.cfg({}), "/"))
        self.assertEqual(sa.excluded_paths(self.cfg({}), "/Volumes/Drive"), set())

    def test_carve_out_is_skipped_by_the_containing_root(self):
        cfg = self.cfg({"Big": "/data", "Photos": "/data/photos"}, carve_out=["Photos"])
        self.assertEqual(sa.excluded_paths(cfg, "/data"), {"/data/photos"})
        self.assertEqual(sa.root_overlaps(cfg), [])

    def test_nested_roots_are_reported(self):
        cfg = self.cfg({"Big": "/data", "Photos": "/data/photos", "Other": "/database"})
        self.assertEqual(sa.root_overlaps(cfg), [("Photos", "Big")])

    def test_drive_under_volumes_is_not_an_overlap_with_whole_disk(self):
        self.assertEqual(sa.root_overlaps(self.cfg({"HD": "/", "Drive": "/Volumes/Drive"})), [])


class HelperTests(TempDirTest):
    def test_fmt(self):
        self.assertEqual(sa.fmt(512), "512 B")
        self.assertEqual(sa.fmt(1536), "1.5 KB")
        self.assertEqual(sa.fmt(5 * 1024 ** 5), "5,120.0 TB")

    def test_partial_hash_reads_head_and_tail(self):
        size = 65536 * 3
        a, b, c = (os.path.join(self.tmp, n) for n in "abc")
        write(a, b"x" * size)
        write(b, b"x" * size)
        write(c, b"x" * (size - 1) + b"y")  # differs only in the last byte
        self.assertEqual(sa.partial_hash(a, size), sa.partial_hash(b, size))
        self.assertNotEqual(sa.partial_hash(a, size), sa.partial_hash(c, size))
        self.assertEqual(sa.full_hash(a), sa.full_hash(b))


class ScanIndexDupesTests(TempDirTest):
    """End to end on a throwaway tree: nothing outside the temp folder is read or written."""

    def setUp(self):
        super().setUp()
        self.root = os.path.join(self.tmp, "drive")
        blob = os.urandom(2048)
        write(os.path.join(self.root, "Photos", "2020", "a.JPG"), blob)
        write(os.path.join(self.root, "Photos", "2021", "copy.jpg"), blob)
        write(os.path.join(self.root, "Docs", "note.pdf"), b"pdf")
        write(os.path.join(self.root, "Catalogs", "Main.lrcat"), b"catalogue")
        write(os.path.join(self.root, "loose.txt"), b"hi")
        write(os.path.join(self.root, ".Trashes", "gone.jpg"), blob)  # excluded by name
        self.cfg = sa.load_config(self.config({"Drive": self.root, "Absent": os.path.join(self.tmp, "unmounted")},
                                              min_dupe_bytes=1, report_dir=os.path.join(self.tmp, "out")))
        # the cmd_* functions leave their connection to process exit (fine for a CLI); close them per test
        real_db = sa.db

        def tracked_db(cfg):
            con = real_db(cfg)
            self.addCleanup(con.close)
            return con
        patcher = mock.patch.object(sa, "db", tracked_db)
        patcher.start()
        self.addCleanup(patcher.stop)

    def con(self):
        con = sqlite3.connect(self.cfg["db_path"])
        self.addCleanup(con.close)
        return con

    def quiet(self, fn, *args):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            fn(*args)
        return out.getvalue()

    def test_scan_index_dupes_report(self):
        out = self.quiet(sa.cmd_scan, self.cfg, set())
        self.assertIn("[skip] Absent", out)
        con = self.con()
        files = {r: (k, t) for r, k, t in con.execute("SELECT rel, kind, top FROM files")}
        self.assertEqual(set(files), {"Photos/2020/a.JPG", "Photos/2021/copy.jpg", "Docs/note.pdf",
                                      "Catalogs/Main.lrcat", "loose.txt"})
        self.assertEqual(files["Photos/2020/a.JPG"], ("photo", "Photos"))
        self.assertEqual(files["loose.txt"], ("document", "(root)"))
        self.assertEqual(files["Catalogs/Main.lrcat"][0], "lightroom")
        self.assertEqual(con.execute("SELECT nfiles FROM scans WHERE root='Drive'").fetchone()[0], 5)

        dirs = {(p, n): (f, b) for p, n, f, b in con.execute("SELECT parent, name, files, bytes FROM dirs")}
        self.assertEqual(dirs[("", "Photos")], (2, 4096))  # rolled up from both year folders
        self.assertEqual(dirs[("Photos", "2020")], (1, 2048))
        self.assertEqual(con.execute("SELECT kind, rel FROM finds").fetchall(), [("lrcat", "Catalogs/Main.lrcat")])

        self.quiet(sa.cmd_dupes, self.cfg, False, None)
        hashed = dict(con.execute("SELECT rel, phash FROM files WHERE phash IS NOT NULL"))
        self.assertEqual(set(hashed), {"Photos/2020/a.JPG", "Photos/2021/copy.jpg"})
        self.assertEqual(len(set(hashed.values())), 1)

        ui.CFG = self.cfg
        d = ui.api_dupes()
        self.assertEqual((d["groups"], d["reclaimable"]), (1, 2048))
        self.assertTrue(ui.is_indexed("Drive"))
        path = ui.write_index(self.cfg)
        self.assertEqual(path, os.path.join(self.tmp, "out", "index.html"))
        with open(path) as f:
            self.assertIn("const DATA=", f.read())

    def test_rescan_replaces_old_rows(self):
        self.quiet(sa.cmd_scan, self.cfg, {"Drive"})
        os.remove(os.path.join(self.root, "loose.txt"))
        self.quiet(sa.cmd_scan, self.cfg, {"Drive"})
        rels = [r for (r,) in self.con().execute("SELECT rel FROM files")]
        self.assertNotIn("loose.txt", rels)
        self.assertEqual(len(rels), 4)


class VerifyCopyTests(TempDirTest):
    def run_main(self, *argv):
        with mock.patch.object(sys, "argv", ["verify_copy.py", *argv]), \
                contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as cm:
                vc.main()
        return cm.exception.code, out.getvalue()

    def test_regenerable(self):
        self.assertTrue(vc.regenerable("Lib.fcpbundle/Thumbnail Media/x.png"))
        self.assertTrue(vc.regenerable("a/b/.DS_Store"))
        self.assertFalse(vc.regenerable("a/b/clip.mov"))

    def test_walk_skips_system_dirs(self):
        write(os.path.join(self.tmp, "a", "keep.txt"), b"1")
        write(os.path.join(self.tmp, "a", "@eaDir", "thumb.jpg"), b"2")
        self.assertEqual([r for r, _, _ in vc.walk(os.path.join(self.tmp, "a"))], ["keep.txt"])

    def test_verdicts(self):
        src, dst = os.path.join(self.tmp, "src"), os.path.join(self.tmp, "dst")
        t = 1_600_000_000
        write(os.path.join(src, "same.mov"), b"abc", t)
        write(os.path.join(dst, "same.mov"), b"abc", t)
        write(os.path.join(src, ".DS_Store"), b"x", t)  # regenerable, ignored even though missing
        write(os.path.join(src, "edited.mov"), b"a", t)
        write(os.path.join(dst, "edited.mov"), b"ab", t + 100)  # destination is the live copy
        self.assertEqual(self.run_main(src, dst)[0], 0)

        write(os.path.join(src, "only_here.mov"), b"z", t)
        write(os.path.join(src, "stale.mov"), b"new", t + 100)
        write(os.path.join(dst, "stale.mov"), b"old", t)
        code, out = self.run_main(src, dst)
        self.assertEqual(code, 1)
        self.assertIn("missing: 1", out)
        self.assertIn("src-newer: 1", out)

    def test_hash_finds_silent_corruption(self):
        src, dst = os.path.join(self.tmp, "src"), os.path.join(self.tmp, "dst")
        t = 1_600_000_000
        write(os.path.join(src, "clip.mov"), b"good", t)
        write(os.path.join(dst, "clip.mov"), b"bad!", t)
        self.assertEqual(self.run_main(src, dst)[0], 0)
        code, out = self.run_main(src, dst, "--hash")
        self.assertEqual(code, 1)
        self.assertIn("hash-diff: 1", out)


if __name__ == "__main__":
    unittest.main()
