import gc
import math
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
import traceback
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, List, Optional

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, UploadFile
from fastapi.responses import FileResponse

# =========================
# Configuration (Env Overridable)
# =========================
WORK_ROOT = Path(os.getenv("VIDEO_WORK_ROOT", "/tmp/video_worker_jobs"))
JOB_TTL_SECONDS = int(os.getenv("JOB_TTL_SECONDS", "1800"))  # 30 minutes
SWEEP_INTERVAL_SECONDS = int(os.getenv("SWEEP_INTERVAL_SECONDS", "300"))  # 5 minutes
MAX_CONCURRENT_RENDERS = max(1, int(os.getenv("MAX_CONCURRENT_RENDERS", "1")))
MAX_IMAGES = max(1, int(os.getenv("MAX_IMAGES", "30")))
DEFAULT_CRF = int(os.getenv("DEFAULT_CRF", "24"))
SCENE_TIMEOUT_SECONDS = int(os.getenv("SCENE_TIMEOUT_SECONDS", "180"))
MUX_TIMEOUT_SECONDS = int(os.getenv("MUX_TIMEOUT_SECONDS", "180"))
API_KEY = os.getenv("API_KEY", "").strip()

ASPECT_RESOLUTIONS: dict[str, tuple[int, int]] = {
    "9:16": (720, 1280),   # YouTube Shorts / Reels (default)
    "16:9": (1280, 720),   # Standard YouTube Landscape
    "1:1": (720, 720),     # Square Social Video
}
ALLOWED_PRESETS = {"ultrafast", "superfast", "veryfast"}

jobs: dict[str, dict[str, Any]] = {}
jobs_lock = threading.Lock()
render_semaphore = threading.Semaphore(MAX_CONCURRENT_RENDERS)
stop_sweeper = threading.Event()


# =========================
# Job State & Cleanup Helpers
# =========================
def set_job_state(job_id: str, **updates: Any) -> None:
    with jobs_lock:
        current = jobs.get(job_id, {})
        current.update(updates)
        current["updated_at"] = time.time()
        jobs[job_id] = current


def get_job_state(job_id: str) -> dict[str, Any] | None:
    with jobs_lock:
        data = jobs.get(job_id)
        return dict(data) if data is not None else None


def safe_remove_path(path: str | Path) -> None:
    try:
        target = Path(path)
        if target.is_dir():
            shutil.rmtree(target, ignore_errors=True)
        elif target.exists():
            target.unlink(missing_ok=True)
    except Exception:
        pass


def sanitize_extension(filename: str | None, fallback: str) -> str:
    if not filename:
        return fallback
    ext = Path(filename).suffix.lower()
    if re.fullmatch(r"\.[a-z0-9]{1,5}", ext):
        return ext
    return fallback


def sweep_expired_jobs() -> None:
    now = time.time()
    expired_entries: list[tuple[str, str | None]] = []

    with jobs_lock:
        for job_id, data in list(jobs.items()):
            status = data.get("status")
            updated_at = float(data.get("updated_at", now))
            if status in {"completed", "failed"} and (now - updated_at) > JOB_TTL_SECONDS:
                expired_entries.append((job_id, data.get("workspace")))
                jobs.pop(job_id, None)

    for job_id, workspace in expired_entries:
        if workspace:
            safe_remove_path(workspace)
        print(f"🧹 [{job_id[:8]}] Cleaned up expired workspace.")


def sweeper_loop() -> None:
    while not stop_sweeper.wait(SWEEP_INTERVAL_SECONDS):
        try:
            sweep_expired_jobs()
        except Exception as exc:
            print(f"⚠️ Cleanup sweeper warning: {exc}")


@asynccontextmanager
async def lifespan(_: FastAPI):
    WORK_ROOT.mkdir(parents=True, exist_ok=True)
    # Remove orphaned directories left from previous container restarts
    for child in WORK_ROOT.iterdir():
        safe_remove_path(child)

    sweeper_thread = threading.Thread(target=sweeper_loop, daemon=True)
    sweeper_thread.start()
    print("✅ Universal Streaming FFmpeg Video Worker Ready (512MB RAM Mode)")
    try:
        yield
    finally:
        stop_sweeper.set()


app = FastAPI(
    title="Universal AI Video Worker (Streaming FFmpeg)",
    version="3.0.0",
    lifespan=lifespan,
)


# =========================
# Optional API Key Security
# =========================
def verify_optional_api_key(
    x_api_key: Optional[str] = Header(default=None),
    authorization: Optional[str] = Header(default=None),
) -> None:
    if not API_KEY:
        return

    candidate = (x_api_key or "").strip()
    if not candidate and authorization and authorization.lower().startswith("bearer "):
        candidate = authorization[7:].strip()

    if not candidate or not secrets.compare_digest(candidate, API_KEY):
        raise HTTPException(status_code=401, detail="Invalid or missing API key.")


# =========================
# Health & Root Routes (GET + HEAD for clean Render probes)
# =========================
@app.api_route("/", methods=["GET", "HEAD"])
def home():
    with jobs_lock:
        active_count = sum(1 for j in jobs.values() if j.get("status") == "processing")
    return {
        "status": "✅ Universal AI Video Worker Running (Streaming FFmpeg + 512MB Safe)",
        "active_jobs": active_count,
        "supported_aspect_ratios": list(ASPECT_RESOLUTIONS.keys()),
    }


@app.api_route("/health", methods=["GET", "HEAD"])
def health():
    return {"status": "ok", "service": "universal-video-worker"}


# =========================
# Streaming FFmpeg & ffprobe Helpers (Low-RAM)
# =========================
def run_ffmpeg(cmd: list[str], stage: str, timeout: int) -> None:
    res = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
    )
    if res.returncode != 0:
        err = res.stderr.decode("utf-8", errors="ignore")[-600:]
        raise RuntimeError(f"FFmpeg {stage} failed: {err}")


def fix_audio(input_path: str) -> str:
    output = f"{input_path}_fixed.wav"
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-i", input_path,
        "-ac", "2", "-ar", "44100",
        "-c:a", "pcm_s16le",
        output,
    ]
    try:
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
        if res.returncode != 0 or not os.path.exists(output) or os.path.getsize(output) == 0:
            print(f"⚠️ Audio normalize fallback: {res.stderr.decode('utf-8', errors='ignore')[-300:]}")
            return input_path
        return output
    except Exception as exc:
        print(f"⚠️ Audio normalize exception: {exc}")
        return input_path


def probe_audio_duration(audio_path: str) -> float:
    cmd = [
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        audio_path,
    ]
    try:
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
        if res.returncode == 0:
            raw_val = res.stdout.decode("utf-8", errors="ignore").strip()
            duration = float(raw_val)
            if math.isfinite(duration) and duration > 0.2:
                return duration
    except Exception:
        pass
    return 10.0


def render_scene_segment(
    img_path: str,
    seg_path: str,
    index: int,
    frames: int,
    fps: int,
    width: int,
    height: int,
    zoom_effect: bool,
    fade_duration: float,
    preset: str,
) -> None:
    clip_duration = frames / float(fps)
    fade_dur = max(0.0, min(fade_duration, round(clip_duration / 3.0, 3)))

    if zoom_effect:
        # Pre-scale to 1.25x output size for smooth sub-pixel zoompan while staying low-RAM
        pre_w = int(round(width * 1.25))
        pre_h = int(round(height * 1.25))
        pre_w += pre_w % 2
        pre_h += pre_h % 2

        denom = max(1, frames)
        if index % 2 == 0:
            # Smooth Zoom In: 1.00 -> 1.06
            z_expr = f"1+0.06*on/{denom}"
        else:
            # Smooth Zoom Out: 1.06 -> 1.005
            z_expr = f"1.06-0.055*on/{denom}"

        filters = [
            f"scale={pre_w}:{pre_h}:force_original_aspect_ratio=increase",
            f"crop={pre_w}:{pre_h}",
            "setsar=1",
            f"zoompan=z='{z_expr}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={frames}:s={width}x{height}:fps={fps}",
            "eq=brightness=0.02:contrast=1.05:saturation=1.08",
        ]
        if fade_dur > 0 and clip_duration > (fade_dur * 2.2):
            fade_out_start = max(0.0, round(clip_duration - fade_dur, 3))
            filters.append(f"fade=t=in:st=0:d={fade_dur}")
            filters.append(f"fade=t=out:st={fade_out_start}:d={fade_dur}")
        filters.extend(["setsar=1", "format=yuv420p"])

        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-i", img_path,
            "-vf", ",".join(filters),
            "-frames:v", str(frames),
            "-r", str(fps),
            "-c:v", "libx264",
            "-preset", preset,
            "-crf", str(DEFAULT_CRF),
            "-maxrate", "2500k",
            "-bufsize", "2500k",
            "-threads", "1",
            "-pix_fmt", "yuv420p",
            "-an",
            seg_path,
        ]
    else:
        filters = [
            f"scale={width}:{height}:force_original_aspect_ratio=increase",
            f"crop={width}:{height}",
            "eq=brightness=0.02:contrast=1.05:saturation=1.08",
        ]
        if fade_dur > 0 and clip_duration > (fade_dur * 2.2):
            fade_out_start = max(0.0, round(clip_duration - fade_dur, 3))
            filters.append(f"fade=t=in:st=0:d={fade_dur}")
            filters.append(f"fade=t=out:st={fade_out_start}:d={fade_dur}")
        filters.extend(["setsar=1", "format=yuv420p"])

        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-loop", "1",
            "-t", f"{clip_duration:.3f}",
            "-i", img_path,
            "-vf", ",".join(filters),
            "-frames:v", str(frames),
            "-r", str(fps),
            "-c:v", "libx264",
            "-preset", preset,
            "-crf", str(DEFAULT_CRF),
            "-maxrate", "2500k",
            "-bufsize", "2500k",
            "-threads", "1",
            "-pix_fmt", "yuv420p",
            "-an",
            seg_path,
        ]

    run_ffmpeg(cmd, f"scene_{index}", timeout=SCENE_TIMEOUT_SECONDS)


# =========================
# STREAMING CINEMATIC VIDEO PIPELINE (512MB RAM Safe)
# =========================
def process_video(
    job_id: str,
    image_paths: List[str],
    audio_path: str,
    workspace: str,
    width: int,
    height: int,
    fps: int,
    zoom_effect: bool,
    fade_duration: float,
    preset: str,
) -> None:
    fixed_audio_path = audio_path
    segment_paths: list[str] = []

    with render_semaphore:
        try:
            scene_count = len(image_paths)
            print(
                f"🎬 [{job_id[:8]}] Starting Streaming FFmpeg Merge "
                f"({scene_count} scenes, {width}x{height}@{fps}fps, zoom={zoom_effect})"
            )
            set_job_state(job_id, progress=5)

            # 1. Normalize Audio & Probe Exact Duration
            fixed_audio_path = fix_audio(audio_path)
            duration = max(1.0, probe_audio_duration(fixed_audio_path))

            # Distribute total frames across scenes so video never cuts audio short
            total_frames = max(scene_count * 12, int(math.ceil(duration * fps)))
            base_frames = total_frames // scene_count
            remainder = total_frames % scene_count

            # 2. Encode Scenes Sequentially (1 scene at a time keeps RAM flat)
            for idx, img_path in enumerate(image_paths):
                frames = base_frames + (1 if idx < remainder else 0)
                seg_path = os.path.join(workspace, f"seg_{idx:04d}.mp4")

                render_scene_segment(
                    img_path=img_path,
                    seg_path=seg_path,
                    index=idx,
                    frames=frames,
                    fps=fps,
                    width=width,
                    height=height,
                    zoom_effect=zoom_effect,
                    fade_duration=fade_duration,
                    preset=preset,
                )
                segment_paths.append(seg_path)
                safe_remove_path(img_path)  # Free disk immediately

                pct = 10 + int(((idx + 1) / scene_count) * 75)
                set_job_state(job_id, progress=pct)

            # 3. Stream-Copy Concat Segments + Mux Audio in One Pass
            output_path = os.path.join(workspace, "output.mp4")
            print(f"🚀 [{job_id[:8]}] Muxing Final MP4 ({duration:.1f}s)...")

            if len(segment_paths) == 1:
                mux_cmd = [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-i", segment_paths[0],
                    "-i", fixed_audio_path,
                    "-map", "0:v:0", "-map", "1:a:0",
                    "-c:v", "copy",
                    "-c:a", "aac", "-b:a", "128k",
                    "-ar", "44100", "-ac", "2",
                    "-shortest",
                    "-movflags", "+faststart",
                    output_path,
                ]
                run_ffmpeg(mux_cmd, "single_mux", timeout=MUX_TIMEOUT_SECONDS)
            else:
                concat_list = os.path.join(workspace, "concat.txt")
                with open(concat_list, "w", encoding="utf-8") as fh:
                    for seg in segment_paths:
                        fh.write(f"file '{Path(seg).as_posix()}'\n")

                mux_cmd = [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-f", "concat", "-safe", "0", "-i", concat_list,
                    "-i", fixed_audio_path,
                    "-map", "0:v:0", "-map", "1:a:0",
                    "-c:v", "copy",
                    "-c:a", "aac", "-b:a", "128k",
                    "-ar", "44100", "-ac", "2",
                    "-shortest",
                    "-movflags", "+faststart",
                    output_path,
                ]
                run_ffmpeg(mux_cmd, "concat_mux", timeout=MUX_TIMEOUT_SECONDS)
                safe_remove_path(concat_list)

            if not os.path.exists(output_path) or os.path.getsize(output_path) == 0:
                raise RuntimeError("Final MP4 file was not created or is empty.")

            # 4. Immediate Intermediate Cleanup (keep only final output.mp4 until TTL)
            for seg in segment_paths:
                safe_remove_path(seg)
            safe_remove_path(audio_path)
            if fixed_audio_path != audio_path:
                safe_remove_path(fixed_audio_path)

            set_job_state(
                job_id,
                status="completed",
                progress=100,
                file=output_path,
                workspace=workspace,
                duration_sec=round(duration, 2),
            )
            print(f"✅ [{job_id[:8]}] Video ready successfully! ({round(duration, 2)}s)")

        except Exception as exc:
            print(f"❌ Error [{job_id[:8]}]: {exc}")
            traceback.print_exc()
            safe_remove_path(workspace)
            set_job_state(job_id, status="failed", error=str(exc), workspace=workspace)

        finally:
            gc.collect()


# =========================
# MULTIPART FILE UPLOAD API (Backward-Compatible + Universal Options)
# =========================
@app.post("/merge-video", dependencies=[Depends(verify_optional_api_key)])
def merge_video_file(
    audio: UploadFile = File(...),
    images: List[UploadFile] = File(...),
    text: str = Form(default=""),
    aspect_ratio: str = Form(default="9:16"),
    fps: int = Form(default=24),
    zoom_effect: bool = Form(default=True),
    fade_duration: float = Form(default=0.3),
    preset: str = Form(default="ultrafast"),
):
    if not images:
        raise HTTPException(status_code=400, detail="At least one image file is required.")
    if len(images) > MAX_IMAGES:
        raise HTTPException(status_code=400, detail=f"Too many images (max allowed: {MAX_IMAGES}).")

    width, height = ASPECT_RESOLUTIONS.get(aspect_ratio.strip(), ASPECT_RESOLUTIONS["9:16"])
    safe_fps = max(15, min(30, int(fps)))
    safe_fade = max(0.0, min(1.0, float(fade_duration)))
    safe_preset = preset.strip().lower() if preset.strip().lower() in ALLOWED_PRESETS else "ultrafast"

    job_id = str(uuid.uuid4())
    workspace_path = WORK_ROOT / f"work_{job_id}"
    workspace_path.mkdir(parents=True, exist_ok=True)
    workspace = str(workspace_path)

    try:
        # Save Audio in 1 MB chunks (low RAM)
        audio_ext = sanitize_extension(audio.filename, ".wav")
        audio_path = os.path.join(workspace, f"input_audio{audio_ext}")
        with open(audio_path, "wb") as f:
            shutil.copyfileobj(audio.file, f, length=1024 * 1024)

        # Save Images in 1 MB chunks
        saved_images: list[str] = []
        for i, img in enumerate(images):
            img_ext = sanitize_extension(img.filename, ".jpg")
            img_path = os.path.join(workspace, f"img_{i:04d}{img_ext}")
            with open(img_path, "wb") as f:
                shutil.copyfileobj(img.file, f, length=1024 * 1024)
            saved_images.append(img_path)

    except Exception as exc:
        safe_remove_path(workspace)
        raise HTTPException(status_code=500, detail=f"Failed to save uploaded media: {exc}")
    finally:
        try:
            audio.file.close()
        except Exception:
            pass
        for img in images:
            try:
                img.file.close()
            except Exception:
                pass

    set_job_state(
        job_id,
        status="processing",
        progress=0,
        workspace=workspace,
        title=text[:120] if text else "",
    )

    # Start Background Render Thread
    threading.Thread(
        target=process_video,
        args=(
            job_id,
            saved_images,
            audio_path,
            workspace,
            width,
            height,
            safe_fps,
            bool(zoom_effect),
            safe_fade,
            safe_preset,
        ),
        daemon=True,
    ).start()

    return {
        "job_id": job_id,
        "check_url": f"/check-video/{job_id}",
        "download_url": f"/download-video/{job_id}",
    }


@app.get("/check-video/{job_id}", dependencies=[Depends(verify_optional_api_key)])
def check(job_id: str):
    job = get_job_state(job_id)
    if not job:
        return {"status": "not_found"}
    response: dict[str, Any] = {
        "status": job["status"],
        "progress": job.get("progress", 0),
    }
    if job["status"] == "completed" and job.get("duration_sec") is not None:
        response["duration_sec"] = job["duration_sec"]
    if job["status"] == "failed" and job.get("error"):
        response["error"] = job["error"]
    return response


@app.get("/download-video/{job_id}", dependencies=[Depends(verify_optional_api_key)])
def download(job_id: str):
    job = get_job_state(job_id)
    if not job:
        return {"error": "job not found"}
    if job["status"] != "completed":
        return {"status": job["status"]}

    file_path = job.get("file")
    if not file_path or not os.path.exists(file_path):
        return {"error": "video file expired or missing"}

    return FileResponse(file_path, media_type="video/mp4", filename=f"video_{job_id[:8]}.mp4")
