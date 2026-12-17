#!/usr/bin/env python3
"""Audit Plex media libraries for data-quality problems.

Walks each library folder and, if it can reach them, compares what it finds
with Plex, Sonarr and Radarr. Every problem is stored in a SQLite database so
each run can say what is new and what has been resolved, and so plex_fix.py
can fix the ones that have a safe fix.

Checks (see ISSUE_TYPES in common.py for the full list):

* any library: junk and half-downloaded files, empty media files, empty
  folders, names that break SMB/Windows, upper-case extensions, unreadable
  files, subtitles Plex ignores because their name doesn't match a video,
  and with --probe (ffprobe) damaged files, low resolutions and old codecs;
* movies: Plex's "Title (Year)/Title (Year).ext" layout, several versions
  in one folder, the same movie in two folders;
* TV: episode numbers in names, season folders, duplicates, missing episodes
  (from Sonarr when it manages the show, else gaps in the numbering);
* music: album folders without cover art;
* Plex: unmatched items, likely wrong matches (title/year far from the folder
  name), missing posters, items whose files are gone, files Plex never added;
* Sonarr/Radarr: files they would rename, folders they don't manage.

Usage:
    python3 plex_audit.py audit --libraries movie:/media/Movies,tv:/media/TV
    python3 plex_audit.py audit --plex-url http://plex:32400 --path-map /data=/media --probe
    python3 plex_audit.py report --severity warning --csv issues.csv
    python3 plex_audit.py libraries
    python3 plex_audit.py history
"""

from __future__ import annotations

import argparse
import csv
import difflib
import fnmatch
import json
import os
import re
import subprocess
import sys
import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from common import (AUDIO_EXTS, CATEGORIES, ISSUE_TYPES, PHOTO_EXTS, SEVERITY_ORDER, SUB_EXTS,
                    VIDEO_EXTS, Issue, Library, PathMap, add_common_args,
                    connect_plex, fmt_time, hint, human_size, ignored_keys, latest_run, load_issues,
                    load_libraries, open_db, parse_libraries)

JUNK_NAMES = {".ds_store", "thumbs.db", "desktop.ini", "ehthumbs.db", "ehthumbs_vista.db",
              ".directory", "icon\r", ".localized"}
JUNK_EXTS = {".url", ".lnk", ".website", ".exe", ".bat", ".cmd", ".scr", ".nzb", ".torrent",
             ".sfv", ".par2", ".srr", ".srs", ".md5", ".tmp", ".bak", ".log", ".db-journal"}
PARTIAL_EXTS = {".part", ".!qb", ".!ut", ".crdownload", ".partial", ".download", ".aria2"}
SKIP_DIRS = {"@eadir", "#recycle", "#snapshot", "lost+found", "$recycle.bin",
             "system volume information", ".grab"}
# Plex's extras folders (inside a movie or show folder).
EXTRAS_DIRS = {"behind the scenes", "deleted scenes", "featurettes", "interviews", "scenes",
               "shorts", "trailers", "other", "extras", "bonus", "specials features"}
SAMPLE_DIRS = {"sample", "samples"}
SUBS_DIRS = {"subs", "subtitles", "sub"}
COVER_STEMS = {"cover", "folder", "front", "album", "albumart", "albumartsmall", "poster"}
SAMPLE_MAX = 500 * 1024 ** 2
LEGACY_CODECS = {"mpeg4", "msmpeg4v1", "msmpeg4v2", "msmpeg4v3", "wmv1", "wmv2", "wmv3",
                 "vc1", "rv30", "rv40", "flv1", "h263", "mpeg1video", "theora"}

LANG_CODES = set("""
aa ab af ak am ar as ay az ba be bg bh bi bn bo br bs ca ce co cs cy da de dv dz el en eo es
et eu fa fi fj fo fr fy ga gd gl gn gu ha he hi hr ht hu hy id ig is it iu ja jv ka kk kl km
kn ko ks ku ky la lb ln lo lt lv mg mi mk ml mn mr ms mt my nb ne nl nn no oc om or pa pl ps
pt qu rm ro ru rw sa sd si sk sl sm sn so sq sr st su sv sw ta te tg th ti tk tl tn to tr ts
tt ug uk ur uz vi wo xh yi yo za zh zu
ara bul cat ces chi zho cze dan deu ger dut nld ell gre eng est fin fra fre heb hin hrv hun
ind ita jpn kor lav lit may msa nob nor per fas pol por ron rum rus slk slo slv spa srp swe
tha tur ukr vie pob
""".split())
LANG_NAMES = {"english": "en", "spanish": "es", "french": "fr", "german": "de", "italian": "it",
              "portuguese": "pt", "dutch": "nl", "russian": "ru", "japanese": "ja",
              "chinese": "zh", "korean": "ko", "swedish": "sv", "norwegian": "no",
              "danish": "da", "finnish": "fi", "polish": "pl", "turkish": "tr", "greek": "el",
              "hebrew": "he", "arabic": "ar", "hindi": "hi", "czech": "cs", "hungarian": "hu",
              "romanian": "ro", "vietnamese": "vi", "thai": "th", "indonesian": "id"}
SUB_FLAGS = {"forced", "sdh", "cc", "hi", "default"}

BAD_CHARS_RE = re.compile(r'[<>"|?*\x00-\x1f]')
MOVIE_DIR_RE = re.compile(r"^(?P<title>.+?)\s*\((?P<year>(?:18|19|20)\d{2})\)(?P<rest>.*)$")
SCENE_RE = re.compile(r"^(?P<title>.+)[\s._\-(\[]+(?P<year>(?:19|20)\d{2})(?=[\s._\-)\]]|$)")
YEAR_IN_NAME_RE = re.compile(r"\((?:18|19|20)\d{2}\)")
EP_RE = re.compile(r"(?i)(?<![a-z0-9])s(\d{1,3})[ ._-]?e(\d{1,4})"
                   r"(?P<more>(?:[ ._]?-?[ ._]?e\d{1,4}|-\d{1,4}(?![\dpi]))*)")
XEP_RE = re.compile(r"(?i)(?<![\da-z])(\d{1,2})x(\d{2,3})(?![\dp])")
DATE_RE = re.compile(r"(?<!\d)(?:19|20)\d{2}[-._ ](?:0[1-9]|1[0-2])[-._ ](?:0[1-9]|[12]\d|3[01])(?!\d)")
SEASON_DIR_RE = re.compile(r"(?i)^(?:season|series|s|staffel|saison|temporada)[ ._-]*(\d{1,3})$")
CANON_SEASON_RE = re.compile(r"^Season (\d+)$")
PART_RE = re.compile(r"(?i)[ ._-]*(?:cd|disc|disk|dvd|part|pt)[ ._-]*(\d{1,2})$")
EDITION_RE = re.compile(r"\{edition-[^}]+\}")
SAMPLE_RE = re.compile(r"(?i)(?:^|[ ._-])sample(?:$|[ ._-])")


# --------------------------------------------------------------------------
# Names
# --------------------------------------------------------------------------

def clean_name(name: str, is_dir: bool = False) -> str:
    """The name with SMB/Windows-hostile characters and stray spaces removed."""
    new = re.sub(r"\s*:\s*", " - ", name)
    new = BAD_CHARS_RE.sub("", new).replace("\t", " ")
    new = re.sub(r" {2,}", " ", new)
    stem, ext = os.path.splitext(new) if not is_dir else (new, "")
    stem = stem.strip()
    if is_dir:
        stem = stem.rstrip(". ")
    return (stem + ext.strip()) or name


def norm_title(s: str) -> str:
    s = s.lower().replace("&", "and")
    s = re.sub(r"^(the|a|an)\s+", "", s)
    return re.sub(r"[^a-z0-9]+", "", s)


def similarity(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, norm_title(a), norm_title(b)).ratio()


def kind_of(name: str) -> str:
    ext = os.path.splitext(name)[1].lower()
    if ext in VIDEO_EXTS:
        return "video"
    if ext in AUDIO_EXTS:
        return "audio"
    if ext in PHOTO_EXTS:
        return "photo"
    if ext in SUB_EXTS:
        return "sub"
    return "other"


def parse_movie_name(name: str) -> Optional[tuple[str, int]]:
    """'Alien (1979)' or 'Alien.1979.1080p.BluRay' -> ('Alien', 1979)."""
    m = MOVIE_DIR_RE.match(name)
    if m:
        return m["title"].strip(), int(m["year"])
    m = SCENE_RE.match(name)
    if m:
        title = re.sub(r"[._]+", " ", m["title"]).strip(" -")
        if title.islower():
            title = title.title()
        return (title, int(m["year"])) if title else None
    return None


def parse_episode(name: str) -> Optional[tuple[int, list[int]]]:
    """(season, [episodes]) from S01E02, S01E02E03, S01E02-03 or 1x02. None if absent."""
    m = EP_RE.search(name)
    if m:
        first = int(m.group(2))
        more = [int(n) for n in re.findall(r"\d+", m["more"] or "")]
        last = max([first] + more)
        eps = list(range(first, last + 1)) if last - first < 50 else [first]
        return int(m.group(1)), eps
    m = XEP_RE.search(name)
    if m:
        return int(m.group(1)), [int(m.group(2))]
    return None


def season_of_dir(name: str) -> tuple[Optional[int], bool]:
    """(season number, is canonical Plex name) for a season folder name."""
    if name.lower() == "specials":
        return 0, True
    m = CANON_SEASON_RE.match(name)
    if m:
        return int(m.group(1)), True
    m = SEASON_DIR_RE.match(name)
    if m:
        return int(m.group(1)), False
    return None, False


def sub_suffix(sub_name: str) -> str:
    """'.en.forced' from 'Some.Release.EN.forced.srt'; '' when there's no language."""
    stem = os.path.splitext(sub_name)[0]
    tokens = re.split(r"[._ ]", stem)
    keep: list[str] = []
    for tok in reversed(tokens[1:] if len(tokens) > 1 else tokens):
        t = tok.lower()
        if t in SUB_FLAGS or t in LANG_CODES:
            keep.insert(0, t)
        elif t in LANG_NAMES:
            keep.insert(0, LANG_NAMES[t])
        else:
            break
    if not keep and len(tokens) == 1:
        t = re.sub(r"^\d+_", "", stem).lower()      # Subs/2_English.srt
        if t in LANG_NAMES:
            keep = [LANG_NAMES[t]]
    return "".join("." + k for k in keep)


# --------------------------------------------------------------------------
# Walking a library
# --------------------------------------------------------------------------

@dataclass
class FileEntry:
    path: Path
    rel: str
    size: int
    mtime: float
    kind: str
    readable: bool = True
    junk: str = ""                # why it is junk, if it is

    @property
    def name(self) -> str:
        return self.path.name


@dataclass
class Scan:
    root: Path
    files: list[FileEntry] = field(default_factory=list)
    dirs: list[Path] = field(default_factory=list)
    by_dir: dict[Path, list[FileEntry]] = field(default_factory=lambda: defaultdict(list))
    plexignore: dict[Path, list[str]] = field(default_factory=dict)

    def tree(self, top: Path) -> list[FileEntry]:
        prefix = str(top) + os.sep
        return [f for f in self.files if str(f.path).startswith(prefix)]


def junk_reason(name: str, kind: str, size: int, parent: str) -> str:
    low = name.lower()
    ext = os.path.splitext(low)[1]
    if low in JUNK_NAMES or low.startswith("._"):
        return "OS metadata"
    if ext in PARTIAL_EXTS:
        return "unfinished download"
    if ext in JUNK_EXTS:
        return "downloader leftover"
    if kind == "video" and size < SAMPLE_MAX and (
            parent.lower() in SAMPLE_DIRS or SAMPLE_RE.search(os.path.splitext(name)[0])):
        return "sample clip"
    return ""


def scan_library(root: Path) -> Scan:
    scan = Scan(root)
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames
                             if not d.startswith(".") and d.lower() not in SKIP_DIRS)
        here = Path(dirpath)
        if here != root:
            scan.dirs.append(here)
        for name in sorted(filenames):
            path = here / name
            if name == ".plexignore":
                try:
                    scan.plexignore[here] = [ln.strip() for ln in path.read_text(errors="replace").splitlines()
                                             if ln.strip() and not ln.lstrip().startswith("#")]
                except OSError:
                    pass
                continue
            try:
                st = path.lstat()
            except OSError:
                continue
            if not os.path.isfile(path):          # broken symlinks, sockets...
                continue
            kind = kind_of(name)
            entry = FileEntry(path, str(path.relative_to(root)), st.st_size, st.st_mtime, kind,
                              readable=os.access(path, os.R_OK),
                              junk=junk_reason(name, kind, st.st_size, here.name))
            scan.files.append(entry)
            scan.by_dir[here].append(entry)
    return scan


def plex_ignored(path: Path, scan: Scan) -> bool:
    for d, patterns in scan.plexignore.items():
        try:
            rel = path.relative_to(d).as_posix()
        except ValueError:
            continue
        parts = rel.split("/")
        for pat in patterns:
            pat = pat.strip("/")
            if "/" in pat:
                if fnmatch.fnmatch(rel.lower(), pat.lower()) or rel.lower().startswith(pat.lower() + "/"):
                    return True
            elif any(fnmatch.fnmatch(p.lower(), pat.lower()) for p in parts):
                return True
    return False


def in_extras(rel_parts: tuple[str, ...]) -> bool:
    return any(p.lower() in EXTRAS_DIRS or p.lower() in SAMPLE_DIRS for p in rel_parts)


def companions(video: Path, siblings: list[FileEntry]) -> list[Path]:
    """Files that belong to a video by name: Movie.en.srt, Movie.nfo, Movie-poster.jpg."""
    stem = video.stem
    return [f.path for f in siblings
            if f.path != video and f.kind != "video"
            and f.name.startswith(stem) and f.name[len(stem):len(stem) + 1] in (".", "-")]


def moves_for(video: Path, new_dir: Path, new_stem: str, siblings: list[FileEntry]) -> list[list[str]]:
    moves = [[str(video), str(new_dir / (new_stem + video.suffix.lower()))]]
    for c in companions(video, siblings):
        moves.append([str(c), str(new_dir / (new_stem + c.name[len(video.stem):]))])
    return moves


def move_fix(moves: list[list[str]], category: str = "rename") -> dict:
    return {"category": category, "op": "move", "moves": moves}


# --------------------------------------------------------------------------
# The audit
# --------------------------------------------------------------------------

# Which rename wins when two fixes would move the same file.
FIX_PRIORITY = ["movie_not_in_folder", "movie_name_mismatch", "episode_not_in_season", "arr_rename",
                "orphan_subtitle", "movie_missing_year", "season_folder_name", "bad_name", "ext_case"]


class Auditor:
    def __init__(self, libraries: list[Library], *, plex=None, pathmap: Optional[PathMap] = None,
                 arrs=(), probe: bool = False, min_height: int = 0, db=None,
                 arr_renames: bool = True, log: Callable[[str], None] = print):
        self.libraries = libraries
        self.plex = plex
        self.pathmap = pathmap or PathMap()
        self.arrs = list(arrs)
        self.probe = probe
        self.min_height = min_height
        self.db = db
        self.arr_renames = arr_renames
        self.log = log
        self.issues: list[Issue] = []
        self.files_seen = 0
        self.notes: list[str] = []
        self._plex_cache: dict[tuple[str, str], list] = {}
        self._missing_year: dict[str, Issue] = {}     # movie folder -> its issue
        self._arr_titles: list[tuple[object, object]] = []
        self._arr_managed: set[str] = set()

    def add(self, lib: Library, code: str, path, detail: str = "", fix: Optional[dict] = None) -> Issue:
        issue = Issue(lib.name, code, str(path), detail, fix)
        self.issues.append(issue)
        return issue

    def note(self, msg: str) -> None:
        self.notes.append(msg)
        self.log(f"note: {msg}")

    def run(self) -> list[Issue]:
        self._load_arr()
        for lib in self.libraries:
            if not lib.root.is_dir():
                self.note(f"{lib.name}: {lib.root} isn't a folder here, skipped")
                continue
            self.log(f"Scanning {lib.name} ({lib.kind}) at {lib.root} ...")
            scan = scan_library(lib.root)
            self.files_seen += len(scan.files)
            self.check_files(lib, scan)
            {"movie": self.check_movies, "tv": self.check_tv,
             "music": self.check_music}.get(lib.kind, lambda *_: None)(lib, scan)
            if self.probe and lib.kind in ("movie", "tv", "other"):
                self.check_probe(lib, scan)
            if self._arr_titles:
                self.check_arr(lib, scan)
            if self.plex and lib.section_key:
                try:
                    self.check_plex(lib, scan)
                except Exception as e:          # Plex down: keep the disk results
                    self.note(f"{lib.name}: Plex checks skipped: {e}")
        self.resolve_conflicts()
        return self.issues

    # ---- every library --------------------------------------------------------

    def check_files(self, lib: Library, scan: Scan) -> None:
        for f in scan.files:
            if f.junk:
                code = "partial_file" if f.junk == "unfinished download" else "junk_file"
                self.add(lib, code, f.path, f"{f.junk}, {human_size(f.size)}",
                         {"category": "junk", "op": "trash"})
                continue
            if f.kind in ("video", "audio", "photo") and f.size == 0:
                self.add(lib, "zero_byte", f.path, "", {"category": "junk", "op": "trash"})
                continue
            if not f.readable:
                self.add(lib, "unreadable", f.path, "check the owner and permissions on the host")
            if f.name.startswith("."):
                continue
            clean = clean_name(f.name)
            if clean != f.name:
                self.add(lib, "bad_name", f.path, f"-> {clean}",
                         move_fix([[str(f.path), str(f.path.with_name(clean))]]))
            elif f.kind in ("video", "audio", "photo", "sub") and f.path.suffix != f.path.suffix.lower():
                new = f.path.with_name(f.path.stem + f.path.suffix.lower())
                self.add(lib, "ext_case", f.path, f"-> {new.name}", move_fix([[str(f.path), str(new)]]))

        for d in scan.dirs:
            clean = clean_name(d.name, is_dir=True)
            if clean != d.name:
                self.add(lib, "bad_name", d, f"-> {clean}", move_fix([[str(d), str(d.with_name(clean))]]))

        # Empty folders: nothing but junk inside. Report only the topmost one.
        reported: list[str] = []
        for d in scan.dirs:
            if any(str(d).startswith(r + os.sep) for r in reported):
                continue
            tree = scan.tree(d)
            if all(f.junk for f in tree):
                reported.append(str(d))
                self.add(lib, "empty_dir", d, f"only junk inside ({len(tree)} files)" if tree else "",
                         {"category": "empty-dirs", "op": "rmdir"})

        self.check_subtitles(lib, scan)

    def check_subtitles(self, lib: Library, scan: Scan) -> None:
        for d, entries in scan.by_dir.items():
            subs = [f for f in entries if f.kind == "sub" and not f.junk]
            if not subs:
                continue
            video_dir = d.parent if d.name.lower() in SUBS_DIRS else d
            videos = [f for f in scan.by_dir.get(video_dir, []) if f.kind == "video" and not f.junk]
            stems = [v.path.stem for v in videos]
            for s in subs:
                if d == video_dir and any(s.name.startswith(st + ".") for st in stems):
                    continue
                if d != video_dir and not videos:
                    continue          # a Subs folder without a video beside it: leave it
                fix, detail = None, "no video in this folder"
                if len(videos) == 1:
                    v = videos[0].path
                    dst = video_dir / (v.stem + sub_suffix(s.name) + s.path.suffix.lower())
                    fix, detail = move_fix([[str(s.path), str(dst)]], "subtitles"), f"-> {dst.name}"
                elif videos:
                    detail = f"{len(videos)} videos here, can't tell which it belongs to"
                self.add(lib, "orphan_subtitle", s.path, detail, fix)

    # ---- movies -----------------------------------------------------------------

    def check_movies(self, lib: Library, scan: Scan) -> None:
        root = lib.root
        for f in scan.by_dir.get(root, []):
            if f.kind != "video" or f.junk or f.size == 0:
                continue
            parsed = parse_movie_name(f.path.stem)
            fix, detail = None, "can't work out the title and year from the name"
            if parsed:
                folder = clean_name(f"{parsed[0]} ({parsed[1]})", is_dir=True)
                stem = folder + self._part_edition(f.path.stem)
                fix = move_fix(moves_for(f.path, root / folder, stem, scan.by_dir[root]))
                detail = f"-> {folder}/{stem}{f.path.suffix.lower()}"
            self.add(lib, "movie_not_in_folder", f.path, detail, fix)

        seen: dict[tuple[str, int], list[Path]] = defaultdict(list)
        for d in (p for p in scan.dirs if p.parent == root):
            tree = [f for f in scan.tree(d) if not f.junk]
            if not tree:
                continue                      # empty_dir covers it
            main = [f for f in scan.by_dir.get(d, []) if f.kind == "video" and not f.junk and f.size]
            if not any(f.kind == "video" for f in tree):
                self.add(lib, "movie_no_video", d, f"{len(tree)} other files")
                continue
            m = MOVIE_DIR_RE.match(d.name)
            if not m:
                parsed = parse_movie_name(d.name)
                fix, detail = None, "add (Year) to the folder name"
                if parsed:
                    new = clean_name(f"{parsed[0]} ({parsed[1]})", is_dir=True)
                    fix, detail = move_fix([[str(d), str(root / new)]]), f"-> {new}"
                self._missing_year[str(d)] = self.add(lib, "movie_missing_year", d, detail, fix)
                continue
            title, year = m["title"].strip(), int(m["year"])
            seen[(norm_title(title), year)].append(d)
            base = f"{title} ({year})"
            parts = {f.path: PART_RE.search(f.path.stem) for f in main}
            mismatched = [f for f in main if not norm_title(f.path.stem).startswith(norm_title(base))]
            versions = [f for f in main if not parts[f.path]]
            if len(versions) > 1:
                self.add(lib, "movie_multiple_versions", d,
                         ", ".join(f"{f.name} ({human_size(f.size)})" for f in versions))
            if not mismatched:
                continue
            managed = str(d) in self._arr_managed
            part_nums = [int(p.group(1)) for p in parts.values() if p]
            all_parts = len(main) > 1 and len(part_nums) == len(main) and len(set(part_nums)) == len(main)
            for f in mismatched:
                fix = None
                new_stem = clean_name(base, is_dir=True)
                if all_parts:
                    new_stem += f" - pt{int(parts[f.path].group(1))}"
                elif len(main) == 1:
                    new_stem += self._edition(f.path.stem)
                else:
                    new_stem = ""
                if new_stem and not managed:
                    fix = move_fix(moves_for(f.path, d, new_stem, scan.by_dir[d]))
                detail = (f"-> {new_stem}{f.path.suffix.lower()}" if new_stem else "several videos: rename by hand")
                if managed:
                    detail += " (managed by Radarr: see arr_rename)"
                self.add(lib, "movie_name_mismatch", f.path, detail, fix)
        for (_, year), dirs in seen.items():
            if len(dirs) > 1:
                for d in dirs:
                    others = ", ".join(o.name for o in dirs if o != d)
                    self.add(lib, "duplicate_movie", d, f"also: {others}")

    @staticmethod
    def _edition(stem: str) -> str:
        m = EDITION_RE.search(stem)
        return f" {m.group(0)}" if m else ""

    def _part_edition(self, stem: str) -> str:
        p = PART_RE.search(stem)
        return self._edition(stem) + (f" - pt{int(p.group(1))}" if p else "")

    # ---- tv -----------------------------------------------------------------------

    def check_tv(self, lib: Library, scan: Scan) -> None:
        root = lib.root
        for f in scan.by_dir.get(root, []):
            if f.kind == "video" and not f.junk and f.size:
                self.add(lib, "episode_not_in_season", f.path, "not inside a show folder")
        for show in (p for p in scan.dirs if p.parent == root):
            if not YEAR_IN_NAME_RE.search(show.name):
                self.add(lib, "show_missing_year", show)
            managed = str(show) in self._arr_managed
            episodes: dict[tuple[int, int], list[Path]] = defaultdict(list)
            renamed_dirs: set[Path] = set()
            season_dirs: dict[int, Path] = {}
            for d in sorted(p for p in scan.dirs if p.parent == show):
                n, _ = season_of_dir(d.name)
                if n is not None:
                    season_dirs.setdefault(n, d)
            for f in scan.tree(show):
                if f.kind != "video" or f.junk or f.size == 0:
                    continue
                rel_parts = f.path.relative_to(show).parts[:-1]
                if in_extras(rel_parts):
                    continue
                parsed = parse_episode(f.path.stem)
                if not parsed:
                    if not DATE_RE.search(f.path.stem):
                        self.add(lib, "episode_unparsed", f.path)
                    continue
                season, eps = parsed
                for e in eps:
                    episodes[(season, e)].append(f.path)
                parent = f.path.parent
                if parent == show:
                    target = season_dirs.get(season) or show / (
                        "Specials" if season == 0 else f"Season {season:02d}")
                    self.add(lib, "episode_not_in_season", f.path, f"-> {target.name}/",
                             move_fix(moves_for(f.path, target, f.path.stem, scan.by_dir[show])))
                    continue
                dir_season, canonical = season_of_dir(parent.name)
                if dir_season is None:
                    continue
                if not canonical and parent not in renamed_dirs:
                    renamed_dirs.add(parent)
                    new = parent.with_name(f"Season {dir_season:02d}")
                    self.add(lib, "season_folder_name", parent, f"-> {new.name}",
                             move_fix([[str(parent), str(new)]]))
                if dir_season != season:
                    self.add(lib, "season_mismatch", f.path,
                             f"S{season:02d} in folder {parent.name}")
            for (season, ep), paths in sorted(episodes.items()):
                distinct = sorted(set(paths))
                if len(distinct) > 1:
                    for p in distinct[1:]:
                        self.add(lib, "duplicate_episode", p,
                                 f"S{season:02d}E{ep:02d} is also in {distinct[0].name}")
            if not managed:
                self._gaps(lib, show, episodes, season_dirs)

    def _gaps(self, lib: Library, show: Path, episodes: dict, season_dirs: dict) -> None:
        by_season: dict[int, set[int]] = defaultdict(set)
        for season, ep in episodes:
            if season > 0:
                by_season[season].add(ep)
        for season, eps in sorted(by_season.items()):
            missing = sorted(set(range(1, max(eps) + 1)) - eps)
            if missing:
                self.add(lib, "missing_episodes", season_dirs.get(season, show),
                         f"S{season:02d}: " + ", ".join(f"E{e:02d}" for e in missing[:30])
                         + (" ..." if len(missing) > 30 else ""))

    # ---- music --------------------------------------------------------------------

    def check_music(self, lib: Library, scan: Scan) -> None:
        for d, entries in scan.by_dir.items():
            if not any(f.kind == "audio" and not f.junk for f in entries):
                continue
            if not any(f.kind == "photo" and f.path.stem.lower() in COVER_STEMS for f in entries):
                self.add(lib, "music_no_cover", d)

    # ---- ffprobe ------------------------------------------------------------------

    def check_probe(self, lib: Library, scan: Scan) -> None:
        videos = [f for f in scan.files if f.kind == "video" and not f.junk and f.size > 0
                  and f.readable and f.path.suffix.lower() != ".iso"]
        for n, f in enumerate(videos, 1):
            if n % 500 == 0:
                self.log(f"  probed {n} of {len(videos)} videos")
            info = self._probe(f)
            if not info["ok"]:
                self.add(lib, "corrupt", f.path, info["error"] or "no video stream")
                continue
            if self.min_height and info["height"] and info["height"] < self.min_height:
                self.add(lib, "low_resolution", f.path, f"{info['width']}x{info['height']}")
            if info["vcodec"] in LEGACY_CODECS:
                self.add(lib, "legacy_codec", f.path, info["vcodec"])

    def _probe(self, f: FileEntry) -> dict:
        if self.db is not None:
            row = self.db.execute("SELECT * FROM probe WHERE path=? AND size=? AND mtime=?",
                                  (str(f.path), f.size, f.mtime)).fetchone()
            if row:
                return dict(row)
        info = probe_file(f.path)
        if self.db is not None:
            self.db.execute("INSERT OR REPLACE INTO probe VALUES (?,?,?,?,?,?,?,?,?)",
                            (str(f.path), f.size, f.mtime, info["ok"], info["error"],
                             info["duration"], info["width"], info["height"], info["vcodec"]))
            self.db.commit()
        return info

    # ---- sonarr / radarr --------------------------------------------------------------

    def _load_arr(self) -> None:
        for a in self.arrs:
            try:
                for t in a.titles():
                    if t.path:
                        self._arr_titles.append((a, t))
                        self._arr_managed.add(t.path)
            except Exception as e:
                self.note(f"{a.app} checks skipped: {e}")

    def check_arr(self, lib: Library, scan: Scan) -> None:
        app = {"movie": "radarr", "tv": "sonarr"}.get(lib.kind)
        mine = [(a, t) for a, t in self._arr_titles
                if a.app == app and Path(t.path).parent == lib.root]
        if not mine:
            return
        managed = {t.path for _, t in mine}
        for d in (p for p in scan.dirs if p.parent == lib.root):
            if str(d) not in managed and any(not f.junk for f in scan.tree(d)):
                self.add(lib, "arr_untracked", d, f"not in {app.title()}")
        arr = mine[0][0]
        if self.arr_renames:
            for a, t in mine:
                if not Path(t.path).is_dir():
                    continue
                try:
                    for s in a.rename_suggestions(t.id, t.path):
                        self.add(lib, "arr_rename", s.existing, f"-> {os.path.relpath(s.new, t.path)}",
                                 {"category": "rename", "op": "arr_rename", "app": a.app,
                                  "title_id": t.id, "file_id": s.file_id})
                except Exception as e:
                    self.note(f"{a.app}: rename check for {t.title} failed: {e}")
                    break
        if app == "sonarr":
            try:
                missing = arr.missing_episodes()
            except Exception as e:
                self.note(f"sonarr: missing episodes skipped: {e}")
                return
            folders = {t.id: Path(t.path) for _, t in mine}
            grouped: dict[tuple[int, int], list] = defaultdict(list)
            for m in missing:
                if m.series_id in folders:
                    grouped[(m.series_id, m.season)].append(m)
            for (sid, season), eps in sorted(grouped.items()):
                eps.sort(key=lambda m: m.episode)
                text = ", ".join(f"E{m.episode:02d}" + (f" ({m.air_date})" if m.air_date else "")
                                 for m in eps[:20]) + (" ..." if len(eps) > 20 else "")
                self.add(lib, "missing_episodes", folders[sid] / f"Season {season:02d}",
                         f"Sonarr: S{season:02d} aired but missing: {text}")

    # ---- plex ---------------------------------------------------------------------

    def _plex_items(self, section: str, libtype: str) -> list:
        key = (section, libtype)
        if key not in self._plex_cache:
            self._plex_cache[key] = self.plex.items(section, libtype)
        return self._plex_cache[key]

    def _under(self, path: str, root: Path) -> bool:
        return path.startswith(str(root) + os.sep)

    def check_plex(self, lib: Library, scan: Scan) -> None:
        sec = lib.section_key
        known: set[str] = set()
        libtypes = {"movie": ["movie"], "tv": ["episode", "show"], "music": ["track"]}.get(lib.kind, [])
        show_folders: dict[str, Path] = {}     # show rating key -> its folder, from episodes
        for libtype in libtypes:
            for item in self._plex_items(sec, libtype):
                local = [self.pathmap.to_local(p) for p in item.files]
                local = [p for p in local if self._under(p, lib.root)]
                if libtype == "show":
                    folder = Path(local[0]) if local else show_folders.get(item.rating_key)
                    if folder is not None and folder.is_dir():
                        self._check_plex_title(lib, item, folder)
                    continue
                if not local:
                    continue
                if libtype == "episode" and item.show_key:
                    first = Path(local[0]).relative_to(lib.root).parts[0]
                    show_folders.setdefault(item.show_key, lib.root / first)
                for p in local:
                    known.add(p)
                    if not os.path.exists(p):
                        self.add(lib, "plex_missing_file", p, f"Plex item {item.title!r}",
                                 {"category": "plex", "op": "empty_trash", "section": sec})
                if libtype == "movie":
                    existing = next((Path(p) for p in local if os.path.exists(p)), None)
                    if existing is None:
                        continue
                    folder = existing.parent if existing.parent != lib.root else existing
                    self._check_plex_title(lib, item, folder)

        if lib.kind in ("movie", "tv", "music"):
            want = "audio" if lib.kind == "music" else "video"
            recent = time.time() - 3600
            for f in scan.files:
                if f.kind != want or f.junk or f.size == 0 or str(f.path) in known:
                    continue
                if f.mtime > recent or in_extras(f.path.relative_to(lib.root).parts[:-1]):
                    continue
                if plex_ignored(f.path, scan):
                    continue
                self.add(lib, "plex_not_scanned", f.path, "Plex hasn't added this file",
                         {"category": "plex", "op": "scan", "section": sec,
                          "path": self.pathmap.to_remote(str(f.path.parent))})

    def _check_plex_title(self, lib: Library, item, folder: Path) -> None:
        sec = lib.section_key
        refresh = {"category": "plex", "op": "refresh", "section": sec, "rating_key": item.rating_key}
        label = f"{item.title} ({item.year})" if item.year else item.title
        if item.unmatched:
            self.add(lib, "plex_unmatched", folder, f"Plex shows it as {label!r}", refresh)
            return
        if not item.thumb:
            self.add(lib, "plex_missing_poster", folder, label, refresh)
        name = folder.name if folder.is_dir() else folder.stem
        parsed = parse_movie_name(name)
        title = parsed[0] if parsed else re.sub(r"\s*\{.*\}\s*$", "", name)
        year = parsed[1] if parsed else None
        sim = max(similarity(title, item.title),
                  similarity(title, item.original_title) if item.original_title else 0)
        pending = self._missing_year.get(str(folder))
        if pending is not None and item.year and sim >= 0.6:
            new = clean_name(f"{item.title} ({item.year})", is_dir=True)
            pending.fix = move_fix([[str(folder), str(folder.with_name(new))]])
            pending.detail = f"-> {new} (from Plex)"
        if sim < 0.5 or (year and item.year and abs(year - item.year) > 1):
            self.add(lib, "plex_wrong_match", folder,
                     f"folder {name!r}, Plex matched {label!r}: fix the match in Plex "
                     "(Fix Match...) or the folder name")
        elif year and item.year and year != item.year:
            self.add(lib, "plex_year_mismatch", folder, f"folder {year}, Plex {item.year}")

    # ---- conflicts ----------------------------------------------------------------

    def resolve_conflicts(self) -> None:
        """Keep one fix per file, and never a fix that would overwrite something."""
        claimed_src: set[str] = set()
        claimed_dst: set[str] = set()
        claimed_dirs: set[str] = set()     # every folder above a claimed target
        rank = {c: i for i, c in enumerate(FIX_PRIORITY)}
        movers = [i for i in self.issues if i.fix and i.fix.get("op") == "move"]
        movers.sort(key=lambda i: rank.get(i.code, len(rank)))
        for issue in movers:
            moves = issue.fix["moves"]
            srcs = {s for s, _ in moves}
            clash = srcs & claimed_src
            bad_dst = [d for s, d in moves
                       if d in claimed_dst or d in claimed_dirs
                       or any(str(a) in claimed_dst for a in Path(d).parents)
                       or (os.path.lexists(d) and not _same(s, d))]
            if clash or bad_dst:
                issue.fix = None
                issue.detail += (" (handled by another fix)" if clash else
                                 f" (not fixed: {Path(bad_dst[0]).name} already exists or is "
                                 "the target of another fix; run the audit again after fixing)")
                continue
            claimed_src |= srcs
            for _, d in moves:
                claimed_dst.add(d)
                claimed_dirs.update(str(a) for a in Path(d).parents)


def _same(a: str, b: str) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def probe_file(path: Path, timeout: int = 120) -> dict:
    info = {"ok": 0, "error": "", "duration": None, "width": None, "height": None, "vcodec": ""}
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-print_format", "json",
                            "-show_format", "-show_streams", str(path)],
                           capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        raise SystemExit("ffprobe isn't installed (it comes with ffmpeg); run without --probe")
    except subprocess.TimeoutExpired:
        info["error"] = f"ffprobe gave up after {timeout}s"
        return info
    try:
        data = json.loads(r.stdout or "{}")
    except json.JSONDecodeError:
        data = {}
    video = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"
                  and s.get("disposition", {}).get("attached_pic") != 1), None)
    if r.returncode != 0 or not video:
        info["error"] = (r.stderr.strip().splitlines() or ["no video stream"])[0][:300]
        return info
    try:
        info["duration"] = float(data.get("format", {}).get("duration") or 0) or None
    except ValueError:
        pass
    info.update(ok=1, width=video.get("width"), height=video.get("height"),
                vcodec=video.get("codec_name", ""))
    return info


# --------------------------------------------------------------------------
# Libraries
# --------------------------------------------------------------------------

def discover_libraries(spec: str, plex, pathmap: PathMap, log=print) -> list[Library]:
    """Libraries from LIBRARIES, plus Plex's own (their paths through the path map)."""
    libs = [Library(name, kind, Path(path)) for kind, path, name in parse_libraries(spec)]
    if plex is None:
        return libs
    for s in plex.sections():
        if s.kind == "other":
            continue
        for loc in s.locations:
            local = Path(pathmap.to_local(loc))
            match = next((lib for lib in libs if lib.root == local), None)
            if match:
                match.section_key = s.key
            elif not local.is_dir():
                log(f"note: Plex library {s.title!r} is at {loc}, which isn't visible here "
                    f"as {local}. Set PATH_MAP (Plex's path=ours) or mount it.")
            else:
                name = s.title if len(s.locations) == 1 else f"{s.title} ({local.name})"
                libs.append(Library(name, s.kind, local, s.key))
    return libs


# --------------------------------------------------------------------------
# Storing and reporting
# --------------------------------------------------------------------------

def save_run(db, started: float, libraries: list[Library], auditor: Auditor, plex_name: str) -> int:
    cur = db.execute("INSERT INTO audit_run (started, finished, files, issues, plex, notes) "
                     "VALUES (?,?,?,?,?,?)",
                     (started, time.time(), auditor.files_seen, len(auditor.issues), plex_name,
                      "\n".join(auditor.notes)))
    run_id = cur.lastrowid
    db.executemany("INSERT INTO library VALUES (?,?,?,?,?)",
                   [(run_id, lib.name, lib.kind, str(lib.root), lib.section_key) for lib in libraries])
    db.executemany("INSERT INTO issue VALUES (?,?,?,?,?,?,?)",
                   [(run_id, i.library, i.code, i.severity, i.path, i.detail,
                     json.dumps(i.fix) if i.fix else None) for i in auditor.issues])
    db.commit()
    return run_id


def display_path(path: str, roots: dict[str, Path], library: str) -> str:
    root = roots.get(library)
    if root is not None:
        try:
            return str(Path(path).relative_to(root))
        except ValueError:
            pass
    return path


def report(db, run_id: Optional[int] = None, *, library: Optional[str] = None,
           codes: Optional[list[str]] = None, severity: Optional[str] = None,
           new_only: bool = False, show_all: bool = False, limit: int = 15,
           csv_path: Optional[Path] = None, json_path: Optional[Path] = None,
           include_ignored: bool = False, out=sys.stdout) -> int:
    run = (db.execute("SELECT * FROM audit_run WHERE id=?", (run_id,)).fetchone()
           if run_id else latest_run(db))
    if run is None:
        print(f"No audit has been run yet. Run: {hint('plex_audit.py', 'audit')}", file=out)
        return 1
    issues = load_issues(db, run["id"])
    libs = load_libraries(db, run["id"])
    roots = {lib.name: lib.root for lib in libs}
    prev = latest_run(db, before=run["id"])
    prev_keys = {i.key for i in load_issues(db, prev["id"])} if prev else set()
    cur_keys = {i.key for i in issues}

    sev_max = SEVERITY_ORDER.get(severity, 9) if severity else 9
    ignored = set() if include_ignored else ignored_keys(db)
    shown = [i for i in issues
             if i.key not in ignored
             and (not library or i.library == library)
             and (not codes or i.code in codes)
             and SEVERITY_ORDER[i.severity] <= sev_max
             and (not new_only or not prev or i.key not in prev_keys)]

    took = (run["finished"] or run["started"]) - run["started"]
    print(f"Audit #{run['id']}  {fmt_time(run['started'])}  (took {took / 60:.1f} min)  "
          f"{run['files']:,} files in {len(libs)} librar{'y' if len(libs) == 1 else 'ies'}", file=out)
    print(f"Plex:  {run['plex'] or 'not connected'}", file=out)
    if prev:
        new = len(cur_keys - prev_keys)
        gone = len(prev_keys - cur_keys)
        print(f"Since audit #{prev['id']} ({fmt_time(prev['started'])}): {new} new, {gone} resolved", file=out)
    for note in (run["notes"] or "").splitlines():
        print(f"Note:  {note}", file=out)
    hidden = sum(1 for i in issues if i.key in ignored)
    if hidden:
        print(f"Ignored: {hidden} issue(s) marked ignore in the reviewer are hidden (--include-ignored shows them)", file=out)
    print(file=out)

    if not shown:
        print("No issues" + (" match those filters." if (library or codes or severity or new_only) else ". "), file=out)
    else:
        rows: dict[tuple[str, str], list[Issue]] = defaultdict(list)
        for i in shown:
            rows[(i.library, i.code)].append(i)
        w = max(8, max(len(lib) for lib, _ in rows))
        print(f"{'Library':<{w}}  {'Issue':<24} {'Severity':<8} {'Count':>6} {'New':>5} {'Fixable':>8}", file=out)
        for (lib, code), items in sorted(rows.items(), key=lambda kv: (
                kv[0][0], SEVERITY_ORDER[ISSUE_TYPES[kv[0][1]][0]], kv[0][1])):
            new = sum(1 for i in items if prev and i.key not in prev_keys)
            fixable = sum(1 for i in items if i.fix)
            print(f"{lib:<{w}}  {code:<24} {ISSUE_TYPES[code][0]:<8} {len(items):>6} "
                  f"{new if prev else '-':>5} {fixable:>8}", file=out)

        by_cat: dict[str, int] = defaultdict(int)
        for i in shown:
            if i.fix:
                by_cat[i.fix["category"]] += 1
        if by_cat:
            print("\nFixable: " + ", ".join(f"{c} {by_cat[c]}" for c in CATEGORIES if c in by_cat), file=out)
            print(f"  {hint('plex_fix.py', 'fix'):<28} shows what would change (nothing is touched)", file=out)
            print(f"  {hint('plex_fix.py', 'fix --apply'):<28} makes the changes (files go to .cleanup-trash, undo works)", file=out)

        by_code: dict[str, list[Issue]] = defaultdict(list)
        for i in shown if (limit or show_all) else []:
            by_code[i.code].append(i)
        for code in sorted(by_code, key=lambda c: (SEVERITY_ORDER[ISSUE_TYPES[c][0]], c)):
            items = by_code[code]
            sev, _, meaning = ISSUE_TYPES[code]
            print(f"\n--- {code} ({sev}, {len(items)}): {meaning}", file=out)
            for i in (items if show_all else items[:limit]):
                mark = " *" if prev and i.key not in prev_keys else ""
                p = display_path(i.path, roots, i.library)
                print(f"  [{i.library}] {p}" + (f"  {i.detail}" if i.detail else "") + mark, file=out)
            if not show_all and len(items) > limit:
                print(f"  ... and {len(items) - limit} more (--all lists them)", file=out)
        if prev and by_code:
            print("\n* = new since the previous audit", file=out)

    if csv_path:
        csv_path.parent.mkdir(parents=True, exist_ok=True)
        with open(csv_path, "w", newline="") as fh:
            w_ = csv.writer(fh)
            w_.writerow(["library", "severity", "code", "path", "detail", "fix", "new"])
            for i in shown:
                w_.writerow([i.library, i.severity, i.code, i.path, i.detail,
                             i.fix["category"] if i.fix else "",
                             "yes" if prev and i.key not in prev_keys else ""])
        print(f"\nCSV written to {csv_path}", file=out)
    if json_path:
        json_path.parent.mkdir(parents=True, exist_ok=True)
        json_path.write_text(json.dumps({
            "run": run["id"], "started": run["started"], "files": run["files"],
            "issues": [{"library": i.library, "severity": i.severity, "code": i.code,
                        "path": i.path, "detail": i.detail, "fix": i.fix,
                        "new": bool(prev and i.key not in prev_keys)} for i in shown],
            "resolved": sorted(prev_keys - cur_keys)}, indent=1))
        print(f"JSON written to {json_path}", file=out)
    return 0


def history(db, out=sys.stdout) -> int:
    rows = db.execute("SELECT * FROM audit_run ORDER BY id DESC LIMIT 30").fetchall()
    if not rows:
        print("No audits yet.", file=out)
        return 0
    print(f"{'Audit':>5}  {'Started':<16}  {'Files':>8}  {'Issues':>7}  {'Errors':>6}  {'Warnings':>8}", file=out)
    for r in rows:
        counts = dict(db.execute("SELECT severity, COUNT(*) FROM issue WHERE run_id=? GROUP BY severity",
                                 (r["id"],)).fetchall())
        print(f"{r['id']:>5}  {fmt_time(r['started']):<16}  {r['files'] or 0:>8,}  {r['issues'] or 0:>7}  "
              f"{counts.get('error', 0):>6}  {counts.get('warning', 0):>8}", file=out)
    return 0


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)

    def lib_args(p):
        add_common_args(p)
        p.add_argument("--libraries", default=os.environ.get("LIBRARIES", ""),
                       help="kind:/path[=Name], comma separated; kinds movie, tv, music, photo, "
                            "other (default: $LIBRARIES). Plex's libraries are added automatically")
        p.add_argument("--no-plex", action="store_true", help="don't contact Plex")

    aud = sub.add_parser("audit", help="check the libraries and store the results")
    lib_args(aud)
    aud.add_argument("--library", action="append", help="only this library (repeatable)")
    aud.add_argument("--probe", action=argparse.BooleanOptionalAction,
                     default=os.environ.get("PROBE", "false").lower() in ("1", "true", "yes"),
                     help="check every video with ffprobe (cached; first run is slow) (default: $PROBE)")
    aud.add_argument("--min-height", type=int, default=int(os.environ.get("MIN_HEIGHT", "0") or 0),
                     help="with --probe, flag videos shorter than this many lines, e.g. 720 (default: $MIN_HEIGHT)")
    aud.add_argument("--no-arr", action="store_true", help="don't contact Sonarr/Radarr")
    aud.add_argument("--no-arr-renames", action="store_true",
                     help="skip asking Sonarr/Radarr about renames (one request per title)")
    aud.add_argument("-q", "--quiet", action="store_true", help="print only the summary")

    rep = sub.add_parser("report", help="show the results of the latest (or a given) audit")
    add_common_args(rep)
    rep.add_argument("--run", type=int, help="audit number (default: latest)")
    rep.add_argument("--library")
    rep.add_argument("--code", action="append", choices=sorted(ISSUE_TYPES), help="repeatable")
    rep.add_argument("--severity", choices=["error", "warning", "info"],
                     help="this severity and worse")
    rep.add_argument("--new", action="store_true", help="only issues new since the previous audit")
    rep.add_argument("--all", action="store_true", help="list every issue, not the first 15 of each")
    rep.add_argument("--include-ignored", action="store_true",
                     help="also show issues marked ignore in the reviewer")
    rep.add_argument("--csv", type=Path)
    rep.add_argument("--json", type=Path)

    lb = sub.add_parser("libraries", help="show which libraries would be audited, and Plex's paths")
    lib_args(lb)

    hist = sub.add_parser("history", help="list past audits")
    add_common_args(hist)

    args = ap.parse_args(argv)

    if args.cmd in ("report", "history"):
        db = open_db(args.db)
        if args.cmd == "history":
            return history(db)
        return report(db, args.run, library=args.library, codes=args.code, severity=args.severity,
                      new_only=args.new, show_all=args.all, csv_path=args.csv, json_path=args.json,
                      include_ignored=args.include_ignored)

    plex, plex_problem = None, ""
    try:
        pathmap = PathMap(args.path_map)
        if not args.no_plex:
            try:
                plex = connect_plex(args)
            except Exception as e:      # keep going: the disk checks don't need Plex
                plex_problem = f"Plex not used: {e}"
                print(f"warning: {plex_problem}", file=sys.stderr)
        libraries = discover_libraries(args.libraries, plex, pathmap)
    except Exception as e:
        print(f"error: {e}", file=sys.stderr)
        return 2

    if args.cmd == "libraries":
        if plex:
            print(f"Plex: {plex.name}")
            for s in plex.sections():
                for loc in s.locations:
                    local = pathmap.to_local(loc)
                    ok = "ok" if Path(local).is_dir() else "NOT FOUND here"
                    print(f"  section {s.key} {s.title!r} ({s.type}): {loc} -> {local}  {ok}")
        else:
            print(f"Plex: {plex_problem or 'not configured (set PLEX_URL and PLEX_TOKEN)'}")
        print("\nLibraries to audit:")
        for lib in libraries:
            print(f"  {lib.name:<20} {lib.kind:<6} {lib.root}"
                  + (f"  (Plex section {lib.section_key})" if lib.section_key else "")
                  + ("" if lib.root.is_dir() else "  NOT FOUND"))
        if not libraries:
            print("  none: set LIBRARIES or connect Plex")
        return 0

    if args.library:
        libraries = [lib for lib in libraries if lib.name in args.library]
    if not libraries:
        print("error: no libraries to audit. Set LIBRARIES (e.g. movie:/media/Movies) "
              "or PLEX_URL/PLEX_TOKEN.", file=sys.stderr)
        return 2
    arrs = []
    if not args.no_arr:
        from arr import arrs_from_env
        try:
            arrs = arrs_from_env()
        except Exception as e:
            print(f"error: {e}", file=sys.stderr)
            return 2

    db = open_db(args.db)
    started = time.time()
    log = (lambda _m: None) if args.quiet else (lambda m: print(m, flush=True))
    auditor = Auditor(libraries, plex=plex, pathmap=pathmap, arrs=arrs, probe=args.probe,
                      min_height=args.min_height, db=db, arr_renames=not args.no_arr_renames, log=log)
    if plex_problem:
        auditor.notes.append(plex_problem)
    auditor.run()
    run_id = save_run(db, started, libraries, auditor, plex.name if plex else "")
    print()
    return report(db, run_id, limit=0 if args.quiet else 15)


if __name__ == "__main__":
    sys.exit(main())
