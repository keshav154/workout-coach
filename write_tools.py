"""
Write tools for the agentic loop. Unlike the legacy hidden-block approach
(model emits <LOG_SESSION> text that gets regex-parsed AFTER the reply), these
are real function tools: the model calls them mid-turn, the write is validated
and executed immediately, and the RESULT (success, PRs, or a validation error)
is returned to the model so it can react honestly in the same reply.

make_write_tools(ctx) builds per-call implementations bound to a context dict
so messaging.ask_agent can see what actions actually happened.
"""

import logging

from agent_core import (
    _col,
    apply_memory_update,
    detect_prs,
    get_next_day,
    load_log,
    load_memory,
    load_profile,
    mark_rest_day as _mark_rest_day,
    save_memory,
    save_profile,
    save_session,
    today_iso,
)

MEASUREMENT_PARTS = ["waist", "chest", "arm", "thigh", "hips", "shoulders", "neck", "calf"]
from trust import record_audit, undo_last, validate_expense, validate_session
from expense_core import log_expense, save_budget
from nutrition import log_meal
from checkin import save_checkin, format_checkin_block
from goals import clear_goals, goals_status, set_goal
from progression import clear_autodeload_flag, get_autodeload_flags

log = logging.getLogger(__name__)


WRITE_TOOLS = [
    {"type": "function", "function": {
        "name": "log_workout_session",
        "description": "Save today's completed workout. Call ONLY when the user clearly finished training (never for plans or skips). Pass every exercise they reported with weight (kg) and reps of their top set.",
        "parameters": {"type": "object", "properties": {
            "exercises": {"type": "array", "items": {"type": "object", "properties": {
                "name": {"type": "string"},
                "weight": {"type": "number", "description": "kg used (0 for bodyweight moves)"},
                "reps_done": {"type": "integer"}},
                "required": ["name"]}},
            "body_weight_kg": {"type": "number", "description": "today's body weight if mentioned"},
            "calories_eaten": {"type": "number"}, "protein_g": {"type": "number"},
            "calories_burnt": {"type": "number"}},
            "required": ["exercises"]},
    }},
    {"type": "function", "function": {
        "name": "log_body_weight",
        "description": "Record the user's body weight check-in (kg). Call whenever they state their current weight.",
        "parameters": {"type": "object", "properties": {
            "kg": {"type": "number"}}, "required": ["kg"]},
    }},
    {"type": "function", "function": {
        "name": "log_meal_entry",
        "description": "Log something the user ate, any time of day. Estimate calories, protein, carbs and fat from Indian portions if they didn't give numbers.",
        "parameters": {"type": "object", "properties": {
            "description": {"type": "string"},
            "calories": {"type": "number"},
            "protein_g": {"type": "number"},
            "carbs_g": {"type": "number"},
            "fat_g": {"type": "number"}},
            "required": ["description", "calories", "protein_g"]},
    }},
    {"type": "function", "function": {
        "name": "log_expense_entry",
        "description": "Log money the user spent. Categories: Food, Transport, Bills, Shopping, Health, Entertainment, Other. Never use for body weight, reps, or other non-money numbers.",
        "parameters": {"type": "object", "properties": {
            "amount": {"type": "number", "description": "rupees"},
            "description": {"type": "string"},
            "category": {"type": "string"}},
            "required": ["amount", "description", "category"]},
    }},
    {"type": "function", "function": {
        "name": "save_daily_checkin",
        "description": "Record wellness check-in when the user mentions sleep, energy or soreness. Omit fields they didn't mention.",
        "parameters": {"type": "object", "properties": {
            "sleep_hours": {"type": "number"},
            "energy": {"type": "integer", "description": "1-10"},
            "soreness": {"type": "integer", "description": "1-10"}}},
    }},
    {"type": "function", "function": {
        "name": "set_user_goal",
        "description": "Set a goal when the user states one: body-weight target (kind='weight') or a lift target (kind='lift').",
        "parameters": {"type": "object", "properties": {
            "kind": {"type": "string", "enum": ["weight", "lift"]},
            "target": {"type": "number"},
            "by_date": {"type": "string", "description": "YYYY-MM-DD, optional"},
            "exercise": {"type": "string", "description": "for lift goals"}},
            "required": ["kind", "target"]},
    }},
    {"type": "function", "function": {
        "name": "clear_user_goals",
        "description": "Delete all goals. Only when the user explicitly asks to clear/reset their goals.",
        "parameters": {"type": "object", "properties": {}},
    }},
    {"type": "function", "function": {
        "name": "set_category_budget",
        "description": "Set a monthly spending budget for a category.",
        "parameters": {"type": "object", "properties": {
            "category": {"type": "string"},
            "amount": {"type": "number"}},
            "required": ["category", "amount"]},
    }},
    {"type": "function", "function": {
        "name": "update_training_days",
        "description": "Change how many days per week the user trains (1-7).",
        "parameters": {"type": "object", "properties": {
            "days_per_week": {"type": "integer"}}, "required": ["days_per_week"]},
    }},
    {"type": "function", "function": {
        "name": "undo_last_action",
        "description": "Reverse the most recently logged item (session or expense). Only when the user asks to undo/remove/delete the last thing.",
        "parameters": {"type": "object", "properties": {}},
    }},
    {"type": "function", "function": {
        "name": "log_water",
        "description": "Log water the user drank today. Pass glasses (250ml each) OR ml directly. Use set_total_litres to overwrite the day's total when they state a running total ('I've had 2 litres today').",
        "parameters": {"type": "object", "properties": {
            "glasses": {"type": "number", "description": "number of 250ml glasses"},
            "ml": {"type": "number", "description": "millilitres, if given directly"},
            "set_total_litres": {"type": "number", "description": "overwrite today's total, in litres"}}},
    }},
    {"type": "function", "function": {
        "name": "log_cardio",
        "description": "Log a cardio session (treadmill, run, walk, cycle) when the user reports one, e.g. 'ran 3km in 20 min' or 'treadmill 30 minutes incline 5'.",
        "parameters": {"type": "object", "properties": {
            "type": {"type": "string", "description": "e.g. Treadmill run, Walk, Cycle"},
            "minutes": {"type": "number"},
            "distance_km": {"type": "number"},
            "incline": {"type": "number"},
            "calories": {"type": "number", "description": "calories burned if known"}},
            "required": ["minutes"]},
    }},
    {"type": "function", "function": {
        "name": "log_health",
        "description": "Record wearable/watch metrics the user reports: steps, active calories, resting heart rate, sleep hours, and/or the watch's energy/readiness score (0-100).",
        "parameters": {"type": "object", "properties": {
            "steps": {"type": "number"},
            "active_kcal": {"type": "number", "description": "active calories burned today"},
            "resting_hr": {"type": "number", "description": "resting heart rate (bpm)"},
            "sleep_hours": {"type": "number"},
            "energy_score": {"type": "number", "description": "watch energy/readiness score, 0-100"}}},
    }},
    {"type": "function", "function": {
        "name": "mark_rest_day",
        "description": "Record TODAY as a deliberate rest day when the user says they're resting / taking a rest day / not training today. Suppresses the workout nudge and keeps their streak intact.",
        "parameters": {"type": "object", "properties": {}},
    }},
    {"type": "function", "function": {
        "name": "add_habit",
        "description": "Start tracking a daily habit (a quest) when the user asks (e.g. 'track drinking 3L water daily', 'add a habit: 10 min walk after dinner, recovery, 10 XP'). Keep the name short. Optional: stat (strength/fuel/recovery/mind/discipline, default discipline), xp (1-50, default 10), days ('every day', 'weekdays', 'mon wed fri').",
        "parameters": {"type": "object", "properties": {
            "name": {"type": "string", "description": "short habit name, e.g. '3L water'"},
            "stat": {"type": "string", "enum": ["strength", "fuel", "recovery", "mind", "discipline"]},
            "xp": {"type": "integer", "description": "XP per day, 1-50"},
            "days": {"type": "string", "description": "which weekdays, e.g. 'weekdays' or 'mon wed fri'"}},
            "required": ["name"]},
    }},
    {"type": "function", "function": {
        "name": "add_library_habits",
        "description": "Add one or more prebuilt habits from the habit library when the user picks them (e.g. 'add no caffeine after 4 and read 10 pages'). Call browse_habit_library first if you need the names. Pass names or ids.",
        "parameters": {"type": "object", "properties": {
            "habits": {"type": "array", "items": {"type": "string"}}},
            "required": ["habits"]},
    }},
    {"type": "function", "function": {
        "name": "update_habit",
        "description": "Change an existing habit's target, stat, XP or days when the user asks (e.g. 'make my steps target 10k', 'stretching only on weekdays').",
        "parameters": {"type": "object", "properties": {
            "name": {"type": "string"},
            "target": {"type": "number", "description": "new target, e.g. 10000 steps or 7.5 hours"},
            "stat": {"type": "string", "enum": ["strength", "fuel", "recovery", "mind", "discipline"]},
            "xp": {"type": "integer"},
            "days": {"type": "string"}},
            "required": ["name"]},
    }},
    {"type": "function", "function": {
        "name": "log_habit_done",
        "description": "Mark a habit as done when the user says they did it (today, or 'yesterday' for things like 'screens were off by 11 last night'). Set undo=true to untick it. Auto habits (training, protein, water, calories, meals, steps, sleep) tick themselves from logged data; only call this for them when the data is missing.",
        "parameters": {"type": "object", "properties": {
            "name": {"type": "string"},
            "day": {"type": "string", "enum": ["today", "yesterday"]},
            "undo": {"type": "boolean"}}, "required": ["name"]},
    }},
    {"type": "function", "function": {
        "name": "skip_habit",
        "description": "Move one of today's habits to Skipped when the user says they're skipping it today (e.g. 'skipping the walk today, it's raining'). It still counts as not done. Set undo=true to put it back on the to-do list.",
        "parameters": {"type": "object", "properties": {
            "name": {"type": "string"}, "undo": {"type": "boolean"}}, "required": ["name"]},
    }},
    {"type": "function", "function": {
        "name": "archive_habit",
        "description": "Stop showing a habit but keep its history (e.g. 'drop the screens habit'). Prefer this over remove_habit.",
        "parameters": {"type": "object", "properties": {
            "name": {"type": "string"}}, "required": ["name"]},
    }},
    {"type": "function", "function": {
        "name": "remove_habit",
        "description": "Delete a habit entirely. Only when the user explicitly asks to delete it; otherwise use archive_habit.",
        "parameters": {"type": "object", "properties": {
            "name": {"type": "string"}}, "required": ["name"]},
    }},
    {"type": "function", "function": {
        "name": "start_habit_program",
        "description": "Start (or restart) the 66-day habit program with its default quests, when the user asks. start_date as YYYY-MM-DD, 'today' or 'tomorrow' (default today); at most a week back or a month ahead.",
        "parameters": {"type": "object", "properties": {
            "start_date": {"type": "string"}}},
    }},
    {"type": "function", "function": {
        "name": "pause_habits",
        "description": "Pause the habits for a date range (travel, illness), e.g. 'pause habits 9 to 16 Feb': nothing is due, nudges stop, the streak is frozen and the 66 days move back. Max 21 days, starting today or later. Set resume=true to end the current or next pause instead.",
        "parameters": {"type": "object", "properties": {
            "start": {"type": "string", "description": "YYYY-MM-DD"},
            "end": {"type": "string", "description": "YYYY-MM-DD"},
            "resume": {"type": "boolean"}}},
    }},
    {"type": "function", "function": {
        "name": "set_hard_mode",
        "description": "Turn hard mode on or off when the user asks. With it on, a missed day costs 50 XP and the streak unless a shield covers it.",
        "parameters": {"type": "object", "properties": {
            "on": {"type": "boolean"}}, "required": ["on"]},
    }},
    {"type": "function", "function": {
        "name": "log_body_measurement",
        "description": "Record a body measurement in cm when the user reports one (e.g. 'waist is 92cm', 'arms at 38'). One call per part mentioned.",
        "parameters": {"type": "object", "properties": {
            "part": {"type": "string", "enum": [
                "waist", "chest", "arm", "thigh", "hips", "shoulders", "neck", "calf"]},
            "cm": {"type": "number"}},
            "required": ["part", "cm"]},
    }},
    {"type": "function", "function": {
        "name": "record_memory_note",
        "description": "Save a durable observation about the user for future sessions: injuries/soreness, preferences, form cues, nutrition patterns, or coach observations.",
        "parameters": {"type": "object", "properties": {
            "category": {"type": "string", "enum": [
                "injuries_soreness", "preferences", "form_notes",
                "nutrition_notes", "coach_observations", "general_notes"]},
            "note": {"type": "string"}},
            "required": ["category", "note"]},
    }},
    {"type": "function", "function": {
        "name": "record_lesson",
        "description": "Call whenever the user CORRECTS you — wrong assumption, misread intent, wrong number, anything. Store what you got wrong and the rule to apply next time. This is how you improve.",
        "parameters": {"type": "object", "properties": {
            "mistake": {"type": "string", "description": "what you got wrong, briefly"},
            "rule": {"type": "string", "description": "the generalized rule to follow in future"}},
            "required": ["mistake", "rule"]},
    }},
]


def make_write_tools(ctx: dict) -> dict:
    """Build tool implementations bound to a per-call context dict.
    ctx collects what actually happened so ask_agent can add UI suffixes."""

    def log_workout_session(exercises: list, body_weight_kg: float | None = None,
                            calories_eaten: float | None = None, protein_g: float | None = None,
                            calories_burnt: float | None = None) -> str:
        workout_log = load_log()
        # If a session already exists for today, merge into it (same day letter)
        # instead of logging a second session that advances the rotation —
        # "oh, I also did curls" must not turn today into two training days.
        existing = next((s for s in reversed(workout_log.get("sessions", []))
                         if s.get("date") == today_iso()), None)
        merged = False
        if existing:
            day = existing.get("day") or get_next_day(workout_log)
            session = dict(existing)
            by_name = {e.get("name"): dict(e) for e in existing.get("exercises", []) if e.get("name")}
            for e in exercises or []:
                if e.get("name"):
                    by_name[e["name"]] = e
            session["exercises"] = list(by_name.values())
            merged = True
        else:
            day = get_next_day(workout_log)
            session = {"day": day, "date": today_iso(), "exercises": exercises or []}
        if body_weight_kg:
            session["body_weight_kg"] = body_weight_kg
        nutrition = dict(session.get("nutrition") or {})
        if calories_eaten: nutrition["calories_eaten"] = calories_eaten
        if protein_g:      nutrition["protein_g"] = protein_g
        if calories_burnt: nutrition["calories_burnt"] = calories_burnt
        if nutrition:
            session["nutrition"] = nutrition

        ok, reason, cleaned = validate_session(session)
        if not ok:
            return f"REJECTED — not saved: {reason} Ask the user to confirm the numbers."
        cleaned["date"] = today_iso()
        cleaned["day"]  = day
        prs = detect_prs(workout_log, cleaned)
        save_session(workout_log, cleaned)
        record_audit("session", f"Day {day} on {cleaned['date']}",
                     ref={"date": cleaned["date"], "day": day})
        if get_autodeload_flags():
            for e in cleaned.get("exercises", []):
                if e.get("name"):
                    clear_autodeload_flag(e["name"])
        if body_weight_kg:
            mem = load_memory()
            apply_memory_update(mem, {"weight_log": [
                {"date": today_iso(), "kg": round(float(body_weight_kg), 1)}]})
            save_memory(mem)
        ctx["session"] = cleaned
        ctx["prs"] = prs
        result = (f"SAVED: {'updated' if merged else 'logged'} Day {day} session on "
                  f"{cleaned['date']} with {len(cleaned.get('exercises', []))} exercise(s).")
        if prs:
            result += " NEW PRs: " + "; ".join(prs)
        return result

    def log_body_weight(kg: float) -> str:
        if not (30 <= float(kg) <= 300):
            return f"REJECTED: {kg} kg is outside the sane range (30-300). Confirm with the user."
        profile = load_profile() or {}
        prev_kg = profile.get("weight_kg")
        entry   = {"date": today_iso(), "kg": round(float(kg), 1)}
        mem = load_memory()
        apply_memory_update(mem, {"weight_log": [entry]})
        save_memory(mem)
        profile["weight_kg"] = float(kg)
        save_profile(profile)
        record_audit("weight", f"{float(kg):.1f} kg on {today_iso()}",
                     ref={"entry": entry, "prev_kg": prev_kg})
        ctx.setdefault("notes", []).append(f"⚖️ Weight logged: {float(kg):.1f} kg")
        return f"SAVED: body weight {float(kg):.1f} kg on {today_iso()}."

    def log_meal_entry(description: str, calories: float, protein_g: float,
                       carbs_g: float | None = None, fat_g: float | None = None) -> str:
        if calories and calories > 12000:
            return "REJECTED: calories over 12000 look wrong — confirm with the user."
        entry = log_meal(description, calories or 0, protein_g or 0,
                         carbs=carbs_g or 0, fat=fat_g or 0)
        # Cache a single-item meal so future logs of it stay consistent + token-free.
        try:
            from foods import remember_food, lookup_foods
            desc = (description or "").strip()
            if desc and calories and lookup_foods(desc)["coverage"] < 1.0 \
                    and len(desc.split()) <= 4:
                remember_food(desc, calories or 0, protein_g or 0, carbs_g or 0, fat_g or 0)
        except Exception as e:
            log.warning(f"remember_food failed: {e}")
        record_audit("meal", f"{description} ({calories or 0:g} kcal)", ref=entry.get("id"))
        ctx.setdefault("notes", []).append("🍽️ Meal logged.")
        from nutrition import today_totals
        t = today_totals()
        return (f"SAVED meal '{description}'. Today so far: {t['calories']} kcal, "
                f"{t['protein_g']}g protein, {t['carbs_g']}g carbs, {t['fat_g']}g fat "
                f"across {t['count']} meal(s).")

    def log_expense_entry(amount: float, description: str, category: str) -> str:
        ok, reason = validate_expense(amount)
        if not ok:
            return f"REJECTED — not saved: {reason}"
        entry = log_expense(amount=float(amount), description=description,
                            category=(category or "Other").capitalize())
        record_audit("expense", f"Rs {entry['amount']:,.0f} {entry['category']} — {description}",
                     ref=entry.get("id"))
        ctx.setdefault("notes", []).append(
            f"💸 Logged Rs {entry['amount']:,.0f} under {entry['category']}.")
        return f"SAVED: Rs {entry['amount']:,.0f} under {entry['category']}."

    def save_daily_checkin(sleep_hours: float | None = None, energy: int | None = None,
                           soreness: int | None = None) -> str:
        if sleep_hours is None and energy is None and soreness is None:
            return "Nothing to save — no fields given."
        save_checkin(sleep_hours=sleep_hours, energy=energy, soreness=soreness)
        ctx.setdefault("notes", []).append("✅ Check-in saved.")
        return "SAVED. " + format_checkin_block()

    def set_user_goal(kind: str, target: float, by_date: str | None = None,
                      exercise: str | None = None) -> str:
        if kind == "lift" and not (exercise or "").strip():
            return "REJECTED: a lift goal needs an exercise name — ask the user which lift."
        set_goal(kind=kind, target=target, by_date=by_date, exercise=exercise)
        ctx.setdefault("notes", []).append("🎯 Goal set.")
        return "SAVED. Current goals:\n" + goals_status()

    def clear_user_goals() -> str:
        n = clear_goals()
        ctx.setdefault("notes", []).append(f"🗑️ Cleared {n} goal(s).")
        return f"Cleared {n} goal(s)."

    def set_category_budget(category: str, amount: float) -> str:
        save_budget(str(category).capitalize(), float(amount))
        ctx.setdefault("notes", []).append(
            f"💰 Budget set: {category} = Rs {float(amount):,.0f}/month.")
        return f"SAVED: {category} budget Rs {float(amount):,.0f}/month."

    def update_training_days(days_per_week: int) -> str:
        if not (1 <= int(days_per_week) <= 7):
            return "REJECTED: days per week must be 1-7."
        profile = load_profile() or {}
        profile["days_per_week"] = int(days_per_week)
        save_profile(profile)
        ctx.setdefault("notes", []).append(f"📅 Now training {days_per_week} days/week.")
        return f"SAVED: training {days_per_week} days/week."

    def undo_last_action() -> str:
        result = undo_last()
        ctx.setdefault("notes", []).append("↩️ " + result)
        return result

    def mark_rest_day() -> str:
        d = _mark_rest_day()
        ctx.setdefault("notes", []).append("🛌 Rest day logged.")
        return f"SAVED: {d} marked as a rest day. Enjoy the recovery — your streak stays intact."

    def log_cardio(minutes: float, type: str = "Other", distance_km: float | None = None,
                   incline: float | None = None, calories: float | None = None) -> str:
        from cardio import log_cardio as _lc
        if not (1 <= float(minutes) <= 600):
            return "REJECTED: minutes should be 1-600."
        e = _lc(type, minutes, distance_km=distance_km or 0, incline=incline or 0,
                calories=calories or 0)
        record_audit("cardio", f"{e['type']} {e['minutes']}min", ref=e.get("id"))
        bits = f"{e['type']} {e['minutes']}min"
        if e["distance_km"]: bits += f", {e['distance_km']}km"
        if e["calories"]:    bits += f", {e['calories']} kcal"
        ctx.setdefault("notes", []).append(f"🏃 Cardio: {bits}")
        return f"SAVED cardio: {bits}."

    def log_health(steps: float | None = None, active_kcal: float | None = None,
                   resting_hr: float | None = None, sleep_hours: float | None = None,
                   energy_score: float | None = None) -> str:
        from health import record_health
        saved = record_health({"steps": steps, "active_kcal": active_kcal,
                               "resting_hr": resting_hr, "sleep_hours": sleep_hours,
                               "energy_score": energy_score})
        if not saved:
            return "REJECTED: no valid metric to save (check the numbers)."
        parts = []
        if "steps" in saved:        parts.append(f"{saved['steps']:,} steps")
        if "active_kcal" in saved:  parts.append(f"{saved['active_kcal']:g} active kcal")
        if "resting_hr" in saved:   parts.append(f"{saved['resting_hr']} bpm resting HR")
        if "sleep_hours" in saved:  parts.append(f"{saved['sleep_hours']:g}h sleep")
        if "energy_score" in saved: parts.append(f"energy score {saved['energy_score']}/100")
        ctx.setdefault("notes", []).append("⌚ " + ", ".join(parts))
        return "SAVED wearable metrics: " + ", ".join(parts) + "."

    def log_water(glasses: float | None = None, ml: float | None = None,
                  set_total_litres: float | None = None) -> str:
        from water import (GLASS_ML, add_water, set_water_total, water_goal_ml,
                           water_today)
        if set_total_litres is not None:
            set_water_total(int(float(set_total_litres) * 1000))
        else:
            amount = int(float(ml)) if ml else int(float(glasses or 1) * GLASS_ML)
            if amount <= 0 or amount > 6000:
                return "REJECTED: that water amount looks off — confirm with the user."
            add_water(amount)
        t = water_today()
        goal = water_goal_ml()
        ctx.setdefault("notes", []).append(f"💧 Water: {t['ml']/1000:.2f}L today")
        return (f"SAVED. Water today: {t['ml']/1000:.2f}L of {goal/1000:.1f}L goal "
                f"({max(0, goal - t['ml'])/1000:.2f}L to go).")

    def _habit_names() -> list[str]:
        return [d["_id"] for d in _col("habits").find() if d.get("status") != "archived"]

    def add_habit(name: str, stat: str | None = None, xp: int | None = None,
                  days: str | None = None) -> str:
        import quests
        name = (name or "").strip()[:40]
        if not name:
            return "REJECTED: give the habit a short name."
        ok, res = quests.save_habit(name, stat=stat, xp=xp, days=days)
        if not ok:
            return f"REJECTED: {res}"
        ctx.setdefault("notes", []).append(f"✅ Now tracking habit: {res}")
        return f"SAVED: now tracking daily habit '{res}'. Current habits: {', '.join(_habit_names())}"

    def add_library_habits(habits: list | None = None) -> str:
        import quests
        added, problems = quests.add_from_library(list(habits or []))
        if not added:
            return "REJECTED: " + ("; ".join(problems) or "no habits given") + "."
        ctx.setdefault("notes", []).append("✅ Added habits: " + ", ".join(added))
        out = "SAVED: added " + ", ".join(added) + " (they start today)."
        if problems:
            out += " Not added: " + "; ".join(problems) + "."
        return out

    def update_habit(name: str, target: float | None = None, stat: str | None = None,
                     xp: int | None = None, days: str | None = None) -> str:
        import quests
        h = quests.find_habit(name)
        if not h:
            return f"REJECTED: no tracked habit matches '{name}'. Tracked: {', '.join(_habit_names()) or 'none yet'}."
        ok, res = quests.save_habit(h["name"], target=target, stat=stat, xp=xp, days=days)
        if not ok:
            return f"REJECTED: {res}"
        h = quests.find_habit(res)
        ctx.setdefault("notes", []).append(f"✏️ Updated habit: {res}")
        return (f"SAVED: '{res}' is now {h['stat']}, {h['xp']} XP, target {h.get('target')}, "
                f"days {h['days']} (0 = Monday).")

    def log_habit_done(name: str, day: str | None = None, undo: bool = False) -> str:
        import quests
        names = _habit_names()
        h = quests.find_habit(name)
        if not h:
            return (f"REJECTED: no tracked habit matches '{name}'. "
                    f"Tracked: {', '.join(names) or 'none yet'}.")
        from datetime import timedelta
        from agent_core import today
        ds = (today() - timedelta(days=1)).isoformat() if day == "yesterday" else today_iso()
        already = any(l.get("name") == h["name"] for l in _col("habit_log").find({"date": ds}))
        if not undo and already:
            return f"Already marked '{h['name']}' done for {ds}."
        ok, res = quests.set_done(h["name"], not undo, ds)
        if not ok:
            return f"REJECTED: {res}"
        ctx.setdefault("notes", []).append(
            f"↩️ Habit unticked: {res}" if undo else f"✅ Habit done: {res}")
        return f"SAVED: '{res}' {'unticked' if undo else 'marked done'} for {ds}."

    def skip_habit(name: str, undo: bool = False) -> str:
        import quests
        ok, res = quests.set_skip(name, not undo)
        if not ok:
            return f"REJECTED: {res}"
        ctx.setdefault("notes", []).append(("↩️ Back to to-do: " if undo else "⏭️ Skipped today: ") + res)
        return (f"SAVED: '{res}' is back on today's to-do list." if undo else
                f"SAVED: '{res}' skipped for today. It still counts as not done for the streak.")

    def archive_habit(name: str) -> str:
        import quests
        ok, res = quests.archive_habit(name)
        if not ok:
            return f"REJECTED: {res}"
        ctx.setdefault("notes", []).append(f"🗂️ Archived habit: {res}")
        return f"SAVED: archived '{res}'; its history is kept."

    def start_habit_program(start_date: str | None = None) -> str:
        import quests
        ok, res = quests.start_program(start_date or "today")
        if not ok:
            return f"REJECTED: {res}"
        ctx.setdefault("notes", []).append("🏁 " + res)
        return "SAVED: " + res + "\n" + quests.format_today()

    def pause_habits(start: str | None = None, end: str | None = None,
                     resume: bool = False) -> str:
        import quests
        ok, res = quests.end_pause() if resume else quests.add_pause(start or "", end or "")
        if not ok:
            return f"REJECTED: {res}"
        ctx.setdefault("notes", []).append("⏸️ " + res)
        return "SAVED: " + res

    def set_hard_mode(on: bool) -> str:
        import quests
        ok, res = quests.set_hard_mode(bool(on))
        ctx.setdefault("notes", []).append(("🔥 " if on else "") + res)
        return "SAVED: " + res

    def remove_habit(name: str) -> str:
        name = (name or "").strip()
        match = next((h for h in _habit_names() if h.lower() == name.lower()), None)
        if not match:
            return f"REJECTED: no tracked habit named '{name}'."
        _col("habits").delete_one({"_id": match})
        ctx.setdefault("notes", []).append(f"🗑️ Stopped tracking habit: {match}")
        return f"SAVED: stopped tracking '{match}'."

    def log_body_measurement(part: str, cm: float) -> str:
        part = (part or "").lower().strip()
        if part not in MEASUREMENT_PARTS:
            return f"REJECTED: unknown body part '{part}'. Use one of: {', '.join(MEASUREMENT_PARTS)}."
        try:
            cm = float(cm)
        except (TypeError, ValueError):
            return "REJECTED: couldn't read that measurement."
        if not (10 <= cm <= 250):
            return f"REJECTED: {cm} cm is outside the sane range (10-250). Confirm with the user."
        result = _col("measurements").insert_one({"date": today_iso(), "part": part, "cm": cm})
        record_audit("measurement", f"{part} {cm:.1f} cm", ref=str(result.inserted_id))
        ctx.setdefault("notes", []).append(f"📏 {part.capitalize()}: {cm:.1f} cm logged.")
        return f"SAVED: {part} {cm:.1f} cm on {today_iso()}."

    def record_memory_note(category: str, note: str) -> str:
        mem = load_memory()
        apply_memory_update(mem, {category: [note]})
        save_memory(mem)
        return f"Remembered under {category}: {note}"

    def record_lesson(mistake: str, rule: str) -> str:
        from memory_core import save_lesson
        save_lesson(mistake, rule)
        ctx.setdefault("notes", []).append("📚 Lesson learned.")
        return f"Lesson recorded — will apply in future: {rule}"

    return {
        "log_workout_session":  log_workout_session,
        "log_body_weight":      log_body_weight,
        "log_meal_entry":       log_meal_entry,
        "log_expense_entry":    log_expense_entry,
        "save_daily_checkin":   save_daily_checkin,
        "set_user_goal":        set_user_goal,
        "clear_user_goals":     clear_user_goals,
        "set_category_budget":  set_category_budget,
        "update_training_days": update_training_days,
        "undo_last_action":     undo_last_action,
        "mark_rest_day":        mark_rest_day,
        "log_cardio":           log_cardio,
        "log_health":           log_health,
        "log_water":            log_water,
        "add_habit":            add_habit,
        "update_habit":         update_habit,
        "add_library_habits":   add_library_habits,
        "log_habit_done":       log_habit_done,
        "archive_habit":        archive_habit,
        "skip_habit":           skip_habit,
        "remove_habit":         remove_habit,
        "start_habit_program":  start_habit_program,
        "pause_habits":         pause_habits,
        "set_hard_mode":        set_hard_mode,
        "log_body_measurement": log_body_measurement,
        "record_memory_note":   record_memory_note,
        "record_lesson":        record_lesson,
    }
