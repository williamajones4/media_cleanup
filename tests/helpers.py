"""Shared test helpers: build a fake media tree, fake Plex and Sonarr/Radarr."""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from common import Library, PlexItem, PlexSection, open_db  # noqa: E402


class TreeCase(unittest.TestCase):
    """A temporary folder with Movies/, TV/ and Music/ libraries."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="media_cleanup_test_"))
        self.movies = self.tmp / "Movies"
        self.tv = self.tmp / "TV"
        self.music = self.tmp / "Music"
        for d in (self.movies, self.tv, self.music):
            d.mkdir()
        self.db = open_db(self.tmp / "db.sqlite")

    def tearDown(self):
        self.db.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def touch(self, rel: str, size: int = 100, root: Path = None) -> Path:
        path = (root or self.tmp) / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * size)
        old = 1_600_000_000        # not "recent", so Plex checks consider it
        os.utime(path, (old, old))
        return path

    def libs(self, *kinds: str) -> list[Library]:
        all_ = {"movie": Library("Movies", "movie", self.movies, "1"),
                "tv": Library("TV", "tv", self.tv, "2"),
                "music": Library("Music", "music", self.music, "3")}
        return [all_[k] for k in (kinds or all_)]


class FakePlexSource:
    """Stands in for common.PlexSource."""

    def __init__(self, items: dict[tuple[str, str], list[PlexItem]] = None,
                 sections: list[PlexSection] = None):
        self._items = items or {}
        self._sections = sections or []
        self.calls: list[tuple] = []
        self.name = "FakePlex"

    def sections(self):
        return self._sections

    def items(self, section_key, libtype):
        return self._items.get((section_key, libtype), [])

    def scan(self, section_key, path=None):
        self.calls.append(("scan", section_key, path))

    def empty_trash(self, section_key):
        self.calls.append(("empty_trash", section_key))

    def refresh_item(self, rating_key):
        self.calls.append(("refresh", rating_key))


class FakeArr:
    def __init__(self, app, titles, renames=None, missing=None):
        self.app = app
        self._titles = titles
        self._renames = renames or {}
        self._missing = missing or []
        self.renamed: list[tuple[int, list[int]]] = []

    def titles(self):
        return self._titles

    def rename_suggestions(self, title_id, folder):
        return self._renames.get(title_id, [])

    def rename(self, title_id, file_ids):
        self.renamed.append((title_id, file_ids))

    def missing_episodes(self):
        return self._missing
