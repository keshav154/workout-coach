"""
User-editable app settings (stored on the profile doc):

- dumbbells       — the weights you own; every suggestion snaps to these
- auto_rest       — start the rest timer automatically when a set is logged
- rest_compound   — rest (s) after heavy multi-joint lifts (press/row/squat…)
- rest_isolation  — rest (s) after single-joint lifts (curls/raises/…)
"""

import re

from agent_core import get_dumbbells, load_profile, save_dumbbells, save_profile

DEFAULTS = {"auto_rest": True, "rest_compound": 120, "rest_isolation": 75,
            "phone_notifications": True, "morning_time": "07:00", "evening_time": "21:00",
            "spend_reminder": True, "spend_time": "20:30", "quiet_days": []}
REST_BOUNDS = (20, 600)

# Isolation keywords win over compound ones ("dumbbell bench fly" is a fly).
_ISOLATION = re.compile(
    r"\b(curls?|raises?|fl(y|ies|yes)|kickbacks?|extensions?|skull|crushers?|"
    r"shrugs?|pullovers?|calf|calves|crunch(es)?|plank|twists?|face pull|"
    r"rear delt|lateral|front raise|wrist)\b")
_COMPOUND = re.compile(
    r"\b(press|bench|row|squats?|deadlifts?|rdl|lunges?|step[- ]?ups?|thrusts?|"
    r"pull[- ]?ups?|chin[- ]?ups?|dips?|push[- ]?ups?|good mornings?|clean|snatch)\b")


def get_settings() -> dict:
    p = load_profile() or {}
    out = {k: p.get(k, v) for k, v in DEFAULTS.items()}
    out["dumbbells"] = get_dumbbells()
    return out


def rest_seconds_for(name: str, settings: dict | None = None) -> int:
    """Default rest after a working set of `name`."""
    s = settings or get_settings()
    n = (name or "").lower()
    if _ISOLATION.search(n):
        return int(s["rest_isolation"])
    if _COMPOUND.search(n):
        return int(s["rest_compound"])
    return int(s["rest_isolation"])


def update_settings(data: dict) -> tuple[bool, str, dict]:
    """Validate and save any subset of settings. Returns (ok, message, settings)."""
    patch, msgs = {}, []
    if "dumbbells" in data:
        raw = data["dumbbells"]
        if isinstance(raw, str):
            raw = [x for x in re.split(r"[,\s]+", raw) if x]
        ok, msg, _ = save_dumbbells(raw if isinstance(raw, list) else [])
        if not ok:
            return False, msg, get_settings()
        msgs.append(msg)
    for k in ("auto_rest", "phone_notifications", "spend_reminder"):
        if k in data:
            patch[k] = bool(data[k])
    if "quiet_days" in data:
        try:
            q = sorted({int(x) for x in (data["quiet_days"] or [])})
        except (TypeError, ValueError):
            return False, "quiet_days must be weekday numbers 0-6.", get_settings()
        if any(not 0 <= x <= 6 for x in q):
            return False, "quiet_days must be weekday numbers 0-6 (Mon=0).", get_settings()
        patch["quiet_days"] = q
    for k in ("morning_time", "evening_time", "spend_time"):
        if k in data:
            v = str(data[k] or "").strip()
            if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", v):
                return False, "Times must be HH:MM (24-hour), e.g. 07:00.", get_settings()
            patch[k] = v
    for k in ("rest_compound", "rest_isolation"):
        if k in data:
            try:
                v = int(float(data[k]))
            except (TypeError, ValueError):
                return False, f"{k} must be a number of seconds.", get_settings()
            if not REST_BOUNDS[0] <= v <= REST_BOUNDS[1]:
                return False, f"Rest must be {REST_BOUNDS[0]}–{REST_BOUNDS[1]} seconds.", get_settings()
            patch[k] = v
    if patch:
        save_profile(patch)
        msgs.append("Settings saved.")
    return True, " ".join(msgs) or "Nothing to change.", get_settings()


def is_quiet_today() -> bool:
    """True if today is one of the user's quiet days (no reminders)."""
    from agent_core import today
    try:
        return today().weekday() in set((load_profile() or {}).get("quiet_days") or [])
    except Exception:
        return False
