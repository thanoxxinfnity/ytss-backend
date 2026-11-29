"""YT Stream Studio — cookieless YouTube downloader API (FastAPI + yt-dlp + FFmpeg).

Endpoints
  GET  /api/health
  POST /api/info      {url}                -> title / thumbnail / channel / available qualities
  POST /api/download  {url, quality}       -> file stream (mp4 or mp3), temp files removed afterwards
"""
import glob
import logging
import os
import re
import shutil
import socket
import tempfile
import threading
import time
from typing import Literal
from urllib.parse import parse_qs, urlparse

import yt_dlp
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel
from starlette.background import BackgroundTask
from yt_dlp.utils import DownloadError, match_filter_func

log = logging.getLogger("ytss")
logging.basicConfig(level=logging.INFO)

TMP_ROOT = os.getenv("TMP_ROOT", "/tmp")
MAX_DURATION = int(os.getenv("MAX_DURATION_SECONDS", str(4 * 3600)))
MAX_CONCURRENT = int(os.getenv("MAX_CONCURRENT", "2"))
POT_HOST, POT_PORT = "127.0.0.1", 4416

# Optional YouTube cookies (Netscape format) via env var - defeats IP bot-checks.
# Set YOUTUBE_COOKIES in the Render dashboard (Environment tab).
COOKIES_FILE = os.path.join(TMP_ROOT, "yss_cookies.txt")
_cookies_env = os.getenv("YOUTUBE_COOKIES", "")
if _cookies_env.strip():
    try:
        with open(COOKIES_FILE, "w") as f:
            f.write(_cookies_env.replace("\\n", "\n"))
        log.info("YouTube cookies loaded from YOUTUBE_COOKIES env var")
    except OSError as e:
        log.warning("could not write cookies file: %s", e)

ALLOWED_HOSTS = {
    "youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be",
}
ANSI = re.compile(r"\x1b\[[0-9;]*m")

app = FastAPI(title="YT Stream Studio API", version="1.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Content-Disposition", "Content-Length"],
)

_slots = threading.BoundedSemaphore(MAX_CONCURRENT)


# ───────────────────────── helpers ─────────────────────────
class InfoReq(BaseModel):
    url: str


class DownloadReq(BaseModel):
    url: str
    quality: Literal["2160", "1080", "720", "audio"] = "1080"


def validate_url(raw: str) -> str:
    raw = (raw or "").strip()
    if not re.match(r"^https?://", raw, re.I):
        raw = "https://" + raw
    p = urlparse(raw)
    if (p.hostname or "").lower() not in ALLOWED_HOSTS:
        raise HTTPException(400, "Only YouTube links are supported.")
    return raw


def is_single_video(url: str) -> bool:
    p = urlparse(url)
    if p.hostname == "youtu.be" or p.path.startswith(("/shorts/", "/live/", "/embed/")):
        return True
    return "v" in parse_qs(p.query)


def base_opts() -> dict:
    """Options with optional cookies. PO tokens are produced automatically by the
    bgutil-ytdlp-pot-provider plugin (HTTP server on 127.0.0.1:4416).

    fetch_pot=always is REQUIRED: without it yt-dlp only fetches PO tokens
    when the client policy marks them required, and web/mweb/tv default to
    required=False - so requests go out tokenless and YouTube bot-checks
    datacenter IPs (LOGIN_REQUIRED)."""
    return {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "cookiefile": COOKIES_FILE if os.path.exists(COOKIES_FILE) else None,
        "socket_timeout": 30,
        "retries": 5,
        "fragment_retries": 5,
        "concurrent_fragment_downloads": 4,
        "extractor_args": {"youtube": {
            "player_client": ["tv", "web_safari", "mweb", "web"],
            "fetch_pot": ["always"],
        }},
        # yt-dlp needs a JS runtime (node 22 in the image) for JS challenges
        "js_runtimes": {"node": {}},
    }


def cookies_active() -> bool:
    return os.path.exists(COOKIES_FILE)


def clean_error(e: Exception) -> str:
    msg = ANSI.sub("", str(e)).strip().splitlines()[-1] if str(e).strip() else "Unknown error"
    msg = re.sub(r"^ERROR:\s*(\[[^\]]+\]\s*[\w-]*:\s*)?", "", msg)
    low = msg.lower()
    if "not a bot" in low or "sign in to confirm" in low:
        return ("YouTube blocked this server's IP (bot check). Try again in a minute, "
                "or restart the Space to get a fresh IP.")
    if "private video" in low:
        return "This video is private."
    if "unavailable" in low or "not available" in low:
        return "This video is unavailable (removed or region-locked)."
    if "age" in low and "restrict" in low:
        return "Age-restricted videos can't be fetched without an account."
    return msg[:300]


def format_selector(quality: str) -> str:
    if quality == "audio":
        return "bestaudio/best"
    h = int(quality)
    if h >= 2160:  # 4K only exists as VP9/AV1 — merged into MP4 by ffmpeg
        return (f"bv*[height<={h}]+ba[ext=m4a]/bv*[height<={h}]+ba/"
                f"b[height<={h}]/bv*+ba/b")
    return (f"bv*[height<={h}][vcodec^=avc1]+ba[ext=m4a]/"
            f"bv*[height<={h}]+ba[ext=m4a]/bv*[height<={h}]+ba/"
            f"b[height<={h}]/bv*+ba/b")


def safe_name(title: str, ext: str) -> str:
    t = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "", title or "video").strip(" .")
    return f"{(t or 'video')[:120]}.{ext}"


def pot_provider_up() -> bool:
    try:
        with socket.create_connection((POT_HOST, POT_PORT), timeout=1):
            return True
    except OSError:
        return False


def sweep_stale(max_age: int = 1800) -> None:
    now = time.time()
    for d in glob.glob(os.path.join(TMP_ROOT, "ytss_*")):
        try:
            if now - os.path.getmtime(d) > max_age:
                shutil.rmtree(d, ignore_errors=True)
        except OSError:
            pass


# ───────────────────────── routes ─────────────────────────
@app.get("/")
def root():
    return {"name": "YT Stream Studio API", "docs": "/docs", "health": "/api/health"}


@app.get("/api/health")
def health():
    return {
        "status": "ok",
        "yt_dlp": yt_dlp.version.__version__,
        "ffmpeg": shutil.which("ffmpeg") is not None,
        "pot_provider": pot_provider_up(),
        "cookies": cookies_active(),
    }


class _Cap:
    """yt-dlp logger that captures verbose output for /api/dbg."""
    def __init__(self):
        self.lines = []
    def debug(self, msg): self.lines.append(str(msg)[:280])
    def info(self, msg): self.lines.append(str(msg)[:280])
    def warning(self, msg): self.lines.append("W: " + str(msg)[:280])
    def error(self, msg): self.lines.append("E: " + str(msg)[:280])


@app.get("/api/dbg")
def dbg():
    """TEMP diagnostics: probe several player_client configs in parallel."""
    import importlib.metadata
    from concurrent.futures import ThreadPoolExecutor

    url = "https://www.youtube.com/watch?v=jNQXAC9IVRw"
    out = {
        "yt_dlp": yt_dlp.version.__version__,
        "node_in_path": shutil.which("node"),
        "pot_plugin": None,
        "pot_provider_up": pot_provider_up(),
        "bgutil_ping": None,
        "configs": {},
    }
    try:
        out["pot_plugin"] = importlib.metadata.version("bgutil-ytdlp-pot-provider")
    except Exception:  # noqa: BLE001
        pass
    try:
        import requests as _rq
        pr = _rq.get("http://127.0.0.1:4416/ping", timeout=5)
        out["bgutil_ping"] = {"status": pr.status_code, "body": pr.text[:200]}
    except Exception as e:  # noqa: BLE001
        out["bgutil_ping"] = {"error": str(e)[:150]}

    configs = [["tv", "web_safari", "web"], ["mweb", "web"]]

    def probe(clients):
        cap = _Cap()
        opts = base_opts() | {"skip_download": True, "noplaylist": True, "logger": cap,
                              "verbose": True, "socket_timeout": 15}
        ea = dict(((base_opts().get("extractor_args") or {}).get("youtube")) or {})
        ea["player_client"] = clients
        opts["extractor_args"] = {"youtube": ea}
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                data = ydl.extract_info(url, download=False)
            pot_lines = [ln for ln in cap.lines if "pot" in ln.lower() or "token" in ln.lower()]
            return {"ok": True, "title": (data or {}).get("title"), "pot_lines": pot_lines[-20:]}
        except Exception as e:  # noqa: BLE001
            pot_lines = [ln for ln in cap.lines if "pot" in ln.lower() or "token" in ln.lower()]
            return {"ok": False, "error": clean_error(e),
                    "pot_lines": pot_lines[-20:], "tail": cap.lines[-30:]}

    with ThreadPoolExecutor(max_workers=len(configs)) as ex:
        for clients, res in zip(configs, ex.map(probe, configs)):
            out["configs"]["+".join(clients)] = res
    return out


@app.post("/api/info")
def info(req: InfoReq):
    url = validate_url(req.url)
    single = is_single_video(url)
    opts = base_opts() | {"skip_download": True, "noplaylist": single}
    if not single:
        opts["extract_flat"] = "in_playlist"
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            data = ydl.extract_info(url, download=False)
    except DownloadError as e:
        raise HTTPException(502, clean_error(e))
    except Exception as e:  # noqa: BLE001
        log.exception("info failed")
        raise HTTPException(500, clean_error(e))

    if not data:
        raise HTTPException(404, "Nothing found at that link.")

    # Playlist
    if data.get("_type") == "playlist" or data.get("entries") is not None:
        entries = []
        for en in (data.get("entries") or [])[:50]:
            if not en or not en.get("id"):
                continue
            entries.append({
                "id": en["id"],
                "title": en.get("title") or en["id"],
                "duration": en.get("duration"),
                "url": f"https://www.youtube.com/watch?v={en['id']}",
            })
        if not entries:
            raise HTTPException(404, "This playlist has no accessible videos.")
        return {
            "is_playlist": True,
            "title": data.get("title") or "Playlist",
            "channel": data.get("uploader") or data.get("channel") or "",
            "thumbnail": f"https://i.ytimg.com/vi/{entries[0]['id']}/hqdefault.jpg",
            "count": data.get("playlist_count") or len(entries),
            "entries": entries,
            "available": None,  # unknown until a single video is picked
        }

    if data.get("is_live"):
        raise HTTPException(422, "Live streams can't be downloaded.")

    heights = sorted({
        f["height"] for f in data.get("formats", [])
        if f.get("height") and f.get("vcodec") not in (None, "none")
    })
    max_h = heights[-1] if heights else 0
    return {
        "is_playlist": False,
        "id": data.get("id"),
        "title": data.get("title"),
        "channel": data.get("channel") or data.get("uploader"),
        "thumbnail": data.get("thumbnail") or f"https://i.ytimg.com/vi/{data.get('id')}/hqdefault.jpg",
        "duration": data.get("duration"),
        "duration_string": data.get("duration_string"),
        "resolutions": heights,
        "max_height": max_h,
        "available": {
            "2160": max_h >= 2160,
            "1080": max_h >= 1080,
            "720": max_h >= 720 or 0 < max_h,
            "audio": True,
        },
    }


@app.post("/api/download")
def download(req: DownloadReq):
    url = validate_url(req.url)
    if not _slots.acquire(blocking=False):
        raise HTTPException(429, "Server is busy with other downloads — try again in a moment.")
    sweep_stale()
    workdir = tempfile.mkdtemp(prefix="ytss_", dir=TMP_ROOT)

    def cleanup():
        shutil.rmtree(workdir, ignore_errors=True)

    try:
        opts = base_opts() | {
            "noplaylist": True,
            "format": format_selector(req.quality),
            "outtmpl": os.path.join(workdir, "%(id)s.%(ext)s"),
            "paths": {"home": workdir, "temp": workdir},
            "match_filter": match_filter_func(f"!is_live & duration<={MAX_DURATION}"),
        }
        if req.quality == "audio":
            ext, mime = "mp3", "audio/mpeg"
            opts["postprocessors"] = [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }]
        else:
            ext, mime = "mp4", "video/mp4"
            opts["merge_output_format"] = "mp4"

        with yt_dlp.YoutubeDL(opts) as ydl:
            data = ydl.extract_info(url, download=True)

        files = [p for p in glob.glob(os.path.join(workdir, f"*.{ext}")) if os.path.isfile(p)]
        if not files:
            raise HTTPException(
                422, f"Video skipped (live stream or longer than {MAX_DURATION // 3600}h limit).")
        path = max(files, key=os.path.getsize)
        title = (data or {}).get("title") or "video"
        return FileResponse(
            path,
            media_type=mime,
            filename=safe_name(title, ext),
            background=BackgroundTask(cleanup),
        )
    except HTTPException:
        cleanup()
        raise
    except DownloadError as e:
        cleanup()
        raise HTTPException(502, clean_error(e))
    except Exception as e:  # noqa: BLE001
        cleanup()
        log.exception("download failed")
        raise HTTPException(500, clean_error(e))
    finally:
        _slots.release()
