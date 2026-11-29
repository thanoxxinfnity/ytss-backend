"""YT Stream Studio — YouTube downloader API (FastAPI + yt-dlp + FFmpeg).

Endpoints
  GET  /api/health
  POST /api/info            {url, cookies?}              -> metadata / playlist entries
  POST /api/prepare         {url, quality, cookies?}     -> {token} (background job)
  GET  /api/prepare/{token}                              -> job progress
  GET  /api/file/{token}                                 -> finished file stream
  POST /api/download        {url, quality, cookies?}     -> file stream (legacy, blocking)
"""
import glob
import json
import logging
import os
import re
import shutil
import socket
import tempfile
import threading
import time
import uuid
from typing import Literal, Optional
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
MAX_PLAYLIST = int(os.getenv("MAX_PLAYLIST", "100"))
POT_HOST, POT_PORT = "127.0.0.1", 4416

# Optional server-wide YouTube cookies (Netscape format) via env var.
# Per-request cookies pasted by the user always take precedence.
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

app = FastAPI(title="YT Stream Studio API", version="2.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Content-Disposition", "Content-Length"],
)

_slots = threading.BoundedSemaphore(MAX_CONCURRENT)
_jobs: dict = {}           # token -> job state dict
_jobs_lock = threading.Lock()


# ───────────────────────── helpers ─────────────────────────
class InfoReq(BaseModel):
    url: str
    cookies: Optional[str] = None


class DownloadReq(BaseModel):
    url: str
    quality: Literal["2160", "1080", "720", "audio"] = "1080"
    cookies: Optional[str] = None


class PrepareReq(BaseModel):
    url: str
    quality: Literal["2160", "1080", "720", "audio"] = "1080"
    cookies: Optional[str] = None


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


def _netscape_from_json(txt: str) -> str:
    """Convert pasted JSON cookies (extension export) into Netscape format."""
    data = json.loads(txt)
    if isinstance(data, dict):
        data = data.get("cookies") or [data]
    lines = ["# Netscape HTTP Cookie File", "# Converted from pasted JSON"]
    for c in data:
        name = c.get("name")
        if not name:
            continue
        dom = c.get("domain") or ".youtube.com"
        if not dom.startswith("."):
            dom = "." + dom.lstrip(".")
        flag = "TRUE" if dom.startswith(".") else "FALSE"
        path = c.get("path") or "/"
        secure = "TRUE" if c.get("secure", True) else "FALSE"
        exp = int(c.get("expirationDate") or c.get("expiry") or 2147483647)
        lines.append("\t".join([dom, flag, path, secure, str(exp), name, c.get("value", "")]))
    return "\n".join(lines)


def session_cookie_file(cookies: Optional[str]) -> Optional[str]:
    """Write pasted cookies (Netscape or JSON) to a temp file for this request."""
    txt = (cookies or "").strip()
    if not txt:
        return None
    if txt[0] in "[{":
        try:
            txt = _netscape_from_json(txt)
        except Exception:  # noqa: BLE001
            raise HTTPException(400, "Cookies look like JSON but could not be parsed — "
                                     "paste the cookies.txt (Netscape) export instead.")
    if "# Netscape" not in txt and "\t" not in txt:
        raise HTTPException(400, "Cookies format not recognised — paste the cookies.txt "
                                 "(Netscape) export, one tab-separated line per cookie.")
    path = os.path.join(TMP_ROOT, f"ck_{uuid.uuid4().hex}.txt")
    try:
        with open(path, "w") as f:
            f.write(txt + "\n")
    except OSError as e:
        raise HTTPException(500, f"Could not store cookies: {e}")
    return path


def drop_cookie_file(path: Optional[str]) -> None:
    if path:
        try:
            os.remove(path)
        except OSError:
            pass


def base_opts(cookie_path: Optional[str] = None) -> dict:
    """Options with optional cookies. PO tokens are produced automatically by the
    bgutil-ytdlp-pot-provider plugin (HTTP server on 127.0.0.1:4416).

    fetch_pot=always is REQUIRED: without it yt-dlp only fetches PO tokens
    when the client policy marks them required, and web/mweb/tv default to
    required=False - so requests go out tokenless and YouTube bot-checks
    datacenter IPs (LOGIN_REQUIRED)."""
    ck = cookie_path or (COOKIES_FILE if os.path.exists(COOKIES_FILE) else None)
    return {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "cookiefile": ck,
        "socket_timeout": 30,
        "retries": 5,
        "fragment_retries": 5,
        "concurrent_fragment_downloads": 4,
        "extractor_args": {"youtube": {
            # tv_samsung (late-2026 default): the only client that still returns
            # direct stream URLs from datacenter IPs with account cookies.
            # web/mweb/web_safari get SABR-only responses; tv/ios get bot-checked.
            "player_client": ["tv_samsung"],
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
    if "not available in your country" in low or "available in" in low and "you might want to use a vpn" in low:
        return ("This title is locked to certain countries and can't be saved from this "
                "server's region. Use the studio companion on your own device instead.")
    if "not a bot" in low or "sign in to confirm" in low:
        return ("YouTube blocked this server's IP (bot check). Paste your cookies in the "
                "Cookies box and try again in a minute.")
    if "failed to extract any player response" in low or "unable to download api page" in low:
        return ("YouTube refused the server's request. Paste your cookies in the Cookies box "
                "and try again — that usually clears it.")
    if "private video" in low:
        return "This video is private."
    if "unavailable" in low or "not available" in low:
        return "This video is unavailable (removed or region-locked)."
    if "age" in low and "restrict" in low:
        return "Age-restricted video — paste your cookies in the Cookies box and retry."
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
    with _jobs_lock:
        for tk, j in list(_jobs.items()):
            if now - j.get("ts", now) > 3600 and j.get("job_state") in ("error", "skipped", "ready"):
                shutil.rmtree(j.get("dir") or "", ignore_errors=True)
                _jobs.pop(tk, None)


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
def dbg(clients: Optional[str] = None, pot: Optional[str] = None, ck: Optional[str] = None):
    """Diagnostics: probe player_client configs in parallel.

    Query params:
      clients=tv_simply,ios     client sets ("+" combines clients in one set)
      pot=0                     run WITHOUT fetching PO tokens (default: always fetch)
      ck=0                      run WITHOUT the server cookies file
    """
    import importlib.metadata
    from concurrent.futures import ThreadPoolExecutor

    pot_on = pot != "0"
    ck_on = ck != "0"
    url = "https://www.youtube.com/watch?v=jNQXAC9IVRw"
    out = {
        "yt_dlp": yt_dlp.version.__version__,
        "node_in_path": shutil.which("node"),
        "pot_plugin": None,
        "pot_provider_up": pot_provider_up(),
        "bgutil_ping": None,
        "pot_mode": "always" if pot_on else "off",
        "cookies_mode": "on" if ck_on and os.path.exists(COOKIES_FILE) else "off",
        "configs": {},
    }
    try:
        out["pot_plugin"] = importlib.metadata.version("bgutil-ytdlp-pot-provider")
    except Exception:  # noqa: BLE001
        pass
    try:
        out["ejs"] = importlib.metadata.version("yt-dlp-ejs")
    except Exception:  # noqa: BLE001
        out["ejs"] = None
    try:
        import requests as _rq
        pr = _rq.get("http://127.0.0.1:4416/ping", timeout=5)
        out["bgutil_ping"] = {"status": pr.status_code, "body": pr.text[:200]}
    except Exception as e:  # noqa: BLE001
        out["bgutil_ping"] = {"error": str(e)[:150]}

    if clients:
        configs = [c.strip().split("+") for c in clients.split(",") if c.strip()]
    else:
        configs = [["tv_samsung"], ["tv_samsung"], ["mweb"], ["tv"], ["web_safari"]]

    def probe(clients):
        cap = _Cap()
        ea = {"player_client": clients}
        if pot_on:
            ea["fetch_pot"] = ["always"]
        opts = {
            "quiet": True, "no_warnings": True, "noplaylist": True,
            "skip_download": True, "logger": cap, "verbose": True,
            "socket_timeout": 15, "retries": 2, "js_runtimes": {"node": {}},
            "extractor_args": {"youtube": ea},
        }
        if ck_on and os.path.exists(COOKIES_FILE):
            opts["cookiefile"] = COOKIES_FILE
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
    ck_path = session_cookie_file(req.cookies)
    single = is_single_video(url)
    opts = base_opts(ck_path) | {"skip_download": True, "noplaylist": single}
    if not single:
        opts["extract_flat"] = "in_playlist"
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            data = ydl.extract_info(url, download=False)
    except DownloadError as e:
        raise HTTPException(502, clean_error(e))
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        log.exception("info failed")
        raise HTTPException(500, clean_error(e))
    finally:
        drop_cookie_file(ck_path)

    if not data:
        raise HTTPException(404, "Nothing found at that link.")

    # Playlist
    if data.get("_type") == "playlist" or data.get("entries") is not None:
        entries = []
        for en in (data.get("entries") or [])[:MAX_PLAYLIST]:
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


# ───────────────── background job machinery ─────────────────
class _JobCap:
    """Capture yt-dlp logs for job diagnostics."""
    def __init__(self):
        self.lines = []
    def debug(self, msg): self.lines.append(str(msg)[:220])
    def info(self, msg): self.lines.append(str(msg)[:220])
    def warning(self, msg): self.lines.append("W: " + str(msg)[:220])
    def error(self, msg): self.lines.append("E: " + str(msg)[:220])


def _run_job(token: str, url: str, quality: str, ck_path: Optional[str]) -> None:
    st = _jobs[token]
    workdir = tempfile.mkdtemp(prefix="ytss_", dir=TMP_ROOT)
    st["dir"] = workdir
    cap = _JobCap()
    try:
        def hook(d):
            if d.get("status") == "downloading":
                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                got = d.get("downloaded_bytes") or 0
                st["job_state"] = "downloading"
                st["pct"] = round(got / total * 100, 1) if total else None
                st["speed"] = d.get("speed")
                st["eta"] = d.get("eta")
            elif d.get("status") == "finished":
                st["job_state"] = "merging"

        def pp_hook(d):
            if d.get("status") == "started":
                st["job_state"] = "merging"

        opts = base_opts(ck_path) | {
            "noplaylist": True,
            "logger": cap,
            "format": format_selector(quality),
            "outtmpl": os.path.join(workdir, "%(id)s.%(ext)s"),
            "paths": {"home": workdir, "temp": workdir},
            "match_filter": match_filter_func(f"!is_live & duration<={MAX_DURATION}"),
            "progress_hooks": [hook],
            "postprocessor_hooks": [pp_hook],
        }
        if quality == "audio":
            st["ext"], st["mime"] = "mp3", "audio/mpeg"
            opts["postprocessors"] = [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }]
        else:
            st["ext"], st["mime"] = "mp4", "video/mp4"
            opts["merge_output_format"] = "mp4"

        with yt_dlp.YoutubeDL(opts) as ydl:
            data = ydl.extract_info(url, download=True)

        files = [p for p in glob.glob(os.path.join(workdir, f"*.{st['ext']}")) if os.path.isfile(p)]
        if not files:
            st["job_state"] = "skipped"
            st["error"] = f"Skipped (live stream or longer than {MAX_DURATION // 3600}h limit)."
            return
        st["file"] = max(files, key=os.path.getsize)
        st["size"] = os.path.getsize(st["file"])
        st["title"] = (data or {}).get("title") or "video"
        st["job_state"] = "ready"
        st["pct"] = 100.0
    except Exception as e:  # noqa: BLE001
        log.exception("job %s failed", token)
        st["job_state"] = "error"
        st["error"] = clean_error(e)
        st["error_raw"] = ANSI.sub("", str(e))[:800]
        st["log_tail"] = [ln for ln in cap.lines[-40:] if "debug] [youtube]" not in ln or "API" in ln or "geo" in ln.lower()]
        shutil.rmtree(workdir, ignore_errors=True)
    finally:
        _slots.release()
        drop_cookie_file(ck_path)


@app.post("/api/prepare")
def prepare(req: PrepareReq):
    url = validate_url(req.url)
    if not _slots.acquire(blocking=False):
        raise HTTPException(429, "Server is busy — one file at a time on this plan. Try again shortly.")
    sweep_stale()
    ck_path = None
    try:
        ck_path = session_cookie_file(req.cookies)
    except HTTPException:
        _slots.release()
        raise
    token = uuid.uuid4().hex
    with _jobs_lock:
        _jobs[token] = {"job_state": "queued", "pct": None, "ts": time.time()}
    try:
        threading.Thread(target=_run_job, args=(token, url, req.quality, ck_path), daemon=True).start()
    except Exception:  # noqa: BLE001
        with _jobs_lock:
            _jobs.pop(token, None)
        _slots.release()
        drop_cookie_file(ck_path)
        raise HTTPException(500, "Could not start the job — try again.")
    return {"token": token}


@app.get("/api/prepare/{token}")
def job_status(token: str):
    st = _jobs.get(token)
    if not st:
        raise HTTPException(404, "Unknown or expired job token.")
    return {
        "state": st.get("job_state"),
        "pct": st.get("pct"),
        "speed": st.get("speed"),
        "eta": st.get("eta"),
        "title": st.get("title"),
        "size": st.get("size"),
        "error": st.get("error"),
        "error_raw": st.get("error_raw"),
        "log_tail": st.get("log_tail"),
    }


@app.get("/api/file/{token}")
def job_file(token: str):
    st = _jobs.get(token)
    if not st:
        raise HTTPException(404, "Unknown or expired job token.")
    if st.get("job_state") == "skipped":
        raise HTTPException(422, st.get("error") or "Video skipped.")
    if st.get("job_state") != "ready" or not st.get("file") or not os.path.exists(st["file"]):
        raise HTTPException(409, "File not ready yet.")

    path = st["file"]
    ext = st.get("ext", "mp4")
    mime = st.get("mime", "video/mp4")
    title = st.get("title", "video")
    workdir = st.get("dir") or ""

    def cleanup():
        shutil.rmtree(workdir, ignore_errors=True)
        with _jobs_lock:
            _jobs.pop(token, None)

    return FileResponse(
        path,
        media_type=mime,
        filename=safe_name(title, ext),
        background=BackgroundTask(cleanup),
    )


@app.post("/api/download")
def download(req: DownloadReq):
    """Legacy blocking download — kept for compatibility; the web app uses
    /api/prepare + /api/file so browser and proxy never time out."""
    url = validate_url(req.url)
    if not _slots.acquire(blocking=False):
        raise HTTPException(429, "Server is busy with other downloads — try again in a moment.")
    sweep_stale()
    workdir = tempfile.mkdtemp(prefix="ytss_", dir=TMP_ROOT)
    ck_path = None

    def cleanup():
        shutil.rmtree(workdir, ignore_errors=True)
        drop_cookie_file(ck_path)

    try:
        ck_path = session_cookie_file(req.cookies)
        opts = base_opts(ck_path) | {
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
