YT Stream Studio backend — FastAPI + yt-dlp + FFmpeg, bgutil PO-token provider.

Endpoints
- `GET  /api/health`
- `POST /api/info`            `{ "url": "...", "cookies": "optional" }`
- `POST /api/prepare`         `{ "url": "...", "quality": "2160|1080|720|audio", "cookies": "optional" }` -> `{ "token": "..." }`
- `GET  /api/prepare/{token}` job progress
- `GET  /api/file/{token}`    finished file stream
- `POST /api/download`        legacy blocking variant

Cookies: optional per-request, Netscape cookies.txt or JSON export. Quality merge to MP4 via ffmpeg; MP3 via ffmpeg extract.
