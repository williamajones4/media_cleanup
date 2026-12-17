import base64
import io
import json
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

from helpers import TreeCase

import plex_audit as pa
import review_server as rs
from common import latest_run


class ReviewerBase(TreeCase):
    def setUp(self):
        super().setUp()
        self.touch("Movies/Alien (1979)/Alien (1979).mkv")
        self.junk = self.touch("Movies/Alien (1979)/RARBG.url")
        self.loose = self.touch("Movies/Gladiator.2000.mkv")
        self.touch("Movies/Heat (1995)/Heat (1995).mkv")
        self.touch("Movies/Heat (1995) {edition-Extended}/Heat (1995).mkv")   # duplicate_movie: no fix
        self.audit()
        self.db.close()
        self.reviewer = rs.Reviewer(self.tmp / "db.sqlite", audit_cmd=[
            sys.executable, str(rs.APP_DIR / "plex_audit.py"), "audit", "-q", "--no-plex",
            "--db", str(self.tmp / "db.sqlite"), "--libraries", f"movie:{self.movies}"])

    def tearDown(self):
        self.db = self.reviewer.db()
        super().tearDown()

    def audit(self):
        libs = self.libs("movie")
        auditor = pa.Auditor(libs, db=self.db, log=lambda m: None)
        auditor.run()
        pa.save_run(self.db, time.time(), libs, auditor, "")

    def issue(self, code):
        return next(i for i in self.reviewer.issues()["issues"] if i["code"] == code)


class ReviewerTests(ReviewerBase):
    def test_issues_are_relative_and_have_fixes(self):
        data = self.reviewer.issues()
        self.assertEqual(data["run"]["id"], 1)
        junk = self.issue("junk_file")
        self.assertEqual(junk["rel"], "Alien (1979)/RARBG.url")
        self.assertEqual(junk["fix"]["category"], "junk")
        mv = self.issue("movie_not_in_folder")
        self.assertEqual(mv["fix"]["moves"], [["Gladiator.2000.mkv", "Gladiator (2000)/Gladiator (2000).mkv"]])
        self.assertFalse(junk["new"])          # no previous audit to compare with

    def test_preview_changes_nothing_and_apply_only_selected(self):
        junk = self.issue("junk_file")
        r = self.reviewer.fix([junk["id"]], apply=False)
        self.assertEqual((r["done"], r["applied"]), (1, False))
        self.assertNotIn("--apply", r["output"])
        self.assertTrue(self.junk.exists())
        r = self.reviewer.fix([junk["id"]], apply=True)
        self.assertEqual((r["done"], r["errors"]), (1, 0), r["output"])
        self.assertFalse(self.junk.exists())
        self.assertTrue(self.loose.exists())            # not selected, not touched
        r = self.reviewer.undo(r["fix_run"])
        self.assertTrue(r["ok"], r["output"])
        self.assertTrue(self.junk.exists())

    def test_issues_without_fix_are_refused(self):
        dup = self.issue("duplicate_movie")
        with self.assertRaises(ValueError):
            self.reviewer.fix([dup["id"]], apply=False)
        with self.assertRaises(ValueError):
            self.reviewer.fix([], apply=False)

    def test_ignore_is_kept_across_audits_and_respected_by_cli(self):
        junk = self.issue("junk_file")
        self.reviewer.decide([junk["key"]], "ignored", "keep it")
        with self.assertRaises(ValueError):          # ignored issues aren't fixed
            self.reviewer.fix([junk["id"]], apply=True)
        self.db = self.reviewer.db()
        self.audit()                                 # a new audit finds it again...
        self.db.close()
        again = self.issue("junk_file")
        self.assertTrue(again["ignored"])            # ...and it is still ignored
        self.assertEqual(again["note"], "keep it")
        db = self.reviewer.db()
        out = io.StringIO()
        pa.report(db, out=out)
        self.assertIn("1 issue(s) marked ignore", out.getvalue())
        self.assertNotIn("RARBG.url", out.getvalue())
        db.close()
        self.reviewer.decide([junk["key"]], "")
        self.assertFalse(self.issue("junk_file")["ignored"])

    def test_old_audit_cannot_be_applied(self):
        db = self.reviewer.db()
        db.execute("UPDATE audit_run SET finished=?", (time.time() - 100 * 3600,))
        db.commit()
        db.close()
        junk = self.issue("junk_file")
        self.reviewer.fix([junk["id"]], apply=False)          # preview still works
        with self.assertRaisesRegex(ValueError, "hours old"):
            self.reviewer.fix([junk["id"]], apply=True)

    def test_lock_blocks_overlap(self):
        with self.reviewer.lock():
            with self.assertRaises(rs.Busy):
                self.reviewer.fix([self.issue("junk_file")["id"]], apply=False)

    def test_audit_job(self):
        job = self.reviewer.start_audit()
        for _ in range(100):
            if self.reviewer.job(job["id"])["status"] != "running":
                break
            time.sleep(0.1)
        self.assertEqual(self.reviewer.job(job["id"])["status"], "done", job["output"])
        db = self.reviewer.db()
        self.assertEqual(latest_run(db)["id"], 2)
        db.close()


class HttpTests(ReviewerBase):
    """The same reviewer over HTTP: page, JSON, the CSRF header and the password."""

    def serve(self, password=""):
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), rs.make_handler(self.reviewer, password))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        return f"http://127.0.0.1:{httpd.server_address[1]}"

    def call(self, url, body=None, headers=None):
        req = urllib.request.Request(url, data=None if body is None else json.dumps(body).encode(),
                                     headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def test_http(self):
        base = self.serve()
        status, page = self.call(base + "/")
        self.assertEqual(status, 200)
        self.assertIn(b"media_cleanup", page)
        status, body = self.call(base + "/api/issues")
        self.assertEqual(status, 200)
        junk = next(i for i in json.loads(body)["issues"] if i["code"] == "junk_file")
        status, _ = self.call(base + "/api/apply", {"ids": [junk["id"]]})
        self.assertEqual(status, 403)                     # no X-Requested-With header
        self.assertTrue(self.junk.exists())
        status, body = self.call(base + "/api/apply", {"ids": [junk["id"]]},
                                 {"X-Requested-With": "media-cleanup", "Content-Type": "application/json"})
        self.assertEqual(status, 200, body)
        self.assertFalse(self.junk.exists())
        status, body = self.call(base + "/api/preview", {"ids": []}, {"X-Requested-With": "media-cleanup"})
        self.assertEqual(status, 400)

    def test_password(self):
        base = self.serve(password="s3cret")
        self.assertEqual(self.call(base + "/api/state")[0], 401)
        auth = "Basic " + base64.b64encode(b"anyone:s3cret").decode()
        self.assertEqual(self.call(base + "/api/state", headers={"Authorization": auth})[0], 200)
        bad = "Basic " + base64.b64encode(b"anyone:nope").decode()
        self.assertEqual(self.call(base + "/api/state", headers={"Authorization": bad})[0], 401)
