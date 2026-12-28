"""
Moments router: auto-generated video montages from event photos/videos.

Endpoints (all under /api via api_router):
  GET    /moments                  list moments (status, progress)
  POST   /moments                  create + start background render
  GET    /moments/{moment_id}      detail + status + progress
  GET    /moments/{moment_id}/download  download rendered mp4
  DELETE /moments/{moment_id}      delete moment + output file
  GET    /moments/preview          what the auto-selection would pick
"""
import json
import logging
import os
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db
from app.models.moment import Moment
from app.models.user import User
from app.services.moments_service import (
    MOMENTS_SUBDIR,
    get_moment_preview,
    start_background_render,
)
from app.utils.security import get_current_user

logger = logging.getLogger(__name__)

router = APIRouter()


class MomentCreate(BaseModel):
    """Body for POST /moments — all fields optional, sensible defaults."""
    event_id: Optional[int] = None
    event_ids: Optional[list[int]] = None
    title: Optional[str] = None
    music_track_id: Optional[int] = None
    duration_s: float = 30.0
    vertical: bool = False
    mode: str = "mixed"  # mixed | photos | videos
    analyze_actions: bool = False  # LLM (Qwen4) analyzes video clips for action
    style: str = ""  # empty = montage; 'trailer' = movie trailer (LLM EDL)


def _moment_dict(m: Moment) -> dict:
    return {
        "id": m.id,
        "event_id": m.event_id,
        "event_ids": json.loads(m.event_ids) if m.event_ids else None,
        "title": m.title,
        "config": json.loads(m.config) if m.config else None,
        "status": m.status,
        "progress": m.progress,
        "output_path": m.output_path,
        "error_message": m.error_message,
        "created_at": m.created_at.isoformat() if m.created_at else None,
    }


@router.get("/moments", response_model=list)
async def list_moments(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(Moment).where(Moment.deleted_at.is_(None))
        .order_by(Moment.created_at.desc()))
    moments = result.scalars().all()
    return [_moment_dict(m) for m in moments]


@router.post("/moments", status_code=status.HTTP_201_CREATED)
async def create_moment(
    body: MomentCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    config = {
        "mode": body.mode if body.mode in ("mixed", "photos", "videos") else "mixed",
        "duration_s": max(5.0, min(600.0, body.duration_s)),
        "vertical": bool(body.vertical),
        "music_track_id": body.music_track_id,
        "title": body.title,
        "analyze_actions": bool(body.analyze_actions),
        "style": body.style if body.style in ('', 'trailer') else '',
    }
    moment = Moment(
        event_id=body.event_id,
        event_ids=json.dumps(body.event_ids) if body.event_ids else None,
        title=(body.title or "").strip() or None,
        config=json.dumps(config),
        status="pending",
        progress=0,
        created_by=current_user.id,
    )
    db.add(moment)
    await db.commit()
    await db.refresh(moment)
    start_background_render(moment.id)
    return _moment_dict(moment)


@router.get("/moments/preview")
async def preview_moment_selection(
    event_id: Optional[int] = None,
    duration_s: float = 30.0,
    mode: str = "mixed",
    event_ids: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    ids = None
    if event_ids:
        try:
            ids = [int(x) for x in event_ids.split(",") if x.strip()]
        except ValueError:
            ids = None
    return await get_moment_preview(db, event_id=event_id,
                                    duration_s=duration_s, mode=mode,
                                    event_ids=ids)


@router.get("/moments/analyze")
async def analyze_clip_endpoint(
    photo_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Run the LLM action analyzer on a single video clip (no rendering).

    Returns the decision map (is_action, intensity, segments, peak_times,
    suggested rhythm) so the user can see what the model detected.
    """
    from app.models.photo import Photo
    from app.services.action_analyzer_service import analyze_clip
    import tempfile

    result = await db.execute(select(Photo).where(Photo.id == photo_id))
    photo = result.scalar_one_or_none()
    if not photo or photo.media_type != "video":
        raise HTTPException(status_code=404, detail="Clip video negasit")
    full_path = os.path.join(settings.UPLOAD_DIR, photo.file_path)
    if not os.path.isfile(full_path):
        raise HTTPException(status_code=404, detail="Fisierul lipseste de pe disc")
    work = tempfile.mkdtemp(prefix=f"act_{photo_id}_")
    try:
        return analyze_clip(full_path, work)
    finally:
        import shutil
        shutil.rmtree(work, ignore_errors=True)


@router.get("/moments/trash")
async def list_trash(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Moments moved to the trash (soft-deleted), newest first."""
    result = await db.execute(
        select(Moment).where(Moment.deleted_at.isnot(None))
        .order_by(Moment.deleted_at.desc()))
    moments = result.scalars().all()
    return [_moment_dict(m) for m in moments]


@router.post("/moments/{moment_id}/restore", status_code=status.HTTP_200_OK)
async def restore_moment(
    moment_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Bring a trashed moment back to the list."""
    result = await db.execute(select(Moment).where(Moment.id == moment_id))
    moment = result.scalar_one_or_none()
    if not moment:
        raise HTTPException(status_code=404, detail="Moment negasit")
    moment.deleted_at = None
    await db.commit()
    return _moment_dict(moment)


@router.delete("/moments/{moment_id}/purge", status_code=status.HTTP_204_NO_CONTENT)
async def purge_moment(
    moment_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Permanently destroy a trashed moment and its file (explicit only)."""
    result = await db.execute(select(Moment).where(Moment.id == moment_id))
    moment = result.scalar_one_or_none()
    if not moment:
        raise HTTPException(status_code=404, detail="Moment negasit")
    if moment.output_path:
        try:
            full_path = os.path.join(settings.UPLOAD_DIR, moment.output_path)
            if os.path.isfile(full_path):
                os.remove(full_path)
        except OSError:
            logger.warning(f"Could not remove moment file {moment.output_path}")
    await db.delete(moment)
    await db.commit()


@router.get("/moments/{moment_id}")
async def get_moment(
    moment_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(select(Moment).where(Moment.id == moment_id))
    moment = result.scalar_one_or_none()
    if not moment:
        raise HTTPException(status_code=404, detail="Moment negasit")
    return _moment_dict(moment)


@router.get("/moments/{moment_id}/download")
async def download_moment(
    moment_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(select(Moment).where(Moment.id == moment_id))
    moment = result.scalar_one_or_none()
    if not moment:
        raise HTTPException(status_code=404, detail="Moment negasit")
    if not moment.output_path or moment.status != "done":
        raise HTTPException(status_code=404, detail="Momentul nu este disponibil inca")
    full_path = os.path.join(settings.UPLOAD_DIR, moment.output_path)
    if not os.path.isfile(full_path):
        raise HTTPException(status_code=404, detail="Fisierul lipseste de pe disc")
    return FileResponse(full_path, media_type="video/mp4",
                        filename=f"moment_{moment_id}.mp4")


@router.delete("/moments/{moment_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_moment(
    moment_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Soft delete: the moment moves to the trash (deleted_at set) instead of
    being destroyed, so a mistaken delete never loses rendered work. The file
    is kept on disk; it can be restored or purged later."""
    result = await db.execute(select(Moment).where(Moment.id == moment_id))
    moment = result.scalar_one_or_none()
    if not moment:
        raise HTTPException(status_code=404, detail="Moment negasit")
    from datetime import datetime
    moment.deleted_at = datetime.utcnow()
    await db.commit()
