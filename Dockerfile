FROM denoland/deno:bin AS deno

FROM python:3.12-slim

# yt-dlp needs a JavaScript runtime (Deno) to solve YouTube's player challenges
COPY --from=deno /deno /usr/local/bin/deno

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg tini ca-certificates \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app/ /app/
COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

ENV PORT=8080 DOWNLOAD_DIR=/downloads CONFIG_DIR=/config MAX_UPLOAD_MB=10 \
    DEFAULT_FORMAT=mp3 KEEP_FILES=false AUTO_UPDATE_YTDLP=true YTDLP_CHANNEL=nightly PUID=99 PGID=100 \
    PYTHONUNBUFFERED=1 DENO_DIR=/tmp/deno XDG_CACHE_HOME=/tmp/cache
VOLUME ["/config", "/downloads"]
EXPOSE 8080
HEALTHCHECK --interval=60s --timeout=5s CMD python -c "import urllib.request,os;urllib.request.urlopen(f'http://127.0.0.1:{os.environ[\"PORT\"]}/health')" || exit 1
ENTRYPOINT ["/usr/bin/tini", "--", "/entrypoint.sh"]
