# media_cleanup in a container: Python with python-plexapi, and ffprobe (from
# ffmpeg) for checking video files, so nothing has to be installed on the host
# (handy on Unraid).
#
#   docker build -t media-cleanup .
#   docker/setup-container.sh     asks for your folders and Plex, builds and starts it
#
# Inside the container: /media = your media share (the libraries are folders in
# it), /config = settings, secrets, the results database and reports.
ARG BASE_IMAGE=ubuntu:24.04
FROM ${BASE_IMAGE}

ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
        python3 python3-venv ffmpeg tzdata ca-certificates util-linux \
 && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /app/requirements.txt
RUN python3 -m venv /opt/venv \
 && /opt/venv/bin/pip install --no-cache-dir -r /app/requirements.txt

WORKDIR /app
COPY common.py arr.py plex_audit.py plex_fix.py review_server.py /app/
COPY review/index.html /app/review/index.html
COPY docker/media-cleanup /usr/local/bin/media-cleanup
RUN chmod 755 /usr/local/bin/media-cleanup

# Settings (all can be changed with -e when creating the container):
#   PLEX_URL               e.g. http://192.168.1.10:32400 (token: media-cleanup secret plex)
#   PATH_MAP               Plex's path=ours, e.g. /data=/media
#   LIBRARIES              extra or Plex-less libraries, e.g. movie:/media/Movies,tv:/media/TV
#   SONARR_URL / RADARR_URL and SONARR_PATH_MAP / RADARR_PATH_MAP   optional
#   AUDIT_TIME             time of the daily audit (HH:MM), or off
#   AUDIT_DAYS             days to audit on, e.g. sun or mon,thu (default every day)
#   AUDIT_ON_START         also audit when the container starts
#   PROBE / MIN_HEIGHT     check videos with ffprobe / flag videos below this height
#   AUTO_FIX               fix categories to apply after each audit (default none)
#   TRASH_DAYS             delete .cleanup-trash folders after this many days
#   PUID / PGID / UMASK    owner and permissions of files written (Unraid: 99/100)
#   TZ                     time zone, for the audit schedule
#   REVIEW_UI / REVIEW_PORT  the reviewer web page (password: media-cleanup secret review)
ENV PLEX_URL= \
    PATH_MAP= \
    LIBRARIES= \
    AUDIT_TIME=03:30 \
    AUDIT_DAYS= \
    AUDIT_ON_START=true \
    PROBE=true \
    MIN_HEIGHT=0 \
    AUTO_FIX= \
    TRASH_DAYS=30 \
    PUID=99 \
    PGID=100 \
    UMASK=002 \
    TZ=UTC \
    REVIEW_UI=true \
    REVIEW_PORT=8787 \
    REVIEW_PASSWORD_FILE=/config/secrets/review_password \
    CLEANUP_DB=/config/media_cleanup.sqlite \
    PLEX_TOKEN_FILE=/config/secrets/plex_token \
    SONARR_API_KEY_FILE=/config/secrets/sonarr_api_key \
    RADARR_API_KEY_FILE=/config/secrets/radarr_api_key \
    PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1

EXPOSE 8787
ENTRYPOINT ["media-cleanup"]
CMD ["daemon"]
