"""
Exercise demos — start/end photos + step-by-step form instructions for any
lift in the program, from the public-domain free-exercise-db (Unlicense,
github.com/yuhonas/free-exercise-db, ~870 exercises). The two frames are
alternated client-side so they read as a simple animation.

The dataset is fetched once per process and cached in memory; names are
matched fuzzily (token overlap, dumbbell-biased since that's the equipment).
"""

import logging
import math
import re
import threading

import requests

log = logging.getLogger(__name__)

DATA_URL = "https://raw.githubusercontent.com/yuhonas/free-exercise-db/main/dist/exercises.json"
IMG_BASE = "https://raw.githubusercontent.com/yuhonas/free-exercise-db/main/exercises/"

_data: list | None = None
_lock = threading.Lock()

# Hand-checked demos for the default program (and its common swaps) — exact
# library names, so the lifts you actually do never depend on fuzzy matching.
CURATED = {
    "dumbbell flat bench press": "Dumbbell Bench Press",
    "dumbbell bench press": "Dumbbell Bench Press",
    "dumbbell incline bench press": "Incline Dumbbell Press",
    "incline dumbbell press": "Incline Dumbbell Press",
    "dumbbell flat chest fly": "Dumbbell Flyes",
    "dumbbell chest fly": "Dumbbell Flyes",
    "dumbbell chest press": "Dumbbell Bench Press",
    "dumbbell overhead press": "Dumbbell Shoulder Press",
    "dumbbell shoulder press": "Dumbbell Shoulder Press",
    "seated dumbbell press": "Seated Dumbbell Press",
    "dumbbell arnold press": "Arnold Dumbbell Press",
    "dumbbell lateral raise": "Side Lateral Raise",
    "lateral raise": "Side Lateral Raise",
    "lateral raises": "Side Lateral Raise",
    "dumbbell lateral raises": "Side Lateral Raise",
    "dumbbell front raise": "Front Dumbbell Raise",
    "tricep overhead extension": "Standing Dumbbell Triceps Extension",
    "dumbbell overhead tricep extension": "Standing Dumbbell Triceps Extension",
    "dumbbell skull crusher": "Lying Dumbbell Tricep Extension",
    "dumbbell kickback": "Tricep Dumbbell Kickback",
    "dumbbell bent-over row": "Bent Over Two-Dumbbell Row",
    "dumbbell single-arm row": "One-Arm Dumbbell Row",
    "dumbbell one-arm row": "One-Arm Dumbbell Row",
    "dumbbell pullover": "Straight-Arm Dumbbell Pullover",
    "dumbbell shrug": "Dumbbell Shrug",
    "dumbbell rear delt fly": "Bent Over Dumbbell Rear Delt Raise With Head On Bench",
    "dumbbell upright row": "Standing Dumbbell Upright Row",
    "dumbbell bicep curl": "Dumbbell Bicep Curl",
    "hammer curl": "Hammer Curls",
    "dumbbell hammer curl": "Hammer Curls",
    "incline dumbbell curl": "Incline Dumbbell Curl",
    "goblet squat": "Goblet Squat",
    "bulgarian split squat": "Split Squat with Dumbbells",
    "dumbbell reverse lunge": "Dumbbell Rear Lunge",
    "dumbbell lunge": "Dumbbell Lunges",
    "dumbbell step-up": "Dumbbell Step Ups",
    "romanian deadlift": "Romanian Deadlift",
    "dumbbell romanian deadlift": "Romanian Deadlift",
    "hip thrust": "Barbell Hip Thrust",
    "glute bridge": "Single Leg Glute Bridge",
    "calf raises": "Standing Dumbbell Calf Raise",
    "calf raise": "Standing Dumbbell Calf Raise",
    "push-ups": "Pushups",
    "dumbbell floor press": "Dumbbell Floor Press",
    "plank": "Plank",
    "chest-supported row": "Dumbbell Incline Row",
    "dumbbell incline row": "Dumbbell Incline Row",
    "sumo squat": "Plie Dumbbell Squat",
    "dumbbell sumo squat": "Plie Dumbbell Squat",
    "single-leg rdl": "Kettlebell One-Legged Deadlift",
    "single-leg romanian deadlift": "Kettlebell One-Legged Deadlift",
    "seated overhead press": "Seated Dumbbell Press",
    "walking lunges": "Bodyweight Walking Lunge",
    "dumbbell walking lunge": "Bodyweight Walking Lunge",
    "incline push-ups": "Incline Push-Up",
    "dumbbell deadlift": "Stiff-Legged Dumbbell Deadlift",
    "treadmill walk": "Walking, Treadmill",
    "incline walk": "Walking, Treadmill",
    "treadmill incline walk": "Walking, Treadmill",
    "treadmill run": "Running, Treadmill",
}

# Phrase-level synonyms, applied before tokenising.
_PHRASES = [
    (r"\bover ?head press\b", "shoulder press"), (r"\bohp\b", "shoulder press"),
    (r"\bskull ?crushers?\b", "lying triceps extension"),
    (r"\blateral raises?\b", "side lateral raise"), (r"\blat raises?\b", "side lateral raise"),
    (r"\breverse lunges?\b", "rear lunge"), (r"\bstep[- ]?ups?\b", "stepup"),
    (r"\bpush[- ]?ups?\b", "pushup"), (r"\bpull[- ]?ups?\b", "pullup"), (r"\bchin[- ]?ups?\b", "chinup"),
    (r"\bsit[- ]?ups?\b", "situp"), (r"\brdl\b", "romanian deadlift"),
    (r"\bbulgarian split squats?\b", "split squat"), (r"\bchest fl(y|ies|yes)\b", "fly"),
    (r"\bflat bench press\b", "bench press"), (r"\bbent[- ]over\b", "bent over"),
    (r"\bsingle[- ]arm\b", "one arm"), (r"\bone[- ]arm\b", "one arm"),
]
_IRREGULAR = {"flyes": "fly", "flies": "fly", "flye": "fly", "calves": "calf", "db": "dumbbell",
              "dbs": "dumbbell", "bb": "barbell", "bw": "bodyweight", "stepups": "stepup"}
_STOP = {"the", "a", "with", "on", "onto", "into", "and", "of", "to", "your", "for", "in", "at", "from", "off", "each"}
# Setup/equipment words: they shouldn't decide WHICH movement it is.
_WEAK = {"dumbbell", "barbell", "bench", "kettlebell", "cable", "machine", "band", "bands",
         "ez", "bar", "smith", "plate", "two", "one", "arm", "alternate", "alternating",
         "standing", "seated", "flat", "both", "hand", "grip", "medium", "wide", "close",
         "bodyweight", "weighted", "palm", "palms", "head"}


def _norm(name: str) -> str:
    s = re.sub(r"\([^)]*\)", " ", name.lower())          # "(on bench)" etc. = setup notes
    for pat, rep in _PHRASES:
        s = re.sub(pat, rep, s)
    return re.sub(r"\s+", " ", s).strip(" -")


def _stem(w: str) -> str:
    w = _IRREGULAR.get(w, w)
    if len(w) > 4 and w.endswith("s") and not w.endswith("ss"):
        w = w[:-1]
    return w


def _tokens(name: str) -> set[str]:
    s = re.sub(r"[^a-z0-9 ]", " ", _norm(name))
    return {_stem(w) for w in s.split() if w not in _STOP}


_idf_cache: dict = {}


def _idf(rows: list) -> dict:
    key = id(rows)
    if key not in _idf_cache:
        df: dict[str, int] = {}
        for ex in rows:
            for t in _tokens(ex.get("name", "")):
                df[t] = df.get(t, 0) + 1
        n = max(1, len(rows))
        _idf_cache.clear()
        _idf_cache[key] = {t: 1.0 + math.log(n / c) for t, c in df.items()}
    return _idf_cache[key]


def _w(t: str, idf: dict) -> float:
    return idf.get(t, 3.0) * (0.25 if t in _WEAK else 1.0)


def _fix_text(t: str) -> str:
    """The dataset has some UTF-8 double-encoding (e.g. 'Â°'); undo it."""
    try:
        return t.encode("latin-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return t


def _load() -> list:
    global _data
    if _data is not None:
        return _data
    with _lock:
        if _data is None:
            r = requests.get(DATA_URL, timeout=20)
            r.raise_for_status()
            _data = r.json()
            log.info(f"Loaded {len(_data)} exercises from free-exercise-db")
    return _data


def _score(query: set[str], ex: dict, idf: dict) -> float:
    """How well a library entry covers the query's MOVEMENT words (rare words
    like 'incline', 'pullover', 'skull' count most; 'dumbbell'/'bench' barely),
    minus a penalty for extra movement words the query didn't ask for."""
    cand = _tokens(ex.get("name", ""))
    if not cand or not query:
        return 0.0
    q_total = sum(_w(t, idf) for t in query)
    hit = sum(_w(t, idf) for t in query & cand)
    if not hit:
        return 0.0
    coverage = hit / q_total
    extra = sum(_w(t, idf) for t in cand - query if t not in _WEAK)
    c_total = sum(_w(t, idf) for t in cand if t not in _WEAK) or 1.0
    score = coverage - 0.3 * (extra / c_total)
    eq = ex.get("equipment")
    if eq == "dumbbell":
        score += 0.06                        # home setup is dumbbells + bench
    elif eq in ("barbell", "cable", "machine", "kettlebells", "e-z curl bar", "bands"):
        # Not home equipment — strongly avoid if you asked for dumbbells,
        # mildly otherwise (it's still the right movement if nothing else is).
        score -= 0.12 if "dumbbell" in query else 0.05
    return score


def _shape(ex: dict) -> dict:
    return {
        "name": ex.get("name"),
        "images": [IMG_BASE + p for p in ex.get("images", [])[:2]],
        "instructions": [_fix_text(s) for s in ex.get("instructions", [])],
        "primary": ex.get("primaryMuscles", []),
        "secondary": ex.get("secondaryMuscles", []),
        "equipment": ex.get("equipment"),
        "level": ex.get("level"),
    }


def find_demo(name: str, data: list | None = None) -> dict:
    """Best demo match for `name` plus a few alternatives to pick from."""
    try:
        rows = data if data is not None else _load()
    except Exception as e:
        log.warning(f"exercise db unavailable: {e}")
        return {"error": "Exercise library is unreachable right now — try again shortly."}
    exact = next((e for e in rows if e.get("name", "").lower() == name.lower().strip()), None)
    if exact:                                 # picked straight from the library
        return _shape(exact) | {"others": []}
    idf = _idf(rows)
    q = _tokens(name)
    ranked = sorted(((sc, ex) for ex in rows if (sc := _score(q, ex, idf)) > 0),
                    key=lambda t: -t[0])
    by_name = {e.get("name", "").lower(): e for e in rows}
    key = re.sub(r"\s+", " ", re.sub(r"\([^)]*\)", " ", name.lower())).strip()
    cur = CURATED.get(name.lower().strip()) or CURATED.get(key)
    if cur and cur.lower() in by_name:
        best = _shape(by_name[cur.lower()])
        best["others"] = [ex.get("name") for _, ex in ranked if ex.get("name") != cur][:4]
        return best
    if not ranked or ranked[0][0] < 0.6:
        return {"error": f"No reliable demo found for “{name}”.",
                "others": [ex.get("name") for _, ex in ranked[:4]]}
    best = _shape(ranked[0][1])
    best["others"] = [ex.get("name") for _, ex in ranked[1:5]]
    return best


HOME_EQUIPMENT = {"dumbbell", "body only", None, "other", "exercise ball"}
_SKIP_CATEGORIES = {"stretching", "cardio", "olympic weightlifting", "strongman", "plyometrics"}


def home_exercise_names(data: list | None = None) -> list[str]:
    """Library exercises doable with dumbbells/bodyweight at home, for the
    program builder's picker (each one then has an exact demo)."""
    try:
        rows = data if data is not None else _load()
    except Exception:
        return []
    return sorted({e["name"] for e in rows
                   if e.get("equipment") in HOME_EQUIPMENT
                   and e.get("category") not in _SKIP_CATEGORIES and e.get("name")})


def demo_by_exact(name: str, data: list | None = None) -> dict:
    rows = data if data is not None else _load()
    ex = next((e for e in rows if e.get("name", "").lower() == name.lower()), None)
    return _shape(ex) if ex else find_demo(name, rows)
