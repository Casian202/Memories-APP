"""
LLM action analyzer for moments.

Sends key frames extracted from video clips to a vision-language model
(Qwen4 on the local Mac via oMLX, OpenAI-compatible API) and asks it to
identify action moments, intensity and suggested editing rhythm. Returns a
JSON decision map that the render service can honor (faster cuts on action,
slower on calm moments, optional slow-mo on peaks).

Configuration via env (no secrets in code):
  ACTION_LLM_URL   default http://192.168.0.86:8000/v1
  ACTION_LLM_KEY   bearer token
  ACTION_LLM_MODEL default Qwen4-35B-A3B-oQ4h-mtp
"""
import base64
import json
import logging
import os
import re
import subprocess
import urllib.request

logger = logging.getLogger(__name__)

LLM_URL = os.environ.get("ACTION_LLM_URL", "http://192.168.0.86:8000/v1")
LLM_KEY = os.environ.get("ACTION_LLM_KEY", "byvwaf-1xakce-xevKyh")
LLM_MODEL = os.environ.get("ACTION_LLM_MODEL", "Qwen4-35B-A3B-oQ4h-mtp")
FRAMES_PER_CLIP = 6          # key frames sampled per video
FRAME_TIMEOUT_S = 90         # per-clip LLM call budget


def _extract_frames(video_path: str, out_dir: str, count: int = FRAMES_PER_CLIP):
    """Sample `count` evenly spaced frames from a video using ffmpeg."""
    os.makedirs(out_dir, exist_ok=True)
    # duration
    dur = 0.0
    try:
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", video_path],
            capture_output=True, text=True, timeout=15,
        )
        if probe.returncode == 0 and probe.stdout.strip():
            dur = max(0.5, float(probe.stdout.strip()))
    except Exception:
        pass
    if dur <= 0:
        return []
    step = dur / (count + 1)
    frames = []
    for i in range(1, count + 1):
        t = step * i
        out = os.path.join(out_dir, f"f_{i:02d}.jpg")
        try:
            subprocess.run(
                ["ffmpeg", "-y", "-ss", f"{t:.2f}", "-i", video_path,
                 "-frames:v", "1", "-q:v", "4", out],
                capture_output=True, timeout=20,
            )
            if os.path.isfile(out) and os.path.getsize(out) > 0:
                frames.append((t, out))
        except Exception:
            continue
    return frames


def _frame_to_data_url(path: str) -> str:
    with open(path, "rb") as f:
        return "data:image/jpeg;base64," + base64.b64encode(f.read()).decode()


def _call_llm(messages, max_tokens=1500):
    body = json.dumps({
        "model": LLM_MODEL,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": 0.2,
    }).encode()
    req = urllib.request.Request(
        LLM_URL.rstrip("/") + "/chat/completions",
        data=body,
        headers={
            "Authorization": f"Bearer {LLM_KEY}",
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=FRAME_TIMEOUT_S) as resp:
        data = json.loads(resp.read().decode())
    msg = data["choices"][0]["message"]
    text = msg.get("content") or msg.get("reasoning_content") or ""
    return text


def _parse_json(text: str):
    """Extract the first JSON object from an LLM reply (may have prose)."""
    text = text.strip()
    # strip code fences
    text = re.sub(r"^```[a-z]*\n?|\n?```$", "", text.strip())
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"\{[\s\S]*\}", text)
        if m:
            try:
                return json.loads(m.group(0))
            except json.JSONDecodeError:
                pass
    return None


def analyze_clip(video_path: str, work_dir: str):
    """Analyze one video clip. Returns dict with action intervals + style.

    Output schema (what the renderer consumes):
    {
      "is_action": bool,
      "intensity": "high|medium|low",
      "segments": [{"start": s, "end": e, "level": "high|medium|low",
                     "note": str}],
      "peak_times": [s, ...],       # moments for slow-mo / emphasis
      "style": "action|calm|mixed",
      "suggested_cut_s": float,     # rhythm for the renderer
      "suggested_transition": str
    }
    """
    frames = _extract_frames(video_path, work_dir)
    if not frames:
        return {"is_action": False, "intensity": "low", "segments": [],
                "peak_times": [], "style": "calm", "suggested_cut_s": 5.0,
                "suggested_transition": "fade"}

    content = [{"type": "text",
                "text": ("You are a video editor analyzing frames from a "
                         "GoPro/action camera clip, in time order. Each frame "
                         "has a timestamp given before it. Decide where the "
                         "ACTION happens. Reply with ONLY a JSON object, no "
                         "prose, with this exact schema: {\"is_action\": bool, "
                         "\"intensity\": \"high|medium|low\", \"segments\": "
                         "[{\"start\": number, \"end\": number, \"level\": "
                         "\"high|medium|low\", \"note\": str}], \"peak_times\": "
                         "[number], \"style\": \"action|calm|mixed\", "
                         "\"suggested_cut_s\": number, \"suggested_transition\": "
                         "\"fade|slideleft|wiperight|circleopen|dissolve\"}. "
                         "Segments must cover the clip timeline. peak_times are "
                         "the most exciting moments (for slow motion). "
                         "suggested_cut_s is the ideal cut rhythm (1.5-6).")}]
    for t, path in frames:
        content.append({"type": "text", "text": f"--- frame at {t:.1f}s ---"})
        content.append({"type": "image_url",
                        "image_url": {"url": _frame_to_data_url(path)}})

    try:
        reply = _call_llm([{"role": "user", "content": content}])
    except Exception as e:
        logger.error(f"Action LLM call failed: {e}")
        return {"is_action": False, "intensity": "low", "segments": [],
                "peak_times": [], "style": "calm", "suggested_cut_s": 5.0,
                "suggested_transition": "fade", "llm_error": str(e)[:200]}

    parsed = _parse_json(reply)
    if not isinstance(parsed, dict):
        logger.error(f"Action LLM returned unparseable reply: {reply[:200]}")
        return {"is_action": False, "intensity": "low", "segments": [],
                "peak_times": [], "style": "calm", "suggested_cut_s": 5.0,
                "suggested_transition": "fade", "llm_error": "unparseable"}

    # Normalize/defensive defaults
    parsed.setdefault("is_action", False)
    parsed.setdefault("intensity", "low")
    parsed.setdefault("segments", [])
    parsed.setdefault("peak_times", [])
    parsed.setdefault("style", "mixed")
    parsed.setdefault("suggested_cut_s", 5.0)
    parsed.setdefault("suggested_transition", "fade")
    return parsed
