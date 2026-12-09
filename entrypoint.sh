#!/bin/sh
set -e
# YouTube changes often; grab the newest yt-dlp on start so downloads keep working.
if [ "$AUTO_UPDATE_YTDLP" = "true" ]; then
  if [ "$YTDLP_CHANNEL" = "stable" ]; then pre=""; else pre="--pre"; fi
  echo "Updating yt-dlp ($YTDLP_CHANNEL)..."
  pip install --no-cache-dir -q -U $pre "yt-dlp[default]" bgutil-ytdlp-pot-provider || echo "yt-dlp update failed, using bundled version"
fi
echo "yt-dlp $(yt-dlp --version) | deno $(deno --version 2>/dev/null | head -1 | cut -d' ' -f2)"

# Run as Unraid's nobody:users (99:100) by default so files on the array have sane ownership.
if ! getent group app >/dev/null; then groupadd -o -g "$PGID" app; fi
if ! id app >/dev/null 2>&1; then useradd -o -u "$PUID" -g "$PGID" -M -d /config app; fi
mkdir -p "$CONFIG_DIR" "$DOWNLOAD_DIR"
chown -R "$PUID:$PGID" "$CONFIG_DIR" "$DOWNLOAD_DIR" 2>/dev/null || true

exec setpriv --reuid="$PUID" --regid="$PGID" --init-groups \
  gunicorn --bind "0.0.0.0:$PORT" --workers 1 --threads 8 --timeout 120 --chdir /app app:app
