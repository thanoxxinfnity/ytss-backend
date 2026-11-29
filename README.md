---
title: YT Stream Studio
emoji: 🎞️
colorFrom: red
colorTo: gray
sdk: docker
app_port: 7860
pinned: false
---

FastAPI + yt-dlp + FFmpeg backend for YT Stream Studio. Cookieless; PO tokens via bgutil-ytdlp-pot-provider.

- `GET  /api/health`
- `POST /api/info` — `{ "url": "..." }`
- `POST /api/download` — `{ "url": "...", "quality": "2160|1080|720|audio" }`
