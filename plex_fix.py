#!/usr/bin/env python3
"""Fix what plex_audit.py found, and run Plex maintenance.

`fix` works from the latest audit. It only shows what it would do until you
add --apply. Nothing is deleted: junk goes to a hidden .cleanup-trash folder
in its library (Plex skips folders starting with a dot), every change is
recorded, and `undo` reverses the last run. `purge` empties the trash
folders after a number of days.

Fix categories, in the order they run:
    junk        move junk, unfinished downloads and empty media files to the trash
    subtitles   rename subtitles Plex ignores to match their video (keeps .en/.forced)
    rename      Plex naming: Title (Year) folders, file names, Season NN folders,
                SMB-safe names, lower-case extensions; Sonarr/Radarr renames are
                handed to Sonarr/Radarr
    empty-dirs  remove folders with nothing but junk in them
    plex        rescan for missing or new files, empty Plex's trash, refresh
                unmatched items and missing posters
After file changes the affected Plex libraries are rescanned (--no-scan to skip).

Usage:
    python3 plex_fix.py fix                          # dry run of every category
    python3 plex_fix.py fix --apply --category junk,empty-dirs
    python3 plex_fix.py undo
    python3 plex_fix.py purge --days 30
    python3 plex_fix.py search "alien"
    python3 plex_fix.py edit 12345 --title "Alien" --year 1979
    python3 plex_fix.py scan --library Movies
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Optional

from common import (CATEGORIES, TRASH_DIRNAME, Issue, Library, add_common_args, connect_plex,
                    fmt_time, hint, ignored_keys, latest_run, load_issues, load_libraries, open_db)
from plex_audit import junk_reason, kind_of

STAMP_FMT = "%Y%m%d-%H%M%S"
WHOLE_SECTION_SCAN = 20     # more folders than this: scan the whole library


class Fixer:
    def __init__(self, db, libraries: list[Library], *, apply: bool, plex=None, arrs=(),
                 scan_after: bool = True, out=sys.stdout):
        self.db = db
        self.libraries = sorted(libraries, key=lambda lib: -len(str(lib.root)))
        self.apply = apply
        self.plex = plex
        self.arrs = {a.app: a for a in arrs}
        self.scan_after = scan_after
        self.out = out
        self.run_id: Optional[int] = None
        self.stamp = time.strftime(STAMP_FMT)
        self.done = self.errors = self.skipped = 0
        self.touched_sections: set[str] = set()
        self.handled: set[str] = set()     # sources already moved (or planned) in this run

    # ---- helpers -------------------------------------------------------------

    def say(self, msg: str) -> None:
        print(msg, file=self.out, flush=True)

    def library_of(self, path: str) -> Optional[Library]:
        return next((lib for lib in self.libraries
                     if path == str(lib.root) or path.startswith(str(lib.root) + os.sep)), None)

    def show(self, path: str) -> str:
        lib = self.library_of(path)
        return f"[{lib.name}] {os.path.relpath(path, lib.root)}" if lib else path

    def record(self, op: str, src: str, dst: str = "", info: Optional[dict] = None) -> None:
        self.db.execute("INSERT INTO fix_action (fix_run, ts, op, src, dst, info) VALUES (?,?,?,?,?,?)",
                        (self.run_id, time.time(), op, src, dst, json.dumps(info) if info else None))
        self.db.commit()
        lib = self.library_of(src)
        if lib and lib.section_key:
            self.touched_sections.add(lib.section_key)

    def fail(self, what: str, err) -> None:
        self.errors += 1
        self.say(f"  ERROR {what}: {err}")

    def trash_path(self, path: str) -> Path:
        lib = self.library_of(path)
        base = lib.root if lib else Path(path).parent
        rel = os.path.relpath(path, base)
        return base / TRASH_DIRNAME / self.stamp / rel

    # ---- file operations -------------------------------------------------------

    def move(self, src: str, dst: str, op: str = "move") -> bool:
        verb = "trash" if op == "trash" else "move"
        if src in self.handled:
            return True
        if not os.path.lexists(src):
            self.skipped += 1
            self.say(f"  skip {self.show(src)}: no longer there")
            return False
        same = os.path.lexists(dst) and _samefile(src, dst)
        if os.path.lexists(dst) and not same:
            self.skipped += 1
            self.say(f"  skip {self.show(src)}: {self.show(dst)} already exists")
            return False
        self.say(f"  {verb} {self.show(src)}" + (f"\n      -> {self.show(dst)}" if op != "trash" else ""))
        self.handled.add(src)
        if not self.apply:
            self.done += 1
            return True
        try:
            safe_move(src, dst, same)
        except OSError as e:
            self.fail(f"moving {src}", e)
            return False
        self.record(op, src, dst)
        self.done += 1
        return True

    def remove_empty_tree(self, top: str) -> None:
        if not os.path.isdir(top):
            self.skipped += 1
            self.say(f"  skip {self.show(top)}: no longer there")
            return
        # Leftover junk first (in case the junk category wasn't run), deepest folders first.
        for dirpath, dirnames, filenames in os.walk(top, topdown=False):
            for name in filenames:
                path = os.path.join(dirpath, name)
                try:
                    size = os.path.getsize(path)
                except OSError:
                    size = 0
                if not junk_reason(name, kind_of(name), size, os.path.basename(dirpath)):
                    self.skipped += 1
                    self.say(f"  skip {self.show(top)}: {name} has appeared in it")
                    return
        for dirpath, dirnames, filenames in os.walk(top, topdown=False):
            for name in filenames:
                path = os.path.join(dirpath, name)
                self.move(path, str(self.trash_path(path)), "trash")
            if not self.apply:
                continue
            try:
                os.rmdir(dirpath)
                self.record("rmdir", dirpath)
            except OSError as e:
                self.fail(f"removing {dirpath}", e)
                return
        self.say(f"  rmdir {self.show(top)}")
        self.done += 1

    # ---- the plan ---------------------------------------------------------------

    def run(self, issues: list[Issue], audit_run: int, categories: list[str]) -> int:
        if self.apply:
            cur = self.db.execute("INSERT INTO fix_run (audit_run, started, categories, applied, errors) "
                                  "VALUES (?,?,?,1,0)", (audit_run, time.time(), ",".join(categories)))
            self.run_id = cur.lastrowid
            self.db.commit()
        by_cat: dict[str, list[Issue]] = defaultdict(list)
        for i in issues:
            by_cat[i.fix["category"]].append(i)

        for cat in CATEGORIES:
            items = by_cat.get(cat, [])
            if cat not in categories or not items:
                continue
            self.say(f"\n== {cat} ({len(items)})")
            if cat == "junk":
                for i in items:
                    self.move(i.path, str(self.trash_path(i.path)), "trash")
            elif cat in ("subtitles", "rename"):
                self.run_moves([i for i in items if i.fix["op"] == "move"])
                self.run_arr([i for i in items if i.fix["op"] == "arr_rename"])
            elif cat == "empty-dirs":
                for i in sorted(items, key=lambda i: -i.path.count(os.sep)):
                    self.remove_empty_tree(i.path)
            elif cat == "plex":
                self.run_plex(items)

        if self.scan_after and self.touched_sections and self.plex and self.apply:
            self.say("\n== rescanning Plex")
            for sec in sorted(self.touched_sections):
                try:
                    self.plex.scan(sec)
                    self.say(f"  scan section {sec}")
                except Exception as e:
                    self.fail(f"scanning section {sec}", e)

        if self.apply:
            self.db.execute("UPDATE fix_run SET errors=? WHERE id=?", (self.errors, self.run_id))
            self.db.commit()
        word = "Done" if self.apply else "Would do"
        self.say(f"\n{word}: {self.done}   skipped: {self.skipped}   errors: {self.errors}")
        if not self.apply and self.done:
            self.say("Nothing was changed. Add --apply to make these changes.")
        elif self.apply and self.run_id:
            self.say(f"Recorded as fix run #{self.run_id}. Undo with: {hint('plex_fix.py', 'undo')}")
        return 1 if self.errors else 0

    def run_moves(self, items: list[Issue]) -> None:
        """Files first, then folders deepest first, so earlier paths stay valid."""
        def is_dir(i: Issue) -> bool:
            return os.path.isdir(i.fix["moves"][0][0])
        files = [i for i in items if not is_dir(i)]
        dirs = sorted((i for i in items if is_dir(i)), key=lambda i: -i.path.count(os.sep))
        for i in files + dirs:
            for src, dst in i.fix["moves"]:
                if not self.move(src, dst) and src == i.fix["moves"][0][0]:
                    break           # main file not moved: leave its companions alone

    def run_arr(self, items: list[Issue]) -> None:
        groups: dict[tuple[str, int], list[int]] = defaultdict(list)
        for i in items:
            groups[(i.fix["app"], i.fix["title_id"])].append(i.fix["file_id"])
            self.say(f"  {i.fix['app']} rename {self.show(i.path)}  {i.detail}")
        for (app, title_id), file_ids in groups.items():
            arr = self.arrs.get(app)
            if arr is None:
                self.skipped += len(file_ids)
                self.say(f"  skip: {app.upper()}_URL isn't set")
                continue
            if not self.apply:
                self.done += len(file_ids)
                continue
            try:
                arr.rename(title_id, file_ids)
                self.record("arr_rename", f"{app}:{title_id}", "", {"files": file_ids})
                self.done += len(file_ids)
            except Exception as e:
                self.fail(f"asking {app} to rename", e)

    def run_plex(self, items: list[Issue]) -> None:
        if self.plex is None:
            self.skipped += len(items)
            self.say("  skip: Plex isn't configured (PLEX_URL / PLEX_TOKEN)")
            return
        scans: dict[str, set[str]] = defaultdict(set)
        trash: set[str] = set()
        refresh: dict[str, str] = {}
        for i in items:
            f = i.fix
            if f["op"] == "scan":
                scans[f["section"]].add(f["path"])
            elif f["op"] == "empty_trash":
                scans[f["section"]]        # rescan first so Plex notices the missing files
                trash.add(f["section"])
            elif f["op"] == "refresh":
                refresh[f["rating_key"]] = i.path
        actions = []
        for sec, paths in scans.items():
            if not paths or len(paths) > WHOLE_SECTION_SCAN:
                actions.append((f"scan section {sec}", lambda s=sec: self.plex.scan(s)))
            else:
                for p in sorted(paths):
                    actions.append((f"scan {p}", lambda s=sec, p=p: self.plex.scan(s, p)))
        for sec in sorted(trash):
            actions.append((f"empty trash in section {sec} (items whose files are gone)",
                            lambda s=sec: self.plex.empty_trash(s)))
        for rk, path in refresh.items():
            actions.append((f"refresh {self.show(path)} (item {rk})",
                            lambda rk=rk: self.plex.refresh_item(rk)))
        for label, fn in actions:
            self.say(f"  {label}")
            if not self.apply:
                self.done += 1
                continue
            try:
                fn()
                self.record("plex", label)
                self.done += 1
            except Exception as e:
                self.fail(label, e)
        if trash:
            self.touched_sections -= trash    # already scanned
            self.say("  note: Plex scans in the background. If items whose files are gone are "
                     f"still listed, run `{hint('plex_fix.py', 'empty-trash')}` once the scan has finished.")


def _samefile(a: str, b: str) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def safe_move(src: str, dst: str, same: bool = False) -> None:
    """Move without ever overwriting. 'same' = only the letter case changes."""
    os.makedirs(os.path.dirname(dst) or ".", exist_ok=True)
    if same:                      # case-only rename on a case-insensitive disk
        tmp = f"{dst}.cleanup-tmp"
        os.rename(src, tmp)
        os.rename(tmp, dst)
        return
    if os.path.lexists(dst):
        raise FileExistsError(dst)
    try:
        os.rename(src, dst)
    except OSError as e:
        if e.errno != 18:         # EXDEV: different disks
            raise
        shutil.move(src, dst)


def remove_empty_parents(folder: str, keep: str) -> None:
    """Remove folders left empty by an undo, up to (not including) any folder above `keep`."""
    while folder and folder != os.path.dirname(folder):
        if keep.startswith(folder.rstrip(os.sep) + os.sep):
            return
        try:
            os.rmdir(folder)          # only succeeds when empty
        except OSError:
            return
        folder = os.path.dirname(folder)


# --------------------------------------------------------------------------
# undo, history, purge
# --------------------------------------------------------------------------

def undo(db, run_id: Optional[int], out=sys.stdout) -> int:
    if run_id is None:
        row = db.execute("SELECT fix_run FROM fix_action WHERE undone=0 ORDER BY id DESC LIMIT 1").fetchone()
        if row is None:
            print("Nothing to undo.", file=out)
            return 0
        run_id = row["fix_run"]
    actions = db.execute("SELECT * FROM fix_action WHERE fix_run=? AND undone=0 ORDER BY id DESC",
                         (run_id,)).fetchall()
    if not actions:
        print(f"Fix run #{run_id} has nothing left to undo.", file=out)
        return 0
    print(f"Undoing fix run #{run_id} ({len(actions)} changes)", file=out)
    errors = 0
    for a in actions:
        try:
            if a["op"] in ("move", "trash"):
                if os.path.lexists(a["src"]) and not _samefile(a["src"], a["dst"]):
                    raise FileExistsError(f"{a['src']} exists again")
                safe_move(a["dst"], a["src"], _samefile(a["src"], a["dst"]))
                remove_empty_parents(os.path.dirname(a["dst"]), a["src"])
                print(f"  restored {a['src']}", file=out)
            elif a["op"] == "rmdir":
                os.makedirs(a["src"], exist_ok=True)
                print(f"  recreated {a['src']}/", file=out)
            else:
                print(f"  can't undo {a['op']} {a['src']} (Plex/Sonarr/Radarr action)", file=out)
            db.execute("UPDATE fix_action SET undone=1 WHERE id=?", (a["id"],))
            db.commit()
        except OSError as e:
            errors += 1
            print(f"  ERROR {a['src']}: {e}", file=out)
    print(f"Undone, {errors} errors." + (f" Rescan Plex: {hint('plex_fix.py', 'scan')}" if not errors else ""), file=out)
    return 1 if errors else 0


def fix_history(db, out=sys.stdout) -> int:
    rows = db.execute("SELECT r.*, COUNT(a.id) n, SUM(a.undone) u FROM fix_run r "
                      "LEFT JOIN fix_action a ON a.fix_run=r.id GROUP BY r.id ORDER BY r.id DESC LIMIT 30").fetchall()
    if not rows:
        print("No fixes applied yet.", file=out)
        return 0
    print(f"{'Run':>4}  {'When':<16}  {'Audit':>5}  {'Changes':>7}  {'Undone':>6}  {'Errors':>6}  Categories", file=out)
    for r in rows:
        print(f"{r['id']:>4}  {fmt_time(r['started']):<16}  {r['audit_run']:>5}  {r['n']:>7}  "
              f"{r['u'] or 0:>6}  {r['errors']:>6}  {r['categories']}", file=out)
    return 0


def purge(libraries: list[Library], days: int, dry_run: bool, out=sys.stdout) -> int:
    cutoff = time.time() - days * 86400
    found = 0
    for lib in libraries:
        trash = lib.root / TRASH_DIRNAME
        if not trash.is_dir():
            continue
        for d in sorted(trash.iterdir()):
            try:
                when = time.mktime(time.strptime(d.name, STAMP_FMT))
            except ValueError:
                continue
            if when > cutoff:
                continue
            found += 1
            print(f"  {'would delete' if dry_run else 'delete'} [{lib.name}] {TRASH_DIRNAME}/{d.name}", file=out)
            if not dry_run:
                shutil.rmtree(d, ignore_errors=True)
        if not dry_run and trash.is_dir() and not any(trash.iterdir()):
            trash.rmdir()
    print(f"{found} trash folder(s) older than {days} days" + (" (dry run)" if dry_run else " deleted"), file=out)
    return 0


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def sections_for(args, db, plex) -> list[str]:
    if getattr(args, "section", None):
        return [args.section]
    run = latest_run(db)
    libs = load_libraries(db, run["id"]) if run else []
    if args.library:
        keys = [lib.section_key for lib in libs if lib.name == args.library and lib.section_key]
        keys += [s.key for s in plex.sections() if s.title == args.library]
        if not keys:
            raise SystemExit(f"error: no Plex library called {args.library!r}")
        return sorted(set(keys))
    return [s.key for s in plex.sections() if s.kind != "other"]


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)

    fx = sub.add_parser("fix", help="fix issues from the latest audit (dry run unless --apply)")
    add_common_args(fx)
    fx.add_argument("--apply", action="store_true", help="make the changes (default: only show them)")
    fx.add_argument("--category", default=",".join(CATEGORIES),
                    help=f"comma separated, from {', '.join(CATEGORIES)} (default: all)")
    fx.add_argument("--library", action="append", help="only this library (repeatable)")
    fx.add_argument("--code", action="append", help="only this issue code (repeatable)")
    fx.add_argument("--no-scan", action="store_true", help="don't rescan Plex after changing files")
    fx.add_argument("--max-age-hours", type=float, default=48,
                    help="refuse to work from an older audit (default 48)")

    un = sub.add_parser("undo", help="reverse the last (or a given) fix run")
    add_common_args(un)
    un.add_argument("--run", type=int)

    hist = sub.add_parser("history", help="list past fix runs")
    add_common_args(hist)

    pg = sub.add_parser("purge", help="delete .cleanup-trash folders older than --days")
    add_common_args(pg)
    pg.add_argument("--days", type=int, default=int(os.environ.get("TRASH_DAYS", "30") or 30),
                    help="default: $TRASH_DAYS or 30")
    pg.add_argument("--dry-run", action="store_true")

    for name, text in (("scan", "ask Plex to scan for new and changed files"),
                       ("empty-trash", "remove Plex items whose files are gone")):
        p = sub.add_parser(name, help=text)
        add_common_args(p)
        g = p.add_mutually_exclusive_group()
        g.add_argument("--library", help="Plex library name (default: all)")
        g.add_argument("--section", help="Plex section number")

    rf = sub.add_parser("refresh", help="re-match and refresh metadata for Plex items")
    add_common_args(rf)
    rf.add_argument("rating_keys", nargs="+")

    se = sub.add_parser("search", help="find Plex items (and their numbers, for edit/refresh)")
    add_common_args(se)
    se.add_argument("title")

    ed = sub.add_parser("edit", help="edit a Plex item's metadata; edited fields are locked")
    add_common_args(ed)
    ed.add_argument("rating_key")
    ed.add_argument("--title")
    ed.add_argument("--sort-title")
    ed.add_argument("--original-title")
    ed.add_argument("--year", type=int)
    ed.add_argument("--summary")
    ed.add_argument("--unlocked", action="store_true",
                    help="don't lock the edited fields (a later refresh may change them back)")

    args = ap.parse_args(argv)
    db = open_db(args.db)

    if args.cmd == "undo":
        return undo(db, args.run)
    if args.cmd == "history":
        return fix_history(db)

    run = latest_run(db)
    if args.cmd == "purge":
        if run is None:
            print("No audit yet, so no libraries are known.", file=sys.stderr)
            return 1
        return purge(load_libraries(db, run["id"]), args.days, args.dry_run)

    if args.cmd == "fix":
        if run is None:
            print(f"No audit yet. Run {hint('plex_audit.py', 'audit')} first.", file=sys.stderr)
            return 1
        age = (time.time() - run["finished"]) / 3600
        if age > args.max_age_hours:
            print(f"The latest audit (#{run['id']}) is {age:.0f} hours old. Run a new audit first "
                  f"(or pass --max-age-hours).", file=sys.stderr)
            return 1
        cats = [c.strip() for c in args.category.split(",") if c.strip()]
        bad = [c for c in cats if c not in CATEGORIES]
        if bad:
            ap.error(f"unknown category {bad[0]!r}; use {', '.join(CATEGORIES)}")
        ignored = ignored_keys(db)
        issues = [i for i in load_issues(db, run["id"]) if i.fix and i.key not in ignored
                  and (not args.library or i.library in args.library)
                  and (not args.code or i.code in args.code)]
        plex = None
        if "plex" in cats or (args.apply and not args.no_scan):
            try:
                plex = connect_plex(args)
            except Exception as e:
                print(f"warning: Plex not available, its fixes are skipped: {e}", file=sys.stderr)
        arrs = []
        if any(i.fix.get("op") == "arr_rename" for i in issues):
            from arr import arrs_from_env
            arrs = arrs_from_env()
        print(f"{'Fixing' if args.apply else 'Dry run for'} audit #{run['id']} ({fmt_time(run['started'])}), "
              f"categories: {', '.join(cats)}")
        fixer = Fixer(db, load_libraries(db, run["id"]), apply=args.apply, plex=plex, arrs=arrs,
                      scan_after=not args.no_scan)
        return fixer.run(issues, run["id"], cats)

    try:
        plex = connect_plex(args)
    except Exception as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    if plex is None:
        print("error: set PLEX_URL and PLEX_TOKEN (or PLEX_TOKEN_FILE)", file=sys.stderr)
        return 2

    if args.cmd in ("scan", "empty-trash"):
        for sec in sections_for(args, db, plex):
            (plex.scan if args.cmd == "scan" else plex.empty_trash)(sec)
            print(f"{args.cmd}: section {sec}")
        return 0
    if args.cmd == "refresh":
        for rk in args.rating_keys:
            plex.refresh_item(rk)
            print(f"refreshing {rk}")
        return 0
    if args.cmd == "search":
        results = plex.server.library.search(args.title)
        for it in results:
            if it.type not in ("movie", "show", "episode", "artist", "album", "track"):
                continue
            year = f" ({it.year})" if getattr(it, "year", None) else ""
            locs = getattr(it, "locations", []) or []
            print(f"{it.ratingKey:>8}  {it.type:<8} {it.title}{year}  [{it.librarySectionTitle}]"
                  + (f"  {locs[0]}" if locs else ""))
        if not results:
            print("Nothing found.")
        return 0
    if args.cmd == "edit":
        fields = {"title": args.title, "titleSort": args.sort_title,
                  "originalTitle": args.original_title, "summary": args.summary,
                  "year": None if args.year is None else str(args.year)}
        fields = {k: v for k, v in fields.items() if v is not None}
        if not fields:
            ap.error("give at least one of --title, --sort-title, --original-title, --year, --summary")
        item = plex.fetch(args.rating_key)
        item.batchEdits()
        for name, value in fields.items():
            item.editField(name, value, locked=not args.unlocked)
        item.saveEdits()
        print(f"Edited {item.title} ({args.rating_key}): " + ", ".join(f"{k}={v!r}" for k, v in fields.items()))
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
