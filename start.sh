#!/bin/sh
# 1) PO-token provider (HTTP mode, 127.0.0.1:4416) — auto-used by yt-dlp plugin
if [ -f /opt/bgutil/server/build/main.js ]; then
  (cd /opt/bgutil/server && node build/main.js >/tmp/bgutil.log 2>&1 &)
fi
# 2) API (PORT env override: Render/Railway/Koyeb set it; HF uses default 7860)
exec uvicorn app:app --host 0.0.0.0 --port "${PORT:-7860}"
