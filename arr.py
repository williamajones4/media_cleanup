"""Read-mostly client for Sonarr and Radarr (API v3).

If Sonarr or Radarr manages a folder, it owns the file names there: renaming
files behind its back makes it lose track of them. So for folders they manage
this tool asks *them* what they would rename (their own naming settings) and
asks them to do it, and takes the list of missing episodes from Sonarr, which
knows what has aired, instead of guessing from gaps.

Settings (environment):
    SONARR_URL, SONARR_API_KEY (or SONARR_API_KEY_FILE), SONARR_PATH_MAP
    RADARR_URL, RADARR_API_KEY (or RADARR_API_KEY_FILE), RADARR_PATH_MAP
The path maps convert Sonarr's/Radarr's paths to ours, like PATH_MAP for Plex.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Optional

from common import PathMap, read_secret


class ArrError(Exception):
    pass


@dataclass
class ArrTitle:
    id: int
    title: str
    year: Optional[int]
    path: str                      # our path to the movie / series folder


@dataclass
class RenameSuggestion:
    title_id: int
    file_id: int
    existing: str                  # our full path
    new: str                       # our full path


@dataclass
class MissingEpisode:
    series_id: int
    season: int
    episode: int
    title: str = ""
    air_date: str = ""


@dataclass
class Arr:
    app: str                       # "sonarr" | "radarr"
    url: str
    api_key: str
    pathmap: PathMap = field(default_factory=PathMap)
    timeout: int = 60

    @property
    def id_field(self) -> str:
        return "seriesId" if self.app == "sonarr" else "movieId"

    def _call(self, method: str, path: str, params: Optional[dict] = None,
              body: Optional[dict] = None):
        import requests
        try:
            r = requests.request(method, f"{self.url.rstrip('/')}/api/v3/{path}",
                                 params=params, json=body, timeout=self.timeout,
                                 headers={"X-Api-Key": self.api_key})
        except requests.RequestException as e:
            raise ArrError(f"can't reach {self.app} at {self.url}: {e}") from None
        if r.status_code == 401:
            raise ArrError(f"{self.app} refused the API key (401)")
        if r.status_code >= 400:
            raise ArrError(f"{self.app} said {r.status_code} for {path}: {r.text[:200]}")
        return r.json() if r.content else None

    def _local(self, path: str) -> str:
        return self.pathmap.to_local(path.rstrip("/")) if path else ""

    def titles(self) -> list[ArrTitle]:
        endpoint = "series" if self.app == "sonarr" else "movie"
        return [ArrTitle(t["id"], t.get("title", ""), t.get("year") or None,
                         self._local(t.get("path", "")))
                for t in self._call("GET", endpoint) or []]

    def rename_suggestions(self, title_id: int, folder: str) -> list[RenameSuggestion]:
        """Files Sonarr/Radarr would rename. Their paths are relative to the folder."""
        out = []
        for s in self._call("GET", "rename", {self.id_field: title_id}) or []:
            out.append(RenameSuggestion(
                title_id, s.get("episodeFileId") or s.get("movieFileId") or 0,
                os.path.join(folder, s.get("existingPath", "")),
                os.path.join(folder, s.get("newPath", ""))))
        return out

    def rename(self, title_id: int, file_ids: list[int]) -> None:
        self._call("POST", "command", body={"name": "RenameFiles", self.id_field: title_id,
                                            "files": file_ids})

    def missing_episodes(self) -> list[MissingEpisode]:
        """Monitored episodes that have aired but have no file (Sonarr only)."""
        if self.app != "sonarr":
            return []
        out, page = [], 1
        while True:
            data = self._call("GET", "wanted/missing", {
                "page": page, "pageSize": 500, "monitored": "true",
                "sortKey": "airDateUtc", "sortDirection": "ascending"}) or {}
            for r in data.get("records", []):
                out.append(MissingEpisode(r.get("seriesId", 0), r.get("seasonNumber", 0),
                                          r.get("episodeNumber", 0), r.get("title", ""),
                                          (r.get("airDateUtc") or "")[:10]))
            if page * 500 >= data.get("totalRecords", 0):
                return out
            page += 1


def arrs_from_env() -> list[Arr]:
    out = []
    for app in ("sonarr", "radarr"):
        url = os.environ.get(f"{app.upper()}_URL", "").strip()
        if url:
            key = read_secret(f"{app.upper()}_API_KEY")
            if not key:
                raise ArrError(f"{app.upper()}_URL is set but {app.upper()}_API_KEY isn't")
            out.append(Arr(app, url, key, PathMap(os.environ.get(f"{app.upper()}_PATH_MAP", ""))))
    return out
