import io
import json
import unittest
from pathlib import Path

from helpers import FakeArr, FakePlexSource, TreeCase

import plex_audit as pa
from arr import ArrTitle, MissingEpisode, RenameSuggestion
from common import PathMap, PlexItem, PlexSection, parse_libraries


def run(case, *kinds, **kw):
    auditor = pa.Auditor(case.libs(*kinds), db=case.db, log=lambda m: None, **kw)
    issues = auditor.run()
    return auditor, issues


def codes(issues, path=None):
    return sorted(i.code for i in issues if path is None or i.path == str(path))


class NameTests(unittest.TestCase):
    def test_parse_episode(self):
        self.assertEqual(pa.parse_episode("Show.S01E02.720p"), (1, [2]))
        self.assertEqual(pa.parse_episode("Show - s01e02e03 - Title"), (1, [2, 3]))
        self.assertEqual(pa.parse_episode("Show S02E01-03"), (2, [1, 2, 3]))
        self.assertEqual(pa.parse_episode("show.3x07.hdtv"), (3, [7]))
        self.assertEqual(pa.parse_episode("Show S01E02 1080p x264"), (1, [2]))
        self.assertIsNone(pa.parse_episode("Movie.1920x1080"))
        self.assertIsNone(pa.parse_episode("Show 2020-01-05"))

    def test_parse_movie_name(self):
        self.assertEqual(pa.parse_movie_name("Alien (1979)"), ("Alien", 1979))
        self.assertEqual(pa.parse_movie_name("Alien (1979) {imdb-tt0078748}"), ("Alien", 1979))
        self.assertEqual(pa.parse_movie_name("the.matrix.1999.1080p.bluray"), ("The Matrix", 1999))
        self.assertEqual(pa.parse_movie_name("2001.A.Space.Odyssey.1968.mkv"), ("2001 A Space Odyssey", 1968))
        self.assertEqual(pa.parse_movie_name("Blade_Runner_2049_2017_2160p"), ("Blade Runner 2049", 2017))
        self.assertIsNone(pa.parse_movie_name("Home Movies"))

    def test_clean_name(self):
        self.assertEqual(pa.clean_name("Star Wars: A New Hope (1977).mkv"), "Star Wars - A New Hope (1977).mkv")
        self.assertEqual(pa.clean_name("What?  Now .mkv"), "What Now.mkv")
        self.assertEqual(pa.clean_name("Folder. ", is_dir=True), "Folder")
        self.assertEqual(pa.clean_name("Fine (2000).mkv"), "Fine (2000).mkv")

    def test_sub_suffix(self):
        self.assertEqual(pa.sub_suffix("Movie.2000.BluRay.DTS.en.srt"), ".en")
        self.assertEqual(pa.sub_suffix("whatever.eng.forced.srt"), ".eng.forced")
        self.assertEqual(pa.sub_suffix("Movie.English.srt"), ".en")
        self.assertEqual(pa.sub_suffix("2_English.srt"), ".en")
        self.assertEqual(pa.sub_suffix("Movie.srt"), "")

    def test_season_of_dir(self):
        self.assertEqual(pa.season_of_dir("Season 1"), (1, True))
        self.assertEqual(pa.season_of_dir("Season 01"), (1, True))
        self.assertEqual(pa.season_of_dir("Specials"), (0, True))
        self.assertEqual(pa.season_of_dir("S2"), (2, False))
        self.assertEqual(pa.season_of_dir("season.03"), (3, False))
        self.assertEqual(pa.season_of_dir("Extras"), (None, False))

    def test_path_map(self):
        m = PathMap("/data=/media,/data/tv=/tv")
        self.assertEqual(m.to_local("/data/movies/a.mkv"), "/media/movies/a.mkv")
        self.assertEqual(m.to_local("/data/tv/show/a.mkv"), "/tv/show/a.mkv")
        self.assertEqual(m.to_local("/database/a"), "/database/a")
        self.assertEqual(m.to_remote("/media/movies"), "/data/movies")
        with self.assertRaises(ValueError):
            PathMap("nonsense")

    def test_parse_libraries(self):
        self.assertEqual(parse_libraries("movie:/m, tv:/t=TV Shows"),
                         [("movie", "/m", "m"), ("tv", "/t", "TV Shows")])
        with self.assertRaises(ValueError):
            parse_libraries("films:/m")


class CommonChecks(TreeCase):
    def test_junk_partial_zero_and_empty(self):
        self.touch("Movies/Alien (1979)/Alien (1979).mkv")
        junk = self.touch("Movies/Alien (1979)/RARBG.url")
        part = self.touch("Movies/Alien (1979)/x.mkv.part")
        sample = self.touch("Movies/Alien (1979)/Sample/alien-sample.mkv")
        zero = self.touch("Movies/Heat (1995)/Heat (1995).mkv", size=0)
        self.touch("Movies/Old/sub/.DS_Store")
        _, issues = run(self, "movie")
        self.assertEqual(codes(issues, junk), ["junk_file"])
        self.assertEqual(codes(issues, part), ["partial_file"])
        self.assertEqual(codes(issues, sample), ["junk_file"])
        self.assertEqual(codes(issues, zero), ["zero_byte"])
        empties = [i.path for i in issues if i.code == "empty_dir"]
        # Only the topmost empty folder is reported.
        self.assertIn(str(self.movies / "Old"), empties)
        self.assertNotIn(str(self.movies / "Old/sub"), empties)
        self.assertIn(str(self.movies / "Alien (1979)/Sample"), empties)

    def test_bad_name_and_ext_case(self):
        bad = self.touch("Movies/Alien (1979)/Alien (1979)  Extended?.mkv")
        upper = self.touch("Movies/Heat (1995)/Heat (1995).MKV")
        _, issues = run(self, "movie")
        fix = next(i.fix for i in issues if i.code == "bad_name")
        self.assertEqual(fix["moves"][0][1], str(bad.with_name("Alien (1979) Extended.mkv")))
        self.assertEqual(codes(issues, upper), ["ext_case"])

    def test_orphan_subtitle(self):
        self.touch("Movies/Alien (1979)/Alien (1979).mkv")
        ok = self.touch("Movies/Alien (1979)/Alien (1979).en.srt")
        orphan = self.touch("Movies/Alien (1979)/alien.1979.bluray.en.forced.srt")
        subs_dir = self.touch("Movies/Alien (1979)/Subs/2_English.srt")
        _, issues = run(self, "movie")
        self.assertEqual(codes(issues, ok), [])
        fix = next(i.fix for i in issues if i.path == str(orphan))
        self.assertEqual(fix["moves"][0][1], str(self.movies / "Alien (1979)/Alien (1979).en.forced.srt"))
        fix = next(i.fix for i in issues if i.path == str(subs_dir))
        # Subs/ folder: moved up beside the video. The .en.srt name is taken, so no fix.
        self.assertIsNone(fix)

    def test_hidden_and_trash_folders_skipped(self):
        self.touch("Movies/.cleanup-trash/20260101-000000/x.url")
        self.touch("Movies/@eaDir/thumb.jpg")
        _, issues = run(self, "movie")
        self.assertEqual(issues, [])


class MovieChecks(TreeCase):
    def test_movie_at_root_gets_folder(self):
        f = self.touch("Movies/The.Matrix.1999.1080p.mkv")
        sub = self.touch("Movies/The.Matrix.1999.1080p.en.srt")
        _, issues = run(self, "movie")
        issue = next(i for i in issues if i.code == "movie_not_in_folder")
        self.assertEqual(issue.fix["moves"], [
            [str(f), str(self.movies / "The Matrix (1999)/The Matrix (1999).mkv")],
            [str(sub), str(self.movies / "The Matrix (1999)/The Matrix (1999).en.srt")]])

    def test_missing_year_from_scene_name(self):
        self.touch("Movies/Heat.1995.1080p.BluRay/Heat.mkv")
        self.touch("Movies/Home Videos/clip.mkv")
        _, issues = run(self, "movie")
        heat = next(i for i in issues if i.path == str(self.movies / "Heat.1995.1080p.BluRay"))
        self.assertEqual(heat.fix["moves"][0][1], str(self.movies / "Heat (1995)"))
        home = next(i for i in issues if i.path == str(self.movies / "Home Videos"))
        self.assertEqual(home.code, "movie_missing_year")
        self.assertIsNone(home.fix)

    def test_name_mismatch_single_parts_and_versions(self):
        f = self.touch("Movies/Alien (1979)/aln-1080p {edition-Director's Cut}.mkv")
        self.touch("Movies/Heat (1995)/heat-cd1.avi")
        self.touch("Movies/Heat (1995)/heat-cd2.avi")
        self.touch("Movies/Ran (1985)/ran-720p.mkv")
        self.touch("Movies/Ran (1985)/ran-1080p.mkv")
        _, issues = run(self, "movie")
        alien = next(i for i in issues if i.path == str(f))
        self.assertEqual(alien.fix["moves"][0][1],
                         str(self.movies / "Alien (1979)/Alien (1979) {edition-Director's Cut}.mkv"))
        heat = sorted(i.fix["moves"][0][1] for i in issues
                      if i.code == "movie_name_mismatch" and "Heat" in i.path)
        self.assertEqual(heat, [str(self.movies / "Heat (1995)/Heat (1995) - pt1.avi"),
                                str(self.movies / "Heat (1995)/Heat (1995) - pt2.avi")])
        ran = [i for i in issues if "Ran" in i.path]
        self.assertIn("movie_multiple_versions", codes(ran))
        self.assertTrue(all(i.fix is None for i in ran))

    def test_no_video_and_duplicates(self):
        self.touch("Movies/Alien (1979)/poster.jpg")
        self.touch("Movies/Heat (1995)/Heat (1995).mkv")
        self.touch("Movies/Heat (1995) {edition-Extended}/Heat (1995).mkv")
        _, issues = run(self, "movie")
        self.assertEqual(codes(issues, self.movies / "Alien (1979)"), ["movie_no_video"])
        self.assertEqual(len([i for i in issues if i.code == "duplicate_movie"]), 2)

    def test_conflicting_fixes_keep_one(self):
        # ext_case and movie_not_in_folder both want to move this file.
        f = self.touch("Movies/Gladiator.2000.MKV")
        _, issues = run(self, "movie")
        moving = [i for i in issues if i.fix and any(s == str(f) for s, _ in i.fix["moves"])]
        self.assertEqual([i.code for i in moving], ["movie_not_in_folder"])

    def test_never_overwrites(self):
        self.touch("Movies/Alien (1979)/alien.mkv")
        self.touch("Movies/Alien (1979)/Alien (1979).mkv.txt")
        self.touch("Movies/Heat 1995/Heat.mkv")
        self.touch("Movies/Heat (1995)/Heat (1995).mkv")
        _, issues = run(self, "movie")
        heat = next(i for i in issues if i.code == "movie_missing_year")
        self.assertIsNone(heat.fix)
        self.assertIn("already exists", heat.detail)


class TvChecks(TreeCase):
    def test_tv_layout(self):
        self.touch("TV/Show (2020)/S1/Show.S01E01.mkv")
        self.touch("TV/Show (2020)/S1/Show.S01E04.mkv")
        loose = self.touch("TV/Show (2020)/Show.S02E01.mkv")
        self.touch("TV/Show (2020)/Season 02/Show.S02E02.mkv")
        self.touch("TV/Show (2020)/Season 02/Show - S02E02 - Copy.mkv")
        wrong = self.touch("TV/Show (2020)/Season 02/Show.S03E01.mkv")
        odd = self.touch("TV/Show (2020)/Season 02/episode two.mkv")
        self.touch("TV/Show (2020)/Featurettes/making of.mkv")
        self.touch("TV/Daily Show/Season 2020/Daily Show 2020-01-05.mkv")
        self.touch("TV/No Year Show/Season 1/No.Year.Show.S01E01.mkv")
        _, issues = run(self, "tv")
        season = next(i for i in issues if i.code == "season_folder_name")
        self.assertEqual(season.fix["moves"][0][1], str(self.tv / "Show (2020)/Season 01"))
        loose_issue = next(i for i in issues if i.path == str(loose))
        self.assertEqual(loose_issue.code, "episode_not_in_season")
        self.assertEqual(loose_issue.fix["moves"][0][1], str(self.tv / "Show (2020)/Season 02/Show.S02E01.mkv"))
        self.assertEqual(codes(issues, wrong), ["season_mismatch"])
        self.assertEqual(codes(issues, odd), ["episode_unparsed"])
        self.assertEqual(len([i for i in issues if i.code == "duplicate_episode"]), 1)
        gaps = {i.path: i.detail for i in issues if i.code == "missing_episodes"}
        self.assertEqual(gaps, {str(self.tv / "Show (2020)/S1"): "S01: E02, E03"})
        self.assertIn("show_missing_year", codes(issues, self.tv / "No Year Show"))
        self.assertFalse(any("making of" in i.path or "Daily" in i.path for i in issues
                             if i.code != "show_missing_year"))


class MusicChecks(TreeCase):
    def test_cover(self):
        self.touch("Music/A/Album1/01.flac")
        self.touch("Music/A/Album2/01.mp3")
        self.touch("Music/A/Album2/folder.jpg")
        _, issues = run(self, "music")
        self.assertEqual([(i.code, Path(i.path).name) for i in issues], [("music_no_cover", "Album1")])


class PlexChecks(TreeCase):
    def plex(self, movies=(), shows=(), episodes=()):
        return FakePlexSource({("1", "movie"): list(movies), ("2", "show"): list(shows),
                               ("2", "episode"): list(episodes)})

    def test_movies_against_plex(self):
        good = self.touch("Movies/Alien (1979)/Alien (1979).mkv")
        self.touch("Movies/Heat (1995)/Heat (1995).mkv")
        self.touch("Movies/Ran (1985)/Ran (1985).mkv")
        self.touch("Movies/Big (1988)/Big (1988).mkv")
        self.touch("Movies/Speed/Speed.mkv")
        new = self.touch("Movies/New (2024)/New (2024).mkv")
        ignored = self.touch("Movies/Skip (2000)/Skip (2000).mkv")
        (self.movies / ".plexignore").write_text("Skip (2000)/*\n")
        m = "/data/movies"
        plex = self.plex(movies=[
            PlexItem("1", "movie", "Alien", 1979, "plex://movie/1", "/t", files=[f"{m}/Alien (1979)/Alien (1979).mkv"]),
            PlexItem("2", "movie", "Heat", 1995, "local://2", "", files=[f"{m}/Heat (1995)/Heat (1995).mkv"]),
            PlexItem("3", "movie", "Seven Samurai", 1954, "plex://movie/3", "/t", files=[f"{m}/Ran (1985)/Ran (1985).mkv"]),
            PlexItem("4", "movie", "Big", 1989, "plex://movie/4", "", files=[f"{m}/Big (1988)/Big (1988).mkv"]),
            PlexItem("5", "movie", "Speed", 1994, "plex://movie/5", "/t", files=[f"{m}/Speed/Speed.mkv"]),
            PlexItem("6", "movie", "Gone", 2001, "plex://movie/6", "/t", files=[f"{m}/Gone (2001)/Gone (2001).mkv"]),
        ])
        _, issues = run(self, "movie", plex=plex, pathmap=PathMap(f"{m}={self.movies}"))
        self.assertEqual(codes(issues, good.parent), [])
        self.assertEqual(codes(issues, self.movies / "Heat (1995)"), ["plex_unmatched"])
        self.assertEqual(codes(issues, self.movies / "Ran (1985)"), ["plex_wrong_match"])
        self.assertEqual(codes(issues, self.movies / "Big (1988)"), ["plex_missing_poster", "plex_year_mismatch"])
        speed = next(i for i in issues if i.path == str(self.movies / "Speed"))
        self.assertEqual(speed.fix["moves"][0][1], str(self.movies / "Speed (1994)"))
        gone = next(i for i in issues if i.code == "plex_missing_file")
        self.assertEqual(gone.fix, {"category": "plex", "op": "empty_trash", "section": "1"})
        scanned = [i for i in issues if i.code == "plex_not_scanned"]
        self.assertEqual([i.path for i in scanned], [str(new)])
        self.assertEqual(scanned[0].fix["path"], f"{m}/New (2024)")
        self.assertNotIn(str(ignored), [i.path for i in issues])

    def test_shows_folder_from_episodes(self):
        self.touch("TV/Show (2020)/Season 01/Show.S01E01.mkv")
        plex = self.plex(
            shows=[PlexItem("10", "show", "Different Thing", 2020, "plex://show/x", "/t")],
            episodes=[PlexItem("11", "episode", "Pilot", None, "plex://episode/y", "/t", show_key="10",
                               files=[str(self.tv / "Show (2020)/Season 01/Show.S01E01.mkv")])])
        _, issues = run(self, "tv", plex=plex)
        self.assertEqual(codes(issues), ["plex_wrong_match"])
        self.assertEqual(issues[0].path, str(self.tv / "Show (2020)"))

    def test_discover_libraries(self):
        plex = FakePlexSource(sections=[
            PlexSection("1", "Films", "movie", ["/data/movies"]),
            PlexSection("2", "Shows", "show", ["/data/tv"]),
            PlexSection("3", "Elsewhere", "movie", ["/other"])])
        notes = []
        libs = pa.discover_libraries(f"tv:{self.tv}=My TV", plex,
                                     PathMap(f"/data/movies={self.movies},/data/tv={self.tv}"), log=notes.append)
        self.assertEqual([(lib.name, lib.kind, lib.section_key) for lib in libs],
                         [("My TV", "tv", "2"), ("Films", "movie", "1")])
        self.assertTrue(any("Elsewhere" in n for n in notes))


class ArrChecks(TreeCase):
    def test_radarr_owns_renames(self):
        f = self.touch("Movies/Alien (1979)/aln.mkv")
        self.touch("Movies/Loose (2001)/Loose (2001).mkv")
        radarr = FakeArr("radarr", [ArrTitle(7, "Alien", 1979, str(self.movies / "Alien (1979)"))],
                         renames={7: [RenameSuggestion(7, 70, str(f), str(f.with_name("Alien (1979) Bluray-1080p.mkv")))]})
        _, issues = run(self, "movie", arrs=[radarr])
        mismatch = next(i for i in issues if i.code == "movie_name_mismatch")
        self.assertIsNone(mismatch.fix)
        rename = next(i for i in issues if i.code == "arr_rename")
        self.assertEqual(rename.fix, {"category": "rename", "op": "arr_rename", "app": "radarr",
                                      "title_id": 7, "file_id": 70})
        self.assertEqual(codes(issues, self.movies / "Loose (2001)"), ["arr_untracked"])

    def test_sonarr_missing_replaces_gaps(self):
        self.touch("TV/Show (2020)/Season 01/Show.S01E01.mkv")
        self.touch("TV/Show (2020)/Season 01/Show.S01E03.mkv")
        sonarr = FakeArr("sonarr", [ArrTitle(3, "Show", 2020, str(self.tv / "Show (2020)"))],
                         missing=[MissingEpisode(3, 1, 2, "Two", "2020-01-08"),
                                  MissingEpisode(3, 1, 4, "Four", "2020-01-22")])
        _, issues = run(self, "tv", arrs=[sonarr])
        gaps = [i for i in issues if i.code == "missing_episodes"]
        self.assertEqual(len(gaps), 1)
        self.assertIn("Sonarr", gaps[0].detail)
        self.assertIn("E04 (2020-01-22)", gaps[0].detail)


class ReportTests(TreeCase):
    def test_new_and_resolved(self):
        self.touch("Movies/Alien (1979)/Alien (1979).mkv")
        junk = self.touch("Movies/Alien (1979)/RARBG.url")
        libs = self.libs("movie")
        for _ in range(2):
            auditor = pa.Auditor(libs, db=self.db, log=lambda m: None)
            auditor.run()
            pa.save_run(self.db, 0.0, libs, auditor, "")
            junk.unlink(missing_ok=True)
            self.touch("Movies/Alien (1979)/Thumbs.db")
        out = io.StringIO()
        json_path = self.tmp / "r.json"
        pa.report(self.db, out=out, json_path=json_path)
        text = out.getvalue()
        self.assertIn("1 new, 1 resolved", text)
        data = json.loads(json_path.read_text())
        self.assertEqual([i["path"].endswith("Thumbs.db") for i in data["issues"]], [True])
        self.assertTrue(data["issues"][0]["new"])
        self.assertEqual(len(data["resolved"]), 1)


if __name__ == "__main__":
    unittest.main()
