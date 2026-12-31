#!/bin/sh
# Keep yt-dlp current: YouTube changes often and old versions stop working.
if [ "${AUTO_UPDATE:-1}" = "1" ]; then
  echo "updating yt-dlp..."
  pip install -q -U --no-cache-dir "yt-dlp[default]" >/dev/null 2>&1 || echo "yt-dlp update failed, using installed version"
fi
exec python -u /app/ytchtv.py
