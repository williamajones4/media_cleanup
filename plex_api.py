#!/usr/bin/env python3
"""Small Plex Media Server client and the settings shared by the other scripts.

Only the Python standard library is used. Plex answers in XML by default, so
responses are parsed with ElementTree. The token is read from the
PLEX_TOKEN environment variable or a file (PLEX_TOKEN_FILE), never from the
command line, so it doesn't show up in `ps` or shell history.

Paths: Plex reports file paths as *it* sees them (inside the Plex container,
e.g. /data/movies/Alien (1979)/Alien (1979).mkv). PathMap converts them to
the paths this tool sees (e.g. /media/movies/...), and back for scans.
"""

from __future__ import annotations

import os
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

# Plex metadata type numbers used in /library/sections/<key>/all?type=N
TYPE_MOVIE, TYPE_SHOW, TYPE_SEASON, TYPE_EPISODE = 1, 2, 3, 4
TYPE_ARTIST, TYPE_ALBUM, TYPE_TRACK = 8, 9, 10

# Plex section type -> our library kind
SECTION_KINDS = {"movie": "movie", "show": "tv", "artist": "music", "photo": "photo"}
KINDS = ("movie", "tv", "music", "photo", "other")

PAGE_SIZE = 500


class PlexError(Exception):
    pass


@dataclass
class Section:
    key: str
    title: str
    type: str                      # movie | show | artist | photo
    locations: list[str] = field(default_factory=list)

    @property
    def kind(self) -> str:
        return SECTION_KINDS.get(self.type, "other")


@dataclass
class Item:
    rating_key: str
    type: str                      # movie | show | episode | track
    title: str
    year: Optional[int] = None
    guid: str = ""
    thumb: str = ""
    original_title: str = ""
    show_key: str = ""             # episodes: grandparentRatingKey
    season: Optional[int] = None
    episode: Optional[int] = None
    files: list[str] = field(default_factory=list)   # Plex's paths

    @property
    def unmatched(self) -> bool:
        """True when Plex found no online match (it uses the file name only)."""
        g = self.guid or ""
        return g.startswith("local://") or "agents.none" in g or g == ""


class PathMap:
    """Converts between Plex's paths and ours. Spec: "plex=local,plex2=local2"."""

    def __init__(self, spec: str = ""):
        self.pairs: list[tuple[str, str]] = []
        for part in (spec or "").split(","):
            part = part.strip()
            if not part:
                continue
            if "=" not in part:
                raise ValueError(f"path map entry must look like /plex/path=/local/path: {part!r}")
            plex, local = (p.strip().rstrip("/") or "/" for p in part.split("=", 1))
            self.pairs.append((plex, local))
        # Longest prefix first, so /data/movies wins over /data.
        self.pairs.sort(key=lambda p: -len(p[0]))

    @staticmethod
    def _swap(path: str, pairs: list[tuple[str, str]]) -> str:
        for src, dst in pairs:
            if path == src:
                return dst
            if path.startswith(src.rstrip("/") + "/"):
                return dst.rstrip("/") + path[len(src.rstrip("/")):]
        return path

    def to_local(self, plex_path: str) -> str:
        return self._swap(plex_path, self.pairs)

    def to_plex(self, local_path: str) -> str:
        rev = sorted(((b, a) for a, b in self.pairs), key=lambda p: -len(p[0]))
        return self._swap(local_path, rev)


def _int(v: Optional[str]) -> Optional[int]:
    try:
        return int(v) if v not in (None, "") else None
    except ValueError:
        return None


class Plex:
    def __init__(self, url: str, token: str, timeout: float = 60):
        if not url:
            raise PlexError("no Plex URL")
        if not token:
            raise PlexError("no Plex token (set PLEX_TOKEN or PLEX_TOKEN_FILE)")
        self.url = url.rstrip("/")
        self.token = token
        self.timeout = timeout

    def request(self, method: str, path: str, params: Optional[dict] = None,
                ) -> Optional[ET.Element]:
        query = urllib.parse.urlencode({k: v for k, v in (params or {}).items() if v is not None})
        url = f"{self.url}{path}" + (f"?{query}" if query else "")
        req = urllib.request.Request(url, method=method, headers={
            "X-Plex-Token": self.token,
            "Accept": "application/xml",
            "X-Plex-Product": "media_cleanup",
            "X-Plex-Client-Identifier": "media-cleanup",
        })
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                body = resp.read()
        except urllib.error.HTTPError as e:
            hint = " (check PLEX_TOKEN)" if e.code == 401 else ""
            raise PlexError(f"Plex said {e.code} {e.reason} for {method} {path}{hint}") from None
        except (urllib.error.URLError, OSError) as e:
            raise PlexError(f"can't reach Plex at {self.url}: {getattr(e, 'reason', e)}") from None
        if not body.strip():
            return None
        try:
            return ET.fromstring(body)
        except ET.ParseError as e:
            raise PlexError(f"Plex sent something that isn't XML for {path}: {e}") from None

    # ---- reading ------------------------------------------------------------

    def identity(self) -> dict:
        root = self.request("GET", "/identity")
        return dict(root.attrib) if root is not None else {}

    def sections(self) -> list[Section]:
        root = self.request("GET", "/library/sections")
        out = []
        for d in (root.findall("Directory") if root is not None else []):
            out.append(Section(key=d.get("key", ""), title=d.get("title", ""),
                               type=d.get("type", ""),
                               locations=[loc.get("path", "") for loc in d.findall("Location")]))
        return out

    def _all(self, section_key: str, type_num: int) -> list[ET.Element]:
        elems: list[ET.Element] = []
        start = 0
        while True:
            root = self.request("GET", f"/library/sections/{section_key}/all", {
                "type": type_num, "includeGuids": 1,
                "X-Plex-Container-Start": start, "X-Plex-Container-Size": PAGE_SIZE,
            })
            if root is None:
                break
            page = list(root)
            elems.extend(page)
            total = _int(root.get("totalSize"))
            start += len(page)
            if not page or total is None or start >= total:
                break
        return elems

    @staticmethod
    def _item(e: ET.Element) -> Item:
        files = [p.get("file", "") for m in e.findall("Media") for p in m.findall("Part")]
        return Item(
            rating_key=e.get("ratingKey", ""), type=e.get("type", ""),
            title=e.get("title", ""), year=_int(e.get("year")), guid=e.get("guid", ""),
            thumb=e.get("thumb", ""), original_title=e.get("originalTitle", ""),
            show_key=e.get("grandparentRatingKey", ""),
            season=_int(e.get("parentIndex")), episode=_int(e.get("index")),
            files=[f for f in files if f])

    def items(self, section_key: str, type_num: int) -> list[Item]:
        return [self._item(e) for e in self._all(section_key, type_num)]

    # ---- changing -----------------------------------------------------------

    def scan(self, section_key: str, path: Optional[str] = None) -> None:
        """Ask Plex to look for new, changed and removed files (whole section or one folder)."""
        self.request("GET", f"/library/sections/{section_key}/refresh", {"path": path})

    def empty_trash(self, section_key: str) -> None:
        """Remove items whose files are gone (Plex marks them unavailable after a scan)."""
        self.request("PUT", f"/library/sections/{section_key}/emptyTrash")

    def refresh_item(self, rating_key: str) -> None:
        """Re-match and re-download metadata and artwork for one item."""
        self.request("PUT", f"/library/metadata/{rating_key}/refresh")

    def analyze(self, rating_key: str) -> None:
        self.request("PUT", f"/library/metadata/{rating_key}/analyze")

    def edit(self, section_key: str, rating_key: str, type_num: int, fields: dict[str, str],
             lock: bool = True) -> None:
        """Edit metadata fields (title, year, titleSort, originalTitle, summary...).

        Locked fields are kept when Plex refreshes the item later."""
        params: dict = {"type": type_num, "id": rating_key}
        for name, value in fields.items():
            params[f"{name}.value"] = value
            if lock:
                params[f"{name}.locked"] = 1
        self.request("PUT", f"/library/sections/{section_key}/all", params)

    def metadata(self, rating_key: str) -> Optional[Item]:
        root = self.request("GET", f"/library/metadata/{rating_key}")
        if root is None or not len(root):
            return None
        return self._item(root[0])


# --------------------------------------------------------------------------
# Settings shared by plex_audit.py and plex_fix.py
# --------------------------------------------------------------------------

def read_token() -> str:
    token = os.environ.get("PLEX_TOKEN", "").strip()
    if token:
        return token
    path = os.environ.get("PLEX_TOKEN_FILE", "").strip()
    if path and Path(path).is_file():
        return Path(path).read_text().strip()
    return ""


def add_common_args(ap) -> None:
    ap.add_argument("--db", type=Path,
                    default=Path(os.environ.get("CLEANUP_DB", "media_cleanup.sqlite")),
                    help="results database (default: $CLEANUP_DB or ./media_cleanup.sqlite)")
    ap.add_argument("--plex-url", default=os.environ.get("PLEX_URL", ""),
                    help="e.g. http://192.168.1.10:32400 (default: $PLEX_URL). "
                         "The token comes from $PLEX_TOKEN or the file in $PLEX_TOKEN_FILE")
    ap.add_argument("--path-map", default=os.environ.get("PATH_MAP", ""),
                    help="Plex path=our path, comma separated, e.g. /data=/media (default: $PATH_MAP)")


def plex_from_args(args) -> Optional[Plex]:
    if not args.plex_url:
        return None
    return Plex(args.plex_url, read_token())


def parse_libraries(spec: str) -> list[tuple[str, str, str]]:
    """'movie:/media/Movies,tv:/media/TV=TV Shows' -> [(kind, path, name)].

    The name after '=' is optional and defaults to the folder name."""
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
