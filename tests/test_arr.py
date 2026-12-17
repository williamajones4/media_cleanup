import json
import os
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

import helpers  # noqa: F401  (sets sys.path)

import arr
from common import PathMap


class FakeArrServer:
    """Answers the few Sonarr/Radarr API v3 calls arr.py makes."""

    def __init__(self, responses):
        self.responses = responses
        self.requests = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _reply(self):
                url = urllib.parse.urlparse(self.path)
                q = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length)) if length else None
                fake.requests.append((self.command, url.path, q, body, self.headers.get("X-Api-Key")))
                if self.headers.get("X-Api-Key") != "key":
                    self.send_response(401)
                    self.end_headers()
                    return
                data = fake.responses.get(url.path)
                if callable(data):
                    data = data(q)
                raw = json.dumps(data).encode()
                self.send_response(200 if data is not None else 404)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            do_GET = do_POST = _reply

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class ArrClientTests(unittest.TestCase):
    def serve(self, responses):
        server = FakeArrServer(responses)
        self.addCleanup(server.close)
        return server

    def test_sonarr(self):
        def missing(q):
            page = int(q["page"])
            records = [{"seriesId": 1, "seasonNumber": 1, "episodeNumber": n,
                        "airDateUtc": f"2020-01-0{n}T00:00:00Z"} for n in range(1, 4)]
            if page == 2:
                records = [{"seriesId": 1, "seasonNumber": 2, "episodeNumber": 1}]
            return {"page": page, "totalRecords": 501, "records": records}

        server = self.serve({
            "/api/v3/series": [{"id": 1, "title": "Show", "year": 2020, "path": "/tv/Show (2020)"}],
            "/api/v3/rename": [{"seriesId": 1, "episodeFileId": 9, "existingPath": "Season 1/a.mkv",
                                "newPath": "Season 01/Show - S01E01.mkv"}],
            "/api/v3/wanted/missing": missing,
            "/api/v3/command": {"id": 5},
        })
        s = arr.Arr("sonarr", server.url, "key", PathMap("/tv=/media/TV"))
        titles = s.titles()
        self.assertEqual([(t.id, t.path) for t in titles], [(1, "/media/TV/Show (2020)")])
        sugg = s.rename_suggestions(1, titles[0].path)
        self.assertEqual((sugg[0].file_id, sugg[0].existing, sugg[0].new),
                         (9, "/media/TV/Show (2020)/Season 1/a.mkv",
                          "/media/TV/Show (2020)/Season 01/Show - S01E01.mkv"))
        miss = s.missing_episodes()
        self.assertEqual([(m.season, m.episode) for m in miss], [(1, 1), (1, 2), (1, 3), (2, 1)])
        self.assertEqual(miss[0].air_date, "2020-01-01")
        s.rename(1, [9])
        self.assertEqual(server.requests[-1][:4], ("POST", "/api/v3/command", {},
                                                   {"name": "RenameFiles", "seriesId": 1, "files": [9]}))

    def test_radarr_and_errors(self):
        server = self.serve({"/api/v3/movie": [{"id": 3, "title": "Alien", "year": 1979,
                                                "path": "/movies/Alien (1979)"}]})
        r = arr.Arr("radarr", server.url, "key")
        self.assertEqual(r.titles()[0].path, "/movies/Alien (1979)")
        self.assertEqual(r.missing_episodes(), [])
        with self.assertRaisesRegex(arr.ArrError, "API key"):
            arr.Arr("radarr", server.url, "wrong").titles()
        with self.assertRaisesRegex(arr.ArrError, "can't reach"):
            arr.Arr("radarr", "http://127.0.0.1:1", "key", timeout=2).titles()

    def test_from_env(self):
        with mock.patch.dict(os.environ, {"RADARR_URL": "http://r:7878", "RADARR_API_KEY": "k",
                                          "RADARR_PATH_MAP": "/movies=/media/Movies"}, clear=True):
            (r,) = arr.arrs_from_env()
            self.assertEqual((r.app, r.api_key, r.pathmap.to_local("/movies/x")),
                             ("radarr", "k", "/media/Movies/x"))
        with mock.patch.dict(os.environ, {"SONARR_URL": "http://s:8989"}, clear=True):
            with self.assertRaisesRegex(arr.ArrError, "SONARR_API_KEY"):
                arr.arrs_from_env()


if __name__ == "__main__":
    unittest.main()
