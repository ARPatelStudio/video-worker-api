import gc
import os
import re
import shutil
import subprocess
import threading
import time
import traceback
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, List

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse

from moviepy.editor import AudioFileClip, ImageClip, concatenate_videoclips
import moviepy.video.fx.all as vfx

# =========================
# Configuration (Env Overridable)
# =========================
WORK_ROOT = Path(os.getenv("VIDEO_WORK_ROOT", "/tmp/video_worker_jobs"))
JOB_TTL_SECONDS = int(os.getenv("JOB_TTL_SECONDS", "1800"))  # 30 minutes
SWEEP_INTERVAL_SECONDS = int(os.getenv("SWEEP_INTERVAL_SECONDS", "300"))  # 5 minutes
MAX_CONCURRENT_RENDERS = max(1, int(os.getenv("MAX_CONCURRENT_RENDERS", "1")))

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
        print(f"🧹 [{job_id}] Cleaned up expired workspace.")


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
    try:
        yield
    finally:
        stop_sweeper.set()


app = FastAPI(
    title="Universal AI Video Worker",
    version="2.0.0",
    lifespan=lifespan,
)


@app.get("/")
def home():
    with jobs_lock:
        active_count = sum(1 for j in jobs.values() if j.get("status") == "processing")
    return {
        "status": "✅ AI Video Worker Running (Memory-Safe + Auto-Cleanup)",
        "active_jobs": active_count,
    }


@app.get("/health")
def health():
    return {"status": "ok", "service": "ai-video-worker"}


# =========================
# Audio Fix (FFmpeg)
# =========================
def fix_audio(input_path: str) -> str:
    output = f"{input_path}_fixed.wav"
    cmd = ["ffmpeg", "-y", "-i", input_path, "-ac", "2", "-ar", "44100", output]
    try:
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
        if res.returncode != 0 or not os.path.exists(output) or os.path.getsize(output) == 0:
            print(f"⚠️ FFmpeg Error: {res.stderr.decode('utf-8', errors='ignore')}")
            return input_path
        return output
    except Exception as exc:
        print(f"⚠️ FFmpeg Exception: {exc}")
        return input_path


# =========================
# FAST CINEMATIC VIDEO PROCESSING (Memory-Safe)
# =========================
def process_video(job_id: str, image_paths: List[str], audio_path: str, workspace: str) -> None:
    clips_to_close: list[Any] = []
    audio_clip = None
    video = None
    fixed_audio_path = audio_path

    with render_semaphore:
        try:
            print(f"🎬 [{job_id}] Starting Cinematic Video Merge ({len(image_paths)} scenes)")

            # 1. Prepare Audio
            fixed_audio_path = fix_audio(audio_path)
            audio_clip = AudioFileClip(fixed_audio_path)
            duration = max(1.0, float(audio_clip.duration or 1.0))
            per_image = max(0.5, duration / max(1, len(image_paths)))

            final_clips = []

            # 2. Process Background Images (Zoom & Fade)
            for i, img in enumerate(image_paths):
                base_clip = ImageClip(img).set_duration(per_image)
                clips_to_close.append(base_clip)

                # Base Resolution Setup (720x1280 vertical Shorts)
                clip = base_clip.resize(height=1400)
                clip = clip.crop(x_center=clip.w / 2, y_center=clip.h / 2, width=720, height=1280)

                # Smooth Alternate Zoom In & Out (bound per_image avoids closure drift)
                if i % 2 == 0:
                    clip = clip.resize(lambda t, dur=per_image: 1.0 + 0.04 * (t / dur))
                else:
                    clip = clip.resize(lambda t, dur=per_image: 1.04 - 0.04 * (t / dur))

                clip = clip.crop(x_center=clip.w / 2, y_center=clip.h / 2, width=720, height=1280)

                # Cinematic Effects
                clip = clip.fx(vfx.colorx, 1.05)
                clip = clip.fadein(0.3).fadeout(0.3)

                clips_to_close.append(clip)
                final_clips.append(clip)

            # 3. Merge Clips
            video = concatenate_videoclips(final_clips, method="compose")
            video = video.set_audio(audio_clip)

            output = os.path.join(workspace, "output.mp4")
            temp_audio = os.path.join(workspace, "temp_audio.m4a")

            # 4. Fast Low-RAM CPU Export
            print(f"🚀 [{job_id}] Rendering Final MP4...")
            video.write_videofile(
                output,
                fps=24,
                codec="libx264",
                audio_codec="aac",
                preset="ultrafast",
                threads=1,
                temp_audiofile=temp_audio,
                remove_temp=True,
                logger=None,
            )

            # Remove heavy source images and WAV immediately; keep only final output.mp4 until TTL
            for img_path in image_paths:
                safe_remove_path(img_path)
            safe_remove_path(audio_path)
            if fixed_audio_path != audio_path:
                safe_remove_path(fixed_audio_path)

            set_job_state(job_id, status="completed", file=output, workspace=workspace)
            print(f"✅ [{job_id}] Video ready successfully!")

        except Exception as exc:
            print(f"❌ Error {job_id}: {exc}")
            traceback.print_exc()
            safe_remove_path(workspace)
            set_job_state(job_id, status="failed", error=str(exc), workspace=workspace)

        finally:
            if video is not None:
                try:
                    video.close()
                except Exception:
                    pass
            if audio_clip is not None:
                try:
                    audio_clip.close()
                except Exception:
                    pass
            for c in clips_to_close:
                try:
                    c.close()
                except Exception:
                    pass
            gc.collect()


# =========================
# MULTIPART FILE UPLOAD API
# =========================
@app.post("/merge-video")
def merge_video_file(
    audio: UploadFile = File(...),
    images: List[UploadFile] = File(...),
    text: str = Form(default=""),  # n8n metadata safely accepted
):
    if not images:
        raise HTTPException(status_code=400, detail="At least one image file is required.")

    job_id = str(uuid.uuid4())
    workspace_path = WORK_ROOT / f"work_{job_id}"
    workspace_path.mkdir(parents=True, exist_ok=True)
    workspace = str(workspace_path)

    try:
        # Save Audio safely
        audio_ext = sanitize_extension(audio.filename, ".wav")
        audio_path = os.path.join(workspace, f"input_audio{audio_ext}")
        with open(audio_path, "wb") as f:
            shutil.copyfileobj(audio.file, f)

        # Save Images safely with preserved extensions
        saved_images: list[str] = []
        for i, img in enumerate(images):
            img_ext = sanitize_extension(img.filename, ".jpg")
            img_path = os.path.join(workspace, f"img_{i}{img_ext}")
            with open(img_path, "wb") as f:
                shutil.copyfileobj(img.file, f)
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
        workspace=workspace,
        title=text[:120] if text else "",
    )

    # Start Background Render Thread
    threading.Thread(
        target=process_video,
        args=(job_id, saved_images, audio_path, workspace),
        daemon=True,
    ).start()

    return {
        "job_id": job_id,
        "check_url": f"/check-video/{job_id}",
        "download_url": f"/download-video/{job_id}",
    }


@app.get("/check-video/{job_id}")
def check(job_id: str):
    job = get_job_state(job_id)
    if not job:
        return {"status": "not_found"}
    response: dict[str, Any] = {"status": job["status"]}
    if job["status"] == "failed" and job.get("error"):
        response["error"] = job["error"]
    return response


@app.get("/download-video/{job_id}")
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
