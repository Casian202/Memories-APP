"""
Music library routes.

Endpoints:
- GET    /api/music            — list local tracks
- POST   /api/music            — upload an audio file
- DELETE /api/music/{id}       — delete a track
- GET    /api/music/search     — search free music online (Audius → Archive.org)
- POST   /api/music/fetch      — download an online track into the library
"""
import os
import re
import uuid
import subprocess
import urllib.parse
import urllib.request
from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, status, UploadFile, File, Form
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, desc
import aiofiles

from app.database import get_db
from app.models.user import User
from app.models.music import MusicTrack
from app.services.music_search_service import search_online
from app.utils.security import get_current_user
from app.config import settings

router = APIRouter()

# ---- Music library constants ----
MUSIC_DIR = os.path.join(settings.UPLOAD_DIR, "music")  # data/music/ inside the container
ALLOWED_AUDIO_TYPES = {
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
    "audio/mp4": "m4a",
    "audio/x-m4a": "m4a",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/ogg": "ogg",
    "audio/opus": "opus",
    "audio/aac": "aac",
    "audio/flac": "flac",
    "audio/webm": "weba",
    "audio/musepack": "ape",
}
MAX_UPLOAD_BYTES = 50 * 1024 * 1024  # 50MB for local uploads
MAX_FETCH_BYTES = 30 * 1024 * 1024   # 30MB hard limit for online fetches
FETCH_TIMEOUT = 60                   # seconds


def _safe_audio_name(name: str) -> str:
    """Sanitize a filename: strip path components and dangerous characters."""
    base = os.path.basename(name or "").strip()
    base = re.sub(r"[^A-Za-z0-9._\- ]", "_", base)
    base = re.sub(r"\s+", "_", base)
    return base[:200] or f"track_{uuid.uuid4().hex[:8]}"


def _probe_duration(file_path: str) -> Optional[float]:
    """Try to read duration with ffprobe (best effort, no hard dependency)."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", file_path],
            capture_output=True, text=True, timeout=10,
        )
        if out.returncode == 0 and out.stdout.strip():
            return float(out.stdout.strip())
    except Exception:
        pass
    return None


class MusicFetchBody(BaseModel):
    """Body for POST /api/music/fetch — either a direct URL or a search result id."""
    url: Optional[str] = None
    id: Optional[str] = None
    title: Optional[str] = None


@router.get("/music", response_model=List[dict])
async def get_music_tracks(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Get all music tracks in the library."""
    result = await db.execute(select(MusicTrack).order_by(desc(MusicTrack.created_at)))
    tracks = result.scalars().all()
    return [
        {
            "id": t.id,
            "title": t.title,
            "artist": t.artist,
            "filename": t.filename,
            "file_path": t.file_path,
            "duration_s": t.duration_s,
            "source": t.source,
            "source_url": t.source_url,
            "created_at": t.created_at,
        }
        for t in tracks
    ]


@router.post("/music")
async def upload_music(
    title: str = Form(...),
    artist: Optional[str] = Form(None),
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Upload a local audio file to the music library."""
    content_type = (file.content_type or "").lower().split(";")[0].strip()
    if content_type not in ALLOWED_AUDIO_TYPES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Tip fișier nepermis: {content_type}"
        )

    os.makedirs(MUSIC_DIR, exist_ok=True)
    ext = ALLOWED_AUDIO_TYPES[content_type]
    final_filename = f"{uuid.uuid4()}.{ext}"
    final_path = os.path.join(MUSIC_DIR, final_filename)

    total_size = 0
    async with aiofiles.open(final_path, "wb") as out_f:
        while True:
            chunk = await file.read(1024 * 1024)
            if not chunk:
                break
            total_size += len(chunk)
            if total_size > MAX_UPLOAD_BYTES:
                await out_f.close()
                os.remove(final_path)
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Fișier prea mare. Maxim {MAX_UPLOAD_BYTES // (1024 * 1024)}MB"
                )
            await out_f.write(chunk)

    if total_size == 0:
        os.remove(final_path)
        raise HTTPException(status_code=400, detail="Fișier gol")

    duration_s = _probe_duration(final_path)
    rel_path = os.path.join("music", final_filename)

    track = MusicTrack(
        title=title.strip()[:255],
        artist=(artist or "").strip()[:255] or None,
        filename=final_filename,
        file_path=rel_path,
        duration_s=duration_s,
        source="local",
    )
    db.add(track)
    await db.commit()
    await db.refresh(track)

    return {
        "message": "Piesa a fost încărcată cu succes",
        "track": {
            "id": track.id,
            "title": track.title,
            "artist": track.artist,
            "filename": track.filename,
            "file_path": track.file_path,
            "duration_s": track.duration_s,
            "source": track.source,
            "source_url": track.source_url,
            "created_at": track.created_at,
        }
    }


@router.delete("/music/{track_id}")
async def delete_music_track(
    track_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Delete a music track (DB row + file on disk)."""
    result = await db.execute(select(MusicTrack).where(MusicTrack.id == track_id))
    track = result.scalar_one_or_none()

    if not track:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Piesa nu a fost găsită"
        )

    # Delete the file (best effort)
    abs_path = os.path.join(settings.UPLOAD_DIR, track.file_path)
    try:
        if os.path.exists(abs_path):
            os.remove(abs_path)
    except OSError:
        pass

    await db.delete(track)
    return {"message": "Piesa a fost ștearsă cu succes"}


@router.get("/music/search")
async def search_music_online(
    q: str,
    current_user: User = Depends(get_current_user),
):
    """Search free music online (Audius first, Archive.org as fallback)."""
    if not q or not q.strip():
        raise HTTPException(status_code=400, detail="Parametrul q este obligatoriu")
    try:
        results = search_online(q.strip(), limit=20)
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Căutarea online a eșuat: {e}"
        )
    return {"query": q.strip(), "count": len(results), "results": results}


@router.post("/music/fetch")
async def fetch_online_track(
    body: MusicFetchBody,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Download an online track by URL (or Audius search id) into the library."""
    url = (body.url or "").strip()
    if not url and body.id:
        # Audius track id from a previous /music/search call
        url = f"https://discoveryprovider.audius.co/v1/tracks/{body.id}/stream"
    if not url:
        raise HTTPException(status_code=400, detail="URL sau id este obligatoriu")

    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise HTTPException(status_code=400, detail="Doar URL-uri http/https sunt permise")

    req = urllib.request.Request(url, headers={"User-Agent": "MemoriesApp/1.0"})
    try:
        resp = urllib.request.urlopen(req, timeout=FETCH_TIMEOUT)
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Descărcarea a eșuat: {e}"
        )

    with resp:
        content_type = (resp.headers.get("Content-Type") or "").lower().split(";")[0].strip()
        if not content_type.startswith("audio/") and content_type not in ("application/octet-stream",):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Conținut neaudio: {content_type}"
            )
        declared_len = resp.headers.get("Content-Length")
        if declared_len and int(declared_len) > MAX_FETCH_BYTES:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Fișier prea mare. Maxim {MAX_FETCH_BYTES // (1024 * 1024)}MB"
            )

        os.makedirs(MUSIC_DIR, exist_ok=True)
        # Guess extension from content type, else from URL
        ext = ALLOWED_AUDIO_TYPES.get(content_type, "")
        if not ext:
            ext = os.path.splitext(parsed.path)[1].lower().lstrip(".")
        if ext not in {"mp3", "m4a", "wav", "ogg", "opus", "aac", "flac", "weba", "mp4"}:
            ext = "mp3" if content_type.startswith("audio/") else "bin"

        final_filename = f"{uuid.uuid4()}.{ext}"
        final_path = os.path.join(MUSIC_DIR, final_filename)

        total = 0
        with open(final_path, "wb") as out_f:
            while True:
                chunk = resp.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_FETCH_BYTES:
                    out_f.close()
                    os.remove(final_path)
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=f"Fișier prea mare. Maxim {MAX_FETCH_BYTES // (1024 * 1024)}MB"
                    )
                out_f.write(chunk)

    if total == 0:
        os.remove(final_path)
        raise HTTPException(status_code=502, detail="Descărcare goală")

    duration_s = _probe_duration(final_path)
    rel_path = os.path.join("music", final_filename)

    # Title: explicit body title wins; else Content-Disposition; else URL basename
    disp = resp.headers.get("Content-Disposition") if resp.headers else None
    title = (body.title or "").strip()[:255] or f"Track din {parsed.netloc}"
    if not (body.title or "").strip():
        if disp and "filename=" in disp:
            m = re.search(r'filename="?([^";]+)"?', disp)
            if m:
                title = _safe_audio_name(m.group(1))
        elif parsed.path:
            title = _safe_audio_name(os.path.basename(parsed.path))

    try:
        track = MusicTrack(
            title=title[:255],
            artist=None,
            filename=final_filename,
            file_path=rel_path,
            duration_s=duration_s,
            source="online",
            source_url=url[:500],
        )
        db.add(track)
        await db.commit()
        await db.refresh(track)
    except Exception:
        if os.path.exists(final_path):
            os.remove(final_path)
        raise

    return {
        "message": "Piesa a fost descărcată cu succes",
        "track": {
            "id": track.id,
            "title": track.title,
            "artist": track.artist,
            "filename": track.filename,
            "file_path": track.file_path,
            "duration_s": track.duration_s,
            "source": track.source,
            "source_url": track.source_url,
            "created_at": track.created_at,
        }
    }
