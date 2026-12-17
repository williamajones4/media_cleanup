#!/usr/bin/env bash
# Build the media-cleanup image and (re)create its container. Run it on the
# server, e.g. on Unraid's terminal:
#
#   bash /mnt/user/appdata/media_cleanup/docker/setup-container.sh
#
# It asks for your media folder, Plex and options the first time and remembers
# the answers in APPDATA/container.conf. Run it again to change them, or after
# a "git pull" to update: it rebuilds the image and recreates the container.
# Results, reports and saved tokens live in APPDATA/config and are kept.
#
#   -y            use the saved answers without asking
#   --no-build    reuse the existing image
#   --appdata=DIR where settings live (default /mnt/user/appdata/media-cleanup
#                 on Unraid, ~/.config/media-cleanup-docker elsewhere)

set -euo pipefail

REPO_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
NAME=${CONTAINER_NAME:-media-cleanup}
IMAGE=${IMAGE:-media-cleanup:latest}
DOCKER=${DOCKER:-docker}
UNRAID_VERSION_FILE=${MEDIA_CLEANUP_UNRAID_VERSION_FILE:-/etc/unraid-version}

YES=0 BUILD=1 APPDATA=""
for arg in "$@"; do
    case "$arg" in
        -y|--yes) YES=1 ;;
        --no-build) BUILD=0 ;;
        --appdata=*) APPDATA=${arg#*=} ;;
        -h|--help) sed -n '2,16s/^# \{0,1\}//p' "$0"; exit 0 ;;
        *) echo "unknown option: $arg" >&2; exit 2 ;;
    esac
done

UNRAID=0
[ -f "$UNRAID_VERSION_FILE" ] && UNRAID=1

die() { echo "error: $*" >&2; exit 1; }

command -v "$DOCKER" >/dev/null 2>&1 || die "docker isn't installed (on Unraid: Settings > Docker > Enable Docker)"
"$DOCKER" info >/dev/null 2>&1 || die "can't talk to Docker. Is it running, and are you root (or in the docker group)?"

if [ -z "$APPDATA" ]; then
    if [ $UNRAID = 1 ]; then APPDATA=/mnt/user/appdata/media-cleanup
    else APPDATA=${XDG_CONFIG_HOME:-$HOME/.config}/media-cleanup-docker; fi
fi
CONF=$APPDATA/container.conf

KEYS=(MEDIA MEDIA_RO PLEX_URL PATH_MAP LIBRARIES SONARR_URL SONARR_PATH_MAP RADARR_URL
      RADARR_PATH_MAP AUDIT_TIME AUDIT_DAYS PROBE MIN_HEIGHT AUTO_FIX TRASH_DAYS REVIEW_PORT TZ PUID PGID)
# Saved answers: KEY=value lines, read without running them.
declare -A S=(
    [MEDIA]="" [MEDIA_RO]="false" [PLEX_URL]="" [PATH_MAP]="" [LIBRARIES]=""
    [SONARR_URL]="" [SONARR_PATH_MAP]="" [RADARR_URL]="" [RADARR_PATH_MAP]=""
    [AUDIT_TIME]="03:30" [AUDIT_DAYS]="" [PROBE]="true" [MIN_HEIGHT]="0" [AUTO_FIX]=""
    [TRASH_DAYS]="30" [REVIEW_PORT]="8787" [TZ]="" [PUID]="" [PGID]=""
)
if [ -f "$CONF" ]; then
    while IFS= read -r line; do
        case "$line" in ''|\#*) continue ;; esac
        key=${line%%=*} val=${line#*=}
        [ -n "${S[$key]+x}" ] && S[$key]=$val
    done <"$CONF"
fi

if [ $UNRAID = 1 ]; then
    : "${S[MEDIA]:=/mnt/user/media}"
    : "${S[PUID]:=99}" "${S[PGID]:=100}"
else
    : "${S[MEDIA]:=$HOME/media}"
    : "${S[PUID]:=$(id -u)}" "${S[PGID]:=$(id -g)}"
fi
if [ -z "${S[TZ]}" ]; then
    S[TZ]=$(readlink /etc/localtime 2>/dev/null | sed -n 's|.*zoneinfo/||p')
    [ -n "${S[TZ]}" ] || S[TZ]=$(cat /etc/timezone 2>/dev/null || echo UTC)
fi

interactive() { [ $YES = 0 ] && [ -t 0 ]; }

ask() {   # key, question
    local key=$1 q=$2 reply
    interactive || return 0
    read -r -p "$q [${S[$key]:-none}]: " reply
    case "$reply" in
        "") ;;
        -) S[$key]="" ;;
        *) S[$key]=$reply ;;
    esac
}

ask_bool() {   # key, question
    local key=$1 q=$2 reply def=n
    [ "${S[$key]}" = true ] && def=y
    interactive || return 0
    while true; do
        read -r -p "$q [$def]: " reply
        case "${reply:-$def}" in
            y|Y|yes) S[$key]=true; return ;;
            n|N|no) S[$key]=false; return ;;
        esac
    done
}

ask_secret() {   # file, question
    local file=$1 q=$2 reply have="not saved yet"
    [ -s "$file" ] && have="saved; Enter keeps it"
    interactive || return 0
    read -r -s -p "$q ($have): " reply
    echo
    if [ -n "$reply" ]; then
        (umask 077; printf '%s\n' "$reply" >"$file")
    fi
}

check_dir() {   # path, description
    local dir=$1 what=$2
    case "$dir" in
        /*) ;;
        *) die "$what must be a full path starting with /: $dir" ;;
    esac
    if [ $UNRAID = 1 ]; then
        case "$dir" in
            /mnt/*) ;;
            *) die "$what must be under /mnt on Unraid (everything else is erased at reboot): $dir" ;;
        esac
    fi
}

cat <<EOF
media-cleanup container setup
Settings are kept in $CONF
Press Enter to keep the value in brackets, or type - to clear it.

EOF
ask MEDIA "Media folder (the share that holds your Movies, TV... folders)"
ask_bool MEDIA_RO "Mount it read-only? Audits only; fixes then can't be applied (y/n)"
ask PLEX_URL "Plex address, e.g. http://192.168.1.10:32400 (- for no Plex)"
mkdir -p "$APPDATA/config/secrets"
chmod 700 "$APPDATA/config/secrets"
if [ -n "${S[PLEX_URL]}" ]; then
    ask_secret "$APPDATA/config/secrets/plex_token" "Plex token (media-cleanup guide explains how to find it)"
    echo "The media folder is /media in this container. If Plex sees it under another path,"
    echo "e.g. /data, the path map is /data=/media (more: media-cleanup guide)."
    ask PATH_MAP "Path map, Plex's path=/media..., comma separated (- if Plex also uses /media)"
fi
echo "Libraries Plex doesn't know about, or all of them without Plex: kind:/media/Folder,"
echo "kinds movie, tv, music, photo, other. E.g. movie:/media/Movies,tv:/media/TV"
ask LIBRARIES "Extra libraries (- for none)"
ask SONARR_URL "Sonarr address, e.g. http://192.168.1.10:8989 (- for none)"
if [ -n "${S[SONARR_URL]}" ]; then
    ask_secret "$APPDATA/config/secrets/sonarr_api_key" "Sonarr API key (Settings > General)"
    ask SONARR_PATH_MAP "Sonarr's path=/media..., if Sonarr sees the files elsewhere (- if not)"
fi
ask RADARR_URL "Radarr address, e.g. http://192.168.1.10:7878 (- for none)"
if [ -n "${S[RADARR_URL]}" ]; then
    ask_secret "$APPDATA/config/secrets/radarr_api_key" "Radarr API key (Settings > General)"
    ask RADARR_PATH_MAP "Radarr's path=/media..., if Radarr sees the files elsewhere (- if not)"
fi
ask AUDIT_TIME "Time of the scheduled audit, HH:MM 24-hour (or off)"
ask AUDIT_DAYS "Days to audit on, e.g. sun or mon,thu (- for every day)"
ask_bool PROBE "Check every video with ffprobe (finds damaged files; first run is slow)? (y/n)"
ask MIN_HEIGHT "Flag videos below this height, e.g. 720 (0 = don't)"
echo "Fixes to apply automatically after each audit: junk, subtitles, rename, empty-dirs, plex."
echo "Leave empty to only report (run fixes by hand); junk,empty-dirs,plex is a safe start."
ask AUTO_FIX "Automatic fixes, comma separated (- for none)"
ask TRASH_DAYS "Keep removed files in .cleanup-trash for how many days"
ask REVIEW_PORT "Port for the reviewer web page on this server (off = no page)"
if [ "${S[REVIEW_PORT]}" != off ]; then
    ask_secret "$APPDATA/config/secrets/review_password" "Password for the reviewer page (Enter alone = none, LAN only)"
fi
ask TZ   "Time zone"
ask PUID "User id that owns the files"
ask PGID "Group id that owns the files"

check_dir "${S[MEDIA]}" "Media folder"
[ -d "${S[MEDIA]}" ] || die "${S[MEDIA]} doesn't exist"
case "${S[AUDIT_TIME]}" in [0-2][0-9]:[0-5][0-9]|off) ;; *) die "the audit time must look like 03:30, or be off" ;; esac
case "${S[MIN_HEIGHT]}" in ''|*[!0-9]*) die "the minimum height must be a whole number" ;; esac
case "${S[TRASH_DAYS]}" in ''|*[!0-9]*) die "the trash days must be a whole number" ;; esac
case "${S[REVIEW_PORT]}" in off) ;; ''|*[!0-9]*) die "the reviewer port must be a number, or off" ;; esac
for c in ${S[AUTO_FIX]//,/ }; do
    case "$c" in junk|subtitles|rename|empty-dirs|plex) ;; *) die "unknown fix category: $c" ;; esac
done
if [ "${S[MEDIA_RO]}" = true ] && [ -n "${S[AUTO_FIX]}" ]; then
    die "automatic fixes need the media folder mounted read-write"
fi

mkdir -p "$APPDATA/config"
chown "${S[PUID]}:${S[PGID]}" "$APPDATA/config" "$APPDATA/config/secrets" 2>/dev/null || true
find "$APPDATA/config/secrets" -type f -exec chmod 600 {} + -exec chown "${S[PUID]}:${S[PGID]}" {} + 2>/dev/null || true

{
    echo "# media-cleanup container settings, written by docker/setup-container.sh"
    echo "# Tokens and API keys are not here: they are in config/secrets/."
    for key in "${KEYS[@]}"; do
        echo "$key=${S[$key]}"
    done
} >"$CONF"

if [ $BUILD = 1 ]; then
    echo
    echo "Building $IMAGE from $REPO_DIR ..."
    "$DOCKER" build -t "$IMAGE" "$REPO_DIR"
fi

media_mount="${S[MEDIA]}:/media"
[ "${S[MEDIA_RO]}" = true ] && media_mount+=":ro"
if [ "${S[REVIEW_PORT]}" = off ]; then review_args=(-e REVIEW_UI=false)
else review_args=(-p "${S[REVIEW_PORT]}:8787"); fi
run_args=(
    -d --name "$NAME" --restart unless-stopped
    -v "$media_mount"
    -v "$APPDATA/config:/config"
    -e "CONTAINER_NAME=$NAME"
    "${review_args[@]}"
)
for key in PLEX_URL PATH_MAP LIBRARIES SONARR_URL SONARR_PATH_MAP RADARR_URL RADARR_PATH_MAP \
           AUDIT_TIME AUDIT_DAYS PROBE MIN_HEIGHT AUTO_FIX TRASH_DAYS TZ PUID PGID; do
    run_args+=(-e "$key=${S[$key]}")
done

if "$DOCKER" container inspect "$NAME" >/dev/null 2>&1; then
    echo "Replacing the existing $NAME container (results and settings are kept)."
    "$DOCKER" rm -f "$NAME" >/dev/null
fi
"$DOCKER" run "${run_args[@]}" "$IMAGE" >/dev/null
sleep 2
if [ "$("$DOCKER" container inspect -f '{{.State.Running}}' "$NAME")" != true ]; then
    "$DOCKER" logs "$NAME" >&2 || true
    die "the container stopped straight away (log above)"
fi

REVIEW_LINE="On the command line:"
if [ "${S[REVIEW_PORT]}" != off ]; then
    host_ip=$(hostname -I 2>/dev/null | awk '{print $1}')
    REVIEW_LINE="Review and fix in the browser: http://${host_ip:-SERVER}:${S[REVIEW_PORT]}/
   or on the command line:"
fi

cat <<EOF

The $NAME container is running. Next steps:

1. Check it can see your libraries (every Plex library should say "ok"):
       docker exec $NAME media-cleanup libraries
   If not, read:  docker exec $NAME media-cleanup guide
2. Watch the first audit:   docker logs -f $NAME
   Latest results:          docker exec $NAME media-cleanup report
   (also saved in $APPDATA/config/reports/latest.txt and .csv)
3. ${REVIEW_LINE}
   See what fix would change:   docker exec $NAME media-cleanup fix
   Make the changes:            docker exec $NAME media-cleanup fix --apply
   Put them back:               docker exec $NAME media-cleanup undo

To update later: git pull in $REPO_DIR, then run this script again with -y.
EOF
