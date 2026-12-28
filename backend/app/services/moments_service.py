"""
Background video montage (moment) generation service.
Selects photos/videos from events, builds an ffmpeg command with Ken Burns
effects, xfade transitions and library music, then renders it in a thread pool
(pattern: transcode_service). Only one render runs at a time.
"""
import asyncio
import json
import logging
import os
import random
import re
import subprocess
import time

from sqlalchemy import select

from app.config import settings
from app.database import async_session
from app.models.moment import Moment
from app.services.action_analyzer_service import analyze_clip
from app.services.trailer_director_service import direct_trailer
from app.models.music import MusicTrack
from app.models.photo import Photo

logger = logging.getLogger(__name__)

MOMENTS_SUBDIR = "moments"
VIDEO_CLIP_S = 5.0              # default clip length for video sources
XFADE_S = 0.6                   # crossfade duration between scenes
PHOTO_SCENE_S = 3.4             # default photo scene length
PHOTO_ZOOM_END = 1.14           # Ken Burns final zoom (more dynamic)
# Varied cinematic transitions, cycled per scene boundary
TRANSITIONS = ["fade", "slideleft", "wipeleft", "circleopen", "dissolve", "slideright", "wipeup"]
PROGRESS_INTERVAL = 2.0         # seconds between progress polls
MAX_SCENES = 40                 # hard cap for memory/cpu

_render_lock = None             # lazily created asyncio.Lock (max 1 render)

_FONTS = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
]


def _get_render_lock():
    global _render_lock
    if _render_lock is None:
        _render_lock = asyncio.Lock()
    return _render_lock


def _abs_path(file_path: str) -> str:
    if os.path.isabs(file_path):
        return file_path
    return os.path.join(settings.UPLOAD_DIR, file_path)


def _find_font() -> str:
    for font in _FONTS:
        if os.path.exists(font):
            return font
    return ""


def _ffprobe_duration(file_path: str) -> float:
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", file_path],
            capture_output=True, text=True, timeout=10,
        )
        if out.returncode == 0 and out.stdout.strip():
            return max(0.1, float(out.stdout.strip()))
    except Exception:
        pass
    return 0.0


def _drawtext_escape(text: str) -> str:
    text = re.sub(r"['\\%:]", lambda m: "\\" + m.group(0), text)
    return text


async def _load_media(db, event_id: int = None, event_ids: list = None):
    """Photos/videos, chronologically ordered (event date, created_at, filename).

    event_ids (list) takes precedence: media from all listed events, merged and
    re-sorted chronologically. Falls back to a single event_id, or everything.
    """
    query = select(Photo).where(Photo.media_type.in_(["image", "video"]))
    if event_ids:
        query = query.where(Photo.event_id.in_(event_ids))
    elif event_id is not None:
        query = query.where(Photo.event_id == event_id)
    result = await db.execute(query)
    photos = list(result.scalars().all())
    from app.models.event import Event
    ev_result = await db.execute(select(Event))
    ev_dates = {e.id: e.event_date for e in ev_result.scalars().all()}
    photos.sort(key=lambda p: (str(ev_dates.get(p.event_id) or ""),
                               str(p.created_at or ""), p.filename or ""))
    return photos


def _select_scene_durations(items, target_s, action_map=None):
    """Per-scene durations: photos ~3.4s, videos 4-6s; trim from the end to target.

    When `action_map` (photo_id -> analyzer result) is provided, action clips
    get shorter, punchier cuts (faster rhythm) and calm clips get longer ones.
    """
    rng = random.Random(int(target_s))
    entries = []
    for item, media_type, path in items:
        if media_type == "video":
            base = min(VIDEO_CLIP_S, _ffprobe_duration(path) or VIDEO_CLIP_S)
            act = (action_map or {}).get(item.id)
            if act and act.get("is_action"):
                intensity = act.get("intensity", "medium")
                if intensity == "high":
                    base = max(2.0, base * 0.55)   # punchy fast cuts
                elif intensity == "medium":
                    base = max(2.5, base * 0.75)
                else:
                    base = max(3.0, base * 0.9)
            clip = max(2.0, base)
            entries.append((item, media_type, path, round(clip, 2)))
        else:
            entries.append((item, media_type, path, PHOTO_SCENE_S))
    total = sum(d for *_, d in entries)
    while len(entries) > 1 and total > target_s:
        total -= entries[-1][3]
        entries.pop()
    return entries, round(total, 2)


async def get_moment_preview(db, event_id: int = None, duration_s: float = 30.0,
                             mode: str = "mixed", event_ids: list = None):
    """Automatic selection preview (no rendering)."""
    photos = await _load_media(db, event_id, event_ids)
    if mode == "photos":
        photos = [p for p in photos if p.media_type == "image"]
    elif mode == "videos":
        photos = [p for p in photos if p.media_type == "video"]
    items = [(p, p.media_type, _abs_path(p.file_path))
             for p in photos if os.path.isfile(_abs_path(p.file_path))]
    items = items[:MAX_SCENES]
    if not items:
        return {"selected": [], "estimated_duration_s": 0.0,
                "photo_count": 0, "video_count": 0}
    entries, total = _select_scene_durations(items, duration_s)
    return {
        "selected": [
            {"photo_id": item.id, "filename": item.filename,
             "media_type": mt, "duration_s": d}
            for item, mt, _, d in entries
        ],
        "estimated_duration_s": total,
        "photo_count": sum(1 for _, mt, _, _ in entries if mt == "image"),
        "video_count": sum(1 for _, mt, _, _ in entries if mt == "video"),
    }


def _build_command(entries, music_path, out_path, W, H, fps, title, font_path):
    """Full ffmpeg command: scene normalization, Ken Burns, xfade, title, music.

    Cinematic pass: varied transitions per boundary, dynamic zoom with real
    pan, warm color grade, elegant intro title (fade in) + subtle watermark,
    and a final fade-out over the last scene.
    """
    cmd = ["ffmpeg", "-y"]
    n = len(entries)
    for i, (_, mt, path, dur) in enumerate(entries):
        if mt == "image":
            cmd += ["-loop", "1", "-t", f"{dur:.2f}", "-i", path]
        else:
            cmd += ["-t", f"{dur:.2f}", "-i", path]
    music_idx = None
    if music_path:
        cmd += ["-i", music_path]
        music_idx = len(entries)

    W_, H_ = str(W), str(H)
    filter_parts = []

    # Per-scene video normalization + Ken Burns with real pan (alternate dirs)
    for i, (_, mt, _, dur) in enumerate(entries):
        base = (f"[{i}:v]scale={W_}:{H_}:force_original_aspect_ratio=increase,"
                f"crop={W_}:{H_},setsar=1,fps={fps},format=yuv420p")
        if mt == "image":
            inc = PHOTO_ZOOM_END / max(1.0, dur * fps)
            # 4 pan directions cycled, so consecutive photos feel different
            direction = i % 4
            if direction == 0:   # zoom in, pan left
                xf = "x='(iw-iw/zoom)*(on/({N}))':y='ih/2-(ih/zoom/2)'"
            elif direction == 1:  # zoom in, pan right
                xf = "x='(iw-iw/zoom)*(1-on/({N}))':y='ih/2-(ih/zoom/2)'"
            elif direction == 2:  # zoom in, pan up
                xf = "x='iw/2-(iw/zoom/2)':y='(ih-ih/zoom)*(1-on/({N}))'"
            else:                # zoom in, pan down
                xf = "x='iw/2-(iw/zoom/2)':y='(ih-ih/zoom)*(on/({N}))'"
            frames = max(1, int(dur * fps))
            xf = xf.replace("{N}", str(frames))
            filter_parts.append(
                f"{base},zoompan=z='min(zoom+{inc:.8f},{PHOTO_ZOOM_END})':{xf}"
                f":d=1:s={W_}x{H_}:fps={fps}[v{i}]"
            )
        else:
            filter_parts.append(f"{base}[v{i}]")

    offset = 0.0
    if n > 1:
        # Iterative xfade with a different transition at each boundary.
        prev = "[v0]"
        for i in range(1, n):
            offset += entries[i - 1][3] - XFADE_S
            out_label = f"vx{i}" if i < n - 1 else "vout"
            tr = TRANSITIONS[(i - 1) % len(TRANSITIONS)]
            filter_parts.append(
                f"{prev}[v{i}]xfade=transition={tr}:duration={XFADE_S}:"
                f"offset={max(0.0, offset):.2f}[{out_label}]"
            )
            prev = f"[{out_label}]"
        final_video = "[vout]"
        total_s = offset + entries[-1][3]
    else:
        final_video = "[v0]"
        total_s = entries[0][3]

    # Warm cinematic grade + gentle contrast, applied once on the whole video
    filter_parts.append(
        f"{final_video}eq=saturation=1.06:contrast=1.03:brightness=0.01[vg]"
    )
    final_video = "[vg]"

    # Elegant intro title: big, centered, fades in over the first scene
    if title and font_path:
        esc = _drawtext_escape(title)
        fs = max(40, H // 14)
        filter_parts.append(
            f"{final_video}drawtext=fontfile='{font_path}':text='{esc}':"
            f"fontsize={fs}:fontcolor=white:"
            f"shadowcolor=black@0.55:shadowx=2:shadowy=2:"
            f"alpha='if(lt(t,0.6),t/0.6,if(lt(t,3.6),1,max(0,1-(t-3.6)/1.2)))':"
            f"x=(w-text_w)/2:y=(h-text_h)/2[vtitle]"
        )
        final_video = "[vtitle]"

    # Subtle watermark bottom-right (event title not available here; keep clean)
    # (skipped on purpose to avoid clutter — title is the hero)

    # Final fade-out over the last 1.2s
    fade_out_start = max(0.5, total_s - 1.2)
    filter_parts.append(
        f"{final_video}fade=t=out:st={fade_out_start:.2f}:d=1.2[vfade]"
    )
    final_video = "[vfade]"

    audio_label = None
    if music_idx is not None:
        fade_start = max(0.5, total_s - 3.0)
        filter_parts.append(
            f"[{music_idx}:a]atrim=0:{total_s:.2f},asetpts=PTS-STARTPTS,"
            f"afade=t=in:st=0:d=1.5,afade=t=out:st={fade_start:.2f}:d=3,"
            f"aformat=sample_rates=44100:channel_layouts=stereo[music]"
        )
        audio_label = "[music]"

    cmd += ["-filter_complex", ";".join(filter_parts), "-map", final_video]
    if audio_label:
        cmd += ["-map", audio_label]
    cmd += [
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
        "-c:a", "aac", "-b:a", "192k",
        "-pix_fmt", "yuv420p", "-movflags", "+faststart",
        "-t", f"{total_s:.2f}",
        out_path,
    ]
    return cmd, round(total_s, 2)


def _render_trailer(moment_id, edl, items, music_path, out_path, W, H, fps,
                    font_path, loop):
    """Render a movie-trailer EDL produced by the LLM director.

    Robust approach: every scene is pre-rendered to its own normalized temp
    file (identical resolution/fps/format), then concatenated. Transitions
    become short fade in/out on each scene instead of an xfade chain, which
    avoids "Error reinitializing filters" when source streams vary.
    """
    id_map = {it.id: (mt, pth) for it, mt, pth in items}
    acts = edl.get("acts", [])
    grade = edl.get("grade", {}) or {}
    music_cfg = edl.get("music", {}) or {}

    # Flatten into a scene list (validate video scenes against real clips)
    scenes = []
    for act in acts:
        act_name = act.get("name", "")
        for sc in act.get("scenes", []):
            if sc.get("type") == "title":
                scenes.append({"kind": "title", "text": sc.get("text", ""),
                               "dur": float(act.get("duration_s", 2.5)),
                               "act": act_name})
            else:
                src_id = sc.get("source")
                entry = id_map.get(src_id)
                if not entry:
                    continue
                mt, pth = entry
                start_t = float(sc.get("start", 0))
                dur = float(sc.get("duration_s", 2.0))
                if mt == "video":
                    clip_dur = _ffprobe_duration(pth)
                    if clip_dur > 0:
                        if start_t >= clip_dur:
                            start_t = max(0.0, clip_dur - 1.0)
                        if start_t + dur > clip_dur:
                            dur = max(0.5, clip_dur - start_t)
                scenes.append({"kind": "media", "mt": mt, "path": pth,
                               "start": start_t, "dur": dur,
                               "transition": sc.get("transition", "fade"),
                               "slow_mo": bool(sc.get("slow_mo", False)),
                               "act": act_name})

    if not scenes:
        raise RuntimeError("EDL has no usable scenes")

    W_, H_ = str(W), str(H)
    tmp_dir = os.path.join(settings.UPLOAD_DIR, MOMENTS_SUBDIR,
                           f"_tmp_{moment_id}")
    os.makedirs(tmp_dir, exist_ok=True)
    scene_files = []
    total_s = 0.0

    try:
        # 1) Pre-render each scene to a normalized temp clip
        for i, sc in enumerate(scenes):
            out_tmp = os.path.join(tmp_dir, f"scene_{i:03d}.mp4")
            scene_files.append(out_tmp)
            if sc["kind"] == "title":
                esc = _drawtext_escape(sc["text"])
                fs = max(40, H // 12)
                cmd = ["ffmpeg", "-y",
                       "-f", "lavfi", "-i",
                       f"color=c=black:s={W_}x{H_}:d={sc['dur']:.2f}:r={fps}",
                       "-vf", (f"drawtext=fontfile='{font_path}':text='{esc}':"
                               f"fontsize={fs}:fontcolor=white:"
                               f"shadowcolor=black@0.6:shadowx=2:shadowy=2:"
                               f"x=(w-text_w)/2:y=(h-text_h)/2,"
                               f"setsar=1,format=yuv420p"),
                       "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                       "-t", f"{sc['dur']:.2f}", out_tmp]
            elif sc["mt"] == "image":
                inc = 0.10 / max(1.0, sc["dur"] * fps)
                vf = (f"scale={W_}:{H_}:force_original_aspect_ratio=increase,"
                      f"crop={W_}:{H_},setsar=1,fps={fps},format=yuv420p,"
                      f"zoompan=z='min(zoom+{inc:.8f},1.10)':"
                      f"x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=1:"
                      f"s={W_}x{H_}:fps={fps},setsar=1,format=yuv420p")
                cmd = ["ffmpeg", "-y", "-loop", "1", "-t", f"{sc['dur']:.2f}",
                       "-i", sc["path"], "-vf", vf,
                       "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                       "-t", f"{sc['dur']:.2f}", out_tmp]
            else:
                span = sc["dur"] * (2.0 if sc["slow_mo"] else 1.0)
                vf = (f"scale={W_}:{H_}:force_original_aspect_ratio=increase,"
                      f"crop={W_}:{H_},setsar=1,fps={fps},format=yuv420p")
                if sc["slow_mo"]:
                    vf += ",setpts=2.0*PTS"
                cmd = ["ffmpeg", "-y", "-analyzeduration", "50M",
                       "-probesize", "50M",
                       "-ss", f"{sc['start']:.2f}", "-t", f"{span:.2f}",
                       "-i", sc["path"], "-vf", vf,
                       "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                       "-an", "-t", f"{sc['dur']:.2f}", out_tmp]
            rc = subprocess.run(cmd, capture_output=True, text=True).returncode
            if rc != 0 or not os.path.isfile(out_tmp) or os.path.getsize(out_tmp) == 0:
                raise RuntimeError(f"scene {i} pre-render failed (rc={rc})")
            total_s += sc["dur"]

        # 2) Concat the normalized scenes (stream copy, identical formats)
        concat_list = os.path.join(tmp_dir, "list.txt")
        with open(concat_list, "w") as f:
            for sf in scene_files:
                f.write(f"file '{sf}'\n")
        concat_out = os.path.join(tmp_dir, "concat.mp4")
        rc = subprocess.run(
            ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", concat_list,
             "-c", "copy", concat_out],
            capture_output=True, text=True).returncode
        if rc != 0 or not os.path.isfile(concat_out):
            raise RuntimeError("concat failed")

        # 3) Final pass: color grade + music bed + fade out
        contrast = float(grade.get("contrast", 1.08))
        saturation = float(grade.get("saturation", 0.97))
        fade_out_start = max(0.5, total_s - 1.2)
        vf = (f"eq=contrast={contrast}:saturation={saturation},"
              f"fade=t=out:st={fade_out_start:.2f}:d=1.2")
        if music_path:
            fade_start = max(0.5, total_s - float(music_cfg.get("fade_out_s", 3)))
            af = (f"atrim=0:{total_s:.2f},asetpts=PTS-STARTPTS,"
                  f"afade=t=in:st=0:d={float(music_cfg.get('fade_in_s', 1.5))},"
                  f"afade=t=out:st={fade_start:.2f}:d=3,"
                  f"aformat=sample_rates=44100:channel_layouts=stereo")
            cmd = ["ffmpeg", "-y", "-i", concat_out, "-i", music_path,
                   "-vf", vf, "-af", af, "-map", "0:v", "-map", "1:a",
                   "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                   "-c:a", "aac", "-b:a", "192k",
                   "-pix_fmt", "yuv420p", "-movflags", "+faststart",
                   "-t", f"{total_s:.2f}", out_path]
        else:
            cmd = ["ffmpeg", "-y", "-i", concat_out, "-vf", vf,
                   "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                   "-pix_fmt", "yuv420p", "-movflags", "+faststart",
                   "-t", f"{total_s:.2f}", out_path]
        err_file = out_path + ".log"
        with open(err_file, "w") as ef:
            proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=ef)
            last_pct = -1
            while proc.poll() is None:
                try:
                    pct = None
                    with open(err_file, "r", errors="replace") as ef2:
                        ef2.seek(max(0, os.path.getsize(err_file) - 4096))
                        tail = ef2.read()
                    m = re.search(r"time=(\d+):(\d+):(\d+(?:\.\d+)?)", tail)
                    if m:
                        elapsed = (int(m.group(1)) * 3600 + int(m.group(2)) * 60
                                   + float(m.group(3)))
                        if total_s > 0:
                            pct = max(1, min(99, int((elapsed / total_s) * 100)))
                    if pct is None:
                        pct = min(99, int((time.time() - 0) * 0))
                    if pct != last_pct and pct is not None:
                        last_pct = pct
                        asyncio.run_coroutine_threadsafe(
                            _update_progress(moment_id, pct), loop)
                except Exception:
                    pass
                time.sleep(PROGRESS_INTERVAL)
            rc = proc.returncode
        try:
            if rc != 0:
                with open(err_file, "r", errors="replace") as ef:
                    tail = ef.read()[-2000:]
                raise RuntimeError(f"ffmpeg final pass exit {rc}: {tail}")
        finally:
            try:
                os.remove(err_file)
            except OSError:
                pass
    finally:
        import shutil
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _sync_render(moments_id: int, entries, music_path, out_path, W, H, fps,
                 title, font_path, loop, moment_id_ref):
    """Synchronous ffmpeg render with progress polling (runs in thread pool)."""
    cmd, total_s = _build_command(entries, music_path, out_path, W, H, fps,
                                  title, font_path)
    logger.info(f"Moment {moments_id}: running ffmpeg ({total_s}s target)")
    # stderr goes to a temp file, NOT a pipe: ffmpeg writes continuously and
    # a full pipe buffer would deadlock the process while we poll for progress.
    err_file = out_path + ".log"
    with open(err_file, "w") as ef:
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=ef)
        start = time.time()
        last_frame = 0
        while proc.poll() is None:
            try:
                # Parse the real frame progress from the ffmpeg log tail
                # ("frame=  516 ... time=00:00:17.13 ...") for an honest pct.
                pct = None
                with open(err_file, "r", errors="replace") as ef:
                    ef.seek(max(0, os.path.getsize(err_file) - 4096))
                    tail = ef.read()
                m = re.search(r"time=(\d+):(\d+):(\d+(?:\.\d+)?)", tail)
                if m:
                    elapsed = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
                    if total_s > 0:
                        pct = max(1, min(99, int((elapsed / total_s) * 100)))
                if pct is None:
                    pct = min(99, int(((time.time() - start) / max(1.0, total_s)) * 100))
                if pct != last_frame:
                    last_frame = pct
                    asyncio.run_coroutine_threadsafe(_update_progress(moment_id_ref, pct), loop)
            except Exception:
                pass
            time.sleep(PROGRESS_INTERVAL)
        rc = proc.returncode
    try:
        if rc != 0:
            with open(err_file, "r", errors="replace") as ef:
                tail = ef.read()[-2000:]
            raise RuntimeError(f"ffmpeg exit {rc}: {tail}")
    finally:
        try:
            os.remove(err_file)
        except OSError:
            pass
    return total_s


async def _update_progress(moments_id: int, pct: int):
    try:
        async with async_session() as db:
            result = await db.execute(select(Moment).where(Moment.id == moments_id))
            moment = result.scalar_one_or_none()
            if moment and moment.status == "rendering":
                moment.progress = max(0, min(99, pct))
                await db.commit()
    except Exception:
        pass


async def background_render_moment(moment_id: int):
    """Render a moment montage in the background (max 1 render at a time)."""
    lock = _get_render_lock()
    async with lock:
        loop = asyncio.get_event_loop()
        try:
            async with async_session() as db:
                result = await db.execute(select(Moment).where(Moment.id == moment_id))
                moment = result.scalar_one_or_none()
                if not moment:
                    return
                try:
                    config = json.loads(moment.config) if moment.config else {}
                except (ValueError, TypeError):
                    config = {}
                mode = config.get("mode", "mixed")
                duration_s = float(config.get("duration_s", 30.0))
                vertical = bool(config.get("vertical", False))
                title = (moment.title or config.get("title") or "").strip()
                music_track_id = config.get("music_track_id")

                music_path = None
                if music_track_id:
                    mres = await db.execute(
                        select(MusicTrack).where(MusicTrack.id == music_track_id))
                    track = mres.scalar_one_or_none()
                    if track:
                        mp = _abs_path(track.file_path)
                        if os.path.isfile(mp):
                            music_path = mp

                event_ids = None
                if moment.event_ids:
                    try:
                        parsed = json.loads(moment.event_ids)
                        if isinstance(parsed, list) and parsed:
                            event_ids = [int(x) for x in parsed]
                    except (ValueError, TypeError):
                        event_ids = None
                photos = await _load_media(db, moment.event_id, event_ids)
                if mode == "photos":
                    photos = [p for p in photos if p.media_type == "image"]
                elif mode == "videos":
                    photos = [p for p in photos if p.media_type == "video"]
                items = [(p, p.media_type, _abs_path(p.file_path))
                         for p in photos if os.path.isfile(_abs_path(p.file_path))]
                items = items[:MAX_SCENES]

                if not items:
                    moment.status = "error"
                    moment.error_message = "Niciun media gasit pentru moment"
                    await db.commit()
                    return

                # Resolve render targets up front (used by both the trailer
                # path and the classic montage path below).
                W, H = (1080, 1920) if vertical else (1920, 1080)
                fps = 30
                font_path = _find_font()
                moments_dir = os.path.join(settings.UPLOAD_DIR, MOMENTS_SUBDIR)
                os.makedirs(moments_dir, exist_ok=True)
                out_path = os.path.join(moments_dir, f"moment_{moment_id}.mp4")

                # Movie-trailer mode: the LLM (movie-maker rules) cuts an EDL
                # from the library and the renderer follows it act by act.
                style = config.get("style", "")
                if style == "trailer":
                    # LLM call in a thread pool: it can take up to ~2 minutes
                    # and must NOT block the event loop (would freeze every
                    # other request and make the client abort / get logged out).
                    # Retry once: Qwen4 is a reasoning model and occasionally
                    # returns a reply without a parseable JSON EDL.
                    edl = None
                    for attempt in (1, 2):
                        edl = await loop.run_in_executor(
                            None, lambda: direct_trailer(items, title=title,
                                                         duration_s=duration_s,
                                                         vertical=vertical))
                        if edl:
                            break
                        logger.warning(
                            f"Moment {moment_id}: trailer EDL attempt {attempt} "
                            f"returned nothing, retrying" if attempt == 1 else
                            f"Moment {moment_id}: trailer EDL failed twice")
                    if edl:
                        _render_trailer(moment_id, edl, items, music_path, out_path,
                                        W, H, fps, font_path, loop)
                        async with async_session() as db:
                            result = await db.execute(
                                select(Moment).where(Moment.id == moment_id))
                            moment = result.scalar_one_or_none()
                            if moment:
                                moment.output_path = os.path.join(
                                    MOMENTS_SUBDIR, f"moment_{moment_id}.mp4")
                                moment.status = "done"
                                moment.progress = 100
                                await db.commit()
                        logger.info(f"Moment {moment_id}: trailer rendered")
                        return
                    # LLM unavailable -> fall through to the normal montage
                    logger.warning(
                        f"Moment {moment_id}: style=trailer but no EDL; "
                        f"falling back to classic montage")

                # Optional LLM action analysis (Qwen4 on the local Mac):
                # only video clips are analyzed, and only when requested.
                analyze_actions = bool(config.get("analyze_actions", False))
                action_map = {}
                if analyze_actions:
                    video_items = [(it, mt, pth) for it, mt, pth in items if mt == "video"]
                    for it, mt, pth in video_items[:6]:  # cap to keep it fast
                        try:
                            work = os.path.join(settings.UPLOAD_DIR, MOMENTS_SUBDIR,
                                                f"_frames_{moment_id}_{it.id}")
                            action_map[it.id] = await loop.run_in_executor(
                                None, lambda p=pth, w=work: analyze_clip(p, w))
                        except Exception as e:
                            logger.warning(f"Action analysis failed for {it.id}: {e}")

                entries, _ = _select_scene_durations(items, duration_s, action_map)

                moment.status = "rendering"
                moment.progress = 1
                moment.error_message = None
                await db.commit()


            await loop.run_in_executor(
                None, _sync_render, moment_id, entries, music_path, out_path,
                W, H, fps, title, font_path, loop, moment_id
            )

            async with async_session() as db:
                result = await db.execute(select(Moment).where(Moment.id == moment_id))
                moment = result.scalar_one_or_none()
                if moment:
                    moment.output_path = os.path.join(MOMENTS_SUBDIR,
                                                      f"moment_{moment_id}.mp4")
                    moment.status = "done"
                    moment.progress = 100
                    await db.commit()
            logger.info(f"Moment {moment_id}: render complete -> {out_path}")
        except Exception as e:
            logger.error(f"Moment {moment_id}: render failed: {e}")
            try:
                async with async_session() as db:
                    result = await db.execute(
                        select(Moment).where(Moment.id == moment_id))
                    moment = result.scalar_one_or_none()
                    if moment:
                        moment.status = "error"
                        moment.error_message = str(e)[:2000]
                        await db.commit()
            except Exception:
                pass


def start_background_render(moment_id: int):
    """Launch background moment rendering as an asyncio task."""
    loop = asyncio.get_event_loop()
    loop.create_task(background_render_moment(moment_id))
