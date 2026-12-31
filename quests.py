"""
Daily quests — habits in the style of a 66-day "life reset" program.

Builds on the existing habits / habit_log collections instead of replacing
them, so existing habits keep their names, history and streaks:

* habits     — one doc per habit (_id = name). New optional fields: stat,
               kind ("auto"/"manual"), rule, target, days, xp, start_week,
               status, archived_on. Missing fields mean the old behaviour:
               a manual Discipline habit worth 10 XP, every day, from week 1.
* habit_log  — {date, name} rows. A row marks a habit done by hand (for an
               auto habit it is a manual override when the data is missing).
* habit_program — one doc (_id "program"): start_date, length_days, pauses,
               hard_mode, shields, graduated_on.
* habit_days — one doc per settled past day (_id = ISO date) with the
               per-habit results, the day's XP breakdown and the running
               streak / shields / XP totals. Totals, level and stats are all
               read from these docs, so re-settling a day is the only "undo"
               ever needed and nothing can drift.

Auto habits tick themselves from data the app already logs (workouts, rest
days, meals, water, watch steps and sleep). Everything is deterministic: no
LLM, no tokens.

Days are settled lazily the next time anything reads the quests, so a missed
cron ping on Render's free tier can never lose a day.
"""

import logging
import math
from datetime import date, timedelta

from agent_core import _col, today, today_iso

log = logging.getLogger(__name__)

STATS = ("strength", "fuel", "recovery", "mind", "discipline")
STAT_LABELS = {"strength": "Strength", "fuel": "Fuel", "recovery": "Recovery",
               "mind": "Mind", "discipline": "Discipline"}

PROGRAM_LENGTH = 66
MILESTONES = (7, 21, 33, 50, 66)
MILESTONE_XP = 50
PERFECT_DAY_XP = 20
WEIGH_IN_XP = 15
STREAK_BONUS_PER_WEEK = 2
STREAK_BONUS_CAP = 10
COUNT_THRESHOLD = 0.7          # share of the day's possible XP that keeps the streak
HARD_MODE_PENALTY = 50
SHIELD_EVERY = 14
SHIELD_CAP = 2
MAX_PAUSE_DAYS = 21
SETTLE_WINDOW_DAYS = 120       # never settle further back than this
DEFAULT_XP = 10

# rule -> (label for the unit, default target)
RULES = {
    "workout_logged_or_rest": ("", None),
    "protein_at_least_target": ("g", None),
    "water_at_least_goal": ("ml", None),
    "calories_within_pct": ("%", 10),
    "meals_logged": ("meals", 3),
    "steps_at_least": ("steps", 8000),
    "sleep_at_least_hours": ("h", 7),
}

DEFAULT_QUESTS = [
    {"name": "Train or rest as planned", "stat": "strength", "kind": "auto",
     "rule": "workout_logged_or_rest", "xp": 20, "start_week": 1},
    {"name": "Hit protein", "stat": "fuel", "kind": "auto",
     "rule": "protein_at_least_target", "xp": 15, "start_week": 1},
    {"name": "Drink water", "stat": "fuel", "kind": "auto",
     "rule": "water_at_least_goal", "xp": 10, "start_week": 1},
    {"name": "Stay in calorie range", "stat": "fuel", "kind": "auto",
     "rule": "calories_within_pct", "target": 10, "xp": 15, "start_week": 2},
    # Same name as the habit seeded at onboarding, so its streak carries over.
    {"name": "Log meals", "stat": "discipline", "kind": "auto",
     "rule": "meals_logged", "target": 3, "xp": 5, "start_week": 2},
    {"name": "Walk", "stat": "recovery", "kind": "auto",
     "rule": "steps_at_least", "target": 8000, "xp": 10, "start_week": 3},
    {"name": "Sleep 7 hours", "stat": "recovery", "kind": "auto",
     "rule": "sleep_at_least_hours", "target": 7, "xp": 10, "start_week": 3},
    {"name": "Mobility and posture", "stat": "recovery", "kind": "manual",
     "xp": 10, "start_week": 4},
    {"name": "No sweets or fried snacks", "stat": "discipline", "kind": "manual",
     "xp": 10, "start_week": 5},
    {"name": "Screens off by 11 PM", "stat": "discipline", "kind": "manual",
     "xp": 5, "start_week": 6},
]



# Prebuilt habits to pick from, grouped by category. Ordered so the ones that
# serve building muscle and losing fat on an Indian vegetarian diet come
# first. Each is a manual habit unless it names an auto rule. "id" is stable
# so a library habit can be recognised after it's renamed.
LIBRARY_CATEGORIES = [
    ("fitness", "Fitness"), ("fuel", "Fuel"), ("sleep", "Sleep and recovery"),
    ("mind", "Mind"), ("discipline", "Discipline"),
]
HABIT_LIBRARY = [
    # Fitness
    {"id": "pushups-50", "category": "fitness", "stat": "strength", "xp": 10,
     "name": "50 push-ups through the day", "about": "Any sets you like, spread across the day. Easy volume for chest and triceps on rest days too."},
    {"id": "core-10", "category": "fitness", "stat": "strength", "xp": 10,
     "name": "10-minute core finisher", "about": "Planks, dead bugs or leg raises after training or before bed."},
    {"id": "zone2-20", "category": "fitness", "stat": "strength", "xp": 15,
     "name": "20 minutes of easy cardio", "about": "Treadmill walk or jog you could hold a conversation at. Burns fat without hurting recovery."},
    {"id": "walk-after-dinner", "category": "fitness", "stat": "recovery", "xp": 10,
     "name": "Walk 15 minutes after dinner", "about": "Helps digestion and blood sugar, and adds steps without a workout."},
    {"id": "stairs", "category": "fitness", "stat": "strength", "xp": 5,
     "name": "Take the stairs", "about": "Skip the lift at least once today."},
    {"id": "dead-hang", "category": "fitness", "stat": "strength", "xp": 5,
     "name": "1 minute of dead hangs", "about": "Hang from a bar or door frame in a few sets. Builds grip and loosens the shoulders."},
    {"id": "steps-10k", "category": "fitness", "stat": "recovery", "xp": 15, "rule": "steps_at_least", "target": 10000,
     "name": "10,000 steps", "about": "Ticks itself from your watch. A step up from the default 8,000."},
    # Fuel
    {"id": "protein-breakfast", "category": "fuel", "stat": "fuel", "xp": 10,
     "name": "Protein with breakfast", "about": "Paneer, curd, sprouts, besan chilla or a whey shake, so the day doesn't start protein-light."},
    {"id": "veg-two", "category": "fuel", "stat": "fuel", "xp": 10,
     "name": "Two servings of vegetables", "about": "A bowl of sabzi and a salad both count. Fibre keeps you full on a calorie deficit."},
    {"id": "no-sugary-drinks", "category": "fuel", "stat": "fuel", "xp": 10,
     "name": "No sugary drinks", "about": "No soft drinks, packaged juice or sweet chai. Water, black coffee and lemon water are fine."},
    {"id": "dinner-by-9", "category": "fuel", "stat": "fuel", "xp": 10,
     "name": "Dinner before 9 PM", "about": "An earlier dinner tends to cut late snacking and helps sleep."},
    {"id": "fruit-not-dessert", "category": "fuel", "stat": "fuel", "xp": 5,
     "name": "Fruit instead of dessert", "about": "Swap mithai or ice cream for fruit when you want something sweet."},
    {"id": "home-cooked", "category": "fuel", "stat": "fuel", "xp": 10,
     "name": "Only home-cooked meals", "about": "No takeaway today. Makes calories and protein far easier to log."},
    {"id": "creatine", "category": "fuel", "stat": "fuel", "xp": 5,
     "name": "Take creatine", "about": "It works by daily use, rest days included."},
    {"id": "protein-floor", "category": "fuel", "stat": "fuel", "xp": 10, "rule": "protein_at_least_target",
     "name": "Protein target", "about": "Ticks itself from your logged meals. Same rule as the default protein quest."},
    # Sleep and recovery
    {"id": "bedtime-same", "category": "sleep", "stat": "recovery", "xp": 10,
     "name": "Same bedtime, give or take 30 minutes", "about": "A steady bedtime does more for sleep quality than a long lie-in."},
    {"id": "no-caffeine-4pm", "category": "sleep", "stat": "recovery", "xp": 10,
     "name": "No caffeine after 4 PM", "about": "Coffee, tea and pre-workout all count. Caffeine lingers for hours."},
    {"id": "sleep-8", "category": "sleep", "stat": "recovery", "xp": 15, "rule": "sleep_at_least_hours", "target": 8,
     "name": "Sleep 8 hours", "about": "Ticks itself from your watch. A step up from the default 7 hours."},
    {"id": "morning-light", "category": "sleep", "stat": "recovery", "xp": 5,
     "name": "10 minutes of morning daylight", "about": "Step outside soon after waking. Helps you feel sleepy at night."},
    {"id": "foam-roll", "category": "sleep", "stat": "recovery", "xp": 5,
     "name": "Foam roll or stretch after training", "about": "Five minutes on whatever you just trained."},
    # Mind
    {"id": "breathe-10", "category": "mind", "stat": "mind", "xp": 10,
     "name": "10 minutes of meditation or breathing", "about": "Sit quietly and follow your breath, or use any guided session."},
    {"id": "read-10", "category": "mind", "stat": "mind", "xp": 10,
     "name": "Read 10 pages", "about": "A book, not a feed."},
    {"id": "study-30", "category": "mind", "stat": "mind", "xp": 15,
     "name": "Study for 30 minutes", "about": "A course video, notes or practice questions for whatever you're learning."},
    {"id": "focus-block", "category": "mind", "stat": "mind", "xp": 10,
     "name": "One 25-minute focus block", "about": "Phone in another room, one task, a timer."},
    {"id": "journal-3", "category": "mind", "stat": "mind", "xp": 5,
     "name": "Write three lines in a journal", "about": "What went well, what didn't, what's next."},
    {"id": "gratitude", "category": "mind", "stat": "mind", "xp": 5,
     "name": "Note one thing you're grateful for", "about": "One line is enough."},
    # Discipline
    {"id": "no-phone-morning", "category": "discipline", "stat": "discipline", "xp": 10,
     "name": "No phone for the first 30 minutes", "about": "Start the day before the inbox does."},
    {"id": "social-30", "category": "discipline", "stat": "discipline", "xp": 10,
     "name": "Under 30 minutes of social media", "about": "Your phone's screen time page keeps the count."},
    {"id": "make-bed", "category": "discipline", "stat": "discipline", "xp": 5,
     "name": "Make the bed", "about": "A small win before anything else."},
    {"id": "cold-finish", "category": "discipline", "stat": "discipline", "xp": 10,
     "name": "Finish the shower cold", "about": "The last 30 seconds cold."},
    {"id": "plan-tomorrow", "category": "discipline", "stat": "discipline", "xp": 5,
     "name": "Plan tomorrow tonight", "about": "Write down tomorrow's workout and the top two tasks."},
    {"id": "no-junk", "category": "discipline", "stat": "discipline", "xp": 10,
     "name": "No packaged snacks", "about": "No chips, namkeen or biscuits today."},
]
LIBRARY_BY_ID = {h["id"]: h for h in HABIT_LIBRARY}


# Card backgrounds. Free photos under the Unsplash License, loaded from
# Unsplash's image CDN (their guidelines ask apps to hotlink). If one can't
# load, for example offline, the card falls back to its plain colour.
# Sources and photographers are listed in IMAGE_CREDITS.md.
_UNSPLASH = "https://images.unsplash.com/{id}?w=720&q=55&auto=format&fit=crop"
CARD_IMAGES = {
    "weights":  {"id": "photo-1589579234096-25cb6b83e021", "by": "Nathan Dumlao",
                 "page": "https://unsplash.com/photos/red-and-silver-dumbbell-on-black-surface-jlf9QyI250Y"},
    "run":      {"id": "photo-1730652128205-f5e98e542786", "by": "Christian Lue",
                 "page": "https://unsplash.com/photos/a-person-running-on-a-track-at-night-iwEw3szy-A0"},
    "food":     {"id": "photo-1606756790138-261d2b21cd75", "by": "Eiliv Aceron",
                 "page": "https://unsplash.com/photos/cooked-food-on-black-ceramic-bowls-w0JzqJZYX_E"},
    "water":    {"id": "photo-1705838942238-f5548a29bd3a", "by": "Yosafat Herdian",
                 "page": "https://unsplash.com/photos/a-glass-filled-with-water-on-top-of-a-table-6Y9r3gw3VWE"},
    "sleep":    {"id": "photo-1742612246521-f313404fdd27", "by": "Allen Y",
                 "page": "https://unsplash.com/photos/an-unmade-bed-in-a-dark-quiet-bedroom-Mb1cVr467w4"},
    "stretch":  {"id": "photo-1758599879666-d5a66a02225e", "by": "Vitaly Gariev",
                 "page": "https://unsplash.com/photos/man-in-white-shirt-twists-body-on-yoga-mat--YZ2SpbhYqE"},
    "book":     {"id": "photo-1707581785908-40cd3e2ee7a8", "by": "Karmishth Tandel",
                 "page": "https://unsplash.com/photos/an-open-book-with-a-glowing-light-on-top-of-it-TCC_ODkdRJc"},
    "sunrise":  {"id": "photo-1780042426982-cb794203ea1d", "by": "Pascal Debrunner",
                 "page": "https://unsplash.com/photos/mountain-peaks-glowing-orange-at-sunset-under-a-dark-sky-V7EgUtCnvLY"},
}
_STAT_IMAGE = {"strength": "weights", "fuel": "food", "recovery": "sleep",
               "mind": "book", "discipline": "sunrise"}
_RULE_IMAGE = {"water_at_least_goal": "water", "steps_at_least": "run",
               "sleep_at_least_hours": "sleep", "workout_logged_or_rest": "weights"}
_NAME_IMAGE = (("walk", "run"), ("cardio", "run"), ("run", "run"), ("step", "run"),
               ("stretch", "stretch"), ("mobility", "stretch"), ("foam", "stretch"),
               ("yoga", "stretch"), ("water", "water"), ("sleep", "sleep"),
               ("bed", "sleep"), ("read", "book"), ("study", "book"),
               ("journal", "book"), ("daylight", "sunrise"))


def card_image(h: dict) -> str | None:
    """URL of the background photo for a habit's card."""
    key = _RULE_IMAGE.get(h.get("rule") or "")
    if not key:
        low = (h.get("name") or "").lower()
        key = next((k for word, k in _NAME_IMAGE if word in low), None)
    key = key or _STAT_IMAGE.get(h.get("stat") or "", "sunrise")
    img = CARD_IMAGES.get(key)
    return _UNSPLASH.format(id=img["id"]) if img else None

# ── Small helpers ─────────────────────────────────────────────────────────────
def _d(s) -> date | None:
    if isinstance(s, date):
        return s
    try:
        return date.fromisoformat(str(s))
    except (TypeError, ValueError):
        return None


def _iso(d: date) -> str:
    return d.isoformat()


def level_for_xp(xp: int) -> int:
    """Level n starts at 50*n*(n-1) XP: L2 = 100, L5 = 1,000, L12 = 6,600."""
    xp = max(0, int(xp))
    n = int((1 + math.sqrt(1 + xp / 12.5)) / 2)
    while 50 * (n + 1) * n <= xp:       # guard against float rounding
        n += 1
    while n > 1 and 50 * n * (n - 1) > xp:
        n -= 1
    return max(1, n)


def level_floor(level: int) -> int:
    return 50 * level * (level - 1)


def level_info(xp: int) -> dict:
    lvl = level_for_xp(xp)
    lo, hi = level_floor(lvl), level_floor(lvl + 1)
    return {"level": lvl, "xp": int(xp), "level_start": lo, "next_level_at": hi,
            "into_level": int(xp) - lo, "level_span": hi - lo}


# ── Habits ────────────────────────────────────────────────────────────────────
def _normalise(doc: dict) -> dict:
    kind = doc.get("kind") if doc.get("kind") in ("auto", "manual") else "manual"
    rule = doc.get("rule") if kind == "auto" and doc.get("rule") in RULES else None
    if kind == "auto" and not rule:
        kind = "manual"
    stat = doc.get("stat") if doc.get("stat") in STATS else "discipline"
    try:
        xp = int(doc.get("xp", DEFAULT_XP))
    except (TypeError, ValueError):
        xp = DEFAULT_XP
    days = doc.get("days")
    if not isinstance(days, list) or not days:
        days = list(range(7))
    target = doc.get("target")
    if target is None and rule:
        target = RULES[rule][1]
    try:
        start_week = max(1, int(doc.get("start_week", 1)))
    except (TypeError, ValueError):
        start_week = 1
    return {
        "name": doc["_id"], "stat": stat, "kind": kind, "rule": rule,
        "target": target, "xp": max(1, min(50, xp)),
        "days": sorted({int(x) for x in days if str(x).isdigit() and 0 <= int(x) <= 6}) or list(range(7)),
        "start_week": start_week,
        "status": doc.get("status") or "active",
        "created": doc.get("created"), "archived_on": doc.get("archived_on"),
        "library_id": doc.get("library_id"),
    }


def all_habits() -> list[dict]:
    return sorted((_normalise(d) for d in _col("habits").find() if d.get("_id")),
                  key=lambda h: (STATS.index(h["stat"]), h["name"].lower()))


def active_habits() -> list[dict]:
    return [h for h in all_habits() if h["status"] != "archived"]


def find_habit(name: str, include_archived: bool = False) -> dict | None:
    name = (name or "").strip().lower()
    if not name:
        return None
    pool = all_habits() if include_archived else active_habits()
    return (next((h for h in pool if h["name"].lower() == name), None)
            or next((h for h in pool if name in h["name"].lower()
                     or h["name"].lower() in name), None))


# ── Program ───────────────────────────────────────────────────────────────────
def get_program() -> dict:
    doc = _col("habit_program").find_one({"_id": "program"}) or {}
    return {
        "start_date": doc.get("start_date"),
        "length_days": int(doc.get("length_days") or PROGRAM_LENGTH),
        "pauses": [p for p in doc.get("pauses", []) if p.get("start") and p.get("end")],
        "hard_mode": bool(doc.get("hard_mode")),
        "graduated_on": doc.get("graduated_on"),
    }


def _save_program(fields: dict) -> None:
    _col("habit_program").update_one({"_id": "program"}, {"$set": fields}, upsert=True)


def is_paused(d: date, program: dict | None = None) -> bool:
    program = program or get_program()
    s = _iso(d)
    return any(p["start"] <= s <= p["end"] for p in program["pauses"])


def program_day(d: date, program: dict | None = None) -> int | None:
    """1-based program day for date d, not counting paused days. None before
    the start or with no program. A paused date reports the day it sits on."""
    program = program or get_program()
    start = _d(program.get("start_date"))
    if not start or d < start:
        return None
    n, cur = 0, start
    while cur <= d:
        if not is_paused(cur, program):
            n += 1
        cur += timedelta(days=1)
    return max(1, n)


def program_end_date(program: dict | None = None) -> date | None:
    program = program or get_program()
    start = _d(program.get("start_date"))
    if not start:
        return None
    n, cur = 0, start
    while True:
        if not is_paused(cur, program):
            n += 1
            if n >= program["length_days"]:
                return cur
        cur += timedelta(days=1)


def _program_week(d: date, program: dict) -> int | None:
    pd = program_day(d, program)
    return None if pd is None else (pd - 1) // 7 + 1


def scheduled_habits(d: date, program: dict | None = None,
                     habits: list[dict] | None = None) -> list[dict]:
    """Habits that are due on date d. Paused days have none."""
    program = program or get_program()
    if is_paused(d, program):
        return []
    week = _program_week(d, program)
    graduated = (program_day(d, program) or 0) > program["length_days"]
    out = []
    for h in (habits if habits is not None else all_habits()):
        created = _d(h.get("created"))
        if created and d < created:
            continue
        archived = _d(h.get("archived_on"))
        if h["status"] == "archived" and (not archived or d >= archived):
            continue
        if d.weekday() not in h["days"]:
            continue
        if week is not None and not graduated and h["start_week"] > week:
            continue
        out.append(h)
    return out


# ── Auto rules ────────────────────────────────────────────────────────────────
class _DayData:
    """Lazily loaded data for one date, shared by every rule."""

    def __init__(self, d: date, shared: dict | None = None):
        self.d, self.ds = d, _iso(d)
        self._cache: dict = {}
        self._shared = shared if shared is not None else {}

    def _get(self, key, loader, shared: bool = False):
        cache = self._shared if shared else self._cache
        if key not in cache:
            try:
                cache[key] = loader()
            except Exception:
                log.exception("quests: loading %s for %s failed", key, self.ds)
                cache[key] = None
        return cache[key]

    def profile(self):
        from agent_core import load_profile
        return self._get("profile", lambda: load_profile() or {}, shared=True)

    def targets(self):
        from agent_core import compute_targets, effective_calorie_target
        def load():
            p = self.profile()
            if not p.get("weight_kg"):
                return None
            t = compute_targets(p)
            return {"protein": t["protein_target_g"],
                    "calories": effective_calorie_target(p, t)}
        return self._get("targets", load, shared=True)

    def meals(self):
        from nutrition import today_totals
        return self._get("meals", lambda: today_totals(self.ds))

    def water(self):
        from water import water_goal_ml, water_today
        return self._get("water", lambda: (water_today(self.ds)["ml"],
                                           water_goal_ml(self.profile())))

    def health(self):
        from health import health_today
        return self._get("health", lambda: health_today(self.ds))

    def trained(self):
        from agent_core import is_rest_day, load_log
        dates = self._get("session_dates", lambda: {
            s.get("date") for s in (load_log() or {}).get("sessions", [])}, shared=True) or set()
        if self.ds in dates:
            return "trained"
        return "rest" if is_rest_day(self.ds) else None


def evaluate_rule(h: dict, data: _DayData) -> tuple[str, object]:
    """Returns (state, value) where state is done | open | no_data."""
    rule, target = h["rule"], h.get("target")
    if rule == "workout_logged_or_rest":
        t = data.trained()
        return ("done", t) if t else ("open", None)
    if rule in ("protein_at_least_target", "calories_within_pct", "meals_logged"):
        m = data.meals() or {}
        if not m.get("count"):
            return "no_data", None
        if rule == "meals_logged":
            need = int(target or 3)
            return ("done" if m["count"] >= need else "open"), m["count"]
        t = data.targets()
        if not t:
            return "no_data", None
        if rule == "protein_at_least_target":
            return ("done" if m["protein_g"] >= t["protein"] else "open"), m["protein_g"]
        pct = float(target or 10) / 100
        ok = abs(m["calories"] - t["calories"]) <= pct * t["calories"]
        return ("done" if ok else "open"), m["calories"]
    if rule == "water_at_least_goal":
        w = data.water()
        if not w or not w[0]:
            return "no_data", None
        return ("done" if w[0] >= w[1] else "open"), w[0]
    if rule == "steps_at_least":
        v = (data.health() or {}).get("steps")
        if v is None:
            return "no_data", None
        return ("done" if v >= float(target or 8000) else "open"), v
    if rule == "sleep_at_least_hours":
        v = (data.health() or {}).get("sleep_hours")
        if v is None:
            return "no_data", None
        return ("done" if v >= float(target or 7) else "open"), v
    return "no_data", None


def _detail(h: dict, value, data: _DayData) -> str:
    rule = h.get("rule")
    if value is None or not rule:
        return ""
    if rule == "workout_logged_or_rest":
        return "rest day" if value == "rest" else "session logged"
    if rule == "protein_at_least_target":
        t = data.targets() or {}
        return f"{value:g} of {t.get('protein', 0):g} g"
    if rule == "calories_within_pct":
        t = data.targets() or {}
        return f"{value:g} of {t.get('calories', 0):g} kcal"
    if rule == "meals_logged":
        return f"{value} of {int(h.get('target') or 3)} meals"
    if rule == "water_at_least_goal":
        w = data.water() or (0, 0)
        return f"{value/1000:.1f} of {w[1]/1000:.1f} L"
    if rule == "steps_at_least":
        return f"{int(value):,} of {int(h.get('target') or 8000):,} steps"
    if rule == "sleep_at_least_hours":
        return f"{value:g} of {float(h.get('target') or 7):g} h"
    return ""


def _manual_done(ds: str) -> set:
    return {l.get("name") for l in _col("habit_log").find({"date": ds}) if l.get("name")}


def _skipped(ds: str) -> set:
    return {l.get("name") for l in _col("habit_skips").find({"date": ds}) if l.get("name")}


_DAY_SHORT = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def frequency_label(h: dict) -> str:
    days = h.get("days") or list(range(7))
    if len(days) == 7:
        return "Daily"
    if days == [0, 1, 2, 3, 4]:
        return "Weekdays"
    if days == [5, 6]:
        return "Weekends"
    if len(days) <= 3:
        return " ".join(_DAY_SHORT[d] for d in days)
    return f"{len(days)}x/week"


def difficulty_label(h: dict) -> str:
    xp = int(h.get("xp") or DEFAULT_XP)
    return "Easy" if xp <= 5 else ("Medium" if xp <= 10 else "Hard")


_RULE_UNIT = {"protein_at_least_target": "g", "water_at_least_goal": "L",
              "calories_within_pct": "kcal", "meals_logged": "meals",
              "steps_at_least": "steps", "sleep_at_least_hours": "h"}


def _progress(h: dict, state: str, value, data) -> dict:
    """{value, target, unit} for the progress line, e.g. 6200 / 8000 steps."""
    rule = h.get("rule")
    if not rule or rule == "workout_logged_or_rest":
        return {"value": 1 if state == "done" else 0, "target": 1, "unit": ""}
    target = h.get("target")
    if rule == "protein_at_least_target":
        target = (data.targets() or {}).get("protein")
    elif rule == "calories_within_pct":
        target = (data.targets() or {}).get("calories")
    elif rule == "water_at_least_goal":
        w = data.water() or (0, 0)
        return {"value": round((w[0] or 0) / 1000, 1), "target": round((w[1] or 0) / 1000, 1), "unit": "L"}
    v = value if isinstance(value, (int, float)) else 0
    return {"value": v, "target": target, "unit": _RULE_UNIT.get(rule, "")}


def evaluate_day(d: date, program: dict | None = None,
                 habits: list[dict] | None = None, shared: dict | None = None) -> dict:
    """Per-habit results for one date. Does not write anything."""
    program = program or get_program()
    habits = habits if habits is not None else all_habits()
    ds, past = _iso(d), d < today()
    paused = is_paused(d, program)
    data = _DayData(d, shared)
    manual = _manual_done(ds)
    skipped = _skipped(ds)
    items = []
    pool = ([h for h in habits if h["kind"] == "auto" and h["status"] != "archived"]
            if paused else scheduled_habits(d, program, habits))
    for h in pool:
        if h["kind"] == "auto":
            state, value = evaluate_rule(h, data)
            source = "auto"
            if state != "done" and h["name"] in manual:
                state, source = "done", "manual"
        else:
            state, value = ("done" if h["name"] in manual else "open"), None
            source = "manual"
        if state in ("open", "no_data") and h["name"] in skipped:
            state = "skipped"
        if state in ("open", "no_data") and past:
            state = "missed"
        items.append({
            "name": h["name"], "stat": h["stat"], "kind": h["kind"], "xp": h["xp"],
            "status": state, "source": source if state == "done" else None,
            "detail": _detail(h, value, data) if h["kind"] == "auto" else "",
            "frequency": frequency_label(h), "difficulty": difficulty_label(h),
            "progress": _progress(h, state, value, data),
            "image": card_image(h),
        })
    if paused:
        # Paused: nothing is due, but anything logged still earns its XP.
        items = [i for i in items if i["status"] == "done"]
        possible = 0
    else:
        possible = sum(i["xp"] for i in items)
    earned = sum(i["xp"] for i in items if i["status"] == "done")
    return {
        "date": ds, "paused": paused, "items": items,
        "possible": possible, "earned": earned,
        "perfect": bool(possible) and all(i["status"] == "done" for i in items),
        "counted": bool(possible) and earned >= COUNT_THRESHOLD * possible,
    }


# ── Settlement ────────────────────────────────────────────────────────────────
def _weigh_in_dates() -> set:
    from agent_core import get_weight_entries, load_memory
    try:
        return {d for d, _ in get_weight_entries(load_memory())}
    except Exception:
        return set()


def _first_weigh_in_of_week(d: date, weigh_ins: set) -> bool:
    if _iso(d) not in weigh_ins:
        return False
    monday = d - timedelta(days=d.weekday())
    cur = monday
    while cur < d:
        if _iso(cur) in weigh_ins:
            return False
        cur += timedelta(days=1)
    return True


def _earliest_date() -> date | None:
    """First day to settle: never before quests were first used ("since"), so
    switching the feature on doesn't hand out XP for months of old data."""
    doc = _col("habit_program").find_one({"_id": "program"}) or {}
    since = _d(doc.get("since"))
    if not since:
        _save_program({"since": today_iso()})
        return today()
    dates = [_d(h.get("created")) for h in _col("habits").find()]
    dates = [x for x in dates if x]
    start = _d(doc.get("start_date"))
    if start:
        dates.append(start)
    first = min(dates) if dates else since
    return max(first, since)


def _settled_docs() -> list[dict]:
    return sorted(_col("habit_days").find(), key=lambda x: str(x.get("_id")))


def _state_before(docs: list[dict]) -> dict:
    last = docs[-1] if docs else {}
    return {"streak": int(last.get("streak_after", 0)),
            "best": int(last.get("best_after", 0)),
            "shields": int(last.get("shields_after", 0)),
            "total": int(last.get("total_after", 0))}


def _bonuses(d: date, res: dict, state: dict, program: dict, weigh_ins: set) -> tuple[list, dict]:
    """XP breakdown and the running state after date d."""
    xp = [{"reason": "habit", "name": i["name"], "stat": i["stat"], "xp": i["xp"]}
          for i in res["items"] if i["status"] == "done"]
    streak, shields, total = state["streak"], state["shields"], state["total"]
    penalty = shield_used = 0
    milestone = None
    if not res["paused"] and res["possible"]:
        if res["counted"]:
            bonus = min(STREAK_BONUS_CAP, STREAK_BONUS_PER_WEEK * (streak // 7))
            if bonus:
                xp.append({"reason": "streak", "xp": bonus})
            if res["perfect"]:
                xp.append({"reason": "perfect_day", "xp": PERFECT_DAY_XP})
            streak += 1
            if streak % SHIELD_EVERY == 0 and shields < SHIELD_CAP:
                shields += 1
        elif program["hard_mode"] and shields > 0:
            shields -= 1
            shield_used = 1
        else:
            if program["hard_mode"]:
                gained = sum(x["xp"] for x in xp)
                floor = level_floor(level_for_xp(total + gained))
                penalty = min(HARD_MODE_PENALTY, max(0, total + gained - floor))
                if penalty:
                    xp.append({"reason": "penalty", "xp": -penalty})
            streak = 0
    if _first_weigh_in_of_week(d, weigh_ins):
        xp.append({"reason": "weigh_in", "xp": WEIGH_IN_XP})
    pd = program_day(d, program)
    if pd in MILESTONES and not res["paused"]:
        milestone = pd
        xp.append({"reason": "milestone", "day": pd, "xp": MILESTONE_XP})
    day_total = sum(x["xp"] for x in xp)
    new_state = {"streak": streak, "best": max(state["best"], streak),
                 "shields": shields, "total": total + day_total}
    extra = {"penalty": penalty, "shield_used": shield_used,
             "milestone": milestone, "program_day": pd}
    return xp, dict(new_state, **extra)


def ensure_settled(until: date | None = None) -> int:
    """Settle every unsettled past day, oldest first. Idempotent. Returns how
    many days were written."""
    until = until or (today() - timedelta(days=1))
    earliest = _earliest_date()
    if not earliest:
        return 0
    docs = _settled_docs()
    last = _d(docs[-1]["_id"]) if docs else None
    start = (last + timedelta(days=1)) if last else earliest
    start = max(start, today() - timedelta(days=SETTLE_WINDOW_DAYS))
    if start > until:
        return 0
    program, habits, weigh_ins = get_program(), all_habits(), _weigh_in_dates()
    state = _state_before(docs)
    shared: dict = {}
    written, cur = 0, start
    while cur <= until:
        res = evaluate_day(cur, program, habits, shared)
        xp, after = _bonuses(cur, res, state, program, weigh_ins)
        doc = {"items": res["items"], "possible": res["possible"],
               "earned": res["earned"], "perfect": res["perfect"],
               "counted": res["counted"], "paused": res["paused"],
               "xp": xp, "xp_total": sum(x["xp"] for x in xp),
               "streak_after": after["streak"], "best_after": after["best"],
               "shields_after": after["shields"], "total_after": after["total"],
               "penalty": after["penalty"], "shield_used": after["shield_used"],
               "milestone": after["milestone"], "program_day": after["program_day"],
               "hard_mode": program["hard_mode"]}
        _col("habit_days").update_one({"_id": _iso(cur)}, {"$set": doc}, upsert=True)
        if (after["program_day"] == program["length_days"] and not res["paused"]
                and not program.get("graduated_on")):
            _save_program({"graduated_on": _iso(cur)})
            program["graduated_on"] = _iso(cur)
        state = {k: after[k] for k in ("streak", "best", "shields", "total")}
        written += 1
        cur += timedelta(days=1)
    return written


def resettle_from(d: date) -> None:
    """Throw away settled days from d on and settle them again (after a late
    tick for yesterday, or a pause / program change)."""
    _col("habit_days").delete_many({"_id": {"$gte": _iso(d)}})
    ensure_settled()


# ── Read models ───────────────────────────────────────────────────────────────
def today_view(d: date | None = None) -> dict:
    """Everything the Today card needs: the day's quests, level, streak,
    program day and pause state."""
    ensure_settled()
    d = d or today()
    program = get_program()
    res = evaluate_day(d, program)
    docs = _settled_docs()
    state = _state_before([x for x in docs if x["_id"] < _iso(d)])
    streak = state["streak"] + (1 if res["counted"] and not res["paused"] else 0)
    live_xp = res["earned"]
    if res["perfect"]:
        live_xp += PERFECT_DAY_XP
    total = state["total"] + (live_xp if d == today() else 0)
    pd = program_day(d, program)
    end = program_end_date(program)
    pause = next((p for p in program["pauses"] if p["start"] <= _iso(d) <= p["end"]), None)
    upcoming = next((p for p in sorted(program["pauses"], key=lambda p: p["start"])
                     if p["start"] > _iso(d)), None)
    streaks = habit_streaks(docs, d, res)
    for i in res["items"]:
        i["streak"] = streaks.get(i["name"], 0)
    lo, hi = view_range(program)
    counts = {"todo": sum(1 for i in res["items"] if i["status"] in ("open", "no_data")),
              "done": sum(1 for i in res["items"] if i["status"] == "done"),
              "skipped": sum(1 for i in res["items"] if i["status"] in ("skipped", "missed"))}
    return {
        "date": _iso(d), "is_today": d == today(),
        "nav": {"prev": _iso(d - timedelta(days=1)) if d > lo else None,
                "next": _iso(d + timedelta(days=1)) if d < hi else None,
                "today": _iso(today())},
        "counts": counts, "total_xp": state["total"] + (live_xp if d == today() else 0),
        "items": res["items"], "possible": res["possible"], "earned": res["earned"],
        "perfect": res["perfect"], "counted": res["counted"],
        "streak": streak, "best_streak": max(state["best"], streak),
        "shields": state["shields"], "hard_mode": program["hard_mode"],
        "paused": res["paused"], "pause": pause, "upcoming_pause": upcoming,
        "program": {
            "started": bool(program.get("start_date")),
            "start_date": program.get("start_date"),
            "day": pd if pd is None else min(pd, program["length_days"]),
            "length": program["length_days"],
            "end_date": _iso(end) if end else None,
            "graduated_on": program.get("graduated_on"),
            "next_milestone": next((m for m in MILESTONES if pd is not None and m > pd), None),
        },
        "level": level_info(total),
    }


def view_range(program: dict | None = None) -> tuple[date, date]:
    """Dates the day switcher can show: from the program start (or the first
    use, or 30 days back) to a week ahead."""
    program = program or get_program()
    t = today()
    doc = _col("habit_program").find_one({"_id": "program"}) or {}
    starts = [x for x in (_d(program.get("start_date")), _d(doc.get("since"))) if x]
    lo = max(min(starts) if starts else t, t - timedelta(days=SETTLE_WINDOW_DAYS))
    return min(lo, t), t + timedelta(days=7)


def parse_view_date(ds: str | None) -> tuple[date | None, str]:
    if not ds:
        return today(), ""
    d = _d(ds)
    if not d:
        return None, "Use a YYYY-MM-DD date."
    lo, hi = view_range()
    if d < lo or d > hi:
        return None, f"Pick a date from {_iso(lo)} to {_iso(hi)}."
    return d, ""


def habit_streaks(docs: list[dict], d: date, live: dict | None = None) -> dict:
    """Days in a row each habit was done, up to date d. Days it wasn't due,
    and paused days, neither count nor break it."""
    by_date = {x["_id"]: x for x in docs if x["_id"] < _iso(d)}
    if live is not None:
        by_date[_iso(d)] = live
    out: dict = {}
    names = {i["name"] for x in by_date.values() for i in x.get("items", [])}
    for name in names:
        n, cur, first = 0, d, True
        for _ in range(SETTLE_WINDOW_DAYS):
            x = by_date.get(_iso(cur))
            if x is None:
                break
            item = next((i for i in x.get("items", []) if i["name"] == name), None)
            if item and not x.get("paused"):
                if item["status"] == "done":
                    n += 1
                elif not (first and item["status"] in ("open", "no_data", "skipped")):
                    break
            first = False
            cur -= timedelta(days=1)
        out[name] = n
    return out


ACHIEVEMENTS = [
    {"id": "first", "icon": "✓", "name": "First tick", "how": "Finish any habit"},
    {"id": "perfect1", "icon": "★", "name": "Clean sweep", "how": "Finish every habit in a day"},
    {"id": "perfect10", "icon": "✦", "name": "Ten clean sweeps", "how": "10 perfect days"},
    {"id": "streak7", "icon": "7", "name": "One week", "how": "A 7-day streak"},
    {"id": "streak21", "icon": "21", "name": "Three weeks", "how": "A 21-day streak"},
    {"id": "streak33", "icon": "33", "name": "Halfway", "how": "A 33-day streak"},
    {"id": "streak50", "icon": "50", "name": "Fifty", "how": "A 50-day streak"},
    {"id": "grad", "icon": "66", "name": "Graduate", "how": "Finish the 66 days"},
    {"id": "level5", "icon": "L5", "name": "Level 5", "how": "Reach 1,000 XP"},
    {"id": "level10", "icon": "L10", "name": "Level 10", "how": "Reach 4,500 XP"},
    {"id": "ticks100", "icon": "100", "name": "Hundred", "how": "100 habits finished"},
    {"id": "ticks500", "icon": "500", "name": "Five hundred", "how": "500 habits finished"},
    {"id": "allstats", "icon": "◆", "name": "Well rounded", "how": "Every stat at 70 or more"},
    {"id": "shield", "icon": "⛨", "name": "Saved by a shield", "how": "A shield covers a missed day"},
    {"id": "hard14", "icon": "!", "name": "Hard way", "how": "14 days in a row on hard mode"},
    {"id": "comeback", "icon": "↺", "name": "Comeback", "how": "Start a new streak after a miss"},
]


def _achievements(docs: list[dict], live: dict, total_xp: int, stats: list[dict]) -> list[dict]:
    days = [x for x in docs] + [dict(live, _id=_iso(today()))]
    got: dict = {}
    ticks = perfect = hard_run = 0
    broke = False
    for x in days:
        ds = x["_id"]
        done = sum(1 for i in x.get("items", []) if i["status"] == "done")
        ticks += done
        if done:
            got.setdefault("first", ds)
        if x.get("perfect"):
            perfect += 1
            got.setdefault("perfect1", ds)
            if perfect >= 10:
                got.setdefault("perfect10", ds)
        streak = int(x.get("streak_after", 0)) if "streak_after" in x else None
        if streak is not None:
            for n in (7, 21, 33, 50):
                if streak >= n:
                    got.setdefault(f"streak{n}", ds)
            if streak == 0 and x.get("possible"):
                broke = True
            elif broke and streak >= 3:
                got.setdefault("comeback", ds)
        if x.get("shield_used"):
            got.setdefault("shield", ds)
        if x.get("hard_mode") and x.get("counted"):
            hard_run += 1
            if hard_run >= 14:
                got.setdefault("hard14", ds)
        elif x.get("possible"):
            hard_run = 0
        for key, n in (("ticks100", 100), ("ticks500", 500)):
            if ticks >= n:
                got.setdefault(key, ds)
    grad = get_program().get("graduated_on")
    if grad:
        got.setdefault("grad", grad)
    if total_xp >= level_floor(5):
        got.setdefault("level5", _iso(today()))
    if total_xp >= level_floor(10):
        got.setdefault("level10", _iso(today()))
    scored = [x["score"] for x in stats if x["score"] is not None]
    if len(scored) == len(stats) and scored and min(scored) >= 70:
        got.setdefault("allstats", _iso(today()))
    return [dict(a, unlocked=a["id"] in got, on=got.get(a["id"])) for a in ACHIEVEMENTS]


def stats_view(days: int = 28) -> dict:
    """Progress tab: level, stat scores, per-habit calendars, XP history."""
    ensure_settled()
    docs = _settled_docs()
    t = today()
    live = evaluate_day(t, get_program())
    cutoff = _iso(t - timedelta(days=days))
    window = [x for x in docs if x["_id"] > cutoff] + [dict(live, _id=_iso(t))]
    earned = {s: 0 for s in STATS}
    possible = {s: 0 for s in STATS}
    for x in window:
        if x.get("paused"):
            continue
        for i in x.get("items", []):
            possible[i["stat"]] += i["xp"]
            if i["status"] == "done":
                earned[i["stat"]] += i["xp"]
    stats = [{"stat": s, "label": STAT_LABELS[s],
              "score": round(100 * earned[s] / possible[s]) if possible[s] else None}
             for s in STATS]
    scored = [s for s in stats if s["score"] is not None]
    weakest = min(scored, key=lambda s: s["score"])["label"] if scored else None

    cal_start = t - timedelta(days=29)
    by_date = {x["_id"]: x for x in docs if x["_id"] >= _iso(cal_start)}
    by_date[_iso(t)] = dict(live, _id=_iso(t))
    calendars = []
    for h in active_habits():
        cells = []
        for k in range(30):
            ds = _iso(cal_start + timedelta(days=k))
            x = by_date.get(ds)
            st = None
            if x:
                if x.get("paused"):
                    st = "paused"
                else:
                    st = next((i["status"] for i in x.get("items", [])
                               if i["name"] == h["name"]), None)
            cells.append({"date": ds, "status": st})
        calendars.append({"name": h["name"], "stat": h["stat"], "days": cells})

    tv = today_view(t)
    history = [{"date": x["_id"], "xp": x.get("xp_total", 0),
                "counted": x.get("counted"), "paused": x.get("paused")}
               for x in docs[-30:]]
    milestones = [{"day": x["milestone"], "date": x["_id"]}
                  for x in docs if x.get("milestone")]
    ticks = sum(1 for x in docs for i in x.get("items", []) if i["status"] == "done") + \
        sum(1 for i in live["items"] if i["status"] == "done")
    perfect_days = sum(1 for x in docs if x.get("perfect")) + (1 if live["perfect"] else 0)
    achievements = _achievements(docs, live, tv["level"]["xp"], stats)
    return {"tiles": {"streak": tv["streak"], "best_streak": tv["best_streak"],
                      "xp": tv["level"]["xp"], "perfect_days": perfect_days, "ticks": ticks},
            "achievements": achievements,
            "achievements_unlocked": sum(1 for a in achievements if a["unlocked"]),
            "level": tv["level"], "streak": tv["streak"], "best_streak": tv["best_streak"],
            "shields": tv["shields"], "hard_mode": tv["hard_mode"],
            "stats": stats, "weakest_stat": weakest, "calendars": calendars,
            "history": history, "milestones": milestones, "program": tv["program"]}


def week_summary(start: date, end: date) -> dict:
    """XP, level-ups and best streak between two dates, for the weekly report."""
    ensure_settled()
    docs = [x for x in _settled_docs() if _iso(start) <= x["_id"] <= _iso(end)]
    if not docs:
        return {}
    before = [x for x in _settled_docs() if x["_id"] < _iso(start)]
    xp_before = int(before[-1]["total_after"]) if before else 0
    xp_after = int(docs[-1]["total_after"])
    stats = stats_view()
    return {"xp": xp_after - xp_before,
            "level_ups": level_for_xp(xp_after) - level_for_xp(xp_before),
            "level": level_for_xp(xp_after),
            "best_streak": max(int(x.get("streak_after", 0)) for x in docs),
            "perfect_days": sum(1 for x in docs if x.get("perfect")),
            "weakest_stat": stats["weakest_stat"]}


def graduation_summary() -> dict | None:
    program = get_program()
    if not program.get("graduated_on"):
        return None
    from agent_core import get_weight_entries, load_memory
    start, end = program["start_date"], program["graduated_on"]
    w = [kg for ds, kg in get_weight_entries(load_memory()) if start <= ds <= end]
    waist = sorted((m for m in _col("measurements").find({"part": "waist"})
                    if start <= m.get("date", "") <= end), key=lambda m: m["date"])
    s = stats_view()
    return {"start_date": start, "graduated_on": end,
            "weight_change_kg": round(w[-1] - w[0], 1) if len(w) >= 2 else None,
            "waist_change_cm": round(waist[-1]["cm"] - waist[0]["cm"], 1) if len(waist) >= 2 else None,
            "best_streak": s["best_streak"], "level": s["level"]["level"],
            "xp": s["level"]["xp"], "stats": s["stats"]}


# ── Writes ────────────────────────────────────────────────────────────────────
def _valid_day_for_logging(ds: str | None) -> tuple[date | None, str]:
    t = today()
    if not ds or ds == "today":
        return t, ""
    if ds == "yesterday":
        return t - timedelta(days=1), ""
    d = _d(ds)
    if not d:
        return None, "Use today, yesterday or a YYYY-MM-DD date."
    if d > t or d < t - timedelta(days=1):
        return None, "Habits can only be ticked for today or yesterday."
    return d, ""


def set_done(name: str, done: bool, ds: str | None = None) -> tuple[bool, str]:
    """Tick or untick a habit for today or yesterday."""
    d, err = _valid_day_for_logging(ds)
    if not d:
        return False, err
    h = find_habit(name, include_archived=True)
    if not h:
        return False, f"No habit matches '{name}'."
    iso = _iso(d)
    existing = [l for l in _col("habit_log").find({"date": iso}) if l.get("name") == h["name"]]
    if done and not existing:
        _col("habit_log").insert_one({"date": iso, "name": h["name"]})
    if done:
        for l in [l for l in _col("habit_skips").find({"date": iso}) if l.get("name") == h["name"]]:
            _col("habit_skips").delete_one({"_id": l["_id"]})
    if not done:
        for l in existing:
            _col("habit_log").delete_one({"_id": l["_id"]})
    if d < today():
        resettle_from(d)
    return True, h["name"]


def set_skip(name: str, skip: bool = True) -> tuple[bool, str]:
    """Move one of today's habits to Skipped, or back to To-do. A skipped
    habit still counts as not done, so skipping never helps the streak; it
    only tidies the list."""
    h = find_habit(name)
    if not h:
        return False, f"No habit matches '{name}'."
    ds = today_iso()
    rows = [l for l in _col("habit_skips").find({"date": ds}) if l.get("name") == h["name"]]
    if skip and not rows:
        _col("habit_skips").insert_one({"date": ds, "name": h["name"]})
    if not skip:
        for l in rows:
            _col("habit_skips").delete_one({"_id": l["_id"]})
    if skip:
        for l in [l for l in _col("habit_log").find({"date": ds}) if l.get("name") == h["name"]]:
            _col("habit_log").delete_one({"_id": l["_id"]})
    return True, h["name"]


def toggle(name: str, ds: str | None = None) -> tuple[bool, str]:
    d, err = _valid_day_for_logging(ds)
    if not d:
        return False, err
    h = find_habit(name, include_archived=True)
    if not h:
        return False, f"No habit matches '{name}'."
    is_done = h["name"] in _manual_done(_iso(d))
    return set_done(h["name"], not is_done, _iso(d))


def save_habit(name: str, **fields) -> tuple[bool, str]:
    """Create a habit, or update the given fields of an existing one."""
    name = (name or "").strip()[:40]
    if not name:
        return False, "Give the habit a short name."
    clean: dict = {}
    if "stat" in fields and fields["stat"] is not None:
        st = str(fields["stat"]).lower()
        if st not in STATS:
            return False, f"Stat must be one of {', '.join(STATS)}."
        clean["stat"] = st
    if fields.get("xp") is not None:
        try:
            xp = int(fields["xp"])
        except (TypeError, ValueError):
            return False, "XP must be a whole number."
        if not 1 <= xp <= 50:
            return False, "XP must be between 1 and 50."
        clean["xp"] = xp
    if fields.get("target") is not None:
        try:
            clean["target"] = float(fields["target"])
        except (TypeError, ValueError):
            return False, "Target must be a number."
    if fields.get("days") is not None:
        days = fields["days"]
        if isinstance(days, str):
            days = _parse_days(days)
        try:
            days = sorted({int(x) for x in days})
        except (TypeError, ValueError):
            return False, "Days must be weekday numbers (0 = Monday)."
        if not days or any(x < 0 or x > 6 for x in days):
            return False, "Days must be weekday numbers (0 = Monday)."
        clean["days"] = days
    if fields.get("rule") is not None:
        if fields["rule"] not in RULES:
            return False, f"Unknown auto rule '{fields['rule']}'."
        clean["rule"], clean["kind"] = fields["rule"], "auto"
    if fields.get("start_week") is not None:
        clean["start_week"] = max(1, int(fields["start_week"]))
    existing = find_habit(name, include_archived=True)
    exact = existing if existing and existing["name"].lower() == name.lower() else None
    if exact:
        if exact["status"] == "archived":
            clean.update({"status": "active", "archived_on": None})
        if clean:
            _col("habits").update_one({"_id": exact["name"]}, {"$set": clean})
        return True, exact["name"]
    clean.setdefault("created", today_iso())
    clean.setdefault("kind", "manual")
    _col("habits").update_one({"_id": name}, {"$set": clean}, upsert=True)
    return True, name


_DAY_NAMES = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}


def _parse_days(text: str) -> list[int]:
    text = text.lower()
    if "weekday" in text:
        return [0, 1, 2, 3, 4]
    if "weekend" in text:
        return [5, 6]
    if "every" in text or "daily" in text:
        return list(range(7))
    out = [v for k, v in _DAY_NAMES.items() if k in text]
    return out or [int(x) for x in text.replace(",", " ").split() if x.isdigit()]


def archive_habit(name: str) -> tuple[bool, str]:
    h = find_habit(name)
    if not h:
        return False, f"No active habit matches '{name}'."
    _col("habits").update_one({"_id": h["name"]},
                              {"$set": {"status": "archived", "archived_on": today_iso()}})
    return True, h["name"]


def library_view() -> dict:
    """The prebuilt habits by category, each marked if it's already active."""
    habits = all_habits()
    active_ids = {h["library_id"] for h in habits if h["status"] != "archived" and h.get("library_id")}
    active_names = {h["name"].lower() for h in habits if h["status"] != "archived"}
    cats = []
    for key, label in LIBRARY_CATEGORIES:
        items = []
        for h in HABIT_LIBRARY:
            if h["category"] != key:
                continue
            items.append({"id": h["id"], "name": h["name"], "about": h["about"],
                          "stat": h["stat"], "xp": h["xp"], "auto": bool(h.get("rule")),
                          "image": card_image(h),
                          "added": h["id"] in active_ids or h["name"].lower() in active_names})
        cats.append({"key": key, "label": label, "habits": items})
    return {"categories": cats}


def _library_match(ref: str) -> dict | None:
    ref = (ref or "").strip().lower()
    if not ref:
        return None
    if ref in LIBRARY_BY_ID:
        return LIBRARY_BY_ID[ref]
    return (next((h for h in HABIT_LIBRARY if h["name"].lower() == ref), None)
            or next((h for h in HABIT_LIBRARY if ref in h["name"].lower()), None))


def add_from_library(refs: list[str]) -> tuple[list[str], list[str]]:
    """Add library habits by id or name. Returns (added names, problems).
    They start today, whatever week the program is in."""
    added, problems = [], []
    for ref in refs or []:
        item = _library_match(ref)
        if not item:
            problems.append(f"'{ref}' isn't in the habit library")
            continue
        existing = find_habit(item["name"], include_archived=True)
        if existing and existing["name"].lower() == item["name"].lower():
            if existing["status"] != "archived":
                problems.append(f"'{item['name']}' is already tracked")
                continue
        fields = {"stat": item["stat"], "xp": item["xp"], "library_id": item["id"],
                  "start_week": 1, "status": "active", "archived_on": None,
                  "kind": "auto" if item.get("rule") else "manual"}
        if item.get("rule"):
            fields["rule"] = item["rule"]
        if item.get("target") is not None:
            fields["target"] = item["target"]
        if not existing:
            fields["created"] = today_iso()
        _col("habits").update_one({"_id": item["name"]}, {"$set": fields}, upsert=True)
        added.append(item["name"])
    return added, problems


def start_program(start: str | None = None, seed_defaults: bool = True) -> tuple[bool, str]:
    """Start (or restart) the 66 days. Seeds the default quests that aren't
    tracked yet, and turns the onboarding 'Log meals' habit into its auto
    version so its streak carries over."""
    t = today()
    d = _d(start) if start and start not in ("today",) else t
    if start == "tomorrow":
        d = t + timedelta(days=1)
    if not d:
        return False, "Give the start date as YYYY-MM-DD."
    if d < t - timedelta(days=7) or d > t + timedelta(days=30):
        return False, "The start date must be within a week ago and a month ahead."
    program = get_program()
    restarting = bool(program.get("start_date"))
    since = _d((_col("habit_program").find_one({"_id": "program"}) or {}).get("since"))
    _save_program({"start_date": _iso(d), "length_days": PROGRAM_LENGTH,
                   "graduated_on": None,
                   "since": _iso(min(since, d)) if since else _iso(min(t, d)),
                   "pauses": [p for p in program["pauses"] if p["end"] >= _iso(d)]})
    if seed_defaults:
        existing = {h["name"].lower(): h for h in all_habits()}
        for q in DEFAULT_QUESTS:
            fields = {k: v for k, v in q.items() if k != "name"}
            cur = existing.get(q["name"].lower())
            if cur is None:
                fields["created"] = _iso(d) if d > t else today_iso()
                _col("habits").update_one({"_id": q["name"]}, {"$set": fields}, upsert=True)
            elif cur["kind"] == "manual" and q["kind"] == "auto" and cur["status"] != "archived":
                fields.pop("start_week", None)          # it's already being done
                _col("habits").update_one({"_id": cur["name"]}, {"$set": fields})
    resettle_from(min(d, t))
    return True, ("Restarted" if restarting else "Started") + f" the 66 days on {_iso(d)}."


def add_pause(start: str, end: str) -> tuple[bool, str]:
    s, e = _d(start), _d(end)
    if not s or not e:
        return False, "Give the pause dates as YYYY-MM-DD."
    if e < s:
        return False, "The pause ends before it starts."
    if (e - s).days + 1 > MAX_PAUSE_DAYS:
        return False, f"A pause can be at most {MAX_PAUSE_DAYS} days."
    t = today()
    if s < t:
        return False, "A pause can start today at the earliest."
    program = get_program()
    for p in program["pauses"]:
        if not (_iso(e) < p["start"] or _iso(s) > p["end"]):
            return False, f"It overlaps the pause from {p['start']} to {p['end']}."
    pauses = program["pauses"] + [{"start": _iso(s), "end": _iso(e)}]
    _save_program({"pauses": sorted(pauses, key=lambda p: p["start"])})
    end_date = program_end_date()
    return True, (f"Paused {_iso(s)} to {_iso(e)}."
                  + (f" The 66 days now end on {_iso(end_date)}." if end_date else ""))


def end_pause() -> tuple[bool, str]:
    """Resume now: cut the current pause short, or drop the next one."""
    t = _iso(today())
    program = get_program()
    pauses, changed = [], ""
    for p in program["pauses"]:
        if p["start"] <= t <= p["end"] and not changed:
            if p["start"] == t:
                changed = "Cancelled today's pause."
                continue
            p = {"start": p["start"], "end": _iso(today() - timedelta(days=1))}
            changed = "Pause ended; habits are back from today."
        pauses.append(p)
    if not changed:
        future = [p for p in pauses if p["start"] > t]
        if not future:
            return False, "There's no pause to end."
        nxt = min(future, key=lambda p: p["start"])
        pauses = [p for p in pauses if p is not nxt]
        changed = f"Cancelled the pause from {nxt['start']} to {nxt['end']}."
    _save_program({"pauses": pauses})
    return True, changed


def set_hard_mode(on: bool) -> tuple[bool, str]:
    _save_program({"hard_mode": bool(on)})
    return True, ("Hard mode is on: a missed day costs 50 XP and the streak "
                  "unless a shield covers it." if on else "Hard mode is off.")


# ── Text for the coach and the nudges ─────────────────────────────────────────
def format_today(d: date | None = None) -> str:
    v = today_view(d)
    lvl = v["level"]
    head = []
    pg = v["program"]
    if pg["started"] and pg["day"]:
        head.append(f"Day {pg['day']} of {pg['length']}")
    head.append(f"level {lvl['level']} ({lvl['xp']} XP, {lvl['next_level_at'] - lvl['xp']} to next)")
    head.append(f"streak {v['streak']} day(s)")
    if v["hard_mode"]:
        head.append(f"hard mode on, {v['shields']} shield(s)")
    lines = ["Habits today: " + ", ".join(head) + "."]
    if v["paused"]:
        lines.append(f"Paused until {v['pause']['end']}: nothing is due and the streak is frozen.")
        return "\n".join(lines)
    for i in v["items"]:
        mark = {"done": "done", "open": "open", "no_data": "no data yet",
                "missed": "missed", "skipped": "skipped"}[i["status"]]
        extra = f" ({i['detail']})" if i.get("detail") else ""
        how = " [ticks itself]" if i["kind"] == "auto" else " [tap to tick]"
        lines.append(f"- {i['name']}: {mark}{extra}, {i['xp']} XP{how}")
    lines.append(f"{v['earned']} of {v['possible']} XP earned; the streak needs "
                 f"{math.ceil(COUNT_THRESHOLD * v['possible'])}.")
    if v.get("upcoming_pause"):
        p = v["upcoming_pause"]
        lines.append(f"Pause planned {p['start']} to {p['end']}.")
    return "\n".join(lines)


def format_stats() -> str:
    s = stats_view()
    lvl = s["level"]
    parts = [f"Level {lvl['level']}, {lvl['xp']} XP ({lvl['next_level_at'] - lvl['xp']} to level {lvl['level'] + 1})",
             f"streak {s['streak']} (best {s['best_streak']})"]
    if s["hard_mode"]:
        parts.append(f"hard mode on with {s['shields']} shield(s)")
    pg = s["program"]
    if pg["started"] and pg["day"]:
        parts.append(f"program day {pg['day']} of {pg['length']}, ends {pg['end_date']}")
    stat_txt = ", ".join(f"{x['label']} {x['score'] if x['score'] is not None else '-'}"
                         for x in s["stats"])
    out = "; ".join(parts) + f". Stats (last 28 days, 0-100): {stat_txt}."
    if s["weakest_stat"]:
        out += f" Weakest: {s['weakest_stat']}."
    return out


def pending_manual_names(d: date | None = None) -> list[str]:
    """Manual habits still open today, for the evening check-in. Auto habits
    tick themselves, so they aren't nagged about."""
    v = today_view(d)
    if v["paused"]:
        return []
    return [i["name"] for i in v["items"] if i["kind"] == "manual" and i["status"] == "open"]
