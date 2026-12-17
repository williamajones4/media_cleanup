"""Settings, the results database and the Plex connection shared by
plex_audit.py and plex_fix.py.

Plex is reached through python-plexapi. Listings are read from the raw XML
plexapi already fetched (obj._data) rather than through attributes, because
plexapi reloads an item from the server whenever a listing attribute is
missing, which would mean one request per item on a large library.

Paths: Plex, Sonarr and Radarr report file paths as *they* see them (inside
their own containers, e.g. /data/movies/...). A PathMap converts those to the
paths this tool sees (e.g. /media/movies/...), and back for scans.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

KINDS = ("movie", "tv", "music", "photo", "other")
# Plex section type -> library kind
SECTION_KINDS = {"movie": "movie", "show": "tv", "artist": "music", "photo": "photo"}

VIDEO_EXTS = {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".wmv", ".mpg", ".mpeg", ".ts", ".m2ts",
              ".mts", ".webm", ".flv", ".vob", ".divx", ".3gp", ".ogv", ".iso"}
AUDIO_EXTS = {".mp3", ".flac", ".m4a", ".aac", ".ogg", ".opus", ".wav", ".wma", ".alac",
              ".aiff", ".aif", ".ape", ".dsf", ".dff", ".mka"}
PHOTO_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".heic", ".heif", ".webp", ".tif", ".tiff",
              ".bmp", ".dng", ".cr2", ".cr3", ".nef", ".arw", ".raf", ".orf", ".rw2"}
SUB_EXTS = {".srt", ".ass", ".ssa", ".vtt", ".sub", ".idx", ".smi", ".sup"}

TRASH_DIRNAME = ".cleanup-trash"


def hint(script: str, args: str) -> str:
    """How to run a command, for messages: 'plex_fix.py undo', or 'media-cleanup undo'
    inside the Docker image (which sets CLEANUP_CLI)."""
    cli = os.environ.get("CLEANUP_CLI", "")
    return f"{cli} {args}" if cli else f"{script} {args}"


# --------------------------------------------------------------------------
# Issues
# --------------------------------------------------------------------------

# code -> (severity, fix category or "", what it means)
ISSUE_TYPES: dict[str, tuple[str, str, str]] = {
    # any library
    "junk_file": ("warning", "junk", "leftover file from a downloader or OS (.DS_Store, .nzb, .url, sample clip...)"),
    "partial_file": ("warning", "junk", "unfinished download (.part, .!qb, .crdownload)"),
    "zero_byte": ("error", "junk", "empty media file"),
    "empty_dir": ("info", "empty-dirs", "folder with no media in it"),
    "bad_name": ("warning", "rename", "name with characters that break SMB/Windows or stray spaces"),
    "ext_case": ("info", "rename", "upper-case file extension"),
    "unreadable": ("error", "", "file this tool's user can't read (Plex probably can't either)"),
    "orphan_subtitle": ("warning", "subtitles", "subtitle whose name doesn't match a video, so Plex ignores it"),
    "corrupt": ("error", "", "ffprobe can't read the file (damaged or incomplete)"),
    "low_resolution": ("info", "", "video below MIN_HEIGHT: upgrade candidate"),
    "legacy_codec": ("info", "", "old codec (XviD, WMV...) that often forces transcoding"),
    # movies
    "movie_not_in_folder": ("warning", "rename", "movie file at the library root instead of in a Title (Year) folder"),
    "movie_missing_year": ("warning", "rename", "movie folder without (Year): Plex matches less reliably"),
    "movie_name_mismatch": ("info", "rename", "movie file not named after its folder"),
    "movie_no_video": ("warning", "", "movie folder without a video file"),
    "movie_multiple_versions": ("info", "", "several videos in one movie folder (Plex shows them as versions)"),
    "duplicate_movie": ("warning", "", "same title and year in more than one folder"),
    # tv
    "show_missing_year": ("info", "", "show folder without (Year): fine unless titles clash"),
    "episode_unparsed": ("warning", "", "no S01E02, 1x02 or date in the file name, so Plex may not place it"),
    "episode_not_in_season": ("info", "rename", "episode directly in the show folder"),
    "season_folder_name": ("info", "rename", "season folder Plex may not recognise (S1, Series 1, Season1...)"),
    "season_mismatch": ("warning", "", "episode's season number differs from its season folder"),
    "duplicate_episode": ("warning", "", "same episode in more than one file"),
    "missing_episodes": ("warning", "", "gap in episode numbers (or Sonarr lists aired episodes as missing)"),
    # music
    "music_no_cover": ("info", "", "album folder without cover.jpg / folder.jpg"),
    # plex
    "plex_unmatched": ("warning", "plex", "Plex found no online match: wrong name or year"),
    "plex_wrong_match": ("warning", "", "Plex's title or year differs a lot from the folder name: probably matched the wrong item"),
    "plex_year_mismatch": ("info", "", "Plex's year is one off from the folder's: usually harmless, check if unsure"),
    "plex_missing_poster": ("info", "plex", "no poster in Plex"),
    "plex_missing_file": ("warning", "plex", "Plex lists a file that no longer exists"),
    "plex_not_scanned": ("warning", "plex", "file on disk that Plex hasn't added"),
    # sonarr / radarr
    "arr_rename": ("info", "rename", "Sonarr/Radarr would rename this file to match its naming settings"),
    "arr_untracked": ("info", "", "folder Sonarr/Radarr doesn't manage"),
}

SEVERITY_ORDER = {"error": 0, "warning": 1, "info": 2}
# Order fixes run in: clear junk first so folders can empty, structure last.
CATEGORIES = ("junk", "subtitles", "rename", "empty-dirs", "plex")


@dataclass
class Issue:
    library: str
    code: str
    path: str
    detail: str = ""
    fix: Optional[dict] = None

    @property
    def severity(self) -> str:
        return ISSUE_TYPES[self.code][0]

    @property
    def key(self) -> str:
        return f"{self.code}|{self.path}"


@dataclass
class Library:
    name: str
    kind: str
    root: Path
    section_key: str = ""          # Plex section, when known


# --------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------

def read_secret(name: str) -> str:
    """NAME from the environment, or the contents of the file in NAME_FILE."""
    value = os.environ.get(name, "").strip()
    if value:
        return value
    path = os.environ.get(f"{name}_FILE", "").strip()
    if path and Path(path).is_file():
        return Path(path).read_text().strip()
    return ""


class PathMap:
    """Converts between another app's paths and ours. Spec: "/theirs=/ours,/theirs2=/ours2"."""

    def __init__(self, spec: str = ""):
        self.pairs: list[tuple[str, str]] = []
        for part in (spec or "").split(","):
            part = part.strip()
            if not part:
                continue
            if "=" not in part:
                raise ValueError(f"path map entry must look like /their/path=/our/path: {part!r}")
            theirs, ours = (p.strip().rstrip("/") or "/" for p in part.split("=", 1))
            self.pairs.append((theirs, ours))

    @staticmethod
    def _swap(path: str, pairs: list[tuple[str, str]]) -> str:
        for src, dst in sorted(pairs, key=lambda p: -len(p[0])):   # longest prefix wins
            if path == src:
                return dst
            prefix = src.rstrip("/") + "/"
            if path.startswith(prefix):
                return dst.rstrip("/") + "/" + path[len(prefix):]
        return path

    def to_local(self, path: str) -> str:
        return self._swap(path, self.pairs)

    def to_remote(self, path: str) -> str:
        return self._swap(path, [(b, a) for a, b in self.pairs])


def parse_libraries(spec: str) -> list[tuple[str, str, str]]:
    """'movie:/media/Movies,tv:/media/TV=TV Shows' -> [(kind, path, name)].

    The name after '=' is optional; it defaults to the folder name."""
    out = []
    for part in (spec or "").split(","):
        part = part.strip()
        if not part:
            continue
        name = ""
        if "=" in part:
            part, name = (s.strip() for s in part.split("=", 1))
        if ":" not in part:
            raise ValueError(f"library must look like kind:/path (kinds: {', '.join(KINDS)}): {part!r}")
        kind, path = (s.strip() for s in part.split(":", 1))
        if kind not in KINDS:
            raise ValueError(f"unknown library kind {kind!r} (use {', '.join(KINDS)})")
        out.append((kind, path, name or Path(path).name or path))
    return out


def add_common_args(ap) -> None:
    env = os.environ.get
    ap.add_argument("--db", type=Path, default=Path(env("CLEANUP_DB", "media_cleanup.sqlite")),
                    help="results database (default: $CLEANUP_DB or ./media_cleanup.sqlite)")
    ap.add_argument("--plex-url", default=env("PLEX_URL", ""),
                    help="e.g. http://192.168.1.10:32400 (default: $PLEX_URL). "
                         "The token comes from $PLEX_TOKEN or the file named in $PLEX_TOKEN_FILE")
    ap.add_argument("--path-map", default=env("PATH_MAP", ""),
                    help="Plex's path=ours, comma separated, e.g. /data=/media (default: $PATH_MAP)")


# --------------------------------------------------------------------------
# Results database
# --------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS audit_run (
    id INTEGER PRIMARY KEY, started REAL, finished REAL, files INTEGER,
    issues INTEGER, plex TEXT, notes TEXT);
CREATE TABLE IF NOT EXISTS library (
    run_id INTEGER, name TEXT, kind TEXT, root TEXT, section_key TEXT);
CREATE TABLE IF NOT EXISTS issue (
    run_id INTEGER, library TEXT, code TEXT, severity TEXT, path TEXT,
    detail TEXT, fix TEXT);
CREATE INDEX IF NOT EXISTS issue_run ON issue(run_id);
CREATE TABLE IF NOT EXISTS probe (
    path TEXT PRIMARY KEY, size INTEGER, mtime REAL, ok INTEGER, error TEXT,
    duration REAL, width INTEGER, height INTEGER, vcodec TEXT);
CREATE TABLE IF NOT EXISTS fix_run (
    id INTEGER PRIMARY KEY, audit_run INTEGER, started REAL, categories TEXT,
    applied INTEGER, errors INTEGER);
CREATE TABLE IF NOT EXISTS fix_action (
    id INTEGER PRIMARY KEY, fix_run INTEGER, ts REAL, op TEXT, src TEXT,
    dst TEXT, info TEXT, undone INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS decision (
    key TEXT PRIMARY KEY, status TEXT, note TEXT, ts REAL);
"""


def open_db(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    return db


def latest_run(db: sqlite3.Connection, before: Optional[int] = None) -> Optional[sqlite3.Row]:
    q = "SELECT * FROM audit_run WHERE finished IS NOT NULL"
    args: tuple = ()
    if before is not None:
        q += " AND id < ?"
        args = (before,)
    return db.execute(q + " ORDER BY id DESC LIMIT 1", args).fetchone()


def load_issues(db: sqlite3.Connection, run_id: int) -> list[Issue]:
    return [Issue(r["library"], r["code"], r["path"], r["detail"] or "",
                  json.loads(r["fix"]) if r["fix"] else None)
            for r in db.execute("SELECT * FROM issue WHERE run_id=? ORDER BY rowid", (run_id,))]


def ignored_keys(db: sqlite3.Connection) -> set[str]:
    """Issues marked "ignore" in the reviewer (code|path). They stay ignored in later audits."""
    return {r["key"] for r in db.execute("SELECT key FROM decision WHERE status='ignored'")}


def set_decision(db: sqlite3.Connection, keys: list[str], status: str, note: str = "") -> None:
    if status:
        db.executemany("INSERT OR REPLACE INTO decision VALUES (?,?,?,?)",
                       [(k, status, note, time.time()) for k in keys])
    else:
        db.executemany("DELETE FROM decision WHERE key=?", [(k,) for k in keys])
    db.commit()


def load_libraries(db: sqlite3.Connection, run_id: int) -> list[Library]:
    return [Library(r["name"], r["kind"], Path(r["root"]), r["section_key"] or "")
            for r in db.execute("SELECT * FROM library WHERE run_id=?", (run_id,))]


def fmt_time(ts: Optional[float]) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)) if ts else "-"


def human_size(n: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(n) < 1024 or unit == "TiB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n} B"


# --------------------------------------------------------------------------
# Plex
# --------------------------------------------------------------------------

@dataclass
class PlexSection:
    key: str
    title: str
    type: str                      # movie | show | artist | photo
    locations: list[str] = field(default_factory=list)

    @property
    def kind(self) -> str:
        return SECTION_KINDS.get(self.type, "other")


@dataclass
class PlexItem:
    rating_key: str
    type: str                      # movie | show | episode | track
    title: str
    year: Optional[int] = None
    guid: str = ""
    thumb: str = ""
    original_title: str = ""
    show_key: str = ""             # episodes: the show's rating key
    files: list[str] = field(default_factory=list)   # Plex's own paths

    @property
    def unmatched(self) -> bool:
        """True when Plex found no online match and made the item from the file name."""
        g = self.guid or ""
        return not g or g.startswith("local://") or "agents.none" in g


def _int(v) -> Optional[int]:
    try:
        return int(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


class PlexSource:
    """What the audit and fixes need from Plex, on top of python-plexapi.

    Tests replace this with a fake that has the same methods."""

    LIBTYPES = {"movie": ["movie"], "show": ["show", "episode"], "artist": ["track"]}

    def __init__(self, url: str, token: str, timeout: int = 60):
        from plexapi.server import PlexServer   # imported here so --help works without it
        if not token:
            raise RuntimeError("no Plex token: set PLEX_TOKEN or PLEX_TOKEN_FILE")
        self.url = url
        self.server = PlexServer(url, token, timeout=timeout)
        self._sections: dict[str, object] = {}

    @property
    def name(self) -> str:
        return f"{self.server.friendlyName} ({self.url}, Plex {self.server.version})"

    def _section(self, key: str):
        if key not in self._sections:
            self._sections[key] = self.server.library.sectionByID(int(key))
        return self._sections[key]

    def sections(self) -> list[PlexSection]:
        out = []
        for s in self.server.library.sections():
            self._sections[str(s.key)] = s
            out.append(PlexSection(str(s.key), s.title, s.type, list(s.locations)))
        return out

    def items(self, section_key: str, libtype: str) -> list[PlexItem]:
        out = []
        for obj in self._section(section_key).search(libtype=libtype, container_size=500):
            a = obj._data.attrib
            files = [p.get("file", "") for m in obj._data.findall("Media")
                     for p in m.findall("Part")]
            if libtype == "show":     # shows have folders, not files
                files = [loc.get("path", "") for loc in obj._data.findall("Location")]
            out.append(PlexItem(
                rating_key=a.get("ratingKey", ""), type=a.get("type", libtype),
                title=a.get("title", ""), year=_int(a.get("year")), guid=a.get("guid", ""),
                thumb=a.get("thumb", ""), original_title=a.get("originalTitle", ""),
                show_key=a.get("grandparentRatingKey", ""), files=[f for f in files if f]))
        return out

    def scan(self, section_key: str, path: Optional[str] = None) -> None:
        self._section(section_key).update(path=path)

    def empty_trash(self, section_key: str) -> None:
        self._section(section_key).emptyTrash()

    def refresh_item(self, rating_key: str) -> None:
        self.server.query(f"/library/metadata/{int(rating_key)}/refresh",
                          method=self.server._session.put)

    def fetch(self, rating_key: str):
        return self.server.fetchItem(int(rating_key))


def connect_plex(args) -> Optional[PlexSource]:
    if not getattr(args, "plex_url", ""):
        return None
    return PlexSource(args.plex_url, read_secret("PLEX_TOKEN"))
