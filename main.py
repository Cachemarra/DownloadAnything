"""
Download Anything – FastAPI Backend
====================================
Endpoints:
  POST /api/info                      – fetch video metadata via yt-dlp
  GET  /api/progress/{task_id}        – SSE progress stream & background download trigger
  GET  /api/file/{task_id}            – instant file delivery after 100% completion
  GET  /                              – serve index.html
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import mimetypes
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
import uuid
from contextlib import asynccontextmanager
from typing import AsyncIterator

import yt_dlp
from fastapi import BackgroundTasks, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

import editor

# ---------------------------------------------------------------------------
# Configuration & Paths
# ---------------------------------------------------------------------------
if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
    BASE_DIR = pathlib.Path(sys._MEIPASS)
else:
    BASE_DIR = pathlib.Path(__file__).parent.resolve()

DOWNLOAD_DIR = pathlib.Path(tempfile.gettempdir()) / "download_anything"
DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
try:
    DOWNLOAD_DIR.chmod(0o700)
except OSError:
    pass

LIBRARY_DIR = pathlib.Path.home() / "Downloads" / "DownloadAnything"
EDITED_DIR = LIBRARY_DIR / "Edited"
LIBRARY_DIR.mkdir(parents=True, exist_ok=True)
EDITED_DIR.mkdir(parents=True, exist_ok=True)

STATIC_DIR = BASE_DIR / "static"
STATIC_DIR.mkdir(parents=True, exist_ok=True)
TEMPLATES_DIR = BASE_DIR / "templates"

# Shared in-memory task registries
task_progress: dict[str, dict] = {}
editor_jobs: dict[str, dict] = {}

# Node.js runtime configuration for yt-dlp JS challenges
NODE_PATH = shutil.which("node")
JS_RUNTIMES_OPT = {"js_runtimes": {"node": {"path": NODE_PATH}}} if NODE_PATH else {}

# FFmpeg discovery and configuration
def _find_ffmpeg() -> str | None:
    exe_name = "ffmpeg.exe" if sys.platform.startswith("win") else "ffmpeg"
    bundled_bin = BASE_DIR / "bin" / exe_name
    if bundled_bin.is_file() and os.access(bundled_bin, os.X_OK):
        return str(bundled_bin.parent)

    local_bin = pathlib.Path(__file__).parent.resolve() / "bin" / exe_name
    if local_bin.is_file() and os.access(local_bin, os.X_OK):
        return str(local_bin.parent)

    sys_ffmpeg = shutil.which("ffmpeg")
    if sys_ffmpeg:
        return str(pathlib.Path(sys_ffmpeg).parent)

    return None

FFMPEG_DIR = _find_ffmpeg()
if FFMPEG_DIR and FFMPEG_DIR not in os.environ.get("PATH", ""):
    os.environ["PATH"] = FFMPEG_DIR + os.pathsep + os.environ.get("PATH", "")

FFMPEG_OPT = {"ffmpeg_location": FFMPEG_DIR} if FFMPEG_DIR else {}


# ---------------------------------------------------------------------------
# Lifespan
# ---------------------------------------------------------------------------

@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
    LIBRARY_DIR.mkdir(parents=True, exist_ok=True)
    EDITED_DIR.mkdir(parents=True, exist_ok=True)
    for f in DOWNLOAD_DIR.iterdir():
        try:
            f.unlink()
        except Exception:
            pass
    yield
    for f in DOWNLOAD_DIR.iterdir():
        try:
            f.unlink()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------
__version__ = "2.0.0"

app = FastAPI(title="Download Anything", version=__version__, lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


# ---------------------------------------------------------------------------
# Pydantic models
# ---------------------------------------------------------------------------

class InfoRequest(BaseModel):
    url: str


class EditSegment(BaseModel):
    start: float = Field(..., ge=0.0)
    end: float = Field(..., gt=0.0)
    label: str | None = None


class EditRequest(BaseModel):
    file: str
    segments: list[EditSegment] = Field(default_factory=list)
    resolution: int | None = None
    fps: float | None = None
    speed: float = 1.0
    audio_only: bool = False
    audio_format: str = "mp3"


class RevealRequest(BaseModel):
    rel_path: str | None = None
    folder: str | None = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_TASK_ID_RE = re.compile(r"^[a-zA-Z0-9_-]+$")


def _validate_task_id(task_id: str) -> str:
    """Validate and sanitise task_id to prevent path traversal."""
    if not task_id or not _TASK_ID_RE.match(task_id) or len(task_id) > 64:
        raise HTTPException(status_code=400, detail="Invalid task ID.")
    return task_id.replace("-", "")[:16]


def _clean_error_message(raw_msg: str) -> str:
    clean = re.sub(r"\x1b\[[0-9;]*[mGKB]", "", raw_msg)
    clean = re.sub(r"^ERROR:\s*", "", clean, flags=re.IGNORECASE)
    clean = re.sub(r"\[youtube\]\s*", "", clean, flags=re.IGNORECASE)
    return clean.strip()


def _clean_filename(name: str | None, ext: str) -> tuple[str, str]:
    """
    Returns (ascii_filename, quoted_utf8_filename) for HTTP Content-Disposition headers.
    RFC 6266 / RFC 5987 compliant. Guarantees 100% latin-1 header safety in Starlette/Uvicorn.
    """
    if not name:
        return f"download.{ext}", f"download.{ext}"
    
    clean = re.sub(r'[\\/*?:\x22<>|\r\n\t]', "", name)
    clean = re.sub(r"\s+", " ", clean).strip()
    if not clean:
        clean = "download"
    utf8_filename = f"{clean}.{ext}"

    ascii_clean = re.sub(r"[^\x20-\x7E]", "", clean).strip()
    if not ascii_clean:
        ascii_clean = "download"
    ascii_filename = f"{ascii_clean}.{ext}"

    quoted_utf8 = urllib.parse.quote(utf8_filename)
    return ascii_filename, quoted_utf8


def _make_progress_hook(task_id: str):
    """
    Track download progress.
    done=True is set ONLY after yt_dlp.download() fully returns.
    """
    segment_count = [0]

    def hook(d: dict) -> None:
        status = d.get("status")
        state = task_progress.get(task_id)
        if state is None:
            return

        if status == "downloading":
            downloaded = d.get("downloaded_bytes", 0) or 0
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            if total > 0:
                raw_pct = int(downloaded / total * 100)
                if segment_count[0] == 0:
                    pct = int(raw_pct * 0.50)
                elif segment_count[0] == 1:
                    pct = 50 + int(raw_pct * 0.45)
                else:
                    pct = 95 + int(raw_pct * 0.04)
                state["progress"] = min(pct, 99)

        elif status == "finished":
            segment_count[0] += 1
            if segment_count[0] == 1:
                state["progress"] = 50
            elif segment_count[0] >= 2:
                state["progress"] = 95

    return hook


def _ydl_opts_for_quality(quality: str, task_id: str, output_template: str) -> dict:
    common = {
        "outtmpl": output_template,
        "progress_hooks": [_make_progress_hook(task_id)],
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        **JS_RUNTIMES_OPT,
        **FFMPEG_OPT,
    }

    if quality == "mp3":
        return {
            **common,
            "format": "bestaudio/best",
            "postprocessors": [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "320",
                }
            ],
        }

    match = re.match(r"^(\d+)p$", quality)
    if match:
        h = int(match.group(1))
        return {
            **common,
            "format": f"bestvideo[height<={h}][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<={h}]+bestaudio/best[height<={h}]/best",
            "merge_output_format": "mp4",
        }

    return {
        **common,
        "format": "bestvideo+bestaudio/best",
        "merge_output_format": "mp4",
    }


def _estimated_filesize(info: dict, quality: str) -> int:
    duration = info.get("duration") or 0
    if quality == "mp3":
        return int(duration * 320 * 1000 / 8)

    match = re.match(r"^(\d+)p$", quality)
    if match:
        target_h = int(match.group(1))
        formats = info.get("formats") or []
        best = None
        for f in formats:
            h = f.get("height") or 0
            if h <= target_h and f.get("filesize"):
                if best is None or h > (best.get("height") or 0):
                    best = f
        if best and best.get("filesize"):
            return best["filesize"]

        bitrate_mbps = {2160: 15.0, 1440: 8.0, 1080: 4.5, 720: 2.5, 480: 1.2, 360: 0.7, 240: 0.4, 144: 0.2}
        mbps = bitrate_mbps.get(target_h, 2.0)
        return int(duration * mbps * 1_000_000 / 8)

    return 0


def _extract_available_formats(info: dict) -> list[dict]:
    formats_list = info.get("formats") or []
    detected_heights: set[int] = set()

    for f in formats_list:
        h = f.get("height")
        vcodec = f.get("vcodec", "none")
        if h and isinstance(h, int) and h >= 144 and vcodec != "none":
            detected_heights.add(h)

    sorted_heights = sorted(detected_heights, reverse=True)
    if not sorted_heights:
        sorted_heights = [1080, 720, 480, 360]

    formats = []
    for h in sorted_heights:
        if h >= 2160:
            quality_tag = "4K Ultra HD"
        elif h >= 1440:
            quality_tag = "2K QHD"
        elif h >= 1080:
            quality_tag = "Full HD"
        elif h >= 720:
            quality_tag = "HD Quality"
        elif h >= 480:
            quality_tag = "Standard Quality"
        else:
            quality_tag = "Standard"

        formats.append({
            "id": f"{h}p",
            "label": "MP4 Video",
            "sublabel": f"{h}p • {quality_tag}",
            "ext": "mp4",
            "filesize": _estimated_filesize(info, f"{h}p"),
        })

    formats.append({
        "id": "mp3",
        "label": "MP3 Audio",
        "sublabel": "320kbps • High Quality",
        "ext": "mp3",
        "filesize": _estimated_filesize(info, "mp3"),
    })

    return formats


def _extract_preview_info(info: dict, url: str) -> dict:
    extractor = (info.get("extractor") or "").lower()
    video_id = info.get("id") or ""
    is_youtube = "youtube" in extractor or "youtube.com" in url or "youtu.be" in url
    embed_url = None
    if is_youtube and video_id:
        embed_url = f"https://www.youtube-nocookie.com/embed/{video_id}?autoplay=1&rel=0"
    elif info.get("embed_url"):
        embed_url = info.get("embed_url")

    preview_url = None
    formats = info.get("formats") or []
    best_combined = None
    for f in formats:
        if f.get("vcodec") != "none" and f.get("acodec") != "none" and f.get("url"):
            if best_combined is None or (f.get("height") or 0) > (best_combined.get("height") or 0):
                best_combined = f
    if best_combined:
        preview_url = best_combined.get("url")
    elif info.get("url"):
        preview_url = info.get("url")

    return {
        "preview_url": preview_url,
        "embed_url": embed_url,
        "is_youtube": is_youtube,
    }


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.get("/", response_class=HTMLResponse)
async def serve_index():
    html_path = TEMPLATES_DIR / "index.html"
    return HTMLResponse(content=html_path.read_text(encoding="utf-8"))


@app.get("/privacy-policy", response_class=HTMLResponse)
async def serve_privacy_policy():
    html_path = TEMPLATES_DIR / "privacy_policy.html"
    return HTMLResponse(content=html_path.read_text(encoding="utf-8"))


@app.get("/about", response_class=HTMLResponse)
async def serve_about():
    html_path = TEMPLATES_DIR / "about.html"
    return HTMLResponse(content=html_path.read_text(encoding="utf-8"))


@app.get("/favicon.ico")
async def favicon():
    icon_path = STATIC_DIR / "logo_icon.png"
    return FileResponse(icon_path, media_type="image/png")


@app.post("/api/heartbeat")
async def heartbeat():
    return {"status": "alive"}


@app.post("/api/info")
async def get_info(body: InfoRequest):
    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": False,
        "noplaylist": True,
        "skip_download": True,
        **JS_RUNTIMES_OPT,
        **FFMPEG_OPT,
    }
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(body.url, download=False)
    except yt_dlp.utils.DownloadError as exc:
        raise HTTPException(status_code=400, detail=_clean_error_message(str(exc))) from exc
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Could not fetch info: {exc}") from exc

    if not info:
        raise HTTPException(status_code=400, detail="No information returned for this URL.")

    preview_data = _extract_preview_info(info, body.url)

    return {
        "title": info.get("title") or "Unknown Title",
        "thumbnail": info.get("thumbnail") or "",
        "duration": int(info.get("duration") or 0),
        "author": info.get("uploader") or info.get("channel") or info.get("creator") or "Unknown",
        "formats": _extract_available_formats(info),
        "preview_url": preview_data["preview_url"],
        "embed_url": preview_data["embed_url"],
        "is_youtube": preview_data["is_youtube"],
    }


@app.get("/api/progress/{task_id}")
async def progress_stream(
    task_id: str,
    request: Request,
    url: str = Query(None),
    quality: str = Query(None),
    title: str = Query(None),
):
    """
    SSE endpoint. Starts the yt-dlp download in a thread executor, then streams
    progress events. Sends done=true ONLY after yt_dlp.download() fully returns.
    """
    safe_task = _validate_task_id(task_id)
    task_progress[task_id] = {
        "progress": 0,
        "done": False,
        "error": None,
        "started": False,
        "library_file": None,
    }

    if url and quality:
        task_progress[task_id]["started"] = True
        output_template = str(DOWNLOAD_DIR / f"{safe_task}.%(ext)s")
        opts = _ydl_opts_for_quality(quality, task_id, output_template)

        def _run_bg_download():
            try:
                info_title = title
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(url, download=True)
                    if not info_title and isinstance(info, dict):
                        info_title = info.get("title")

                # Persist a copy into LIBRARY_DIR so downloads are immediately usable in the Editor
                candidates = [
                    c for c in DOWNLOAD_DIR.glob(f"{safe_task}.*")
                    if c.is_file() and c.resolve().is_relative_to(DOWNLOAD_DIR.resolve())
                ]
                library_rel = None
                if candidates:
                    src = candidates[0]
                    ext = src.suffix.lstrip(".") or "mp4"
                    stem = editor.sanitize_stem(info_title or src.stem, fallback="download")
                    dest = editor.unique_output_path(LIBRARY_DIR, stem, ext)
                    shutil.copy2(src, dest)
                    library_rel = dest.name

                if task_id in task_progress:
                    task_progress[task_id]["library_file"] = library_rel
                    task_progress[task_id]["progress"] = 100
                    task_progress[task_id]["done"] = True
            except yt_dlp.utils.DownloadError as exc:
                err = _clean_error_message(str(exc))
                if task_id in task_progress:
                    task_progress[task_id]["error"] = err
                    task_progress[task_id]["done"] = True
            except Exception as exc:
                err = _clean_error_message(str(exc))
                if task_id in task_progress:
                    task_progress[task_id]["error"] = err
                    task_progress[task_id]["done"] = True

        asyncio.get_event_loop().run_in_executor(None, _run_bg_download)

    async def event_generator():
        last_pct = -1
        timeout = 600
        start = time.monotonic()

        while True:
            if await request.is_disconnected():
                break

            state = task_progress.get(task_id)
            if state is None:
                await asyncio.sleep(0.3)
                if time.monotonic() - start > 5:
                    break
                continue

            pct = state.get("progress", 0)
            is_done = state.get("done", False)
            err = state.get("error")

            if err:
                yield f"data: {json.dumps({'progress': 0, 'error': err})}\n\n"
                break

            if is_done:
                payload = {
                    "progress": 100,
                    "done": True,
                    "task_id": task_id,
                    "library_file": state.get("library_file"),
                }
                yield f"data: {json.dumps(payload)}\n\n"
                break

            if pct != last_pct:
                last_pct = pct
                yield f"data: {json.dumps({'progress': pct, 'done': False})}\n\n"

            if not state.get("started"):
                break

            if time.monotonic() - start > timeout:
                break

            await asyncio.sleep(0.3)

        task_progress.pop(task_id, None)

    from starlette.responses import StreamingResponse
    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


def _json_str(s: str) -> str:
    return json.dumps(s)


@app.get("/api/file/{task_id}")
async def deliver_file(
    task_id: str,
    background_tasks: BackgroundTasks,
    title: str = Query(None),
):
    """
    Deliver the downloaded file. Called by the frontend only after receiving done=true.
    Content-Disposition headers are strictly latin-1 encoded for Starlette safety.
    """
    safe_task = _validate_task_id(task_id)
    candidates = list(DOWNLOAD_DIR.glob(f"{safe_task}.*"))

    # Ensure all candidates are strictly inside DOWNLOAD_DIR
    candidates = [
        c for c in candidates
        if c.resolve().is_relative_to(DOWNLOAD_DIR.resolve())
    ]

    if not candidates:
        raise HTTPException(
            status_code=404,
            detail="File not found. It may have already been downloaded or expired."
        )

    file_path = candidates[0]
    actual_ext = file_path.suffix.lstrip(".")
    ascii_filename, quoted_utf8 = _clean_filename(title, actual_ext)

    def _cleanup():
        try:
            if file_path.exists():
                file_path.unlink()
        except Exception:
            pass

    background_tasks.add_task(_cleanup)

    return FileResponse(
        path=str(file_path),
        media_type="application/octet-stream",
        background=background_tasks,
        headers={
            "Content-Disposition": f"attachment; filename=\"{ascii_filename}\"; filename*=utf-8''{quoted_utf8}",
        },
    )


def _resolve_library_file(rel_path: str) -> pathlib.Path:
    try:
        target = editor.safe_resolve_in_dir(LIBRARY_DIR, rel_path)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not target.is_file():
        raise HTTPException(status_code=404, detail="Archivo no encontrado en la biblioteca.")
    return target


@app.get("/api/library")
async def list_library():
    """List downloaded and edited media files inside LIBRARY_DIR."""
    LIBRARY_DIR.mkdir(parents=True, exist_ok=True)
    EDITED_DIR.mkdir(parents=True, exist_ok=True)
    lib_resolved = LIBRARY_DIR.resolve()
    items = []

    for folder_name, folder_path in (("downloads", LIBRARY_DIR), ("edited", EDITED_DIR)):
        if not folder_path.exists():
            continue
        for entry in folder_path.iterdir():
            if not entry.is_file():
                continue
            ext = entry.suffix.lower()
            if ext not in editor.MEDIA_EXTENSIONS:
                continue
            stat = entry.stat()
            rel_path = entry.resolve().relative_to(lib_resolved).as_posix()
            items.append({
                "rel_path": rel_path,
                "filename": entry.name,
                "folder": folder_name,
                "ext": ext.lstrip("."),
                "is_video": ext in editor.VIDEO_EXTENSIONS,
                "size_bytes": stat.st_size,
                "modified_at": stat.st_mtime,
            })

    items.sort(key=lambda x: x["modified_at"], reverse=True)
    return {
        "library_dir": str(LIBRARY_DIR),
        "edited_dir": str(EDITED_DIR),
        "items": items,
    }


@app.get("/api/library/stream/{rel_path:path}")
async def stream_library_file(rel_path: str, download: bool = Query(False)):
    """Stream or download a file from LIBRARY_DIR (supports HTTP Range for <video> scrubbing)."""
    file_path = _resolve_library_file(rel_path)
    media_type, _ = mimetypes.guess_type(str(file_path))
    if not media_type:
        media_type = "application/octet-stream"

    headers = {}
    if download:
        ascii_name, quoted_utf8 = _clean_filename(file_path.stem, file_path.suffix.lstrip("."))
        headers["Content-Disposition"] = f"attachment; filename=\"{ascii_name}\"; filename*=utf-8''{quoted_utf8}"

    return FileResponse(path=str(file_path), media_type=media_type, headers=headers)


def _thumb_path(file_path: pathlib.Path) -> pathlib.Path:
    stat = file_path.stat()
    key = hashlib.sha256(f"{file_path}|{stat.st_mtime_ns}|{stat.st_size}".encode()).hexdigest()
    return DOWNLOAD_DIR / "thumbs" / f"{key}.png"


@app.get("/api/library/thumb/{rel_path:path}")
def library_thumb(rel_path: str):
    """Return a cached preview image, generating it on first request (sync: runs in a worker thread)."""
    file_path = _resolve_library_file(rel_path)
    if file_path.suffix.lower() not in editor.MEDIA_EXTENSIONS:
        raise HTTPException(status_code=404, detail="Vista previa no disponible.")
    thumb = _thumb_path(file_path)
    if not thumb.is_file():
        thumb.parent.mkdir(parents=True, exist_ok=True)
        # Written aside and renamed so a parallel request never serves half an image.
        partial = thumb.with_name(f"{uuid.uuid4().hex}.png")
        try:
            editor.make_thumbnail(file_path, partial, ffmpeg_dir=FFMPEG_DIR)
            partial.replace(thumb)
        except Exception as exc:
            partial.unlink(missing_ok=True)
            raise HTTPException(status_code=404, detail="Vista previa no disponible.") from exc
    return FileResponse(path=str(thumb), headers={"Cache-Control": "no-cache"})


@app.delete("/api/library/{rel_path:path}")
async def delete_library_file(rel_path: str):
    """Delete a file inside LIBRARY_DIR."""
    file_path = _resolve_library_file(rel_path)
    thumb = _thumb_path(file_path)
    try:
        file_path.unlink()
        thumb.unlink(missing_ok=True)
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Could not delete file: {exc}") from exc
    return {"deleted": rel_path}


@app.get("/api/editor/probe")
async def editor_probe(file: str = Query(...)):
    """Return technical metadata (duration, dimensions, fps, audio) for a library file."""
    file_path = _resolve_library_file(file)
    try:
        meta = editor.probe_media(file_path, ffmpeg_dir=FFMPEG_DIR)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"No se pudo analizar el archivo: {exc}") from exc
    return {"file": file, "filename": file_path.name, **meta}


@app.post("/api/editor/import-url")
async def editor_import_url(body: InfoRequest):
    """Start downloading a video from URL into LIBRARY_DIR for immediate editing."""
    url = body.url.strip()
    if not url:
        raise HTTPException(status_code=400, detail="URL vacía.")

    task_id = f"edimp-{uuid.uuid4().hex[:12]}"
    task_progress[task_id] = {
        "progress": 0,
        "done": False,
        "error": None,
        "status": "Iniciando descarga...",
        "rel_path": None,
        "filename": None,
        "probe": None,
    }

    safe_task = _validate_task_id(task_id)
    output_template = str(DOWNLOAD_DIR / f"{safe_task}.%(ext)s")
    opts = _ydl_opts_for_quality("best", task_id, output_template)

    def _run_import():
        try:
            task_progress[task_id]["status"] = "Descargando video..."
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=True)

            candidates = [
                c for c in DOWNLOAD_DIR.glob(f"{safe_task}.*")
                if c.is_file() and c.resolve().is_relative_to(DOWNLOAD_DIR.resolve())
            ]
            if not candidates:
                raise RuntimeError("No se generó el archivo descargado.")

            src = candidates[0]
            ext = src.suffix.lstrip(".") or "mp4"
            raw_title = info.get("title") if isinstance(info, dict) else src.stem
            dest = editor.unique_output_path(LIBRARY_DIR, editor.sanitize_stem(raw_title), ext)
            shutil.move(str(src), str(dest))

            meta = editor.probe_media(dest, ffmpeg_dir=FFMPEG_DIR)
            if task_id in task_progress:
                task_progress[task_id].update({
                    "progress": 100,
                    "done": True,
                    "status": "Video listo en el editor",
                    "rel_path": dest.name,
                    "filename": dest.name,
                    "probe": meta,
                })
        except yt_dlp.utils.DownloadError as exc:
            if task_id in task_progress:
                task_progress[task_id]["error"] = _clean_error_message(str(exc))
                task_progress[task_id]["done"] = True
        except Exception as exc:
            if task_id in task_progress:
                task_progress[task_id]["error"] = _clean_error_message(str(exc))
                task_progress[task_id]["done"] = True

    asyncio.get_event_loop().run_in_executor(None, _run_import)
    return {"task_id": task_id}


@app.get("/api/editor/import-progress/{task_id}")
async def editor_import_progress(task_id: str, request: Request):
    """SSE stream for editor URL import progress."""
    _validate_task_id(task_id)

    async def event_generator():
        last_pct = -1
        start = time.monotonic()
        while True:
            if await request.is_disconnected():
                break
            state = task_progress.get(task_id)
            if state is None:
                break
            if state.get("error"):
                yield f"data: {json.dumps({'progress': 0, 'error': state['error']})}\n\n"
                break
            if state.get("done"):
                yield f"data: {json.dumps({'progress': 100, 'done': True, 'rel_path': state.get('rel_path'), 'filename': state.get('filename'), 'probe': state.get('probe')})}\n\n"
                break
            pct = state.get("progress", 0)
            if pct != last_pct:
                last_pct = pct
                yield f"data: {json.dumps({'progress': pct, 'done': False, 'status': state.get('status', 'Descargando...')})}\n\n"
            if time.monotonic() - start > 600:
                break
            await asyncio.sleep(0.3)

        task_progress.pop(task_id, None)

    from starlette.responses import StreamingResponse
    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"},
    )


@app.post("/api/editor/process")
async def editor_process(body: EditRequest):
    """Validate edit options and launch background FFmpeg job."""
    input_path = _resolve_library_file(body.file)

    if body.speed < 0.25 or body.speed > 8.0:
        raise HTTPException(status_code=400, detail="La velocidad debe estar entre 0.25x y 8x.")
    if body.fps is not None and (body.fps < 1 or body.fps > 60):
        raise HTTPException(status_code=400, detail="Los FPS deben estar entre 1 y 60.")
    if body.resolution is not None and body.resolution not in {240, 360, 480, 720, 1080}:
        raise HTTPException(status_code=400, detail="Resolución no soportada (usa 240, 360, 480, 720 u 1080).")
    if body.audio_format.lower() not in {"mp3", "m4a", "wav"}:
        raise HTTPException(status_code=400, detail="Formato de audio no soportado (mp3, m4a, wav).")

    segments_dicts: list[dict] = []
    for seg in body.segments:
        if seg.end <= seg.start:
            raise HTTPException(status_code=400, detail="El fin de cada corte debe ser mayor que el inicio.")
        segments_dicts.append({"start": seg.start, "end": seg.end, "label": seg.label})

    job_id = f"edjob-{uuid.uuid4().hex[:12]}"
    editor_jobs[job_id] = {
        "progress": 0,
        "status": "Preparando FFmpeg...",
        "done": False,
        "error": None,
        "outputs": [],
    }

    def _on_progress(pct: int, current_idx: int, total: int, status: str) -> None:
        job = editor_jobs.get(job_id)
        if job is not None:
            job["progress"] = pct
            job["status"] = status

    def _run_job() -> None:
        try:
            outputs = editor.run_edit_job(
                input_path,
                EDITED_DIR,
                LIBRARY_DIR,
                ffmpeg_dir=FFMPEG_DIR,
                segments=segments_dicts,
                resolution=body.resolution,
                fps=body.fps,
                speed=body.speed,
                audio_only=body.audio_only,
                audio_format=body.audio_format,
                progress_cb=_on_progress,
            )
            if job_id in editor_jobs:
                editor_jobs[job_id]["outputs"] = outputs
                editor_jobs[job_id]["progress"] = 100
                editor_jobs[job_id]["status"] = "¡Completado!"
                editor_jobs[job_id]["done"] = True
        except Exception as exc:
            if job_id in editor_jobs:
                editor_jobs[job_id]["error"] = str(exc)
                editor_jobs[job_id]["done"] = True

    asyncio.get_event_loop().run_in_executor(None, _run_job)
    return {"job_id": job_id}


@app.get("/api/editor/progress/{job_id}")
async def editor_progress_stream(job_id: str, request: Request):
    """SSE stream for FFmpeg editor job progress."""
    _validate_task_id(job_id)

    async def event_generator():
        last_key = None
        start = time.monotonic()
        while True:
            if await request.is_disconnected():
                break
            job = editor_jobs.get(job_id)
            if job is None:
                break
            if job.get("error"):
                yield f"data: {json.dumps({'progress': 0, 'done': True, 'error': job['error']})}\n\n"
                break
            if job.get("done"):
                yield f"data: {json.dumps({'progress': 100, 'done': True, 'status': job.get('status', '¡Completado!'), 'outputs': job.get('outputs', [])})}\n\n"
                break

            key = (job.get("progress", 0), job.get("status", ""))
            if key != last_key:
                last_key = key
                yield f"data: {json.dumps({'progress': key[0], 'done': False, 'status': key[1]})}\n\n"
            if time.monotonic() - start > 1800:
                break
            await asyncio.sleep(0.25)

        editor_jobs.pop(job_id, None)

    from starlette.responses import StreamingResponse
    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"},
    )


@app.post("/api/system/reveal")
async def reveal_in_finder(body: RevealRequest):
    """Reveal a file or open the library folder in macOS Finder (or OS file manager)."""
    if body.rel_path:
        target = _resolve_library_file(body.rel_path)
        is_file = True
    elif body.folder == "edited":
        EDITED_DIR.mkdir(parents=True, exist_ok=True)
        target = EDITED_DIR
        is_file = False
    else:
        LIBRARY_DIR.mkdir(parents=True, exist_ok=True)
        target = LIBRARY_DIR
        is_file = False

    if sys.platform == "darwin":
        args = ["open", "-R", str(target)] if is_file else ["open", str(target)]
        subprocess.Popen(args)
    elif sys.platform.startswith("win"):
        if is_file:
            subprocess.Popen(["explorer", "/select,", str(target)])
        else:
            os.startfile(str(target))  # type: ignore[attr-defined]
    else:
        open_target = target.parent if is_file else target
        subprocess.Popen(["xdg-open", str(open_target)])

    return {"opened": str(target)}


def main():
    import argparse
    import multiprocessing
    import socket
    import threading
    import webbrowser
    import uvicorn

    multiprocessing.freeze_support()

    parser = argparse.ArgumentParser(description=f"Download Anything v{__version__} — Fast Media Downloader & Editor")
    parser.add_argument("--host", default="127.0.0.1", help="Host address to bind (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8000, help="Port to bind (default: 8000)")
    parser.add_argument("--no-browser", action="store_true", help="Do not automatically open UI window or browser")
    parser.add_argument("--browser", action="store_true", help="Open in default web browser instead of native window")
    args = parser.parse_args()

    port = args.port

    def is_port_available(h: str, p: int) -> bool:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.5)
            return s.connect_ex((h, p)) != 0

    if not is_port_available(args.host, port):
        for candidate in range(8001, 8050):
            if is_port_available(args.host, candidate):
                port = candidate
                break

    if sys.stdout and hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    if sys.stderr and hasattr(sys.stderr, "reconfigure"):
        try:
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    url = f"http://{args.host}:{port}"
    print("=" * 65)
    print(f"  Download Anything v{__version__}")
    print("=" * 65)
    print(f"  Running locally at: {url}")
    if FFMPEG_DIR:
        print(f"  FFmpeg engine     : {FFMPEG_DIR}")
    else:
        print("  FFmpeg engine     : system PATH / fallback")
    print(f"  Library dir       : {LIBRARY_DIR}")
    print(f"  Temp download dir : {DOWNLOAD_DIR}")
    print("  Press Ctrl+C to stop the application.")
    print("=" * 65)

    use_native_window = sys.platform == "darwin" and not args.no_browser and not args.browser

    if use_native_window:
        try:
            import webview

            config = uvicorn.Config(app, host=args.host, port=port, log_level="info")
            server = uvicorn.Server(config)
            server_thread = threading.Thread(target=server.run, daemon=True)
            server_thread.start()

            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline and is_port_available(args.host, port):
                time.sleep(0.05)

            webview.create_window(
                "Download Anything",
                url,
                width=1180,
                height=820,
                min_size=(860, 640),
            )
            webview.start()
            server.should_exit = True
            server_thread.join(timeout=3.0)
            return
        except Exception as exc:
            print(f"[!] Native WebView unavailable ({exc}), falling back to browser.")

    if not args.no_browser:
        def _open_browser():
            time.sleep(1.0)
            try:
                webbrowser.open(url)
            except Exception:
                pass

        threading.Thread(target=_open_browser, daemon=True).start()

    uvicorn.run(app, host=args.host, port=port, log_level="info")


if __name__ == "__main__":
    main()
