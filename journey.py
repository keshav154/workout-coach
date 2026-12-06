"""
Journey report — what your whole logged history adds up to. Deterministic
(no LLM): training consistency, strength gained per lift, whether the
automatic deloads actually cleared plateaus, body-weight trend, nutrition
adherence and measured-vs-formula maintenance. An optional AI "coach's take"
reads this same report with deep reasoning.
"""

import logging
from collections import defaultdict
from datetime import date, timedelta

from agent_core import (_col, compute_targets, get_weight_entries, load_log,
                        load_memory, load_profile, today)

log = logging.getLogger(__name__)


def _d(s: str) -> date | None:
    try:
        return date.fromisoformat(s)
    except (TypeError, ValueError):
        return None


def _week_start(d: date) -> date:
    return d - timedelta(days=d.weekday())


def _training(sessions: list, profile: dict, now: date) -> dict:
    from progression import session_volume
    dates = sorted({s["date"] for s in sessions})
    first, span = _d(dates[0]), 0
    span = (now - first).days + 1
    dpw = int(profile.get("days_per_week") or 6)

    weeks: dict[date, dict] = defaultdict(lambda: {"sessions": 0, "volume": 0.0})
    for s in sessions:
        wk = _week_start(_d(s["date"]))
        weeks[wk]["sessions"] += 1
        weeks[wk]["volume"] += session_volume(s)
    cur_week = _week_start(now)
    series = []
    wk = _week_start(first)
    while wk <= cur_week:
        w = weeks.get(wk, {"sessions": 0, "volume": 0.0})
        series.append({"week": wk.isoformat(), "sessions": w["sessions"],
                       "volume": round(w["volume"]), "partial": wk == cur_week})
        wk += timedelta(days=7)
    full = [w for w in series if not w["partial"]] or series
    best = max(full, key=lambda w: (w["sessions"], w["volume"]))
    worst = min(full, key=lambda w: (w["sessions"], w["volume"]))
    hit = sum(1 for w in full if w["sessions"] >= dpw)

    run = best_run = 0
    prev = None
    for ds in dates:
        cur = _d(ds)
        run = run + 1 if prev and (cur - prev).days == 1 else 1
        best_run, prev = max(best_run, run), cur

    weeks_elapsed = max(1.0, span / 7)
    return {
        "first_date": dates[0], "span_days": span, "training_days": len(dates),
        "sessions": len(sessions),
        "per_week": round(len(dates) / weeks_elapsed, 1), "target_per_week": dpw,
        "weeks_on_target": hit, "full_weeks": len(full),
        "best_streak": best_run,
        "total_volume_kg": round(sum(session_volume(s) for s in sessions)),
        "best_week": best, "worst_week": worst, "weeks": series,
    }


def _lifts(sessions: list) -> list[dict]:
    from progression import _exercise_best_and_volume
    series: dict[str, list] = defaultdict(list)
    for s in sessions:
        per: dict[str, tuple] = {}
        for e in s.get("exercises", []):
            n = e.get("name")
            if not n:
                continue
            e1, w, r, _ = _exercise_best_and_volume(e)
            if w > 0 and (n not in per or e1 > per[n][0]):
                per[n] = (e1, w, r)
        for n, (e1, w, r) in per.items():
            series[n].append({"date": s["date"], "e1rm": e1, "weight": w, "reps": int(r)})

    out = []
    for n, ser in series.items():
        if len(ser) < 3:
            continue
        # Average the first/last two appearances so one off day doesn't skew it.
        start = sum(x["e1rm"] for x in ser[:2]) / 2
        end = sum(x["e1rm"] for x in ser[-2:]) / 2
        if start <= 0:
            continue
        best = max(ser, key=lambda x: x["e1rm"])
        out.append({
            "name": n, "sessions": len(ser),
            "first": {k: ser[0][k] for k in ("date", "weight", "reps")},
            "latest": {k: ser[-1][k] for k in ("date", "weight", "reps")},
            "best": {k: best[k] for k in ("date", "weight", "reps")},
            "e1rm_start": round(start, 1), "e1rm_now": round(end, 1),
            "gain_pct": round(100 * (end - start) / start, 1),
            "trend": [round(x["e1rm"], 1) for x in ser[-12:]],
        })
    out.sort(key=lambda x: -x["gain_pct"])
    return out


def _deloads() -> dict:
    docs = [d for d in _col("interventions").find() if d.get("kind") == "deload"]
    graded = [d for d in docs if d.get("evaluated")]
    c = {"improved": 0, "worse": 0, "inconclusive": 0}
    for d in graded:
        c[d.get("outcome") if d.get("outcome") in c else "inconclusive"] += 1
    try:
        from progression import detect_plateau_exercise_names
        stalled = detect_plateau_exercise_names()
    except Exception:
        stalled = []
    return {"total": len(docs), "pending": len(docs) - len(graded), **c,
            "currently_stalled": stalled}


def _body(profile: dict) -> dict:
    entries = get_weight_entries(load_memory())
    if not entries:
        return {"entries": 0}
    (d0, w0), (d1, w1) = entries[0], entries[-1]
    days = max(1, ((_d(d1) or today()) - (_d(d0) or today())).days)
    return {"entries": len(entries), "start": {"date": d0, "kg": w0},
            "latest": {"date": d1, "kg": w1}, "change_kg": round(w1 - w0, 1),
            "per_week_kg": round((w1 - w0) / days * 7, 2) if days >= 7 else None,
            "goal": profile.get("goal", ""),
            "series": [{"date": d, "kg": w} for d, w in entries[-40:]]}


def _nutrition(profile: dict, first_date: str, now: date) -> dict:
    days: dict[str, dict] = defaultdict(lambda: {"kcal": 0.0, "protein": 0.0})
    for m in _col("meals").find():
        d = m.get("date") or ""
        if d < first_date or d > now.isoformat():
            continue
        days[d]["kcal"] += float(m.get("calories") or 0)
        days[d]["protein"] += float(m.get("protein_g") or m.get("protein") or 0)
    logged = {d: v for d, v in days.items() if v["kcal"] > 0}
    try:
        t = compute_targets(profile)
    except Exception:
        t = {}
    out = {"logged_days": len(logged),
           "calorie_target": t.get("calorie_target"),
           "protein_target_g": t.get("protein_target_g"),
           "formula_maintenance": t.get("formula_tdee"),
           "measured_maintenance": None}
    if logged:
        n = len(logged)
        out["avg_kcal"] = round(sum(v["kcal"] for v in logged.values()) / n)
        out["avg_protein_g"] = round(sum(v["protein"] for v in logged.values()) / n)
        tgt = out["protein_target_g"]
        if tgt:
            out["protein_days_hit"] = sum(1 for v in logged.values() if v["protein"] >= 0.9 * tgt)
    try:
        from energy import get_learned_maintenance
        out["measured_maintenance"] = get_learned_maintenance()
    except Exception:
        pass
    return out


def _bw_on(date_s: str, entries: list, fallback: float | None) -> float | None:
    """Body weight on (or most recently before) a date."""
    prior = [w for d, w in entries if d <= date_s]
    if prior:
        return prior[-1]
    return entries[0][1] if entries else fallback


def _relative_strength(r: dict, profile: dict) -> None:
    """Estimated 1RM per dumbbell as a fraction of body weight, then vs now.
    During a cut, relative strength can climb even when absolute numbers
    plateau — that's real progress the raw kg hide."""
    entries = get_weight_entries(load_memory())
    try:
        fallback = float(profile.get("weight_kg") or 0) or None
    except (TypeError, ValueError):
        fallback = None
    for l in r["lifts"]:
        bw0 = _bw_on(l["first"]["date"], entries, fallback)
        bw1 = _bw_on(l["latest"]["date"], entries, fallback)
        if bw0 and bw1:
            l["rel_start"] = round(l["e1rm_start"] / bw0, 3)
            l["rel_now"] = round(l["e1rm_now"] / bw1, 3)
            l["rel_gain_pct"] = round(100 * (l["rel_now"] - l["rel_start"]) / l["rel_start"], 1)                 if l["rel_start"] else None


def _highlights(r: dict) -> list[str]:
    h = []
    t = r["training"]
    h.append(f"{t['training_days']} training days over {t['span_days']} days "
             f"({t['per_week']}/week vs a {t['target_per_week']}/week plan).")
    if r["lifts"]:
        top = r["lifts"][0]
        h.append(f"Biggest gain: {top['name']} — estimated 1RM up {top['gain_pct']:+.0f}% "
                 f"({top['first']['weight']:g}kg×{top['first']['reps']} → "
                 f"{top['latest']['weight']:g}kg×{top['latest']['reps']}).")
        rel = [x for x in r["lifts"] if x.get("rel_gain_pct") is not None]
        if rel and r["body"].get("change_kg", 0) < 0:
            better = [x for x in rel if x["rel_gain_pct"] > x["gain_pct"]]
            if better:
                b = max(better, key=lambda x: x["rel_gain_pct"])
                h.append(f"Pound-for-pound you got stronger faster than the kg show: "
                         f"{b['name']} is {b['rel_gain_pct']:+.0f}% relative to body weight "
                         f"({b['rel_start']:.2f}× → {b['rel_now']:.2f}× BW per dumbbell).")
        flat = [x["name"] for x in r["lifts"] if x["gain_pct"] <= 0]
        if flat:
            h.append(f"No net progress yet on: {', '.join(flat[:4])}.")
    dl = r["deloads"]
    if dl["improved"] + dl["worse"]:
        h.append(f"Auto-deloads cleared the plateau {dl['improved']} of "
                 f"{dl['improved'] + dl['worse']} times.")
    b = r["body"]
    if b.get("entries", 0) >= 2:
        h.append(f"Body weight {b['start']['kg']:g} → {b['latest']['kg']:g} kg "
                 f"({b['change_kg']:+g} kg" + (f", {b['per_week_kg']:+g} kg/week)" if b.get("per_week_kg") is not None else ")") + ".")
    n = r["nutrition"]
    if n.get("measured_maintenance") and n.get("formula_maintenance"):
        diff = n["measured_maintenance"] - n["formula_maintenance"]
        h.append(f"Measured maintenance {n['measured_maintenance']} kcal vs formula "
                 f"{n['formula_maintenance']} ({diff:+d} kcal).")
    if n.get("protein_days_hit") is not None and n.get("logged_days"):
        h.append(f"Protein target hit on {n['protein_days_hit']} of {n['logged_days']} logged days.")
    return h


def journey_report(log: dict | None = None) -> dict:
    log = log or load_log()
    sessions = sorted((s for s in log.get("sessions", []) if _d(s.get("date", ""))),
                      key=lambda s: s["date"])
    now = today()
    sessions = [s for s in sessions if s["date"] <= now.isoformat()]
    if not sessions:
        return {"empty": True}
    profile = load_profile() or {}
    r = {"empty": False, "generated": now.isoformat()}
    r["training"] = _training(sessions, profile, now)
    r["lifts"] = _lifts(sessions)
    r["deloads"] = _deloads()
    r["body"] = _body(profile)
    r["nutrition"] = _nutrition(profile, r["training"]["first_date"], now)
    _relative_strength(r, profile)
    r["highlights"] = _highlights(r)
    return r


def coach_take(report: dict) -> str:
    """AI read of the report (deep reasoning): what's working, what isn't,
    and the 2-3 changes most worth making next."""
    import json
    from llm import chat
    slim = {k: v for k, v in report.items() if k != "training"}
    slim["training"] = {k: v for k, v in report["training"].items() if k != "weeks"}
    slim["training"]["last_8_weeks"] = report["training"]["weeks"][-8:]
    for l in slim.get("lifts", []):
        l.pop("trend", None)
    prompt = (
        "You are this person's strength & nutrition coach. Below is a factual report of "
        "their entire logged history (home dumbbell training). Write a short, honest "
        "review in plain language:\n"
        "1. What's clearly working (cite numbers).\n"
        "2. What isn't (stalled lifts, consistency gaps, nutrition) and the likely reason.\n"
        "3. The 3 most valuable concrete changes for the next 4 weeks.\n"
        "Max ~180 words, bullet points, no fluff, no medical claims.\n\n"
        + json.dumps(slim, default=str)[:12000]
    )
    return chat([{"role": "user", "content": prompt}], temperature=0.4, think=True)
