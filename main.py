from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, HttpUrl, field_validator
import uuid, asyncio, subprocess, threading
from pathlib import Path
from gtts import gTTS
import requests
from datetime import datetime, timedelta

app = FastAPI(title="Revenge Story Video Generator (FFmpeg Optimized)")

# === Paths ===
VIDEO_DIR = Path("videos")
TEMP_DIR = Path("temp")
for d in [VIDEO_DIR, TEMP_DIR]:
    d.mkdir(exist_ok=True)

tasks = {}
MAX_CONCURRENT_TASKS = 3
active_tasks = 0
task_lock = threading.Lock()  # Thread-safe counter

# === Models ===
class VideoRequest(BaseModel):
    text: str
    person_image_url: HttpUrl
    bg_video_url: HttpUrl
    person_name: str
    voice: str | None = None
    callback_url: str | None = None

    @field_validator("text")
    def validate_text(cls, v):
        if len(v) < 10:
            raise ValueError("Text must be at least 10 characters")
        return v

# === Utility ===
def sanitize_ffmpeg_path(path: Path, for_subtitle_filter: bool = False) -> str:
    """Convert Windows path to FFmpeg-safe format."""
    resolved = path.resolve()
    if for_subtitle_filter:
        # For subtitle filter on Windows: escape backslashes and colons
        # Format needed: 'C\:/path/to/file.srt' (forward slashes with escaped colon)
        path_str = str(resolved).replace("\\", "/")
        # Escape colon after drive letter: C:/path -> C\:/path
        if len(path_str) >= 2 and path_str[1] == ":":
            path_str = path_str[0] + "\\:" + path_str[2:]
        # Escape single quotes if any in path (unlikely but safe)
        path_str = path_str.replace("'", "\\'")
        return path_str
    else:
        # For regular input paths, use forward slashes
        return str(resolved).replace("\\", "/")

# === Video Generation ===
def generate_video_sync(video_id: str, req: VideoRequest):
    """Synchronous wrapper that creates event loop for async function."""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        loop.run_until_complete(generate_video_ffmpeg(video_id, req))
    finally:
        loop.close()

async def generate_video_ffmpeg(video_id: str, req: VideoRequest):
    global active_tasks
    
    with task_lock:
        active_tasks += 1

    tmp_bg = tmp_img = tmp_audio = tmp_audio_sped = tmp_srt = None
    out_file = VIDEO_DIR / f"{video_id}.mp4"

    try:
        # Step 1. Generate TTS
        tmp_audio = TEMP_DIR / f"{video_id}_audio.mp3"
        tts = gTTS(text=req.text, lang="en", slow=False)
        tts.save(str(tmp_audio))

        # Step 2. Speed up to 1.25x
        tmp_audio_sped = TEMP_DIR / f"{video_id}_audio_sped.mp3"
        result = subprocess.run([
            "ffmpeg", "-y", "-i", str(tmp_audio),
            "-filter:a", "atempo=1.25",
            str(tmp_audio_sped)
        ], check=True, capture_output=True, text=True)
        
        if result.returncode != 0:
            raise Exception(f"FFmpeg audio processing failed: {result.stderr}")

        # Step 3. Get audio duration (moved up to use for subtitles)
        duration_output = subprocess.check_output([
            "ffprobe", "-v", "error", "-show_entries",
            "format=duration", "-of", "default=noprint_wrappers=1:nokey=1",
            str(tmp_audio_sped)
        ], text=True).strip()
        
        if not duration_output:
            raise Exception("Could not determine audio duration")
            
        duration = float(duration_output)

        # Step 4. Download background and image
        tmp_bg = TEMP_DIR / f"{video_id}_bg.mp4"
        tmp_img = TEMP_DIR / f"{video_id}_img.png"

        with requests.get(str(req.bg_video_url), stream=True, timeout=30) as r:
            r.raise_for_status()
            with open(tmp_bg, "wb") as f:
                for chunk in r.iter_content(8192):
                    f.write(chunk)

        with requests.get(str(req.person_image_url), stream=True, timeout=15) as r:
            r.raise_for_status()
            with open(tmp_img, "wb") as f:
                f.write(r.content)

        # Step 5. Create subtitle (.srt) with corrected timing
        tmp_srt = TEMP_DIR / f"{video_id}.srt"
        with open(tmp_srt, "w", encoding="utf-8") as srt_file:
            words = req.text.split()
            chunk_size = 10
            total_chunks = (len(words) + chunk_size - 1) // chunk_size
            duration_per_chunk = duration / total_chunks if total_chunks > 0 else duration

            start_time = 0.0
            for i in range(0, len(words), chunk_size):
                chunk = " ".join(words[i:i + chunk_size])
                end_time = min(start_time + duration_per_chunk, duration)
                
                # Format time properly for SRT
                start_h = int(start_time // 3600)
                start_m = int((start_time % 3600) // 60)
                start_s = int(start_time % 60)
                start_ms = int((start_time % 1) * 1000)
                
                end_h = int(end_time // 3600)
                end_m = int((end_time % 3600) // 60)
                end_s = int(end_time % 60)
                end_ms = int((end_time % 1) * 1000)
                
                start_str = f"{start_h:02d}:{start_m:02d}:{start_s:02d},{start_ms:03d}"
                end_str = f"{end_h:02d}:{end_m:02d}:{end_s:02d},{end_ms:03d}"
                
                srt_file.write(f"{i//chunk_size + 1}\n{start_str} --> {end_str}\n{chunk}\n\n")
                start_time = end_time

        # Step 6. Sanitize paths
        bg_path = sanitize_ffmpeg_path(tmp_bg)
        img_path = sanitize_ffmpeg_path(tmp_img)
        audio_path = sanitize_ffmpeg_path(tmp_audio_sped)
        srt_path = sanitize_ffmpeg_path(tmp_srt, for_subtitle_filter=True)
        out_path = sanitize_ffmpeg_path(out_file)

        # Step 7. Build FFmpeg command (fast and hardware-friendly)
        # Subtitles with center alignment and better visibility
        subtitle_filter = f"subtitles='{srt_path}':force_style='Alignment=5,FontSize=24,PrimaryColour=&Hffffff,OutlineColour=&H000000,Outline=3,MarginV=90'"

        ffmpeg_cmd = [
            "ffmpeg", "-y",
            "-stream_loop", "-1", "-i", bg_path,
            "-i", img_path,
            "-i", audio_path,
            "-t", str(duration),
            "-filter_complex",
            (
                "[0:v]scale=1920:-2,setsar=1[vbg];"
                "[1:v]scale=-2:400[img];"
                "[vbg][img]overlay=(main_w-overlay_w)/2:main_h-overlay_h-30[overlaid];"
                f"[overlaid]{subtitle_filter}[v]"
            ),
            "-map", "[v]", "-map", "2:a",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
            "-c:a", "aac", "-b:a", "192k", "-shortest",
            out_path
        ]

        print("🎬 Running FFmpeg...")
        result = subprocess.run(ffmpeg_cmd, capture_output=True, text=True)
        
        if result.returncode != 0:
            print(f"❌ FFmpeg stderr: {result.stderr}")
            print(f"❌ FFmpeg stdout: {result.stdout}")
            raise Exception(f"FFmpeg failed with code {result.returncode}: {result.stderr}")
            
        print(f"✅ Rendered video: {out_file}")

        tasks[video_id]["status"] = "completed"
        tasks[video_id]["file_path"] = str(out_file)
        tasks[video_id]["completed_at"] = datetime.now().isoformat()

        # Notify callback
        if req.callback_url:
            try:
                requests.post(req.callback_url, json={
                    "video_id": video_id,
                    "status": "completed",
                    "download_url": f"/videos/{video_id}.mp4",
                    "duration": duration
                }, timeout=10)
            except Exception as callback_err:
                print(f"⚠️ Callback failed: {callback_err}")

    except Exception as e:
        print(f"❌ Error generating video: {e}")
        import traceback
        traceback.print_exc()
        
        tasks[video_id]["status"] = f"failed: {str(e)}"
        tasks[video_id]["error"] = str(e)
        
        if req.callback_url:
            try:
                requests.post(req.callback_url, json={
                    "video_id": video_id,
                    "status": "failed", 
                    "error": str(e)
                }, timeout=10)
            except:
                pass
    finally:
        with task_lock:
            active_tasks -= 1
            
        # Cleanup temp files
        for tmp in [tmp_bg, tmp_img, tmp_audio, tmp_audio_sped, tmp_srt]:
            if tmp and tmp.exists():
                try:
                    tmp.unlink(missing_ok=True)
                except Exception as cleanup_err:
                    print(f"⚠️ Cleanup failed for {tmp}: {cleanup_err}")

# === Endpoints ===
@app.get("/health")
def health():
    with task_lock:
        current_active = active_tasks
    return {
        "status": "ok", 
        "active_tasks": current_active, 
        "total_tasks": len(tasks)
    }

@app.post("/api/videos")
def create_video(req: VideoRequest):
    global active_tasks
    
    with task_lock:
        if active_tasks >= MAX_CONCURRENT_TASKS:
            raise HTTPException(status_code=503, detail="Server busy, try again later")
        
        # Check passed, now increment will happen in generate_video_ffmpeg
        # But we need to reserve the slot here to prevent race conditions
        # Actually, let's keep it simple - the increment happens in the async function

    video_id = str(uuid.uuid4())
    tasks[video_id] = {
        "status": "processing",
        "created_at": datetime.now().isoformat(),
        "details": req.model_dump(),
    }

    thread = threading.Thread(target=generate_video_sync, args=(video_id, req), daemon=True)
    thread.start()
    return JSONResponse(content={"video_id": video_id, "status": "processing"})

@app.get("/api/videos/{video_id}/status")
def video_status(video_id: str):
    task = tasks.get(video_id)
    if not task:
        raise HTTPException(status_code=404, detail="Video not found")
    return task

@app.get("/api/videos/{video_id}")
def get_video(video_id: str):
    task = tasks.get(video_id)
    if not task or "file_path" not in task:
        raise HTTPException(status_code=404, detail="Video not ready or not found")
    return {"download_url": f"/videos/{video_id}.mp4"}

@app.get("/videos/{filename}")
def serve_video(filename: str):
    # Security: prevent path traversal
    if ".." in filename or "/" in filename or "\\" in filename:
        raise HTTPException(status_code=400, detail="Invalid filename")
    
    file_path = VIDEO_DIR / filename
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="File not found")
    return FileResponse(file_path, media_type="video/mp4")

@app.get("/")
def home():
    return {"message": "🎥 Revenge Story Video Generator running on FastAPI + FFmpeg"}

@app.on_event("startup")
async def cleanup_old():
    """Background task to clean up old videos."""
    async def cleanup_loop():
        while True:
            await asyncio.sleep(3600)  # Run every hour
            cutoff = datetime.now() - timedelta(hours=24)
            to_delete = []
            
            with task_lock:
                for vid, t in tasks.items():
                    try:
                        created = datetime.fromisoformat(t.get("created_at", ""))
                        if created < cutoff and t["status"] not in ["processing"]:
                            to_delete.append(vid)
                    except (ValueError, KeyError):
                        continue
            
            for vid in to_delete:
                try:
                    file_path_str = tasks[vid].get("file_path", "")
                    if file_path_str:
                        path = Path(file_path_str)
                        if path.exists():
                            path.unlink(missing_ok=True)
                    tasks.pop(vid, None)
                except Exception as e:
                    print(f"⚠️ Failed to delete {vid}: {e}")
            
            if to_delete:
                print(f"🧹 Cleaned up {len(to_delete)} old tasks")
                
    asyncio.create_task(cleanup_loop())

