"""Clip: paste a short/reel URL, get back an iPhone-friendly H.264 MP4."""

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
import unicodedata
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

import yt_dlp
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

log = logging.getLogger("clip")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

WORK_DIR = Path(os.environ.get("CLIP_WORK_DIR", "/tmp/clip"))
MAX_AGE_SECONDS = int(os.environ.get("CLIP_MAX_AGE_SECONDS", "3600"))
MAX_DURATION_SECONDS = int(os.environ.get("CLIP_MAX_DURATION_SECONDS", "900"))
MAX_HEIGHT = int(os.environ.get("CLIP_MAX_HEIGHT", "1080"))
CRF = os.environ.get("CLIP_CRF", "26")
PRESET = os.environ.get("CLIP_PRESET", "medium")
COOKIES_FILE = os.environ.get("CLIP_COOKIES_FILE", "/config/cookies.txt")
WORKERS = int(os.environ.get("CLIP_WORKERS", "2"))

WORK_DIR.mkdir(parents=True, exist_ok=True)
STATIC_DIR = Path(__file__).parent / "static"


@dataclass
class Job:
    id: str
    url: str
    status: str = "queued"  # queued | downloading | converting | done | error
    progress: float = 0.0  # 0..1 within the current stage
    message: str = ""
    title: str = ""
    filename: str = ""
    size: int = 0
    original_size: int = 0
    duration: float = 0.0
    source_codec: str = ""
    created: float = field(default_factory=time.time)

    @property
    def dir(self) -> Path:
        return WORK_DIR / self.id

    def public(self) -> dict:
        return {
            "id": self.id,
            "status": self.status,
            "progress": round(self.progress, 3),
            "message": self.message,
            "title": self.title,
            "filename": self.filename,
            "size": self.size,
            "original_size": self.original_size,
            "duration": self.duration,
            "source_codec": self.source_codec,
        }


jobs: dict[str, Job] = {}
jobs_lock = threading.Lock()
executor = ThreadPoolExecutor(max_workers=WORKERS)


# ---------------------------------------------------------------- helpers


def safe_name(title: str) -> str:
    """Plain-ASCII filename: letters, digits, '-' and '_'; spaces become underscores."""
    # Fold accents to their base letter (é -> e) before dropping everything non-ASCII (emoji etc.).
    name = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode()
    name = re.sub(r"[/\\|:]+", " ", name)  # separators become word breaks
    name = re.sub(r"[^A-Za-z0-9\s_-]", "", name)
    name = re.sub(r"\s+", "_", name.strip())
    name = re.sub(r"_{2,}", "_", name)[:60].strip("_-")
    return name or "clip"


def ffprobe(path: Path) -> dict:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)],
        capture_output=True, text=True, check=True,
    ).stdout
    return json.loads(out)


def stream_info(probe: dict):
    v = next((s for s in probe.get("streams", []) if s.get("codec_type") == "video"), None)
    a = next((s for s in probe.get("streams", []) if s.get("codec_type") == "audio"), None)
    return v, a


def iphone_ready(v: dict | None, a: dict | None) -> bool:
    """True if the streams can be remuxed into an MP4 the Photos app accepts as-is."""
    if not v or v.get("codec_name") != "h264" or v.get("pix_fmt") not in ("yuv420p", "yuvj420p"):
        return False
    if a and a.get("codec_name") != "aac":
        return False
    return True


# ---------------------------------------------------------------- pipeline


def download(job: Job) -> Path:
    job.status = "downloading"
    job.progress = 0.0

    def hook(d):
        if d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate")
            if total:
                job.progress = min(d.get("downloaded_bytes", 0) / total, 1.0)

    opts = {
        "outtmpl": str(job.dir / "source.%(ext)s"),
        # Prefer H.264/AAC (may let us skip re-encoding), capped at MAX_HEIGHT, else best available.
        "format": (
            f"bv*[vcodec^=avc1][height<={MAX_HEIGHT}]+ba[acodec^=mp4a]/"
            f"b[vcodec^=avc1][height<={MAX_HEIGHT}]/"
            f"bv*[height<={MAX_HEIGHT}]+ba/b[height<={MAX_HEIGHT}]/bv*+ba/b"
        ),
        "merge_output_format": "mkv",
        "noplaylist": True,
        "playlist_items": "1",
        "quiet": True,
        "no_warnings": True,
        "progress_hooks": [hook],
        "retries": 3,
        "match_filter": yt_dlp.utils.match_filter_func(f"duration <=? {MAX_DURATION_SECONDS}"),
    }
    if COOKIES_FILE and Path(COOKIES_FILE).is_file():
        # yt-dlp rewrites the cookie jar on exit; give it a private copy.
        tmp_cookies = job.dir / "cookies.txt"
        shutil.copy(COOKIES_FILE, tmp_cookies)
        opts["cookiefile"] = str(tmp_cookies)

    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(job.url, download=True)
        if info is None:
            raise RuntimeError("Video is longer than the allowed limit." if MAX_DURATION_SECONDS else "Nothing to download.")
        if info.get("_type") == "playlist" and info.get("entries"):
            info = info["entries"][0]
        job.title = info.get("title") or info.get("description", "")[:60] or "clip"

    files = [p for p in job.dir.glob("source.*") if p.suffix not in (".part", ".ytdl", ".txt")]
    if not files:
        raise RuntimeError("Download finished but no video file was found.")
    return max(files, key=lambda p: p.stat().st_size)


def convert(job: Job, src: Path) -> Path:
    job.status = "converting"
    job.progress = 0.0
    probe = ffprobe(src)
    v, a = stream_info(probe)
    if not v:
        raise RuntimeError("That link doesn't contain a video stream.")

    job.duration = float(probe.get("format", {}).get("duration") or 0)
    job.source_codec = f"{v.get('codec_name')}/{a.get('codec_name') if a else 'no audio'}"
    job.original_size = src.stat().st_size
    out = job.dir / f"{safe_name(job.title)}.mp4"

    width, height = int(v.get("width") or 0), int(v.get("height") or 0)
    # Scale so the *short* side is at most MAX_HEIGHT (handles vertical video), keep even dims.
    vf = (
        f"scale='if(gt(iw,ih),-2,min({MAX_HEIGHT},iw))':'if(gt(iw,ih),min({MAX_HEIGHT},ih),-2)',"
        "format=yuv420p"
    )
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-nostats",
        "-progress", "pipe:1", "-i", str(src),
        "-map", "0:v:0", "-map", "0:a:0?",
        "-vf", vf,
        "-c:v", "libx264", "-preset", PRESET, "-crf", CRF,
        "-profile:v", "high", "-level:v", "4.1",
        "-maxrate", "6M", "-bufsize", "12M",
        "-c:a", "aac", "-b:a", "128k", "-ac", "2",
        "-movflags", "+faststart", "-tag:v", "avc1",
        "-map_metadata", "-1",
        str(out),
    ]
    log.info("job %s: %s %sx%s -> transcoding", job.id, job.source_codec, width, height)
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    for line in proc.stdout:
        if line.startswith("out_time_us=") and job.duration:
            try:
                job.progress = min(int(line.split("=", 1)[1]) / 1e6 / job.duration, 1.0)
            except ValueError:
                pass
    stderr = proc.stderr.read()
    if proc.wait() != 0:
        raise RuntimeError(f"ffmpeg failed: {stderr.strip()[-300:]}")

    # If the source was already iPhone-friendly and our encode came out bigger, just remux it.
    if iphone_ready(v, a) and out.stat().st_size >= job.original_size:
        log.info("job %s: re-encode not smaller, remuxing original", job.id)
        remux = job.dir / "remux.mp4"
        subprocess.run(
            ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(src),
             "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy",
             "-movflags", "+faststart", "-tag:v", "avc1", "-map_metadata", "-1", str(remux)],
            check=True,
        )
        remux.replace(out)

    job.progress = 1.0
    return out


def run_job(job: Job):
    try:
        job.dir.mkdir(parents=True, exist_ok=True)
        src = download(job)
        out = convert(job, src)
        src.unlink(missing_ok=True)
        job.filename = out.name
        job.size = out.stat().st_size
        job.status = "done"
        log.info("job %s done: %s (%d -> %d bytes)", job.id, out.name, job.original_size, job.size)
    except Exception as e:  # noqa: BLE001
        msg = str(e)
        msg = re.sub(r"\x1b\[[0-9;]*m", "", msg).replace("ERROR: ", "")
        if "login" in msg.lower() or "cookies" in msg.lower():
            msg += " (This site may need cookies — see README.)"
        log.warning("job %s failed: %s", job.id, msg)
        job.status = "error"
        job.message = msg[:500]


def cleanup_loop():
    while True:
        cutoff = time.time() - MAX_AGE_SECONDS
        with jobs_lock:
            stale = [j for j in jobs.values() if j.created < cutoff and j.status in ("done", "error")]
            for j in stale:
                jobs.pop(j.id, None)
        for j in stale:
            shutil.rmtree(j.dir, ignore_errors=True)
        # Orphans from previous container runs.
        for d in WORK_DIR.iterdir():
            if d.is_dir() and d.name not in jobs and d.stat().st_mtime < cutoff:
                shutil.rmtree(d, ignore_errors=True)
        time.sleep(300)


# ---------------------------------------------------------------- api

app = FastAPI(title="Clip", docs_url=None, redoc_url=None)


class JobIn(BaseModel):
    url: str


URL_RE = re.compile(r"https?://\S+")


@app.on_event("startup")
async def startup():
    threading.Thread(target=cleanup_loop, daemon=True).start()


@app.get("/api/health")
def health():
    return {"ok": True, "yt_dlp": yt_dlp.version.__version__}


@app.post("/api/jobs")
async def create_job(body: JobIn):
    # Accept pasted share text like "Check this out https://..." by pulling the first URL.
    m = URL_RE.search(body.url.strip())
    if not m:
        raise HTTPException(400, "That doesn't look like a link.")
    job = Job(id=uuid.uuid4().hex[:12], url=m.group(0))
    with jobs_lock:
        jobs[job.id] = job
    asyncio.get_running_loop().run_in_executor(executor, run_job, job)
    return job.public()


@app.get("/api/jobs/{job_id}")
def get_job(job_id: str):
    job = jobs.get(job_id)
    if not job:
        raise HTTPException(404, "Job not found (it may have expired).")
    return job.public()


@app.get("/api/jobs/{job_id}/file")
def get_file(job_id: str, inline: bool = False):
    job = jobs.get(job_id)
    if not job or job.status != "done":
        raise HTTPException(404, "File not ready.")
    path = job.dir / job.filename
    if not path.is_file():
        raise HTTPException(410, "File expired.")
    return FileResponse(
        path, media_type="video/mp4", filename=job.filename,
        content_disposition_type="inline" if inline else "attachment",
        headers={"Cache-Control": "private, max-age=3600"},
    )


@app.exception_handler(HTTPException)
async def http_error(_, exc: HTTPException):
    return JSONResponse({"error": exc.detail}, status_code=exc.status_code)


app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")
