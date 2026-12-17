import io
import os
import time
import unittest

from helpers import FakeArr, FakePlexSource, TreeCase

import plex_audit as pa
import plex_fix as pf
from common import CATEGORIES, TRASH_DIRNAME, latest_run, load_issues, load_libraries


def files(root):
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())


class FixTests(TreeCase):
    def audit(self, *kinds, **kw):
        libs = self.libs(*kinds)
        auditor = pa.Auditor(libs, db=self.db, log=lambda m: None, **kw)
        auditor.run()
        return pa.save_run(self.db, time.time(), libs, auditor, "")

    def fix(self, apply=True, categories=CATEGORIES, plex=None, arrs=()):
        run = latest_run(self.db)
        issues = [i for i in load_issues(self.db, run["id"]) if i.fix]
        out = io.StringIO()
        fixer = pf.Fixer(self.db, load_libraries(self.db, run["id"]), apply=apply, plex=plex,
                         arrs=arrs, out=out)
        code = fixer.run(issues, run["id"], list(categories))
        return code, out.getvalue(), fixer

    def make_mess(self):
        self.touch("Movies/Alien (1979)/alien.1979.mkv")
        self.touch("Movies/Alien (1979)/random.en.srt")
        self.touch("Movies/Alien (1979)/RARBG.url")
        self.touch("Movies/Alien (1979)/Sample/sample.mkv")
        self.touch("Movies/Gladiator.2000.720p.MKV")
        self.touch("Movies/Old/.DS_Store")
        self.touch("TV/Show (2020)/S1/Show.S01E01.mkv")
        self.touch("TV/Show (2020)/Show.S01E02.mkv")

    def test_dry_run_changes_nothing(self):
        self.make_mess()
        before = files(self.tmp)
        self.audit("movie", "tv")
        code, out, fixer = self.fix(apply=False)
        self.assertEqual(code, 0)
        self.assertEqual(files(self.tmp), before)
        self.assertIn("Add --apply", out)
        self.assertGreater(fixer.done, 5)
        self.assertEqual(out.count("RARBG.url"), 1)      # listed once, not again under empty-dirs

    def test_apply_then_undo(self):
        self.make_mess()
        before = files(self.tmp)
        self.audit("movie", "tv")
        code, out, _ = self.fix()
        self.assertEqual(code, 0, out)
        after = files(self.tmp)
        self.assertIn("Movies/Gladiator (2000)/Gladiator (2000).mkv", after)
        self.assertIn("Movies/Alien (1979)/alien.1979.en.srt", after)
        self.assertIn("TV/Show (2020)/Season 01/Show.S01E01.mkv", after)
        self.assertIn("TV/Show (2020)/Season 01/Show.S01E02.mkv", after)
        self.assertFalse((self.movies / "Old").exists())
        self.assertFalse((self.movies / "Alien (1979)/Sample").exists())
        trashed = [f for f in after if TRASH_DIRNAME in f]
        self.assertEqual(sorted(os.path.basename(f) for f in trashed), [".DS_Store", "RARBG.url", "sample.mkv"])

        # A second audit is clean apart from the gap-free TV show.
        self.audit("movie", "tv")
        remaining = [i for i in load_issues(self.db, latest_run(self.db)["id"]) if i.fix]
        self.assertEqual(remaining, [])

        out = io.StringIO()
        self.assertEqual(pf.undo(self.db, None, out=out), 0, out.getvalue())
        self.assertEqual([f for f in files(self.tmp) if not f.endswith("sqlite")],
                         [f for f in before if not f.endswith("sqlite")])
        # Folders the fix created are gone again, and so is the emptied trash.
        self.assertFalse((self.movies / "Gladiator (2000)").exists())
        self.assertFalse((self.movies / TRASH_DIRNAME).exists())

    def test_only_selected_categories(self):
        self.make_mess()
        self.audit("movie")
        self.fix(categories=["junk"])
        self.assertFalse((self.movies / "Alien (1979)/RARBG.url").exists())
        self.assertTrue((self.movies / "Gladiator.2000.720p.MKV").exists())

    def test_skips_when_target_appeared_or_source_gone(self):
        self.touch("Movies/Gladiator.2000.mkv")
        self.touch("Movies/Alien (1979)/RARBG.url")
        self.audit("movie")
        self.touch("Movies/Gladiator (2000)/Gladiator (2000).mkv", size=5)   # appeared since the audit
        (self.movies / "Alien (1979)/RARBG.url").unlink()
        code, out, fixer = self.fix()
        self.assertEqual(fixer.skipped, 2, out)
        self.assertEqual((self.movies / "Gladiator (2000)/Gladiator (2000).mkv").stat().st_size, 5)
        self.assertTrue((self.movies / "Gladiator.2000.mkv").exists())

    def test_empty_dir_that_gained_a_file_is_kept(self):
        self.touch("Movies/Old/.DS_Store")
        self.audit("movie")
        self.touch("Movies/Old/New (2025).mkv")
        _, out, fixer = self.fix(categories=["empty-dirs"])
        self.assertTrue((self.movies / "Old/New (2025).mkv").exists())
        self.assertIn("has appeared", out)

    def test_plex_actions_and_rescan(self):
        self.touch("Movies/Alien (1979)/RARBG.url")
        self.audit("movie")
        run_id = latest_run(self.db)["id"]
        # Add Plex issues by hand.
        self.db.executemany("INSERT INTO issue VALUES (?,?,?,?,?,?,?)", [
            (run_id, "Movies", "plex_unmatched", "warning", "x", "", '{"category":"plex","op":"refresh","section":"1","rating_key":"42"}'),
            (run_id, "Movies", "plex_not_scanned", "warning", "y", "", '{"category":"plex","op":"scan","section":"1","path":"/data/movies/New"}'),
            (run_id, "Movies", "plex_missing_file", "warning", "z", "", '{"category":"plex","op":"empty_trash","section":"1"}'),
        ])
        plex = FakePlexSource()
        code, out, _ = self.fix(plex=plex)
        self.assertEqual(code, 0, out)
        self.assertEqual(plex.calls, [("scan", "1", "/data/movies/New"), ("empty_trash", "1"), ("refresh", "42")])

    def test_plex_rescan_after_file_changes(self):
        self.touch("Movies/Alien (1979)/RARBG.url")
        self.audit("movie")
        plex = FakePlexSource()
        self.fix(plex=plex)
        self.assertEqual(plex.calls, [("scan", "1", None)])

    def test_arr_rename_is_delegated(self):
        f = self.touch("Movies/Alien (1979)/aln.mkv")
        from arr import ArrTitle, RenameSuggestion
        radarr = FakeArr("radarr", [ArrTitle(7, "Alien", 1979, str(self.movies / "Alien (1979)"))],
                         renames={7: [RenameSuggestion(7, 70, str(f), str(f.with_name("Alien (1979).mkv")))]})
        self.audit("movie", arrs=[radarr])
        self.fix(arrs=[radarr])
        self.assertEqual(radarr.renamed, [(7, [70])])
        self.assertTrue(f.exists())          # we didn't touch the file ourselves

    def test_purge(self):
        self.touch("Movies/Alien (1979)/Alien (1979).mkv")
        old = self.movies / TRASH_DIRNAME / "20200101-000000"
        new = self.movies / TRASH_DIRNAME / time.strftime(pf.STAMP_FMT)
        self.touch(str(old / "a.url"), root=self.tmp)
        self.touch(str(new / "b.url"), root=self.tmp)
        self.audit("movie")
        out = io.StringIO()
        pf.purge(load_libraries(self.db, latest_run(self.db)["id"]), 30, dry_run=False, out=out)
        self.assertFalse(old.exists())
        self.assertTrue(new.exists())


class PlexSourceTests(unittest.TestCase):
    """PlexSource against a fake Plex server, to check how python-plexapi is used."""

    def test_reads_and_actions(self):
        from fake_plex import FakePlex, movie
        from common import PlexSource
        fake = FakePlex()
        self.addCleanup(fake.close)
        fake.movies = [movie(1, "Alien", 1979, "plex://movie/1", "/t", "/data/movies/Alien (1979)/Alien (1979).mkv"),
                       movie(2, "Heat", 1995, "local://2", "", "/data/movies/Heat/Heat.mkv")]
        plex = PlexSource(fake.url, "token")
        self.assertIn("TestPlex", plex.name)
        self.assertEqual([(s.key, s.kind, s.locations) for s in plex.sections()],
                         [("1", "movie", ["/data/movies"]), ("2", "tv", ["/data/tv"])])
        items = plex.items("1", "movie")
        self.assertEqual([(i.title, i.year, i.unmatched, i.files) for i in items], [
            ("Alien", 1979, False, ["/data/movies/Alien (1979)/Alien (1979).mkv"]),
            ("Heat", 1995, True, ["/data/movies/Heat/Heat.mkv"])])
        plex.scan("1", "/data/movies/Heat")
        plex.empty_trash("1")
        calls = [(m, p, q.get("path")) for m, p, q in fake.requests if "refresh" in p or "Trash" in p]
        self.assertEqual(calls, [("GET", "/library/sections/1/refresh", "/data/movies/Heat"),
                                 ("PUT", "/library/sections/1/emptyTrash", None)])


if __name__ == "__main__":
    unittest.main()
