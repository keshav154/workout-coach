"""
Video form check: the phone samples ~8 frames from a short clip of one set
and the vision model reviews them against that lift's form cues. A second
opinion, not a substitute for a coach — the reply says so when the camera
angle or lighting doesn't allow a real judgement.
"""

import logging
import re

log = logging.getLogger(__name__)

MAX_FRAMES = 10
MAX_FRAME_CHARS = 400_000          # ~300 KB JPEG as base64 — plenty at 512-640px
_DATA_URL = re.compile(r"^data:image/(jpeg|png|webp);base64,[A-Za-z0-9+/=]+$")


def _form_cue(name: str) -> str:
    from agent_core import DEFAULT_PROGRAM, get_program
    n = (name or "").lower()
    for prog in (get_program(), DEFAULT_PROGRAM):
        for d in prog.values():
            for e in d.get("exercises", []):
                if e.get("name", "").lower() == n and e.get("form"):
                    return e["form"]
    return ""


def check_form(exercise: str, frames: list, note: str = "") -> dict:
    exercise = (exercise or "").strip()[:80]
    if not exercise:
        return {"error": "Which exercise is this?"}
    if not isinstance(frames, list) or not 3 <= len(frames) <= MAX_FRAMES:
        return {"error": f"Send 3–{MAX_FRAMES} frames from the video."}
    for f in frames:
        if not isinstance(f, str) or len(f) > MAX_FRAME_CHARS or not _DATA_URL.match(f):
            return {"error": "Frames must be small JPEG/PNG images."}
    cue = _form_cue(exercise)
    prompt = (
        f"These {len(frames)} frames are evenly spaced through ONE set of \"{exercise}\" "
        "(home dumbbell training), in order.\n"
        + (f"Coaching cue for this lift: {cue}\n" if cue else "")
        + (f"Lifter's note: {note.strip()[:200]}\n" if note and note.strip() else "")
        + "\nReview the technique like an experienced strength coach. Be specific and honest.\n"
        "Format (plain text, max ~130 words):\n"
        "✅ Good: 1-2 things done well.\n"
        "⚠️ Fix: the 1-2 most important issues, citing frame numbers, each with a short cue to fix it.\n"
        "📷 Confidence: high/medium/low — and if the angle, framing or lighting hides key joints, "
        "say what camera angle to film from instead of guessing.\n"
        "If the frames don't show this exercise, say so. No medical diagnoses."
    )
    from llm import vision_frames
    try:
        text = vision_frames(frames, prompt, think=True)
    except Exception as e:
        log.warning(f"form check failed: {e}")
        return {"error": "The vision coach is unavailable right now — try again later."}
    return {"text": text or "No feedback came back — try a clearer clip."}
