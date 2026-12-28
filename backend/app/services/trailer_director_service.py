"""
Movie-trailer director (LLM).

Sends the movie-maker skill rules + the media library (photos/videos with
metadata) to the local Qwen4 VLM and gets back a JSON edit decision list:
acts (cold open, title, setup, rising, climax, end card), per-scene source,
duration, transition and slow-mo flags. The render service consumes this EDL.

Config via env: ACTION_LLM_URL / ACTION_LLM_KEY / ACTION_LLM_MODEL
(same Mac Qwen4 endpoint as the action analyzer).
"""
import json
import logging
import os
import re
import urllib.request

logger = logging.getLogger(__name__)

LLM_URL = os.environ.get("ACTION_LLM_URL", "http://192.168.0.86:8000/v1")
LLM_KEY = os.environ.get("ACTION_LLM_KEY", "byvwaf-1xakce-xevKyh")
LLM_MODEL = os.environ.get("ACTION_LLM_MODEL", "Qwen4-35B-A3B-oQ4h-mtp")
DIRECTOR_TIMEOUT_S = 120
MAX_SOURCES = 40  # cap the library sent to the LLM

# The movie-maker rules, condensed for the prompt (full version lives in the
# "movie-maker" skill; this is the operative subset the model must follow).
TRAILER_RULES = """You are a movie trailer editor. Cut the given media library
into a trailer with this structure, in order:
1. cold_open (2-4s): ONE strong shot, fade in from black
2. title_card (2-3s): the title, centered, over black
3. act1_setup (30%): calm 3-4s scenes, establish mood/place
4. rising (25%): tighter 2-2.5s scenes, first motion
5. mid_beat (1.5-2.5s): short text over black
6. climax (30%): FAST 1-1.5s cuts, best moments, slow-mo (0.5x) on max 2 peaks
7. final_shot (2-3s): one memorable image, slow zoom
8. end_card (2-3s): fade to black, title resolves

Rules:
- Rhythm accelerates: 3-4s -> 2-2.5s -> 1-1.5s. No two consecutive scenes with
  the same duration. Climax at least 2x faster than setup.
- Pick the shortest, most expressive moments; never whole clips. 2-4 hero
  clips, the rest are 1-2s texture flashes. Prefer motion/faces/change.
- Transitions: fade/dissolve for calm, slide/wipe for tension, HARD CUTS for
  climax, circleopen for reveals. Never the same transition twice in a row.
- Slow-mo ONLY on climax peaks (max 2).
- Title cards are text scenes (type title), max 4 words, no emoji.
- Sum of act durations = total target (within 1s).

Return ONLY a JSON object, no prose, with this schema:
{
  "style": "trailer",
  "total_target_s": <number>,
  "acts": [
    {"name": "cold_open", "duration_s": <n>,
     "scenes": [{"source": <id>, "start": <s>, "duration_s": <n>,
                 "transition": "fade_in_black|fade|dissolve|slideleft|slideright|wipeleft|wipeup|circleopen|hard_cut",
                 "slow_mo": false}]},
    {"name": "title_card", "duration_s": <n>,
     "scenes": [{"type": "title", "text": "THE TITLE"}]},
    {"name": "act1_setup", "duration_s": <n>, "scenes": [...]},
    {"name": "rising", "duration_s": <n>, "scenes": [...]},
    {"name": "mid_beat", "duration_s": <n>,
     "scenes": [{"type": "title", "text": "SHORT BEAT"}]},
    {"name": "climax", "duration_s": <n>, "scenes": [...]},
    {"name": "final_shot", "duration_s": <n>, "scenes": [...]},
    {"name": "end_card", "duration_s": <n>,
     "scenes": [{"type": "title", "text": "THE TITLE"}]}
  ],
  "grade": {"contrast": 1.10, "saturation": 0.96, "climax_boost": 1.02},
  "music": {"fade_in_s": 1.5, "fade_out_s": 3}
}
Every scene "source" must be one of the provided source ids.

IMPORTANT: think briefly, then output ONLY the final JSON object. Do not
write any explanation, analysis or prose outside the JSON."""


def _call_llm(messages, max_tokens=9000):
    body = json.dumps({
        "model": LLM_MODEL,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": 0.3,
    }).encode()
    req = urllib.request.Request(
        LLM_URL.rstrip("/") + "/chat/completions",
        data=body,
        headers={
            "Authorization": f"Bearer {LLM_KEY}",
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=DIRECTOR_TIMEOUT_S) as resp:
        data = json.loads(resp.read().decode())
    msg = data["choices"][0]["message"]
    # Qwen4 reasoning models may put the answer in reasoning_content instead
    # of content (oMLX); accept either, preferring content when present.
    text = msg.get("content") or msg.get("reasoning_content") or ""
    return text


def _parse_json(text: str):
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


def _library_summary(items, max_sources=MAX_SOURCES):
    """Compact text description of the library for the LLM prompt."""
    lines = []
    for i, (item, media_type, path) in enumerate(items[:max_sources]):
        label = f"[{i}] id={item.id} type={media_type}"
        if media_type == "video":
            label += f" file={os.path.basename(path)}"
        lines.append(label)
    return "\n".join(lines)


def direct_trailer(items, title="", duration_s=45.0, vertical=False):
    """Ask the LLM to cut a trailer EDL from the given library items.

    Returns the parsed EDL dict, or None if the LLM reply is unusable.
    """
    if not items:
        return None
    library = _library_summary(items)
    user_msg = (
        f"Trailer title: {title or 'Untitled'}\n"
        f"Target duration: {duration_s:.0f} seconds\n"
        f"Orientation: {'vertical 9:16' if vertical else 'landscape 16:9'}\n"
        f"Media library (use these ids as scene sources):\n{library}"
    )
    try:
        reply = _call_llm([
            {"role": "system", "content": TRAILER_RULES},
            {"role": "user", "content": user_msg},
        ])
    except Exception as e:
        logger.error(f"Trailer director LLM failed: {e}")
        return None
    edl = _parse_json(reply)
    if not isinstance(edl, dict) or "acts" not in edl:
        logger.error(f"Trailer director unparseable: {reply[:200]}")
        return None
    return edl
