#!/usr/bin/env python3
"""A small web page for reviewing audit results and choosing what to fix.

It serves review/index.html and a JSON API over the same results database the
command-line tools use, so anything done here shows up in `report`, `fix`,
`history` and `undo`, and the other way round. Only the Python standard
library is used.

What the page can do:
* browse the latest (or an older) audit, filtered by library, severity,
  issue type, "new since last audit" and free text;
* tick fixable issues, preview exactly what the fix would do (a dry run), and
  apply just those;
* mark issues "ignore" so they stop appearing (in the CLI report too) until
  un-ignored;
* start an audit, see past fix runs, and undo one.

There is no user system: anyone who can open the page can change files. Keep
it on your LAN, or set REVIEW_PASSWORD (or REVIEW_PASSWORD_FILE) to require a
password (HTTP basic auth, any user name).

Usage:
    python3 review_server.py --port 8787
"""

from __future__ import annotations

import argparse
import base64
import fcntl
import hmac
import io
import json
import os
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Optional
from urllib.parse import parse_qs, urlparse

from common import (CATEGORIES, ISSUE_TYPES, Issue, add_common_args, connect_plex, ignored_keys,
                    latest_run, load_libraries, open_db, read_secret, set_decision)

APP_DIR = Path(__file__).resolve().parent
PAGE = APP_DIR / "review" / "index.html"
MAX_AUDIT_AGE_HOURS = 48


class Busy(Exception):
    pass


class Reviewer:
    """Everything the API does, separate from HTTP so it is easy to test."""

    def __init__(self, db_path: Path, plex_url: str = "", path_map: str = "",
                 lock_path: Optional[Path] = None, audit_cmd: Optional[list[str]] = None):
        self.db_path = db_path
        self.plex_url = plex_url
        self.path_map = path_map
        self.lock_path = lock_path or db_path.parent / ".lock"
        self.audit_cmd = audit_cmd or [sys.executable, str(APP_DIR / "plex_audit.py"), "audit", "-q",
                                       "--db", str(db_path)]
        self.jobs: dict[str, dict] = {}

    def db(self):
        return open_db(self.db_path)

    @contextmanager
    def lock(self):
        """The same lock file the Docker command uses, so audits and fixes never overlap."""
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.lock_path, "a") as fh:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Busy("an audit or fix is running; try again when it has finished") from None
            try:
                yield
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)

    # ---- reading --------------------------------------------------------------

    def state(self) -> dict:
        db = self.db()
        try:
            runs = [dict(r) for r in db.execute(
                "SELECT id, started, finished, files, issues, plex, notes FROM audit_run "
                "WHERE finished IS NOT NULL ORDER BY id DESC LIMIT 30")]
            fix_runs = [dict(r) for r in db.execute(
                "SELECT r.id, r.audit_run, r.started, r.categories, r.errors, COUNT(a.id) AS changes, "
                "COALESCE(SUM(a.undone), 0) AS undone FROM fix_run r "
                "LEFT JOIN fix_action a ON a.fix_run=r.id GROUP BY r.id ORDER BY r.id DESC LIMIT 30")]
            ignored = db.execute("SELECT COUNT(*) FROM decision WHERE status='ignored'").fetchone()[0]
        finally:
            db.close()
        return {
            "runs": runs, "fix_runs": fix_runs, "ignored": ignored,
            "categories": list(CATEGORIES), "max_audit_age_hours": MAX_AUDIT_AGE_HOURS,
            "issue_types": {c: {"severity": s, "category": cat, "meaning": m}
                            for c, (s, cat, m) in ISSUE_TYPES.items()},
            "plex": bool(self.plex_url),
            "jobs": [j for j in self.jobs.values() if j["status"] == "running"],
            "now": time.time(),
        }

    def issues(self, run_id: Optional[int] = None) -> dict:
        db = self.db()
        try:
            run = (db.execute("SELECT * FROM audit_run WHERE id=?", (run_id,)).fetchone()
                   if run_id else latest_run(db))
            if run is None:
                return {"run": None, "issues": [], "resolved": []}
            libs = {lib.name: lib for lib in load_libraries(db, run["id"])}
            prev = latest_run(db, before=run["id"])
            prev_keys = ({f"{r['code']}|{r['path']}" for r in db.execute(
                "SELECT code, path FROM issue WHERE run_id=?", (prev["id"],))} if prev else set())
            decisions = {r["key"]: dict(r) for r in db.execute("SELECT * FROM decision")}
            rows = db.execute("SELECT rowid, * FROM issue WHERE run_id=? ORDER BY rowid",
                              (run["id"],)).fetchall()
        finally:
            db.close()

        def rel(path: str, lib) -> str:
            if lib is not None:
                try:
                    return str(Path(path).relative_to(lib.root))
                except ValueError:
                    pass
            return path

        out, keys = [], set()
        for r in rows:
            key = f"{r['code']}|{r['path']}"
            keys.add(key)
            lib = libs.get(r["library"])
            fix = json.loads(r["fix"]) if r["fix"] else None
            if fix and fix.get("op") == "move":
                fix = dict(fix, moves=[[rel(s, lib), rel(d, lib)] for s, d in fix["moves"]])
            dec = decisions.get(key)
            out.append({
                "id": r["rowid"], "key": key, "library": r["library"], "code": r["code"],
                "severity": r["severity"], "path": r["path"], "rel": rel(r["path"], lib),
                "detail": r["detail"] or "", "fix": fix,
                "new": bool(prev) and key not in prev_keys,
                "ignored": bool(dec and dec["status"] == "ignored"),
                "note": dec["note"] if dec else "",
            })
        return {
            "run": dict(run),
            "previous": dict(prev) if prev else None,
            "libraries": [{"name": lib.name, "kind": lib.kind, "root": str(lib.root)} for lib in libs.values()],
            "issues": out,
            "resolved": sorted(prev_keys - keys)[:500],
            "resolved_count": len(prev_keys - keys),
        }

    # ---- changing -------------------------------------------------------------

    def _selected(self, db, run_id: int, ids: list[int]) -> list[Issue]:
        if not ids:
            raise ValueError("nothing selected")
        marks = ",".join("?" * len(ids))
        rows = db.execute(f"SELECT * FROM issue WHERE run_id=? AND rowid IN ({marks}) AND fix IS NOT NULL",
                          (run_id, *ids)).fetchall()
        ignored = ignored_keys(db)
        issues = [Issue(r["library"], r["code"], r["path"], r["detail"] or "", json.loads(r["fix"]))
                  for r in rows]
        return [i for i in issues if i.key not in ignored]

    def fix(self, ids: list[int], apply: bool) -> dict:
        from plex_fix import Fixer      # imported late: it pulls in plex_audit
        with self.lock():
            db = self.db()
            try:
                run = latest_run(db)
                if run is None:
                    raise ValueError("no audit yet")
                age = (time.time() - run["finished"]) / 3600
                if apply and age > MAX_AUDIT_AGE_HOURS:
                    raise ValueError(f"the latest audit is {age:.0f} hours old: run a new audit first")
                issues = self._selected(db, run["id"], ids)
                if not issues:
                    raise ValueError("none of the selected issues has a fix (or they are ignored)")
                cats = sorted({i.fix["category"] for i in issues}, key=CATEGORIES.index)
                plex = arrs = None
                warnings = []
                if "plex" in cats or apply:
                    try:
                        plex = connect_plex(SimpleNamespace(plex_url=self.plex_url))
                    except Exception as e:
                        warnings.append(f"Plex not available: {e}")
                if any(i.fix.get("op") == "arr_rename" for i in issues):
                    from arr import arrs_from_env
                    arrs = arrs_from_env()
                out = io.StringIO()
                fixer = Fixer(db, load_libraries(db, run["id"]), apply=apply, plex=plex,
                              arrs=arrs or (), out=out)
                code = fixer.run(issues, run["id"], cats)
                # The command-line hints ("Add --apply", "Undo with: ...") don't apply here.
                output = "\n".join(ln for ln in out.getvalue().splitlines()
                                   if not ln.startswith(("Nothing was changed.", "Recorded as fix run")))
                return {"ok": code == 0, "output": output.strip() + "\n", "done": fixer.done,
                        "skipped": fixer.skipped, "errors": fixer.errors, "fix_run": fixer.run_id,
                        "warnings": warnings, "applied": apply}
            finally:
                db.close()

    def undo(self, fix_run: Optional[int]) -> dict:
        from plex_fix import undo
        with self.lock():
            db = self.db()
            try:
                out = io.StringIO()
                code = undo(db, fix_run, out=out)
                return {"ok": code == 0, "output": out.getvalue()}
            finally:
                db.close()

    def decide(self, keys: list[str], status: str, note: str = "") -> dict:
        if status not in ("ignored", ""):
            raise ValueError("status must be 'ignored' or ''")
        if not keys:
            raise ValueError("nothing selected")
        db = self.db()
        try:
            set_decision(db, keys, status, note)
        finally:
            db.close()
        return {"ok": True, "count": len(keys)}

    def start_audit(self) -> dict:
        if any(j["status"] == "running" for j in self.jobs.values()):
            raise Busy("an audit is already running")
        job = {"id": uuid.uuid4().hex[:8], "kind": "audit", "status": "running",
               "started": time.time(), "output": ""}
        self.jobs[job["id"]] = job

        def work():
            try:
                with self.lock():
                    p = subprocess.run(self.audit_cmd, capture_output=True, text=True)
                job["output"] = (p.stdout + p.stderr)[-20000:]
                job["status"] = "done" if p.returncode == 0 else "failed"
            except Busy as e:
                job["output"], job["status"] = str(e), "failed"
            except Exception as e:        # never leave a job "running"
                job["output"], job["status"] = f"{type(e).__name__}: {e}", "failed"
            job["finished"] = time.time()

        threading.Thread(target=work, daemon=True).start()
        return job

    def job(self, job_id: str) -> dict:
        if job_id not in self.jobs:
            raise KeyError(job_id)
        return self.jobs[job_id]


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------

def make_handler(reviewer: Reviewer, password: str = ""):
    class Handler(BaseHTTPRequestHandler):
        server_version = "media-cleanup-reviewer"

        def log_message(self, fmt, *args):
            if os.environ.get("REVIEW_LOG"):
                super().log_message(fmt, *args)

        def _send(self, status: int, body: bytes, ctype: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                             "script-src 'self' 'unsafe-inline'; img-src 'self' data:")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, data, status: int = 200) -> None:
            self._send(status, json.dumps(data).encode(), "application/json")

        def _authorized(self) -> bool:
            if not password:
                return True
            header = self.headers.get("Authorization", "")
            if header.startswith("Basic "):
                try:
                    _, _, given = base64.b64decode(header[6:]).decode().partition(":")
                except Exception:
                    given = ""
                if hmac.compare_digest(given.encode(), password.encode()):
                    return True
            self.send_response(HTTPStatus.UNAUTHORIZED)
            self.send_header("WWW-Authenticate", 'Basic realm="media-cleanup"')
            self.send_header("Content-Length", "0")
            self.end_headers()
            return False

        def do_GET(self):
            if not self._authorized():
                return
            url = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(url.query).items()}
            try:
                if url.path in ("/", "/index.html"):
                    return self._send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
                if url.path == "/api/state":
                    return self._json(reviewer.state())
                if url.path == "/api/issues":
                    return self._json(reviewer.issues(int(q["run"]) if q.get("run") else None))
                if url.path.startswith("/api/jobs/"):
                    return self._json(reviewer.job(url.path.rsplit("/", 1)[1]))
                self._json({"error": "not found"}, 404)
            except KeyError:
                self._json({"error": "not found"}, 404)
            except Exception as e:
                self._json({"error": f"{type(e).__name__}: {e}"}, 500)

        def do_POST(self):
            if not self._authorized():
                return
            # Browsers can't send this header cross-site without asking first, which
            # stops other web pages from making this one change files.
            if self.headers.get("X-Requested-With") != "media-cleanup":
                return self._json({"error": "missing X-Requested-With header"}, 403)
            try:
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}") if length else {}
                path = urlparse(self.path).path
                if path == "/api/preview":
                    return self._json(reviewer.fix([int(i) for i in body.get("ids", [])], apply=False))
                if path == "/api/apply":
                    return self._json(reviewer.fix([int(i) for i in body.get("ids", [])], apply=True))
                if path == "/api/decision":
                    return self._json(reviewer.decide(list(body.get("keys", [])), body.get("status", ""),
                                                      str(body.get("note", ""))[:500]))
                if path == "/api/undo":
                    run = body.get("fix_run")
                    return self._json(reviewer.undo(int(run) if run else None))
                if path == "/api/audit":
                    return self._json(reviewer.start_audit())
                self._json({"error": "not found"}, 404)
            except Busy as e:
                self._json({"error": str(e)}, 409)
            except (ValueError, TypeError) as e:
                self._json({"error": str(e)}, 400)
            except Exception as e:
                self._json({"error": f"{type(e).__name__}: {e}"}, 500)

    return Handler


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    add_common_args(ap)
    ap.add_argument("--host", default=os.environ.get("REVIEW_HOST", "0.0.0.0"))
    ap.add_argument("--port", type=int, default=int(os.environ.get("REVIEW_PORT", "8787") or 8787))
    args = ap.parse_args(argv)
    reviewer = Reviewer(args.db, args.plex_url, args.path_map)
    password = read_secret("REVIEW_PASSWORD")
    httpd = ThreadingHTTPServer((args.host, args.port), make_handler(reviewer, password))
    print(f"Reviewer on http://{args.host}:{args.port}/ (database {args.db})"
          + ("" if password else "  no password set: keep it on your LAN"), flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
