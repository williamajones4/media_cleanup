"""A tiny fake Plex server (http.server in a thread) for testing PlexSource."""

from __future__ import annotations

import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = ('<MediaContainer friendlyName="TestPlex" machineIdentifier="abc" version="1.41.0" '
        'myPlexUsername="" platform="Linux" />')
SECTIONS = """<MediaContainer size="2">
 <Directory key="1" type="movie" title="Movies" agent="tv.plex.agents.movie" scanner="Plex Movie">
  <Location id="1" path="/data/movies" /></Directory>
 <Directory key="2" type="show" title="TV Shows" agent="tv.plex.agents.series" scanner="Plex TV Series">
  <Location id="2" path="/data/tv" /></Directory>
</MediaContainer>"""


def movie(rk, title, year, guid, thumb, file):
    return (f'<Video ratingKey="{rk}" key="/library/metadata/{rk}" type="movie" title="{title}" '
            f'year="{year}" guid="{guid}" thumb="{thumb}"><Media id="{rk}0">'
            f'<Part id="{rk}00" file="{file}" /></Media></Video>')


class FakePlex:
    def __init__(self):
        self.requests: list[tuple[str, str, dict]] = []
        self.movies: list[str] = []
        self.shows: list[str] = []
        self.episodes: list[str] = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _reply(self):
                url = urllib.parse.urlparse(self.path)
                q = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
                fake.requests.append((self.command, url.path, q))
                body = fake.route(url.path, q)
                if body is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                data = body.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/xml")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_PUT = do_POST = do_DELETE = _reply

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def route(self, path: str, q: dict):
        if path == "/":
            return ROOT
        if path == "/library":
            return '<MediaContainer size="0" title1="Plex Library" />'
        if path == "/library/sections":
            return SECTIONS
        if path in ("/library/sections/1", "/library/sections/2"):
            return SECTIONS
        if path.endswith("/all") and path.startswith("/library/sections/"):
            items = {"1": self.movies, "2": self.shows, "4": self.episodes}.get(q.get("type", ""), [])
            start = int(q.get("X-Plex-Container-Start", 0))
            size = int(q.get("X-Plex-Container-Size", 10 ** 6))
            page = items[start:start + size]
            return (f'<MediaContainer size="{len(page)}" totalSize="{len(items)}" offset="{start}">'
                    + "".join(page) + "</MediaContainer>")
        if path.endswith("/refresh") or path.endswith("/emptyTrash"):
            return ""
        return None
