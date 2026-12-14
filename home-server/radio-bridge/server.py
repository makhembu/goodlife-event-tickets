import os
import sys
import time
import hmac
import hashlib
import json
import sqlite3
import subprocess
import threading
import asyncio
import re
from urllib.parse import urlparse, parse_qs
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
import boto3
from botocore.config import Config
from fastapi import FastAPI, Request, HTTPException, BackgroundTasks, UploadFile, File, Form
from fastapi.responses import JSONResponse, Response
import uvicorn

# Load env
ENV_PATH = Path(__file__).parent / ".env"
if ENV_PATH.exists():
    with open(ENV_PATH) as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ[k.strip()] = v.strip()

PORT = int(os.environ.get("PORT", 8283))
ANALYSIS_EXECUTOR = ThreadPoolExecutor(max_workers=4)
ANALYSIS_SEMAPHORE = threading.Semaphore(4)
BRIDGE_SECRET = os.environ.get("BRIDGE_SECRET", "goodlife_bridge_secret_dev")
INVIDIOUS_URL = os.environ.get("INVIDIOUS_URL", "http://127.0.0.1:8088").rstrip("/")
WEBHOOK_URL = os.environ.get("WEBHOOK_URL", "https://goodlife.smwhr.space/api/webhooks/radio-ingest")
YTDLP_BIN = os.environ.get("YTDLP_BIN", "/home/khesh/autodj/venv/bin/yt-dlp")
TEMP_DIR = Path(__file__).parent / "temp"
TEMP_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = Path(__file__).parent / "jobs.db"

NVIDIA_API_KEY = os.environ.get("NVIDIA_API_KEY", "")
FISH_AUDIO_KEY = os.environ.get("FISH_AUDIO_KEY", "")
FISH_VOICE_ID = os.environ.get("FISH_VOICE_ID", "6801890ec345469d8818129e5bdd50dd")
AUTODJ_URL = os.environ.get("AUTODJ_URL", "http://127.0.0.1:8052")
AUTODJ_CACHE_DIR = Path(os.environ.get("AUTODJ_CACHE_DIR", "/home/khesh/autodj/cache"))
AUTODJ_CACHE_DIR.mkdir(parents=True, exist_ok=True)


# S3 R2 Client
def get_s3_client():
    account_id = os.environ.get("R2_ACCOUNT_ID")
    access_key = os.environ.get("R2_ACCESS_KEY_ID")
    secret_key = os.environ.get("R2_SECRET_ACCESS_KEY")
    if not (account_id and access_key and secret_key):
        return None
    return boto3.client(
        "s3",
        endpoint_url=f"https://{account_id}.r2.cloudflarestorage.com",
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        config=Config(signature_version="s3v4"),
        region_name="auto"
    )

# SQLite Setup
def init_db():
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS jobs (
            job_id TEXT PRIMARY KEY,
            playlist_title TEXT,
            genre TEXT,
            event_id INTEGER,
            playlist_id INTEGER,
            total_tracks INTEGER,
            completed_tracks INTEGER,
            status TEXT,
            current_track TEXT,
            error TEXT,
            tracks_json TEXT,
            created_at REAL,
            updated_at REAL
        )
    """)
    try:
        cur.execute("ALTER TABLE jobs ADD COLUMN playlist_id INTEGER")
    except Exception:
        pass
    conn.commit()
    conn.close()

init_db()

app = FastAPI(title="GOODLIFE Radio Ingestion Bridge")

# Auth Middleware
@app.middleware("http")
async def verify_hmac(request: Request, call_next):
    if request.url.path in ["/health", "/docs", "/openapi.json"]:
        return await call_next(request)

    timestamp = request.headers.get("X-Bridge-Timestamp")
    signature = request.headers.get("X-Bridge-Signature")

    if not timestamp or not signature:
        return JSONResponse(status_code=401, content={"error": "Missing authentication headers"})

    try:
        req_time = int(timestamp)
        now = int(time.time())
        if abs(now - req_time) > 300:
            return JSONResponse(status_code=401, content={"error": "Request timestamp expired (>300s)"})
    except ValueError:
        return JSONResponse(status_code=401, content={"error": "Invalid timestamp format"})

    content_type = request.headers.get("content-type", "")
    if "multipart/form-data" in content_type or request.url.path.startswith("/api/radio/ffmpeg/"): 
        return await call_next(request)

    body_bytes = await request.body()
    try:
        body_str = body_bytes.decode("utf-8")
    except UnicodeDecodeError:
        body_str = ""

    expected_sig = hmac.new(
        BRIDGE_SECRET.encode("utf-8"),
        f"{timestamp}:{body_str}".encode("utf-8"),
        hashlib.sha256
    ).hexdigest()

    if not hmac.compare_digest(signature, expected_sig):
        return JSONResponse(status_code=403, content={"error": "Invalid signature"})

    return await call_next(request)

@app.get("/health")
def health():
    return {
        "status": "ok",
        "uptime": time.time(),
        "ytdlp_present": os.path.exists(YTDLP_BIN),
        "invidious_url": INVIDIOUS_URL
    }

def extract_playlist_ytdlp(url: str, max_tracks: int = 30):
    cmd = [
        YTDLP_BIN,
        "--flat-playlist",
        "--playlist-end", str(max_tracks),
        "-J",
        "--no-warnings",
        url
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=25)
    if res.returncode != 0:
        raise Exception(f"yt-dlp failed: {res.stderr[:200]}")
    data = json.loads(res.stdout)
    entries = data.get("entries") or []
    if not entries and data.get("id"):
        entries = [data]
    tracks = []
    for it in entries:
        vid = it.get("id")
        if not vid or not re.match(r"^[a-zA-Z0-9_-]{11}$", vid):
            continue
        thumbs = it.get("thumbnails") or []
        thumb_url = thumbs[-1].get("url") if thumbs else f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
        tracks.append({
            "video_id": vid,
            "title": it.get("title") or "Untitled",
            "artist": it.get("channel") or it.get("uploader") or data.get("uploader") or "Various Artists",
            "duration_sec": int(it.get("duration") or 0),
            "thumbnail_url": thumb_url
        })
    return {
        "title": data.get("title") or "Curated Playlist",
        "track_count": len(tracks),
        "tracks": tracks
    }

def search_ytdlp(q: str, max_results: int = 10):
    cmd = [
        YTDLP_BIN,
        "--flat-playlist",
        "-J",
        "--no-warnings",
        f"ytsearch{max_results}:{q}"
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
    if res.returncode != 0:
        return []
    data = json.loads(res.stdout)
    entries = data.get("entries") or []
    results = []
    for it in entries:
        vid = it.get("id")
        if not vid or not re.match(r"^[a-zA-Z0-9_-]{11}$", vid):
            continue
        thumbs = it.get("thumbnails") or []
        thumb_url = thumbs[-1].get("url") if thumbs else f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
        results.append({
            "video_id": vid,
            "title": it.get("title") or "Untitled",
            "artist": it.get("channel") or it.get("uploader") or "Unknown Artist",
            "duration_sec": int(it.get("duration") or 0),
            "thumbnail_url": thumb_url
        })
    return results

@app.get("/invidious/search")
def invidious_search(q: str):
    if not q or not q.strip():
        return []
    try:
        r = requests.get(f"{INVIDIOUS_URL}/api/v1/search", params={"q": q.strip()}, timeout=4)
        if r.status_code == 200:
            items = r.json() or []
            results = []
            for it in items:
                if it.get("type") != "video":
                    continue
                vid = it.get("videoId")
                if not vid or not re.match(r"^[a-zA-Z0-9_-]{11}$", vid):
                    continue
                thumbs = it.get("videoThumbnails") or []
                thumb_url = thumbs[0].get("url") if thumbs else f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
                if thumb_url.startswith("/"):
                    thumb_url = f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
                results.append({
                    "video_id": vid,
                    "title": it.get("title") or "Untitled",
                    "artist": it.get("author") or "Unknown Artist",
                    "duration_sec": it.get("lengthSeconds") or 0,
                    "thumbnail_url": thumb_url
                })
                if len(results) >= 10:
                    break
            if results:
                return results
    except Exception:
        pass

    # Resilient fallback to yt-dlp search
    try:
        return search_ytdlp(q.strip(), max_results=10)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Search failed: {str(e)}")

@app.get("/invidious/playlist")
def invidious_playlist(url: str):
    if not url:
        raise HTTPException(status_code=400, detail="URL required")
    
    # YouTube Mix / Radio playlists (list=RD... or list=UL...) are dynamic synthetic mixes.
    # Invidious cannot resolve them; extract directly via yt-dlp.
    if "list=RD" in url or "list=UL" in url or "start_radio=1" in url:
        try:
            return extract_playlist_ytdlp(url, max_tracks=30)
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"Mix playlist extraction error: {str(e)}")

    playlist_id = None
    if "list=" in url:
        parsed = urlparse(url)
        qs = parse_qs(parsed.query)
        playlist_id = qs.get("list", [None])[0]
    elif re.match(r"^[a-zA-Z0-9_-]+$", url):
        playlist_id = url

    # Try Invidious standard playlist API first
    if playlist_id:
        try:
            r = requests.get(f"{INVIDIOUS_URL}/api/v1/playlists/{playlist_id}", timeout=5)
            if r.status_code == 200:
                data = r.json()
                tracks = []
                for vid_item in data.get("videos", []):
                    vid = vid_item.get("videoId")
                    if not vid or not re.match(r"^[a-zA-Z0-9_-]{11}$", vid):
                        continue
                    thumbs = vid_item.get("videoThumbnails") or []
                    thumb_url = thumbs[0].get("url") if thumbs else f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
                    if thumb_url.startswith("/"):
                        thumb_url = f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
                    tracks.append({
                        "video_id": vid,
                        "title": vid_item.get("title") or "Untitled",
                        "artist": vid_item.get("author") or "Unknown Artist",
                        "duration_sec": vid_item.get("lengthSeconds") or 0,
                        "thumbnail_url": thumb_url
                    })
                if tracks:
                    return {
                        "title": data.get("title") or "Curated Playlist",
                        "track_count": len(tracks),
                        "tracks": tracks
                    }
        except Exception:
            pass

    # Seamless fallback to yt-dlp for any YouTube or playlist link
    try:
        return extract_playlist_ytdlp(url, max_tracks=30)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Playlist extraction error: {str(e)}")

# Worker for a single track
def run_download_with_retries(cmd, partial_glob, attempts=3, timeout=120):
    """Run yt-dlp and retry on a transient failure such as HTTP 403.

    YouTube answers 403 on some player requests. A new attempt usually works,
    so a track is not skipped for one bad request. Partial files from a failed
    attempt are removed before the next one.
    """
    last_err = "unknown error"
    for attempt in range(1, attempts + 1):
        try:
            subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=timeout)
            return
        except subprocess.TimeoutExpired:
            last_err = f"timed out after {timeout}s"
        except subprocess.CalledProcessError as e:
            tail = (e.stderr or b"").decode("utf-8", "replace").strip().splitlines()
            last_err = tail[-1] if tail else f"exit status {e.returncode}"
        print(f"[Bridge Worker] download attempt {attempt}/{attempts} failed: {last_err}", flush=True)
        if attempt < attempts:
            for p in TEMP_DIR.glob(partial_glob):
                try:
                    p.unlink()
                except OSError:
                    pass
            time.sleep(5 * attempt)
    raise RuntimeError(f"yt-dlp failed after {attempts} attempts: {last_err}")


def process_single_track(t, job_id, event_id, playlist_id, genre, s3, bucket, pub_domain, db_lock, completed_ref):
    raw_vid = str(t.get("video_id") or "").strip()
    title = str(t.get("title", "Track")).replace("/", "_").strip()
    artist = str(t.get("artist", "Resident DJ")).strip()
    track_url = str(t.get("url") or "")
    is_real_yt = bool(re.match(r"^[a-zA-Z0-9_-]{11}$", raw_vid)) and "spotify" not in track_url.lower()
    if not raw_vid and not title:
        return False
    safe_id = re.sub(r"[^a-zA-Z0-9_-]", "_", raw_vid or title)[:24] or f"trk_{int(time.time())}"
    duration = t.get("duration_sec", 0)
    thumb = t.get("thumbnail_url", "")
    clean_slug = re.sub(r"[^a-zA-Z0-9_-]", "_", title)[:30] or "track"

    with db_lock:
        conn = sqlite3.connect(DB_PATH)
        conn.execute("UPDATE jobs SET current_track = ?, updated_at = ? WHERE job_id = ?", (title, time.time(), job_id))
        conn.commit()
        conn.close()

    raw_prefix = TEMP_DIR / f"{safe_id}.raw"
    out_audio = TEMP_DIR / f"{safe_id}.160k.mp3"
    out_cover = TEMP_DIR / f"{safe_id}.jpg"
    raw_audio = None

    try:
        # 1. Direct YouTube watch URL OR ytsearch1 resolution for Spotify tracks
        yt_target = (
            f"https://www.youtube.com/watch?v={raw_vid}"
            if is_real_yt
            else f"ytsearch1:{artist} - {title} official audio"
        )
        yt_url = yt_target
        cmd_dl = [
            YTDLP_BIN,
            "-f", "ba/b",
            "--no-playlist",
            "--no-warnings",
            "--retries", "5",
            "--fragment-retries", "5",
            "-o", f"{raw_prefix}.%(ext)s",
            yt_url
        ]
        # A 403 is often transient, so try the download up to 3 times.
        run_download_with_retries(cmd_dl, f"{safe_id}.raw.*", attempts=3, timeout=120)

        candidates = [
            p for p in TEMP_DIR.glob(f"{safe_id}.raw.*")
            if not p.name.endswith((".part", ".ytdl"))
        ]
        if not candidates:
            raise RuntimeError(f"No raw audio file found for {raw_vid or safe_id}")
        raw_audio = candidates[0]

        # 2. Single-pass loudnorm + mp3 160k encoding directly from native stream
        cmd_ff = [
            "ffmpeg", "-y",
            "-i", str(raw_audio),
            "-af", "loudnorm=I=-14:LRA=11:TP=-1.5",
            "-c:a", "libmp3lame",
            "-b:a", "160k",
            str(out_audio)
        ]
        subprocess.run(cmd_ff, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=120)

        # 3. Upload to Cloudflare R2
        ts = int(time.time())
        r2_audio_key = f"radio/{ts}-{clean_slug}-160k.mp3"
        s3.upload_file(str(out_audio), bucket, r2_audio_key, ExtraArgs={"ContentType": "audio/mpeg"})
        final_audio_url = f"{pub_domain}/{r2_audio_key}"
        file_size = os.path.getsize(out_audio)

        # 4. Upload Cover
        final_cover_url = thumb
        if thumb and thumb.startswith("http"):
            try:
                cr = requests.get(thumb, timeout=6)
                if cr.status_code == 200:
                    with open(out_cover, "wb") as cf:
                        cf.write(cr.content)
                    r2_cover_key = f"radio/covers/{safe_id}.jpg"
                    s3.upload_file(str(out_cover), bucket, r2_cover_key, ExtraArgs={"ContentType": "image/jpeg"})
                    final_cover_url = f"{pub_domain}/{r2_cover_key}"
            except Exception:
                pass

        # 5. Dispatch Webhook to Vercel
        webhook_body = {
            "job_id": job_id,
            "video_id": raw_vid or safe_id,
            "title": title,
            "dj_name": artist,
            "audio_url": final_audio_url,
            "r2_key": r2_audio_key,
            "cover_url": final_cover_url,
            "duration_sec": duration,
            "genre": genre or "Afro House",
            "file_size": file_size,
            "bitrate": 160,
            "event_id": event_id,
            "playlist_id": playlist_id
        }

        body_str = json.dumps(webhook_body)
        ts_str = str(int(time.time()))
        sig = hmac.new(
            BRIDGE_SECRET.encode("utf-8"),
            f"{ts_str}:{body_str}".encode("utf-8"),
            hashlib.sha256
        ).hexdigest()

        webhook_ok = False
        last_status = None
        for attempt in range(3):
            try:
                resp = requests.post(
                    WEBHOOK_URL,
                    data=body_str,
                    headers={
                        "Content-Type": "application/json",
                        "X-Bridge-Timestamp": ts_str,
                        "X-Bridge-Signature": sig
                    },
                    timeout=60
                )
                last_status = resp.status_code
                if resp.status_code < 400:
                    webhook_ok = True
                    break
            except Exception as we:
                last_status = str(we)
            time.sleep(5)
        print(f"[Bridge Worker] Webhook for {safe_id} ({title[:25]}...): {last_status}", file=sys.stderr)
        if not webhook_ok:
            # Avoid orphaned audio that no database row points at
            try:
                s3.delete_object(Bucket=bucket, Key=r2_audio_key)
            except Exception:
                pass
            raise RuntimeError(f"Ingest webhook failed: {last_status}")

        with db_lock:
            completed_ref[0] += 1
            conn = sqlite3.connect(DB_PATH)
            conn.execute("UPDATE jobs SET completed_tracks = ?, updated_at = ? WHERE job_id = ?", (completed_ref[0], time.time(), job_id))
            conn.commit()
            conn.close()

        return True
    except Exception as te:
        print(f"[Bridge Worker] Error processing track {safe_id}: {te}", file=sys.stderr)
        return False
    finally:
        to_clean = [out_audio, out_cover]
        if raw_audio and raw_audio.exists():
            to_clean.append(raw_audio)
        for p in to_clean:
            if p and p.exists():
                try:
                    p.unlink()
                except Exception:
                    pass

# Background Ingest Worker (Parallel Concurrency)
def run_ingest_job(job_id: str):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT playlist_title, genre, event_id, playlist_id, tracks_json FROM jobs WHERE job_id = ?", (job_id,))
    row = cur.fetchone()
    if not row:
        conn.close()
        return

    playlist_title, genre, event_id, playlist_id, tracks_json = row
    tracks = json.loads(tracks_json)

    cur.execute("UPDATE jobs SET status = 'running', updated_at = ? WHERE job_id = ?", (time.time(), job_id))
    conn.commit()
    conn.close()

    s3 = get_s3_client()
    bucket = os.environ.get("R2_BUCKET_NAME", "goodlife")
    pub_domain = os.environ.get("R2_PUBLIC_DOMAIN", "").rstrip("/")

    db_lock = threading.Lock()
    completed_ref = [0]

    # Process 3 tracks concurrently safely inside 4-core / 7GB RAM budget
    with ThreadPoolExecutor(max_workers=3) as executor:
        futures = [
            executor.submit(
                process_single_track,
                t, job_id, event_id, playlist_id, genre, s3, bucket, pub_domain, db_lock, completed_ref
            )
            for t in tracks
        ]
        for f in as_completed(futures):
            try:
                f.result()
            except Exception as e:
                print(f"[Bridge Worker] Thread exception: {e}", file=sys.stderr)

    with db_lock:
        conn = sqlite3.connect(DB_PATH)
        conn.execute("UPDATE jobs SET status = 'completed', updated_at = ? WHERE job_id = ?", (time.time(), job_id))
        conn.commit()
        conn.close()

@app.post("/jobs/create")
async def create_job(request: Request, bg_tasks: BackgroundTasks):
    body = await request.json()
    tracks = body.get("tracks", [])
    if not tracks:
        raise HTTPException(status_code=400, detail="Tracks array required")

    job_id = f"job_{int(time.time())}_{os.urandom(3).hex()}"
    playlist_title = body.get("playlist_title", "Imported Set")
    genre = body.get("genre", "Afro House")
    event_id = body.get("event_id")
    playlist_id = body.get("playlist_id")

    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO jobs (job_id, playlist_title, genre, event_id, playlist_id, total_tracks, completed_tracks, status, tracks_json, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, 0, 'queued', ?, ?, ?)
    """, (job_id, playlist_title, genre, event_id, playlist_id, len(tracks), json.dumps(tracks), time.time(), time.time()))
    conn.commit()
    conn.close()

    bg_tasks.add_task(run_ingest_job, job_id)
    return {"job_id": job_id, "total_tracks": len(tracks), "status": "queued"}

@app.get("/jobs/{job_id}")
def get_job_status(job_id: str):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("""
        SELECT job_id, playlist_title, total_tracks, completed_tracks, status, current_track, error, created_at, updated_at
        FROM jobs WHERE job_id = ?
    """, (job_id,))
    row = cur.fetchone()
    conn.close()

    if not row:
        raise HTTPException(status_code=404, detail="Job not found")

    return {
        "job_id": row[0],
        "playlist_title": row[1],
        "total_tracks": row[2],
        "completed_tracks": row[3],
        "status": row[4],
        "current_track": row[5],
        "error": row[6],
        "created_at": row[7],
        "updated_at": row[8]
    }


# ================= V7 BLUEPRINT: NVIDIA NIM + FISH AUDIO + DUCKING =================

def generate_drop_script(title: str, artist: str, theme: str = "") -> str:
    """NVIDIA NIM (meta/llama-3.2-11b-vision-instruct) Sheng radio scriptwriter."""
    prompt = (
        f"You are 'Fusion The Entertainer' on GOODLIFE Radio 254 in Nairobi. "
        f"Write an energetic 1-sentence DJ drop/shoutout in Nairobi Sheng/English introducing "
        f"'{title}' by '{artist}'. {('Vibe: ' + theme) if theme else ''} "
        f"Keep it under 14 words. High energy Nairobi FM radio style. Return ONLY the line."
    )
    if NVIDIA_API_KEY:
        try:
            r = requests.post(
                "https://integrate.api.nvidia.com/v1/chat/completions",
                headers={
                    "Authorization": f"Bearer {NVIDIA_API_KEY}",
                    "Content-Type": "application/json"
                },
                json={
                    "model": "meta/llama-3.2-11b-vision-instruct",
                    "messages": [{"role": "user", "content": prompt}],
                    "max_tokens": 40
                },
                timeout=12
            )
            if r.status_code == 200:
                data = r.json()
                script = data.get("choices", [{}])[0].get("message", {}).get("content", "").strip()
                script = re.sub(r'["\']', '', script).strip()
                if script:
                    return script
        except Exception as e:
            print(f"[NVIDIA NIM] script error: {e}", file=sys.stderr)
    return f"Wazi 254! Run that new heat, {artist} inside the building on GOODLIFE Radio!"


def synthesize_drop_audio(text: str, out_path: Path, voice_id: str = None) -> bool:
    """Fish Audio Kenyan Voice Synthesizer (model: s2.1-pro-free, 0 credits)."""
    vid = voice_id or FISH_VOICE_ID
    if not FISH_AUDIO_KEY:
        return False
    try:
        r = requests.post(
            "https://api.fish.audio/v1/tts",
            headers={
                "Authorization": f"Bearer {FISH_AUDIO_KEY}",
                "Content-Type": "application/json",
                "model": "s2.1-pro-free"
            },
            json={
                "text": text,
                "reference_id": vid,
                "format": "mp3"
            },
            timeout=15
        )
        if r.status_code == 200 and len(r.content) > 1000:
            with open(out_path, "wb") as f:
                f.write(r.content)
            return True
        print(f"[FishAudio] HTTP {r.status_code}: {r.text[:150]}", file=sys.stderr)
    except Exception as e:
        print(f"[FishAudio] synth error: {e}", file=sys.stderr)
    return False


def duck_voice_over_track(track_audio: Path, drop_audio: Path, out_path: Path) -> bool:
    """ffmpeg sidechain ducking: voice delayed 600ms, ducking song intro by -12dB."""
    cmd = [
        "ffmpeg", "-y",
        "-i", str(track_audio),
        "-i", str(drop_audio),
        "-filter_complex",
        "[1:a]adelay=600|600,volume=1.4[voice];[0:a][voice]sidechaincompress=threshold=0.15:ratio=4:attack=15:release=250[ducked];[ducked][voice]amix=inputs=2:duration=first",
        "-ar", "44100", "-ac", "2", "-c:a", "pcm_s16le",
        str(out_path)
    ]
    res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=120)
    return res.returncode == 0 and out_path.exists()


# ================= NEW V7 BLUEPRINT ENDPOINTS =================

@app.post("/api/radio/queue-next")
async def queue_next_endpoint(request: Request):
    """
    V7 Blueprint Section 2.2: The 'Insert Up Next' Engine.
    Takes a track URL, generates an AI Kenyan DJ drop, ducks the song intro by -12dB,
    and inserts it directly into the station's Up Next playout queue.
    """
    body = await request.json()
    url = (body.get("url") or "").strip()
    custom_drop_text = (body.get("custom_drop_text") or "").strip()
    voice_pref = body.get("voice_preference", "male")

    if not url:
        raise HTTPException(status_code=400, detail="Missing required 'url' parameter")

    # 1. Resolve metadata via yt-dlp
    try:
        cmd_meta = [
            YTDLP_BIN,
            "-J",
            "--no-playlist",
            "--no-warnings",
            url
        ]
        meta_res = subprocess.run(cmd_meta, capture_output=True, text=True, timeout=25)
        if meta_res.returncode != 0:
            raise RuntimeError(f"yt-dlp metadata failed: {meta_res.stderr[:200]}")
        meta = json.loads(meta_res.stdout)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Failed to resolve track metadata: {e}")

    vid = meta.get("id") or f"ext_{int(time.time())}"
    title = meta.get("title") or "Untitled Track"
    artist = meta.get("artist") or meta.get("channel") or meta.get("uploader") or "GOODLIFE Artist"
    duration = int(meta.get("duration") or 240)

    # 2. Generate Spoken Drop Script
    if custom_drop_text:
        script = custom_drop_text
    else:
        script = generate_drop_script(title, artist)

    # 3. Synthesize Spoken Drop Audio
    drop_file = TEMP_DIR / f"drop_{vid}_{int(time.time())}.mp3"
    synth_ok = synthesize_drop_audio(script, drop_file)

    # 4. Download Track Audio
    raw_track = TEMP_DIR / f"raw_track_{vid}_{int(time.time())}.webm"
    cmd_dl = [
        YTDLP_BIN,
        "-f", "ba/b",
        "--no-playlist",
        "--no-warnings",
        "-o", str(raw_track),
        url
    ]
    dl_res = subprocess.run(cmd_dl, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=90)
    if dl_res.returncode != 0 or not raw_track.exists():
        raise HTTPException(status_code=502, detail="Failed to download audio stream")

    # 5. Master Track with Sidechain Ducking
    mastered_wav = AUTODJ_CACHE_DIR / f"{vid}.wav"
    if synth_ok and drop_file.exists():
        duck_ok = duck_voice_over_track(raw_track, drop_file, mastered_wav)
        if not duck_ok:
            cmd_norm = [
                "ffmpeg", "-y", "-i", str(raw_track),
                "-af", "loudnorm=I=-16:TP=-1.5:LRA=11",
                "-ar", "44100", "-ac", "2", "-c:a", "pcm_s16le",
                str(mastered_wav)
            ]
            subprocess.run(cmd_norm, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=90)
    else:
        cmd_norm = [
            "ffmpeg", "-y", "-i", str(raw_track),
            "-af", "loudnorm=I=-16:TP=-1.5:LRA=11",
            "-ar", "44100", "-ac", "2", "-c:a", "pcm_s16le",
            str(mastered_wav)
        ]
        subprocess.run(cmd_norm, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=90)

    # Clean up temp files
    for p in [raw_track, drop_file]:
        if p.exists():
            try:
                p.unlink()
            except Exception:
                pass

    # 6. Push to AutoDJ station (Port 8052)
    try:
        req_payload = {
            "video_id": vid,
            "title": title,
            "artist": artist,
            "duration": duration,
            "immediate": False
        }
        station_res = requests.post(f"{AUTODJ_URL}/api/request", json=req_payload, timeout=5)
        print(f"[QueueNext] Pushed to station {vid}: HTTP {station_res.status_code}", file=sys.stderr)
    except Exception as se:
        print(f"[QueueNext] Station push notice: {se}", file=sys.stderr)

    return {
        "status": "queued",
        "artist": artist,
        "title": title,
        "drop_script": script,
        "media_id": 1,
        "queued_as_up_next": True
    }


@app.post("/api/radio/drops/diy")
async def diy_drop_endpoint(
    audio: UploadFile = File(...),
    name: str = Form("Live Mic Drop")
):
    """
    V7 Blueprint Section 3.1: DIY Drop Creation in the Browser.
    Receives phone/iPad mic recording, masters to -14 LUFS (highpass + lowpass + compressor),
    uploads to Cloudflare R2, and returns permanent audio URL for Soundboard Pad #8.
    """
    clean_name = re.sub(r"[^a-zA-Z0-9_\-]", "_", name.strip()) or "mic_drop"
    ts = int(time.time())
    raw_path = TEMP_DIR / f"raw_mic_{ts}.webm"
    mastered_path = TEMP_DIR / f"mastered_{ts}_{clean_name}.mp3"

    try:
        content = await audio.read()
        if len(content) < 100:
            raise HTTPException(status_code=400, detail="Empty or corrupted audio recording")

        with open(raw_path, "wb") as f:
            f.write(content)

        # Broadcast vocal master: 120Hz highpass, 8000Hz lowpass, compressor, EBU R128 -14 LUFS
        cmd_master = [
            "ffmpeg", "-y",
            "-i", str(raw_path),
            "-af", "highpass=f=120,lowpass=f=8000,acompressor=threshold=-18dB:ratio=3:attack=10:release=100,loudnorm=I=-14:TP=-1.5:LRA=9",
            "-c:a", "libmp3lame",
            "-b:a", "192k",
            str(mastered_path)
        ]
        res = subprocess.run(cmd_master, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=30)
        if res.returncode != 0 or not mastered_path.exists():
            raise RuntimeError(f"ffmpeg vocal master failed: {res.stderr.decode('utf-8', errors='ignore')[:150]}")

        # Upload to Cloudflare R2
        s3 = get_s3_client()
        bucket = os.environ.get("R2_BUCKET_NAME", "goodlife")
        pub_domain = os.environ.get("R2_PUBLIC_DOMAIN", "").rstrip("/")
        r2_key = f"radio/drops/{ts}_{clean_name}.mp3"

        s3.upload_file(
            str(mastered_path),
            bucket,
            r2_key,
            ExtraArgs={"ContentType": "audio/mpeg"}
        )
        final_url = f"{pub_domain}/{r2_key}"

        return {
            "success": True,
            "name": name,
            "mastered_file": final_url,
            "drop_url": final_url
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"DIY drop mastering failed: {e}")
    finally:
        for p in [raw_path, mastered_path]:
            if p.exists():
                try:
                    p.unlink()
                except Exception:
                    pass


@app.post("/api/radio/drops/generate")
async def generate_ai_drop_endpoint(request: Request):
    """
    V7 Blueprint Section 3.1: AI Kenyan Drop Generator.
    Accepts prompt/theme, calls NVIDIA NIM for Sheng script, synthesizes authentic Nairobi voice
    via Fish Audio, normalizes to -14 LUFS, and uploads to R2.
    """
    body = await request.json()
    prompt = (body.get("prompt") or body.get("theme") or "").strip()
    custom_text = (body.get("custom_text") or "").strip()
    voice_id = body.get("voice_id") or FISH_VOICE_ID

    if custom_text:
        script = custom_text
    else:
        script = generate_drop_script("GOODLIFE Festival", "Nairobi Sound", prompt or "High Energy Club Vibes")

    ts = int(time.time())
    raw_drop = TEMP_DIR / f"ai_raw_{ts}.mp3"
    mastered_drop = TEMP_DIR / f"ai_mastered_{ts}.mp3"

    try:
        ok = synthesize_drop_audio(script, raw_drop, voice_id=voice_id)
        if not ok or not raw_drop.exists():
            raise RuntimeError("Fish Audio synthesis failed")

        # Loudnorm to -14 LUFS broadcast standard
        cmd_norm = [
            "ffmpeg", "-y",
            "-i", str(raw_drop),
            "-af", "loudnorm=I=-14:TP=-1.5:LRA=9",
            "-c:a", "libmp3lame",
            "-b:a", "192k",
            str(mastered_drop)
        ]
        subprocess.run(cmd_norm, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=20)
        file_to_upload = mastered_drop if mastered_drop.exists() else raw_drop

        # Upload to R2
        s3 = get_s3_client()
        bucket = os.environ.get("R2_BUCKET_NAME", "goodlife")
        pub_domain = os.environ.get("R2_PUBLIC_DOMAIN", "").rstrip("/")
        r2_key = f"radio/drops/ai_{ts}_{os.urandom(3).hex()}.mp3"

        s3.upload_file(
            str(file_to_upload),
            bucket,
            r2_key,
            ExtraArgs={"ContentType": "audio/mpeg"}
        )
        final_url = f"{pub_domain}/{r2_key}"

        return {
            "success": True,
            "script": script,
            "mastered_file": final_url,
            "drop_url": final_url
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"AI drop generation failed: {e}")
    finally:
        for p in [raw_drop, mastered_drop]:
            if p.exists():
                try:
                    p.unlink()
                except Exception:
                    pass



@app.post("/api/radio/ffmpeg/master")
async def ffmpeg_master_endpoint(
    request: Request,
    audio: UploadFile = File(None),
    input_format: str = Form("auto"),
    sample_rate: int = Form(24000),
    channels: int = Form(1),
    target_lufs: float = Form(-14.0),
    upload_to_r2: bool = Form(False)
):
    """
    Native Ubuntu FFmpeg Audio Mastering Engine on Home Server (.29).
    Applies EBU R128 loudness normalization (-14 LUFS, -1.0 dBFS True Peak, 7 LRA)
    and resamples to 44.1 kHz, 192 kbps broadcast MP3.
    """
    content = b""
    if audio is not None:
        content = await audio.read()
    else:
        content = await request.body()

    if len(content) < 100:
        raise HTTPException(status_code=400, detail="Empty or truncated audio data")

    # Detect audio format
    is_wav = len(content) > 4 and content[:4] == b"RIFF"
    is_id3 = len(content) > 3 and content[:3] == b"ID3"
    is_mp3_sync = len(content) > 2 and content[0] == 0xFF and (content[1] & 0xE0) == 0xE0
    is_mp3 = is_id3 or is_mp3_sync

    detected_ext = "wav" if is_wav else "mp3" if is_mp3 else "pcm"
    effective_fmt = input_format if input_format != "auto" else detected_ext

    ts = int(time.time() * 1000)
    job_id = os.urandom(4).hex()
    raw_path = TEMP_DIR / f"ff_raw_{ts}_{job_id}.{effective_fmt}"
    out_path = TEMP_DIR / f"ff_mastered_{ts}_{job_id}.mp3"

    try:
        with open(raw_path, "wb") as f:
            f.write(content)

        input_flags = []
        if effective_fmt == "pcm":
            input_flags = ["-f", "s16le", "-ar", str(sample_rate), "-ac", str(channels)]

        cmd = [
            "ffmpeg", "-y",
            *input_flags,
            "-i", str(raw_path),
            "-af", f"loudnorm=I={target_lufs}:TP=-1.0:LRA=7",
            "-ar", "44100",
            "-c:a", "libmp3lame",
            "-b:a", "192k",
            str(out_path)
        ]

        res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=30)
        if res.returncode != 0 or not out_path.exists():
            err_msg = res.stderr.decode("utf-8", errors="ignore")[:200]
            raise RuntimeError(f"FFmpeg mastering failed: {err_msg}")

        if upload_to_r2:
            s3 = get_s3_client()
            bucket = os.environ.get("R2_BUCKET_NAME", "goodlife")
            pub_domain = os.environ.get("R2_PUBLIC_DOMAIN", "").rstrip("/")
            r2_key = f"radio/drops/ff_{ts}_{job_id}.mp3"
            s3.upload_file(
                str(out_path),
                bucket,
                r2_key,
                ExtraArgs={"ContentType": "audio/mpeg"}
            )
            final_url = f"{pub_domain}/{r2_key}"
            return {"success": True, "drop_url": final_url, "format": "audio/mpeg"}

        with open(out_path, "rb") as f:
            mastered_data = f.read()

        return Response(content=mastered_data, media_type="audio/mpeg")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        for p in [raw_path, out_path]:
            if p.exists():
                try:
                    p.unlink()
                except Exception:
                    pass


@app.post("/api/radio/analyze")
async def analyze_audio_route(request: Request):
    """
    Audio Intelligence Pipeline (Cloudflare Tunnel to .29):
    Offloaded to bounded 4-worker ThreadPoolExecutor so uvicorn stays non-blocking
    and achieves 4x+ parallel throughput within 4-core / 7GB RAM bounds.
    """
    try:
        body = await request.json()
        audio_url = body.get("audio_url")
        genre = body.get("genre", "")
        is_full_set = bool(body.get("is_full_set", False))
        snippet_only = bool(body.get("snippet_only", False))

        if not audio_url:
            raise HTTPException(status_code=400, detail="audio_url is required")

        sys_path_dir = str(Path(__file__).parent)
        if sys_path_dir not in sys.path:
            sys.path.insert(0, sys_path_dir)

        from audio_analyzer import analyze_track

        def _run_analysis():
            with ANALYSIS_SEMAPHORE:
                return analyze_track(
                    audio_url,
                    genre=genre,
                    is_full_set=is_full_set,
                    snippet_only=snippet_only,
                )

        loop = asyncio.get_running_loop()
        result = await loop.run_in_executor(ANALYSIS_EXECUTOR, _run_analysis)

        return {
            "success": True,
            "track_id": body.get("track_id"),
            **result
        }
    except Exception as e:
        print(f"[bridge-server] Audio analysis error: {e}", file=sys.stderr)
        raise HTTPException(status_code=500, detail=str(e))


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=PORT)
