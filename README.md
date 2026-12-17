# media_cleanup

Keeps a Plex media library tidy. On a schedule it audits your Movies, TV and Music folders for
data-quality problems, compares them with what Plex (and optionally Sonarr and Radarr) think is
there, and writes a report of what's new and what's been resolved since the last run. Fixes with a
safe answer, such as removing junk or renaming files to Plex's naming rules, can be applied with
one command. Nothing is deleted outright: removed files go to a hidden trash folder, and every
change can be undone.

It runs as a Docker container (made for Unraid, works on any Docker host) alongside your Plex
container, laid out the same way as [media_backup](https://github.com/williamajones4/media_backup).

## What it does, and what it leaves to other tools

Several mature tools already cover parts of library maintenance. media_cleanup uses them where it
can and does only what none of them does: **comparing the files on disk with Plex, finding data-quality
problems, and fixing them safely and repeatably.**

| Job | Use | How media_cleanup relates |
|---|---|---|
| Talking to Plex | [python-plexapi](https://github.com/pkkid/python-plexapi) | Used for every Plex call: listing, scans, emptying trash, refreshing, editing. |
| Renaming to your naming scheme, missing episodes, quality upgrades | [Sonarr](https://sonarr.tv) / [Radarr](https://radarr.video) | Optional. For folders they manage, it asks *them* which files to rename and has them do it (renaming behind their backs would make them lose track), and takes missing episodes from Sonarr. Without them it does the safe renames itself. |
| Checking video files | ffprobe (part of ffmpeg) | Included in the image. Finds damaged files, low resolutions and old codecs, with results cached. |
| Bulk metadata, collections, overlays | [Kometa](https://kometa.wiki) (formerly Plex Meta Manager) | Not duplicated. For one-off fixes there is `media-cleanup edit`. For edits you want applied again and again, use Kometa. |
| Removing old or unwatched media | [Maintainerr](https://github.com/jorenn92/Maintainerr) | Out of scope. |
| Duplicate photos, similar videos | [Czkawka](https://github.com/qarmin/czkawka) | Out of scope. media_cleanup's duplicate checks are Plex-aware (versions, parts, samples). |
| Database maintenance (optimise, clean bundles) | Plex's **Settings > Scheduled Tasks** | Plex already runs these. media_cleanup only triggers scans and empties trash after its own fixes. |

## How it works

```mermaid
flowchart LR
    subgraph C["media-cleanup container (runs as 99:100)"]
        AUD["daily at AUDIT_TIME:<br/>plex_audit.py audit"] --> DB[("results database<br/>/config")]
        DB --> REP["report<br/>new / resolved"]
        DB --> FIX["plex_fix.py fix<br/>(by hand, or AUTO_FIX)"]
    end

    subgraph HOST["Your server"]
        MEDIA[("Media share<br/>/media")]
        PLEX["Plex"]
        ARR["Sonarr / Radarr<br/>(optional)"]
        REPORTS[("/config/reports<br/>latest.txt .csv .json")]
    end

    MEDIA -->|walk + ffprobe| AUD
    PLEX -->|"python-plexapi:<br/>items, files, matches"| AUD
    ARR -->|"rename suggestions,<br/>missing episodes"| AUD
    REP --> REPORTS
    FIX -->|"move / rename<br/>junk to .cleanup-trash"| MEDIA
    FIX -->|"scan, empty trash,<br/>refresh"| PLEX
    FIX -->|"RenameFiles"| ARR
```

| File | What it does |
|---|---|
| `plex_audit.py` | Walks each library, runs the checks below, compares with Plex, Sonarr and Radarr, and stores the results. `report` shows them, with what's new and what's resolved since the last audit. `libraries` shows what will be audited. |
| `plex_fix.py` | Applies the fixes from the latest audit (a dry run unless `--apply`), keeps a record for `undo`, `purge`s old trash, and runs Plex actions: `scan`, `empty-trash`, `refresh`, `search`, `edit`. |
| `review_server.py` + `review/index.html` | The reviewer web page: browse results, choose fixes, preview and apply them, ignore issues, undo. Standard library only, no build step. |
| `common.py` | Settings, the results database, path maps and the Plex connection. |
| `arr.py` | A small Sonarr/Radarr API client. |
| `docker/media-cleanup` | The command inside the container: runs the schedule and the commands below. |
| `docker/setup-container.sh` | Asks for your folders, Plex and options, builds the image and creates the container. |
| `Dockerfile` | The image: Ubuntu with Python, python-plexapi and ffmpeg. |
| `tests/` | Unit tests, including fake Plex, Sonarr and Radarr servers (`python3 -m unittest discover -s tests`). |

## Setup

### 1. Get the code onto the server

In the Unraid terminal (the `>_` icon in the web UI):

```bash
git clone https://github.com/williamajones4/media_cleanup.git /mnt/user/appdata/media_cleanup
```

### 2. Create the container

```bash
bash /mnt/user/appdata/media_cleanup/docker/setup-container.sh
```

It asks for each setting (press Enter to keep the default), builds the image, and starts a container
named `media-cleanup` that restarts with the server. It asks for:

- **The media folder:** the share that holds your libraries, e.g. `/mnt/user/media` with `Movies/`, `TV/`
  and `Music/` in it. Inside the container it's `/media`. You can mount it read-only for audits only.
- **Plex's address and token.** The token is stored in `/config/secrets/plex_token`, readable only by
  the container's user. It isn't passed as an environment variable, so it doesn't show in `docker inspect`.
- **The path map:** see the next step.
- **Sonarr and Radarr** (optional): address and API key (Settings > General in each app).
- **The schedule**, ffprobe checks, automatic fixes, and how long to keep the trash.

| Inside the container | On the server (Unraid default) | What it holds |
|---|---|---|
| `/media` | `/mnt/user/media` | Your libraries. Read-write if you want fixes applied. |
| `/config` | `/mnt/user/appdata/media-cleanup/config` | Results database, reports, tokens (`secrets/`) |

Your answers are saved in `/mnt/user/appdata/media-cleanup/container.conf`. Run the script again to
change them. Use the script rather than the container's **Edit** button in Unraid's Docker tab,
because the container wasn't made from an Unraid template.

### 3. Check it can see your libraries

```bash
docker exec media-cleanup media-cleanup libraries
```

```
Plex: Tower (http://192.168.1.10:32400, Plex 1.41.3)
  section 1 'Movies' (movie): /data/movies -> /media/Movies  ok
  section 2 'TV Shows' (show): /data/tv -> /media/TV  ok

Libraries to audit:
  Movies               movie  /media/Movies  (Plex section 1)
  TV Shows             tv     /media/TV  (Plex section 2)
```

Plex reports file paths as **the Plex container** sees them. If a library says `NOT FOUND here`, set
the path map to *Plex's path = our path*. For example, if Plex's container maps `/mnt/user/media` to
`/data`, the path map is `/data=/media`. If it maps folders separately:
`/movies=/media/Movies,/tv=/media/TV`. Sonarr and Radarr get their own maps (`SONARR_PATH_MAP`,
`RADARR_PATH_MAP`) when their paths differ. `docker exec media-cleanup media-cleanup guide` explains
where to find the token and keys.

Libraries are taken from Plex automatically. `LIBRARIES` adds folders Plex doesn't have, or lists
all of them if you don't connect Plex: `movie:/media/Movies,tv:/media/TV=TV Shows,music:/media/Music`
(the kinds are `movie`, `tv`, `music`, `photo` and `other`).

## Everyday use

| Command | What it does |
|---|---|
| `docker logs -f media-cleanup` | Watch the schedule and audits |
| `docker exec media-cleanup media-cleanup audit` | Audit now |
| `docker exec media-cleanup media-cleanup report` | Latest results (`--new`, `--severity warning`, `--library Movies`, `--code junk_file`, `--all`, `--csv FILE`) |
| `docker exec media-cleanup media-cleanup fix` | Show what fixing would change. Nothing is touched. |
| `docker exec media-cleanup media-cleanup fix --apply` | Make the changes (`--category junk,empty-dirs`, `--library`, `--code`) |
| `docker exec media-cleanup media-cleanup undo` | Reverse the last fix run |
| `docker exec media-cleanup media-cleanup history` | Past audits and fix runs |
| `docker exec media-cleanup media-cleanup search "alien"` | Find a Plex item and its number |
| `docker exec media-cleanup media-cleanup edit 12345 --title "Alien" --year 1979` | Fix one item's metadata in Plex (the fields are locked so a refresh keeps them) |
| `docker exec media-cleanup media-cleanup refresh 12345` | Re-match and refresh one Plex item |
| `docker exec media-cleanup media-cleanup scan` / `empty-trash` | Plex maintenance for all libraries or `--library NAME` |
| `docker exec -it media-cleanup media-cleanup secret plex` | Save or replace the Plex token (`sonarr`, `radarr` for API keys, `review` for the page's password) |

After every scheduled audit the report is saved as `/config/reports/latest.txt`, `latest.csv` and
`latest.json`, with a dated copy of each day's text report (the last 60 are kept).

**A typical routine:** read the report after the overnight audit, run `fix` to see the plan, then
`fix --apply`. Once you trust it, set `AUTO_FIX=junk,empty-dirs,plex` so the boring fixes happen on
their own, and leave renames for you to review.

**Updating:** `cd /mnt/user/appdata/media_cleanup && git pull`, then `bash docker/setup-container.sh -y`.

### The reviewer web page

The container also serves a page for deciding what to fix, at `http://SERVER:8787/` (the setup
script asks for the port). It works on the same results as the commands above, so anything done
in one shows up in the other.

![Issues from the latest audit, grouped by type, with the fix for each](review/screenshots/issues.png)

- **Browse** the latest audit, or an older one, grouped by issue type. Filter by library, severity,
  issue type, *only new since the last audit*, *only ones with a fix*, or search (press `/`).
- **Choose fixes:** tick single issues or *Select all* in a group, then **Preview fixes**. The preview
  is the same dry run as `media-cleanup fix`, limited to what you ticked. **Apply** makes those changes
  and nothing else.

![Previewing the selected fixes before applying them](review/screenshots/preview.png)

- **Ignore** issues you've decided to live with (a show folder without a year, two versions of a movie
  on purpose), with an optional note. They stay ignored in later audits, `report` hides them
  (`--include-ignored` shows them), and `fix` skips them. **Include ignored** in the sidebar shows them
  again so you can unignore them.
- **History** lists past audits and fix runs, with an **Undo** button for each fix run.
- **Run audit now** starts an audit in the background and reloads when it finishes.
- Light and dark themes follow your system setting.

![Only Plex problems, in dark mode](review/screenshots/plex-dark.png)

**Safety.** Fixes can only be applied from the latest audit, and only when it's less than 48 hours old.
The page and the scheduled jobs share one lock, so nothing overlaps. The page has no user accounts:
anyone who can open it can apply fixes. Keep it on your LAN, and set a password (any user name works):

```bash
docker exec -it media-cleanup media-cleanup secret review
```

```bash
docker restart media-cleanup
```

Set `REVIEW_UI=false` (or answer `off` for the port in the setup script) to turn the page off.

### What a report looks like

```
Audit #12  2026-12-17 03:30  (took 4.2 min)  14,203 files in 3 libraries
Plex:  Tower (http://192.168.1.10:32400, Plex 1.41.3)
Since audit #11 (2026-12-16 03:30): 3 new, 9 resolved

Library   Issue                    Severity  Count   New  Fixable
Movies    corrupt                  error         1     0        0
Movies    junk_file                warning      14     2       14
Movies    plex_wrong_match         warning       2     1        0
Movies    movie_name_mismatch      info          6     0        6
TV Shows  missing_episodes         warning       3     0        0
TV Shows  season_folder_name       info          2     0        2

Fixable: junk 14, rename 8
  media-cleanup fix            shows what would change (nothing is touched)
  media-cleanup fix --apply    makes the changes (files go to .cleanup-trash, undo works)

--- plex_wrong_match (warning, 2): Plex's title or year differs a lot from the folder name: probably matched the wrong item
  [Movies] The Thing (1982)  folder 'The Thing (1982)', Plex matched 'The Thing (2011)': fix the match in Plex (Fix Match...) or the folder name *
...
```

## The checks

| Where | Code | Severity | Fix | Meaning |
|---|---|---|---|---|
| Any library | `junk_file` | warning | junk | leftover file from a downloader or OS (.DS_Store, .nzb, .url, sample clip...) |
| Any library | `partial_file` | warning | junk | unfinished download (.part, .!qb, .crdownload) |
| Any library | `zero_byte` | error | junk | empty media file |
| Any library | `empty_dir` | info | empty-dirs | folder with no media in it |
| Any library | `bad_name` | warning | rename | name with characters that break SMB/Windows or stray spaces |
| Any library | `ext_case` | info | rename | upper-case file extension |
| Any library | `unreadable` | error | by hand | file this tool's user can't read (Plex probably can't either) |
| Any library | `orphan_subtitle` | warning | subtitles | subtitle whose name doesn't match a video, so Plex ignores it |
| Any library | `corrupt` | error | by hand | ffprobe can't read the file (damaged or incomplete) |
| Any library | `low_resolution` | info | by hand | video below MIN_HEIGHT: upgrade candidate |
| Any library | `legacy_codec` | info | by hand | old codec (XviD, WMV...) that often forces transcoding |
| Movies | `movie_not_in_folder` | warning | rename | movie file at the library root instead of in a Title (Year) folder |
| Movies | `movie_missing_year` | warning | rename | movie folder without (Year): Plex matches less reliably |
| Movies | `movie_name_mismatch` | info | rename | movie file not named after its folder |
| Movies | `movie_no_video` | warning | by hand | movie folder without a video file |
| Movies | `movie_multiple_versions` | info | by hand | several videos in one movie folder (Plex shows them as versions) |
| Movies | `duplicate_movie` | warning | by hand | same title and year in more than one folder |
| TV | `show_missing_year` | info | by hand | show folder without (Year): fine unless titles clash |
| TV | `episode_unparsed` | warning | by hand | no S01E02, 1x02 or date in the file name, so Plex may not place it |
| TV | `episode_not_in_season` | info | rename | episode directly in the show folder |
| TV | `season_folder_name` | info | rename | season folder Plex may not recognise (S1, Series 1, Season1...) |
| TV | `season_mismatch` | warning | by hand | episode's season number differs from its season folder |
| TV | `duplicate_episode` | warning | by hand | same episode in more than one file |
| TV | `missing_episodes` | warning | by hand | gap in episode numbers (or Sonarr lists aired episodes as missing) |
| Music | `music_no_cover` | info | by hand | album folder without cover.jpg / folder.jpg |
| Plex | `plex_unmatched` | warning | plex | Plex found no online match: wrong name or year |
| Plex | `plex_wrong_match` | warning | by hand | Plex's title or year differs a lot from the folder name: probably matched the wrong item |
| Plex | `plex_year_mismatch` | info | by hand | Plex's year is one off from the folder's: usually harmless, check if unsure |
| Plex | `plex_missing_poster` | info | plex | no poster in Plex |
| Plex | `plex_missing_file` | warning | plex | Plex lists a file that no longer exists |
| Plex | `plex_not_scanned` | warning | plex | file on disk that Plex hasn't added |
| Sonarr / Radarr | `arr_rename` | info | rename | Sonarr/Radarr would rename this file to match its naming settings |
| Sonarr / Radarr | `arr_untracked` | info | by hand | folder Sonarr/Radarr doesn't manage |

Notes on how the checks behave:

- **Skipped everywhere:** hidden folders (including `.cleanup-trash`), Synology `@eaDir`, `#recycle`,
  and Plex extras folders (`Featurettes`, `Trailers`, `Behind The Scenes`…) for naming and episode checks.
- **Plex's naming rules** are the reference: `Movies/Title (Year)/Title (Year).ext`, multi-part files as
  `Title (Year) - pt1.ext`, editions as `{edition-Director's Cut}`, and `TV/Show (Year)/Season 01/…S01E02…`.
  Renames keep a file's part number and edition tag, and move its subtitles, `.nfo` and `-poster.jpg`
  with it.
- **Missing years** are filled in from the folder's own scene-style name (`Heat.1995.1080p` → `Heat (1995)`),
  or from Plex's match when the titles agree.
- **Wrong matches:** if the folder says *The Thing (1982)* and Plex matched *The Thing (2011)*, Plex will
  show the wrong poster, summary and cast. This is reported for you to fix in Plex (**Fix Match…**),
  because only you know which is right.
- **Files Plex hasn't added** ignore anything matched by a `.plexignore`, and files changed in the last hour.
- **ffprobe results are cached** by path, size and modification time. The first audit of a big library takes
  a while (roughly 0.1–0.5 s per video); after that only new or changed files are probed.
- **With Sonarr/Radarr**, renames in the folders they manage are left to them (`arr_rename`), and missing
  episodes come from Sonarr's *Wanted* list (aired and monitored episodes) instead of gaps in numbering.

## How fixes stay safe

```mermaid
flowchart TD
    A["plex_fix.py fix"] --> B{"Latest audit less<br/>than 48 hours old?"}
    B -->|no| X["Stop: run an audit first"]
    B -->|yes| C["Fixable issues, filtered by<br/>--category / --library / --code"]
    C --> D{"--apply?"}
    D -->|no| E["Print the plan<br/>nothing is touched"]
    D -->|yes| F["junk → .cleanup-trash/DATE/…"]
    F --> G["subtitles, then renames:<br/>files first, folders deepest first"]
    G --> H["empty folders removed<br/>(re-checked: only junk inside)"]
    H --> I["Plex: scans, empty trash, refreshes"]
    I --> J["Rescan the Plex libraries<br/>that changed"]
    J --> K["Every change recorded<br/>→ undo"]
```

- **Dry run first.** `fix` only prints the plan. `--apply` makes the changes.
- **Never overwrites.** The audit drops a fix whose target already exists, or that clashes with another fix
  for the same file. The fixer checks again just before each move and skips anything that has changed
  since the audit.
- **Nothing is deleted.** Junk goes to `<library>/.cleanup-trash/<date-time>/`, keeping its folder structure.
  Plex skips folders whose names start with a dot. `purge` deletes trash older than `TRASH_DAYS` (30);
  the daily schedule runs it.
- **Undo.** Every move, trashing and removed folder is recorded. `undo` puts the last fix run back, removes
  folders the fix created, and can be given `--run N` for an older one. Plex, Sonarr and Radarr actions
  can't be undone (they're scans, refreshes and renames done by those apps).
- **One thing at a time.** Audits and fixes share a lock, so a scheduled audit never runs during a fix.
- **Runs as 99:100** (Unraid's `nobody:users`), not root, so new files have the same owner as the rest of
  the share.

## Container variables

The setup script sets these. They're listed for anyone using `docker run` or Compose.

| Variable | Default | Meaning |
|---|---|---|
| `PLEX_URL` | (none) | Plex's address, e.g. `http://192.168.1.10:32400`. The token is in `/config/secrets/plex_token` (`media-cleanup secret plex`), or `PLEX_TOKEN`. |
| `PATH_MAP` | (none) | Plex's path=our path, comma separated, e.g. `/data=/media` |
| `LIBRARIES` | (none) | Extra libraries, or all of them without Plex: `kind:/media/Folder[=Name]`, comma separated |
| `SONARR_URL` / `RADARR_URL` | (none) | Optional. API keys in `/config/secrets/sonarr_api_key` / `radarr_api_key`. |
| `SONARR_PATH_MAP` / `RADARR_PATH_MAP` | (none) | Their path=our path, if different |
| `AUDIT_TIME` | `03:30` | Time of the scheduled audit (24-hour), or `off` |
| `AUDIT_DAYS` | every day | Days to audit on, e.g. `sun` or `mon,thu` |
| `AUDIT_ON_START` | `true` | Also audit when the container starts |
| `PROBE` | `true` | Check every video with ffprobe |
| `MIN_HEIGHT` | `0` | Flag videos below this height, e.g. `720` (`0` = off) |
| `AUTO_FIX` | (none) | Fix categories to apply after each audit, e.g. `junk,empty-dirs,plex` |
| `TRASH_DAYS` | `30` | Delete `.cleanup-trash` folders after this many days |
| `PUID` / `PGID` / `UMASK` | `99` / `100` / `002` | Owner and permissions of files written |
| `REVIEW_UI` | `true` | Serve the reviewer page |
| `REVIEW_PORT` | `8787` | Its port inside the container (the setup script maps the host port you choose to it) |
| `TZ` | `UTC` | Time zone, for the schedule |

Compose equivalent:

```yaml
services:
  media-cleanup:
    build: /mnt/user/appdata/media_cleanup
    container_name: media-cleanup
    restart: unless-stopped
    volumes:
      - /mnt/user/media:/media
      - /mnt/user/appdata/media-cleanup/config:/config
    ports:
      - "8787:8787"
    environment:
      PLEX_URL: http://192.168.1.10:32400
      PATH_MAP: /data=/media
      AUDIT_TIME: "03:30"
      PUID: "99"
      PGID: "100"
      TZ: America/New_York
```

## The results database

`/config/media_cleanup.sqlite` keeps every audit, so reports can show what changed and fixes can be undone.

| Table | Purpose |
|---|---|
| `audit_run` | One row per audit: when, how many files, Plex server, notes (e.g. a library Plex has that isn't mounted) |
| `library` | The libraries each audit covered, with their Plex section |
| `issue` | Every issue found, with its fix (if any) as JSON. New/resolved are worked out by comparing two audits. |
| `probe` | Cached ffprobe results, keyed by path, size and modification time |
| `fix_run` / `fix_action` | Every fix applied: what moved where, for `undo` |
| `decision` | Issues marked *ignore* in the reviewer (by issue type and path), with your note |

## Without Docker

The scripts need Python 3.9+, `pip install -r requirements.txt` (python-plexapi and requests), and ffmpeg
for `--probe`. Settings come from the same environment variables or from flags (`--help` lists them):

```bash
export PLEX_URL=http://localhost:32400 PLEX_TOKEN_FILE=~/.plex_token CLEANUP_DB=~/media_cleanup.sqlite
python3 plex_audit.py audit --libraries movie:/srv/media/Movies,tv:/srv/media/TV --probe
python3 plex_audit.py report --new
python3 plex_fix.py fix --category junk,empty-dirs --apply
```

The reviewer page runs the same way:

```bash
python3 review_server.py --port 8787
```

Scheduling is then up to you, for example with cron.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

The tests build small fake libraries in a temporary folder and use fake Plex, Sonarr and Radarr servers, so
they need no network, Plex or Docker.
