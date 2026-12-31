"""
Local FFmpeg video & audio editor engine for Download Anything.
Handles probing, safe path resolution, multi-segment trimming, resolution
scaling, FPS & speed/duration adjustments, and audio extraction.
"""

from __future__ import annotations

import json
import pathlib
import re
import shutil
import subprocess
import sys
from collections.abc import Callable


MEDIA_EXTENSIONS = {".mp4", ".mkv", ".webm", ".mov", ".m4v", ".mp3", ".m4a", ".wav"}
VIDEO_EXTENSIONS = {".mp4", ".mkv", ".webm", ".mov", ".m4v"}


def get_ffmpeg_path(ffmpeg_dir: str | None = None) -> str:
    """Return path to the ffmpeg executable."""
    exe = "ffmpeg.exe" if sys.platform.startswith("win") else "ffmpeg"
    if ffmpeg_dir:
        candidate = pathlib.Path(ffmpeg_dir) / exe
        if candidate.is_file():
            return str(candidate)
    found = shutil.which("ffmpeg")
    return found or exe


def get_ffprobe_path(ffmpeg_dir: str | None = None) -> str | None:
    """Return path to ffprobe if available, otherwise None."""
    exe = "ffprobe.exe" if sys.platform.startswith("win") else "ffprobe"
    if ffmpeg_dir:
        candidate = pathlib.Path(ffmpeg_dir) / exe
        if candidate.is_file():
            return str(candidate)
    return shutil.which("ffprobe")


def safe_resolve_in_dir(base_dir: pathlib.Path, rel_path: str) -> pathlib.Path:
    """Resolve rel_path strictly inside base_dir, rejecting traversal or absolute paths."""
    if not rel_path or not isinstance(rel_path, str):
        raise ValueError("Invalid relative file path.")
    cleaned = rel_path.strip().lstrip("/\\")
    if not cleaned:
        raise ValueError("Invalid relative file path.")

    base_resolved = base_dir.resolve()
    target = (base_resolved / cleaned).resolve()
    if target == base_resolved or not target.is_relative_to(base_resolved):
        raise ValueError("Path escapes allowed directory.")
    return target


def sanitize_stem(name: str | None, fallback: str = "video") -> str:
    """Sanitize a filename stem for macOS/cross-platform filesystem safety."""
    if not name:
        return fallback
    clean = re.sub(r'[\\/*?:"<>|\r\n\t]', "", name)
    clean = re.sub(r"\s+", " ", clean).strip(" .")
    return clean[:120] if clean else fallback


def unique_output_path(directory: pathlib.Path, stem: str, ext: str) -> pathlib.Path:
    """Return a non-colliding file path in directory for <stem>.<ext>."""
    directory.mkdir(parents=True, exist_ok=True)
    clean_stem = sanitize_stem(stem)
    clean_ext = ext.lstrip(".").lower() or "mp4"
    candidate = directory / f"{clean_stem}.{clean_ext}"
    counter = 2
    while candidate.exists():
        candidate = directory / f"{clean_stem} ({counter}).{clean_ext}"
        counter += 1
    return candidate


def _parse_fps(rate_str: str | None) -> float:
    if not rate_str or rate_str in ("0/0", "N/A"):
        return 0.0
    if "/" in rate_str:
        num, den = rate_str.split("/", 1)
        try:
            d = float(den)
            return round(float(num) / d, 2) if d > 0 else 0.0
        except ValueError:
            return 0.0
    try:
        return round(float(rate_str), 2)
    except ValueError:
        return 0.0


def probe_media(file_path: pathlib.Path, ffmpeg_dir: str | None = None) -> dict:
    """Extract duration, dimensions, fps, audio presence, codec, and byte size."""
    if not file_path.is_file():
        raise FileNotFoundError(f"Media file not found: {file_path.name}")

    size_bytes = file_path.stat().st_size
    ffprobe_bin = get_ffprobe_path(ffmpeg_dir)

    if ffprobe_bin:
        cmd = [
            ffprobe_bin,
            "-v",
            "quiet",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(file_path),
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
        if res.returncode == 0 and res.stdout.strip():
            data = json.loads(res.stdout)
            fmt = data.get("format") or {}
            streams = data.get("streams") or []
            v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
            a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)

            duration = float(fmt.get("duration") or (v_stream or a_stream or {}).get("duration") or 0.0)
            width = int(v_stream.get("width") or 0) if v_stream else 0
            height = int(v_stream.get("height") or 0) if v_stream else 0
            fps = _parse_fps(v_stream.get("avg_frame_rate") or v_stream.get("r_frame_rate")) if v_stream else 0.0
            codec = (v_stream or a_stream or {}).get("codec_name") or ""

            return {
                "duration": round(duration, 3),
                "width": width,
                "height": height,
                "fps": fps,
                "has_audio": a_stream is not None,
                "has_video": v_stream is not None,
                "size_bytes": size_bytes,
                "codec": codec,
            }

    # Fallback: parse `ffmpeg -i` stderr when ffprobe is unavailable
    ffmpeg_bin = get_ffmpeg_path(ffmpeg_dir)
    res = subprocess.run([ffmpeg_bin, "-i", str(file_path)], capture_output=True, text=True, timeout=20)
    info_text = res.stderr or ""

    duration = 0.0
    dur_m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", info_text)
    if dur_m:
        duration = int(dur_m.group(1)) * 3600 + int(dur_m.group(2)) * 60 + float(dur_m.group(3))

    width, height, fps, codec = 0, 0, 0.0, ""
    vid_m = re.search(r"Video:\s*([a-zA-Z0-9_]+).*?,\s*(\d{2,5})x(\d{2,5})", info_text)
    if vid_m:
        codec = vid_m.group(1)
        width = int(vid_m.group(2))
        height = int(vid_m.group(3))

    fps_m = re.search(r"(\d+(?:\.\d+)?)\s*fps", info_text)
    if fps_m:
        fps = round(float(fps_m.group(1)), 2)

    has_audio = bool(re.search(r"Audio:\s*", info_text))
    has_video = vid_m is not None

    return {
        "duration": round(duration, 3),
        "width": width,
        "height": height,
        "fps": fps,
        "has_audio": has_audio,
        "has_video": has_video,
        "size_bytes": size_bytes,
        "codec": codec,
    }


def atempo_chain(speed: float) -> str:
    """Build chained FFmpeg atempo filters valid for any speed in [0.25, 8.0]."""
    if speed <= 0:
        raise ValueError("Speed must be positive.")
    factors: list[float] = []
    remaining = float(speed)
    while remaining > 2.0 + 1e-6:
        factors.append(2.0)
        remaining /= 2.0
    while remaining < 0.5 - 1e-6:
        factors.append(0.5)
        remaining /= 0.5
    factors.append(round(remaining, 6))
    return ",".join(f"atempo={f:g}" for f in factors)


def build_ffmpeg_cmd(
    ffmpeg_bin: str,
    input_path: pathlib.Path,
    output_path: pathlib.Path,
    *,
    start: float | None = None,
    end: float | None = None,
    resolution: int | None = None,
    fps: float | None = None,
    speed: float = 1.0,
    audio_only: bool = False,
    audio_format: str = "mp3",
    has_audio: bool = True,
) -> list[str]:
    """Build a safe, deterministic FFmpeg command list for the requested edit options."""
    cmd: list[str] = [ffmpeg_bin]

    # Place -ss and -t as input options so slicing happens on source timestamps before setpts/atempo
    if start is not None and start > 0:
        cmd.extend(["-ss", f"{start:.3f}"])
    if end is not None:
        clip_duration = end - (start or 0.0)
        if clip_duration <= 0:
            raise ValueError("Segment end time must be greater than start time.")
        cmd.extend(["-t", f"{clip_duration:.3f}"])

    cmd.extend(["-i", str(input_path)])

    speed_changed = abs(speed - 1.0) > 1e-4

    if audio_only:
        cmd.append("-vn")
        if speed_changed:
            cmd.extend(["-af", atempo_chain(speed)])

        fmt = audio_format.lower()
        if fmt == "mp3":
            cmd.extend(["-c:a", "libmp3lame", "-b:a", "320k"])
        elif fmt == "m4a":
            cmd.extend(["-c:a", "aac", "-b:a", "256k"])
        elif fmt == "wav":
            cmd.extend(["-c:a", "pcm_s16le"])
        else:
            raise ValueError(f"Unsupported audio format: {audio_format}")
    else:
        vf_filters: list[str] = []
        if resolution:
            vf_filters.append(f"scale=-2:'min(ih,{int(resolution)})'")
        if speed_changed:
            vf_filters.append(f"setpts=PTS/{speed:.6f}")
        if fps:
            vf_filters.append(f"fps={fps:g}")

        if vf_filters:
            cmd.extend(["-vf", ",".join(vf_filters)])

        cmd.extend([
            "-c:v", "libx264",
            "-preset", "veryfast",
            "-crf", "23",
            "-pix_fmt", "yuv420p",
            "-movflags", "+faststart",
        ])

        if has_audio:
            if speed_changed:
                cmd.extend(["-af", atempo_chain(speed)])
            cmd.extend(["-c:a", "aac", "-b:a", "192k"])
        else:
            cmd.append("-an")

    cmd.extend(["-progress", "pipe:1", "-nostats", "-y", str(output_path)])
    return cmd


def _fmt_time_tag(seconds: float) -> str:
    total_s = max(0, int(round(seconds)))
    m, s = divmod(total_s, 60)
    h, m = divmod(m, 60)
    if h > 0:
        return f"{h:02d}h{m:02d}m{s:02d}s"
    return f"{m:02d}m{s:02d}s"


def _build_output_stem(
    base_stem: str,
    seg_index: int | None,
    seg: dict | None,
    resolution: int | None,
    fps: float | None,
    speed: float,
    audio_only: bool,
) -> str:
    parts = [base_stem]
    if seg is not None and seg_index is not None:
        label = sanitize_stem(seg.get("label"), fallback="") if seg.get("label") else ""
        if label:
            parts.append(label)
        else:
            parts.append(f"part{seg_index + 1}_{_fmt_time_tag(seg['start'])}-{_fmt_time_tag(seg['end'])}")
    if audio_only:
        parts.append("audio")
    else:
        if resolution:
            parts.append(f"{resolution}p")
        if fps:
            parts.append(f"{fps:g}fps")
        if abs(speed - 1.0) > 1e-4:
            parts.append(f"{speed:g}x")
        if seg is None and not resolution and not fps and abs(speed - 1.0) <= 1e-4:
            parts.append("edited")
    return "_".join(parts)


def run_edit_job(
    input_path: pathlib.Path,
    output_dir: pathlib.Path,
    library_dir: pathlib.Path,
    *,
    ffmpeg_dir: str | None = None,
    segments: list[dict] | None = None,
    resolution: int | None = None,
    fps: float | None = None,
    speed: float = 1.0,
    audio_only: bool = False,
    audio_format: str = "mp3",
    progress_cb: Callable[[int, int, int, str], None] | None = None,
) -> list[dict]:
    """
    Execute FFmpeg edit job across all requested segments (or full video if segments empty).
    Returns metadata for each generated output file.
    """
    meta = probe_media(input_path, ffmpeg_dir=ffmpeg_dir)
    if audio_only and not meta.get("has_audio"):
        raise ValueError("El archivo de entrada no contiene pista de audio.")

    ffmpeg_bin = get_ffmpeg_path(ffmpeg_dir)
    work_items: list[dict | None] = list(segments) if segments else [None]
    total = len(work_items)
    ext = audio_format.lower() if audio_only else "mp4"
    outputs: list[dict] = []
    lib_resolved = library_dir.resolve()

    for idx, seg in enumerate(work_items):
        start = float(seg["start"]) if seg is not None else None
        end = float(seg["end"]) if seg is not None else None

        expected_src_dur = (end - (start or 0.0)) if seg is not None else (meta["duration"] or 1.0)
        expected_out_dur = max(0.1, expected_src_dur / max(speed, 0.01))

        stem = _build_output_stem(
            input_path.stem,
            idx if seg is not None else None,
            seg,
            resolution,
            fps,
            speed,
            audio_only,
        )
        out_path = unique_output_path(output_dir, stem, ext)

        status_label = (
            f"Procesando corte {idx + 1} de {total}..."
            if total > 1
            else ("Extrayendo audio..." if audio_only else "Procesando video...")
        )
        if progress_cb:
            progress_cb(int((idx / total) * 100), idx + 1, total, status_label)

        cmd = build_ffmpeg_cmd(
            ffmpeg_bin,
            input_path,
            out_path,
            start=start,
            end=end,
            resolution=resolution,
            fps=fps,
            speed=speed,
            audio_only=audio_only,
            audio_format=audio_format,
            has_audio=bool(meta.get("has_audio")),
        )

        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )

        last_pct = -1
        if proc.stdout:
            for line in proc.stdout:
                line = line.strip()
                if line.startswith("out_time_us="):
                    try:
                        out_us = int(line.split("=", 1)[1])
                        seg_frac = min(0.99, max(0.0, (out_us / 1_000_000.0) / expected_out_dur))
                        overall = min(99, int(((idx + seg_frac) / total) * 100))
                        if overall != last_pct and progress_cb:
                            last_pct = overall
                            progress_cb(overall, idx + 1, total, status_label)
                    except ValueError:
                        pass

        stderr_output = proc.stderr.read() if proc.stderr else ""
        ret = proc.wait()
        if ret != 0:
            if out_path.exists():
                out_path.unlink(missing_ok=True)
            tail = "\n".join(stderr_output.strip().splitlines()[-6:])
            raise RuntimeError(f"FFmpeg error (code {ret}): {tail or 'Unknown processing error'}")

        out_meta = probe_media(out_path, ffmpeg_dir=ffmpeg_dir)
        rel_path = out_path.resolve().relative_to(lib_resolved).as_posix()
        outputs.append({
            "filename": out_path.name,
            "rel_path": rel_path,
            "size_bytes": out_path.stat().st_size,
            "duration": out_meta.get("duration", 0.0),
            "width": out_meta.get("width", 0),
            "height": out_meta.get("height", 0),
            "fps": out_meta.get("fps", 0.0),
        })

    if progress_cb:
        progress_cb(100, total, total, "¡Completado!")

    return outputs


def make_thumbnail(src: pathlib.Path, dest: pathlib.Path, ffmpeg_dir: str | None = None) -> None:
    """Write a preview image: a representative frame for video, the waveform for audio."""
    cmd = [get_ffmpeg_path(ffmpeg_dir), "-v", "error", "-y"]
    if src.suffix.lower() in VIDEO_EXTENSIONS:
        # 10% in skips the black frames and title cards most videos open with.
        start = probe_media(src, ffmpeg_dir)["duration"] * 0.1
        cmd += ["-ss", f"{start:.2f}", "-i", str(src), "-vf", "thumbnail=30,scale=640:-2"]
    else:
        wave = "aformat=channel_layouts=mono,showwavespic=s=640x360:colors=0x2a1430"
        cmd += ["-i", str(src), "-filter_complex", wave]
    subprocess.run([*cmd, "-frames:v", "1", str(dest)], check=True, capture_output=True, timeout=60)
    if not dest.is_file():
        raise RuntimeError("FFmpeg produced no preview image.")
