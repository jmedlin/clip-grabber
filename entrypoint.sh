#!/bin/sh
# Sites change constantly and yt-dlp ships fixes often: grab the newest on each start.
if [ "${CLIP_AUTO_UPDATE:-1}" = "1" ]; then
  timeout 90 pip install --no-cache-dir -q -U "yt-dlp[default,curl-cffi]" || echo "yt-dlp update skipped"
fi
exec uvicorn app.main:app --host 0.0.0.0 --port 8000 --proxy-headers --forwarded-allow-ips='*'
