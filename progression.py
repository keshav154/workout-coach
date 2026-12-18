"""
Progression intelligence: weekly training volume, plateau detection,
weak-point spotting, and exercise-swap suggestions.
"""

import logging
import re
from collections import defaultdict
from datetime import datetime, timedelta

from agent_core import _col, _num, get_dumbbells, load_log, today

log = logging.getLogger(__name__)

# Sensible home-gym alternatives for when a movement bothers the user.
EXERCISE_ALTERNATIVES = {
    "Dumbbell Flat Bench Press":   ["Push-Ups", "Dumbbell Floor Press", "Dumbbell Incline Bench Press"],
    "Dumbbell Incline Bench Press": ["Dumbbell Flat Bench Press", "Incline Push-Ups"],
    "Dumbbell Overhead Press":     ["Dumbbell Arnold Press", "Seated Dumbbell Press", "Pike Push-Ups"],
    "Dumbbell Bent-Over Row":      ["Dumbbell Single-Arm Row", "Chest-Supported Row (on incline bench)"],
    "Goblet Squat":                ["Bulgarian Split Squat (bench)", "Dumbbell Reverse Lunge", "Box Squat"],
    "Romanian Deadlift":           ["Dumbbell Good Morning", "Single-Leg RDL", "Hip Thrust (shoulders on bench)"],
    "Bulgarian Split Squat (bench)": ["Dumbbell Reverse Lunge", "Goblet Squat", "Dumbbell Step-Up (on bench)"],
    "Dumbbell Skull Crusher (bench)": ["Tricep Overhead Extension", "Dumbbell Kickback"],
    "Dumbbell Lateral Raise":      ["Dumbbell Upright Row", "Dumbbell Front Raise"],
}


def alternatives_for(name: str) -> list[str]:
    name_l = name.lower().strip()
    for k, v in EXERCISE_ALTERNATIVES.items():
        if name_l in k.lower() or k.lower() in name_l:
            return v
    return []


def ai_swap_alternatives(name: str, n: int = 3) -> list[str]:
    """LLM-picked swaps for ANY exercise (including custom-program lifts the
    static table doesn't cover), grounded in the user's actual equipment and
    injuries. Falls back to the static table, then to [] — so a caller always
    gets something usable and never an error."""
    import json as _json
    from agent_core import load_profile, load_memory

    static = alternatives_for(name)
    prof = load_profile() or {}
    mem = load_memory() or {}
    injuries = (prof.get("injuries") or "none")
    soreness = "; ".join(str(x) for x in (mem.get("injuries_soreness") or [])[-5:])
    limits = ", ".join(filter(None, [injuries if injuries.lower() != "none" else "", soreness])) or "none"

    prompt = (
        f'Suggest {n} alternative exercises for "{name}" that train the same primary muscles.\n'
        "Use ONLY this home equipment: adjustable dumbbells, incline-decline bench, "
        "treadmill, and bodyweight. No machines, cables, barbells or resistance bands.\n"
        f"Injuries / current limitations to work around: {limits}.\n"
        f'Do not repeat "{name}" itself. Return ONLY a JSON array of {n} short exercise '
        'names, e.g. ["Push-Ups", "Dumbbell Floor Press", "Incline Push-Ups"].'
    )
    try:
        from llm import chat
        raw = chat([{"role": "system", "content": "You output only a strict JSON array of strings."},
                    {"role": "user", "content": prompt}], temperature=0.4)
        m = re.search(r"\[.*\]", raw or "", re.DOTALL)
        items = _json.loads(m.group(0)) if m else []
    except Exception as e:
        log.warning(f"ai_swap_alternatives error: {e}")
        return static

    name_l = name.lower().strip()
    out, seen = [], set()
    for it in items:
        s = str(it).strip()
        key = s.lower()
        if s and key != name_l and key not in seen:
            out.append(s); seen.add(key)
        if len(out) >= n:
            break
    return out or static


def session_volume(session: dict) -> float:
    """Total tonnage for a session = sum(weight * reps) across all sets.
    Uses per-set detail when logged (workout mode); falls back to the
    summary weight x reps otherwise."""
    total = 0.0
    for e in session.get("exercises", []):
        sets = e.get("sets")
        if isinstance(sets, list) and sets:
            for s in sets:
                if s.get("type") != "warmup":
                    total += _num(s.get("weight")) * _num(s.get("reps"))
        else:
            total += _num(e.get("weight")) * _num(e.get("reps_done"))
    return total


def weekly_volume(log: dict | None = None) -> dict:
    """Tonnage for the current calendar week, plus the prior week for comparison."""
    log = log or load_log()
    now = today()
    wk_start = now - timedelta(days=now.weekday())
    this_wk, last_wk = 0.0, 0.0
    for s in log.get("sessions", []):
        try:
            d = datetime.strptime(s.get("date", ""), "%Y-%m-%d").date()
        except ValueError:
            continue
        if d >= wk_start:
            this_wk += session_volume(s)
        elif d >= wk_start - timedelta(days=7):
            last_wk += session_volume(s)
    return {"this_week": round(this_wk), "last_week": round(last_wk)}


def epley_1rm(weight: float, reps: float) -> float:
    """Estimated 1-rep max (Epley). Captures BOTH heavier weight and more reps
    as progress, so adding reps at the same weight counts as an improvement."""
    w, r = _num(weight), _num(reps)
    return w * (1 + r / 30.0) if w > 0 and r > 0 else 0.0


def _exercise_best_and_volume(e: dict) -> tuple[float, float, float, float]:
    """For one logged exercise: (best_e1rm, best_weight, best_reps, total_volume).
    Uses per-set detail when present (workout mode), else the summary set."""
    sets = e.get("sets")
    if isinstance(sets, list) and sets:
        best_w, best_r, best_e1, vol = 0.0, 0.0, 0.0, 0.0
        for s in sets:
            if s.get("type") == "warmup":          # warm-ups aren't training load
                continue
            w, r = _num(s.get("weight")), _num(s.get("reps"))
            vol += w * r
            e1 = epley_1rm(w, r)
            if e1 > best_e1:
                best_e1, best_w, best_r = e1, w, r
        return best_e1, best_w, best_r, vol
    w, r = _num(e.get("weight")), _num(e.get("reps_done"))
    return epley_1rm(w, r), w, r, w * r


def _plateau_series(log: dict) -> dict[str, list[dict]]:
    """Per exercise, one entry per session it appeared in, capturing best e1RM,
    the top set, and the total volume for that exercise that session."""
    by_ex: dict[str, list[dict]] = defaultdict(list)
    for s in log.get("sessions", []):
        per: dict[str, dict] = {}
        for e in s.get("exercises", []):
            name = e.get("name")
            if not name:
                continue
            e1, w, r, vol = _exercise_best_and_volume(e)
            cur = per.get(name)
            if cur is None:
                per[name] = {"e1rm": e1, "weight": w, "reps": r, "vol": vol}
            else:                       # same exercise logged twice in a session
                cur["vol"] += vol
                if e1 > cur["e1rm"]:
                    cur.update(e1rm=e1, weight=w, reps=r)
        for name, d in per.items():
            if d["weight"] > 0:
                by_ex[name].append(d)
    return by_ex


def _is_plateau(series: list[dict], lookback: int) -> bool:
    """A plateau only if NEITHER estimated-1RM (weight or reps) NOR volume
    (sets) improved across the window — so more reps or more sets clears it."""
    if len(series) < lookback:
        return False
    window = series[-lookback:]
    eps = 1e-6
    e1_improved = window[-1]["e1rm"] > window[0]["e1rm"] + eps
    vol_improved = window[-1]["vol"] > window[0]["vol"] + eps
    return not (e1_improved or vol_improved)


def detect_plateaus(log: dict | None = None, lookback: int | None = None) -> list[str]:
    """Human-readable plateau lines: exercises with no strength (weight/reps)
    OR volume (sets) gain over the last `lookback` sessions they appeared in.
    `lookback` defaults to the learned per-user value."""
    log = log or load_log()
    if lookback is None:
        from learned_params import get_param
        lookback = get_param("plateau_lookback")
    plateaus = []
    for name, series in _plateau_series(log).items():
        if _is_plateau(series, lookback):
            last = series[-1]
            plateaus.append(f"{name} (no strength or volume gain in {lookback} "
                            f"sessions — top set {last['weight']:g}kg x {last['reps']:g})")
    return plateaus


def detect_plateau_exercise_names(log: dict | None = None, lookback: int | None = None) -> list[str]:
    """Bare exercise names currently plateaued (for autonomous deload flagging).
    `lookback` defaults to the learned per-user value."""
    log = log or load_log()
    if lookback is None:
        from learned_params import get_param
        lookback = get_param("plateau_lookback")
    return [name for name, series in _plateau_series(log).items()
            if _is_plateau(series, lookback)]


# ── Progressive-overload suggestion (double progression) ──────────────────────
def _rep_bounds(rep_range) -> tuple[int, int]:
    """(bottom, top) rep targets from '8-12', '10 each', '15', '15-20'."""
    nums = re.findall(r"\d+", str(rep_range))
    if not nums:
        return (8, 12)
    if len(nums) == 1:
        return (int(nums[0]), int(nums[0]))
    return (int(nums[0]), int(nums[1]))


def next_dumbbell_up(weight: float) -> float | None:
    for a in get_dumbbells():
        if a > _num(weight) + 1e-9:
            return a
    return None                          # already at the heaviest dumbbell


def suggest_next(rep_range, last_weight, last_reps, deload_factor: float | None = None) -> dict | None:
    """Double progression: keep the weight and add reps until the top of the
    range, then move up a dumbbell and reset to the bottom of the range.
    `deload_factor` (e.g. 0.6 for a deload WEEK, 0.9 for a per-exercise plateau
    flag) overrides that with a lighter target. Returns {weight, target_reps,
    reason, kind} or None when there's no history."""
    lw = _num(last_weight)
    if lw <= 0:
        return None
    bottom, top = _rep_bounds(rep_range)
    if deload_factor:
        target = lw * deload_factor
        owned = get_dumbbells()
        lighter = [a for a in owned if a <= target] or [owned[0]]
        pct = round((1 - deload_factor) * 100)
        return {"weight": lighter[-1], "target_reps": top, "kind": "deload",
                "reason": f"deload — ~{pct}% lighter than {lw:g}kg"}
    lr = _num(last_reps)
    if lr >= top:
        up = next_dumbbell_up(lw)
        if up:
            return {"weight": up, "target_reps": bottom, "kind": "weight_up",
                    "reason": f"↑ up to {up:g}kg — you hit {lr:g} reps at {lw:g}kg last time"}
        return {"weight": lw, "target_reps": top, "kind": "max",
                "reason": "already at your heaviest dumbbell — add reps or a set"}
    if lr > 0:
        from learned_params import get_param
        inc = get_param("rep_increment")
        target = min(int(lr) + inc, top)
        return {"weight": lw, "target_reps": target, "kind": "rep_up",
                "reason": f"same {lw:g}kg — aim for {target}+ reps (last {lr:g})"}
    return {"weight": lw, "target_reps": bottom, "kind": "same",
            "reason": f"around {lw:g}kg"}


def autoregulate(suggestion: dict | None, readiness: int | None,
                 threshold: int | None = None, max_trim: float | None = None) -> dict | None:
    """Ease today's working weight to recovery readiness. Only ever backs OFF
    (never adds load), and never stacks on top of a scheduled deload — a normal
    or fresh day is returned exactly as double progression decided. When it does
    trim, returns a copy with kind 'autoreg' and an explanatory reason."""
    if not suggestion or readiness is None:
        return suggestion
    if suggestion.get("kind") == "deload":        # a deload is already a back-off
        return suggestion
    from learned_params import get_param
    threshold = threshold if threshold is not None else get_param("autoreg_threshold")
    max_trim = max_trim if max_trim is not None else get_param("autoreg_max_trim")
    if readiness > threshold:
        return suggestion
    trim = max_trim if readiness <= 2 else max_trim * 0.6
    w = _num(suggestion.get("weight"))
    if w <= 0:
        return suggestion
    target = w * (1 - trim)
    lighter = [a for a in get_dumbbells() if a <= target]
    new_w = lighter[-1] if lighter else None
    if new_w is None or new_w >= w:               # nothing lighter to drop to
        return suggestion
    pct = round((1 - new_w / w) * 100)
    return {**suggestion, "weight": new_w, "kind": "autoreg",
            "reason": f"readiness {readiness}/10 — eased ~{pct}% to {new_w:g}kg "
                      f"(back off today, push when you recover)"}


# ── On-demand AI suggestion (uses full history + recovery) ────────────────────
def _exercise_history(log: dict, name: str, n: int = 8) -> list[dict]:
    name_l = (name or "").lower().strip()
    rows = []
    for s in log.get("sessions", []):
        for e in s.get("exercises", []):
            if name_l and name_l in (e.get("name", "").lower()):
                w, r = _num(e.get("weight")), _num(e.get("reps_done"))
                if w > 0 or r > 0:
                    row = {"date": s.get("date"), "weight": w, "reps": int(r)}
                    if e.get("rpe"):
                        row["rpe"] = e["rpe"]
                    if isinstance(e.get("sets"), list):
                        row["sets"] = len(e["sets"])
                    rows.append(row)
    return rows[-n:]


def ai_suggest_exercise(name: str, rep_range: str = "8-12") -> dict:
    """LLM recommendation for the next set of `name`, grounded in the full
    logged history + recovery. Always snaps the weight to an available dumbbell.
    Returns {weight, target_reps, reason, kind:'ai'} or {'error': ...}."""
    import json as _json

    wlog = load_log()
    hist = _exercise_history(wlog, name)
    if not hist:
        return {"error": "No history yet for this lift — log it once and I can suggest from your numbers."}

    rec_line = ""
    try:
        from checkin import recovery_summary
        r = recovery_summary(log=wlog)
        rec_line = f"Recovery today: {r['score']}/10 ({r['label']})."
    except Exception:
        pass
    plateaued = name in set(detect_plateau_exercise_names(wlog))
    bottom, top = _rep_bounds(rep_range)
    owned = get_dumbbells()
    dumbbells = ", ".join(f"{x:g}" for x in owned)
    hist_lines = "\n".join(
        f"- {h['date']}: {h['weight']:g}kg x {h['reps']}"
        + (f" @RPE{h['rpe']}" if h.get("rpe") else "")
        + (f" ({h['sets']} sets)" if h.get("sets") else "")
        for h in hist)

    prompt = (
        f'You are a strength coach. Recommend the working weight and rep target for the NEXT set of "{name}".\n'
        f"Available dumbbells (kg) — you MUST choose exactly one of these: {dumbbells}\n"
        f"Target rep range for this exercise: {bottom}-{top}.\n"
        f"{rec_line}"
        + (" This lift has PLATEAUED (no strength/volume gain in ~3 sessions).\n" if plateaued else "\n")
        + "Recent history (oldest to newest):\n" + hist_lines + "\n\n"
        "Apply double progression: add reps within the range before adding weight; when they beat "
        "the top of the range, move up ONE dumbbell and reset toward the bottom; if plateaued or "
        "recovery is low, hold the weight or back off ~10%. Consider RPE trend if present.\n"
        'Reply with ONLY a JSON object, no prose:\n'
        '{"weight": <one of the available kg numbers>, "target_reps": <int>, "reason": "<max 14 words>"}'
    )
    try:
        from llm import chat
        raw = chat([{"role": "system", "content": "You output only strict JSON, nothing else."},
                    {"role": "user", "content": prompt}], temperature=0.3, think=True)
    except Exception as e:
        log.warning(f"ai_suggest_exercise LLM error: {e}")
        return {"error": "Coach is unavailable right now — the standard suggestion still applies."}

    m = re.search(r"\{.*\}", raw or "", re.DOTALL)
    if not m:
        return {"error": "Couldn't read the coach's suggestion — try again."}
    try:
        obj = _json.loads(m.group(0))
    except Exception:
        return {"error": "Couldn't parse the coach's suggestion — try again."}

    last_w = hist[-1]["weight"]
    try:
        w = float(obj.get("weight"))
    except (TypeError, ValueError):
        w = last_w
    weight = min(owned, key=lambda a: abs(a - w))   # snap to owned dumbbell
    try:
        tr = int(float(obj.get("target_reps") or top))
    except (TypeError, ValueError):
        tr = top
    tr = max(1, min(30, tr))
    reason = str(obj.get("reason") or "").strip()[:140]
    return {"weight": weight, "target_reps": tr, "reason": reason, "kind": "ai"}


# ── Autonomous plateau intervention (auto-deload flags) ───────────────────────
def set_autodeload_flags(names: list[str]) -> list[str]:
    """Flag exercises for an automatic 10% deload on their next occurrence.
    Returns the names newly flagged (skips ones already pending)."""
    newly = []
    wlog = load_log()
    series_by_ex = _plateau_series(wlog)
    for name in names:
        existing = _col("auto_flags").find_one({"_id": name})
        if not existing:
            _col("auto_flags").insert_one({"_id": name, "kind": "deload"})
            newly.append(name)
            # Record the pre-deload strength so the feedback loop can later
            # judge whether the deload actually cleared this plateau.
            try:
                from feedback import record_intervention
                series = series_by_ex.get(name)
                if series:
                    record_intervention("deload", name, series[-1]["e1rm"])
            except Exception as e:
                log.warning(f"record_intervention (deload) failed: {e}")
    return newly


def get_autodeload_flags() -> list[str]:
    return [d["_id"] for d in _col("auto_flags").find({"kind": "deload"})]


def clear_autodeload_flag(name: str) -> None:
    _col("auto_flags").delete_one({"_id": name})


def format_autodeload_block() -> str:
    flags = get_autodeload_flags()
    if not flags:
        return ""
    return ("AUTO-DELOAD SCHEDULED (the system already decided this, don't ask permission): "
            f"{', '.join(flags)} — reduce weight ~10% (round to the nearest available dumbbell) "
            "for these specific exercises THIS session, and briefly explain it's a scheduled "
            "deload because they'd plateaued. After this session these lifts resume normal "
            "progressive overload.")


def _program_rep_ranges() -> dict[str, str]:
    from agent_core import get_program
    out = {}
    for day in get_program().values():
        for ex in day.get("exercises", []):
            if ex.get("name"):
                out[ex["name"].lower()] = ex.get("rep_range", "8-12")
    return out


def pr_predictions(log: dict | None = None, n_recent: int = 6) -> list[dict]:
    """Project each lift's next strength milestone from its estimated-1RM trend.
    Milestone = doing the next dumbbell up for the bottom of the rep range.
    Returns [{name, current, milestone, sessions_away, trend}] for lifts with a
    positive trend, soonest first. Stalled/declining lifts are reported with
    sessions_away=None so the UI can say 'no recent progress'."""
    log = log or load_log()
    ranges = _program_rep_ranges()
    out = []
    for name, series in _plateau_series(log).items():
        if len(series) < 3:
            continue
        window = series[-n_recent:]
        if len(window) < 3:
            continue
        e1s = [p["e1rm"] for p in window]
        slope = (e1s[-1] - e1s[0]) / (len(e1s) - 1)      # e1RM gained per session
        cur = window[-1]
        cur_e1 = cur["e1rm"]
        bottom, _top = _rep_bounds(ranges.get(name.lower(), "8-12"))

        # Next milestone: the next dumbbell up, for the bottom of the range —
        # advance until it's actually harder than what they can do now.
        target_w = cur["weight"]
        target_e1 = 0.0
        for _ in range(len(get_dumbbells())):
            nxt = next_dumbbell_up(target_w)
            if nxt is None:
                target_w = None
                break
            target_w = nxt
            target_e1 = epley_1rm(nxt, bottom)
            if target_e1 > cur_e1:
                break
        if target_w is None:
            continue                                     # already at the heaviest bell

        trend = "improving" if slope > 0.05 else ("stalled" if slope > -0.05 else "declining")
        sessions_away = None
        if slope > 1e-6:
            import math
            sessions_away = max(1, math.ceil((target_e1 - cur_e1) / slope))
        out.append({
            "name": name,
            "current": f"{cur['weight']:g}kg x {cur['reps']:g}",
            "milestone": f"{target_w:g}kg x {bottom}",
            "sessions_away": sessions_away,
            "trend": trend,
        })

    # Soonest achievable first; stalled (None) sink to the bottom.
    out.sort(key=lambda r: (r["sessions_away"] is None, r["sessions_away"] or 0))
    return out


def format_progression_block(log: dict | None = None) -> str:
    log = log or load_log()
    vol = weekly_volume(log)
    plateaus = detect_plateaus(log)
    lines = []
    if vol["this_week"] or vol["last_week"]:
        trend = ""
        if vol["last_week"]:
            diff = vol["this_week"] - vol["last_week"]
            trend = f" (last week {vol['last_week']:,}, {'+' if diff >= 0 else ''}{diff:,})"
        lines.append(f"Training volume this week: {vol['this_week']:,} kg total{trend}")
    if plateaus:
        lines.append("PLATEAUS to address: " + "; ".join(plateaus))
    if not lines:
        return ""
    return "PROGRESSION:\n" + "\n".join(f"- {l}" for l in lines)


# ── Variation swap for lifts that stay stuck ──────────────────────────────────
VARIATION_STALL_SESSIONS = 6


def _stalled_for(series: list[dict]) -> int:
    """Sessions since this lift's best estimated 1RM (0 = best is the latest)."""
    if not series:
        return 0
    # The FIRST session that reached the top e1RM: repeating the same best
    # (18 kg x 10 every week) is exactly the stall we're measuring.
    top = max(s["e1rm"] for s in series)
    first_best = next(i for i, s in enumerate(series) if s["e1rm"] >= top - 1e-9)
    return len(series) - 1 - first_best


def variation_suggestions(log: dict | None = None, day_exercises: list[str] | None = None) -> dict:
    """{lift: {to, reason, stalled_for}} for lifts that are plateaued AND either
    stuck for VARIATION_STALL_SESSIONS+ sessions or a deload already failed to
    fix them. A new variation is a fresh stimulus; a deload alone isn't."""
    log = log or load_log()
    stalled = set(detect_plateau_exercise_names(log))
    if not stalled:
        return {}
    failed_deload = {d.get("key") for d in _col("interventions").find()
                     if d.get("kind") == "deload" and d.get("outcome") == "worse"}
    try:
        from agent_core import load_profile, today_iso
        dismissed = (load_profile() or {}).get("variation_dismissed") or {}
    except Exception:
        dismissed, today_iso = {}, None
    series = _plateau_series(log)
    in_day = {n.lower() for n in (day_exercises or [])}
    out = {}
    for name in stalled:
        n = _stalled_for(series.get(name, []))
        deload_failed = name in failed_deload
        if n < VARIATION_STALL_SESSIONS and not deload_failed:
            continue
        until = dismissed.get(name)
        if until and today_iso and today_iso() < until:
            continue
        alts = [a for a in alternatives_for(name)
                if a.lower() not in in_day and "push-up" not in a.lower()]
        if not alts:
            continue
        why = (f"no new best in {n} sessions" + (" and a deload didn't fix it" if deload_failed else ""))
        out[name] = {"to": alts[0], "stalled_for": n,
                     "reason": f"{name}: {why} — a different variation for the next block "
                               f"gives a fresh stimulus."}
    return out
