"""
Saved recipes — enter a home dish once (ingredients + servings), log a
serving in one tap with the same macros every time.

Macro calculation per ingredient line:
- count-based lines the verified food DB knows ("2 roti", "1 bowl dal")
  use the DB numbers;
- weighed/measured lines ("200g paneer", "1 tbsp ghee") and anything the DB
  doesn't know are estimated by the LLM for that exact quantity.
The user can correct the totals before saving. Saving also teaches the food
cache the per-serving numbers, so "had a bowl of <recipe>" in chat matches.
"""

import json
import logging
import re
import time

from agent_core import _col

log = logging.getLogger(__name__)

_MEASURED = re.compile(r"\d\s*(g|gm|gms|grams?|kg|ml|l|litres?|liters?|tbsp|tsp|"
                       r"tablespoons?|teaspoons?|cups?|oz)\b", re.I)
MACROS = ("calories", "protein_g", "carbs_g", "fat_g")


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:50]


def _lines(text: str) -> list[str]:
    parts = re.split(r"[\n;]|,(?![^()]*\))", text or "")
    return [p.strip(" -•\t") for p in parts if p.strip(" -•\t")][:40]


def _llm_estimate(lines: list[str]) -> dict[str, dict]:
    if not lines:
        return {}
    from llm import chat
    prompt = (
        "Estimate macros for each ingredient line EXACTLY as written (respect the "
        "quantity; raw weight unless it says cooked). Indian home cooking context.\n"
        "Return ONLY a JSON array, one object per line, same order:\n"
        '[{"line": "<line>", "calories": n, "protein_g": n, "carbs_g": n, "fat_g": n}]\n\n'
        + "\n".join(f"- {l}" for l in lines))
    raw = chat([{"role": "system", "content": "You output only strict JSON."},
                {"role": "user", "content": prompt}], temperature=0.1)
    m = re.search(r"\[.*\]", raw or "", re.S)
    out = {}
    try:
        arr = json.loads(m.group(0)) if m else []
    except Exception:
        arr = []
    for i, obj in enumerate(arr if isinstance(arr, list) else []):
        if not isinstance(obj, dict):
            continue
        key = lines[i] if i < len(lines) else str(obj.get("line", ""))
        try:
            vals = {k: max(0.0, float(obj.get(k) or 0)) for k in MACROS}
        except (TypeError, ValueError):
            continue
        if vals["calories"] <= 5000:
            out[key] = vals
    return out


def calculate(ingredients: str) -> dict:
    """Per-line macros + totals for a whole recipe batch."""
    from foods import lookup_foods
    rows, to_estimate = [], []
    for line in _lines(ingredients):
        if not _MEASURED.search(line):
            hit = lookup_foods(line)
            if hit["matched"] and not hit["unmatched"]:
                rows.append({"line": line, "source": "db",
                             **{k: hit["totals"][k] for k in MACROS}})
                continue
        rows.append({"line": line, "source": "estimate"})
        to_estimate.append(line)
    est = {}
    if to_estimate:
        try:
            est = _llm_estimate(to_estimate)
        except Exception as e:
            log.warning(f"recipe estimate failed: {e}")
    missing = []
    for r in rows:
        if r["source"] == "estimate":
            v = est.get(r["line"])
            if v:
                r.update(v)
            else:
                r.update({k: 0.0 for k in MACROS}); r["source"] = "unknown"
                missing.append(r["line"])
    totals = {k: round(sum(r[k] for r in rows), 1) for k in MACROS}
    return {"lines": rows, "totals": totals, "unknown": missing}


def save_recipe(name: str, ingredients: str, servings: float, totals: dict) -> tuple[bool, str, dict | None]:
    name = (name or "").strip()[:60]
    if not name:
        return False, "Give the recipe a name.", None
    try:
        servings = float(servings)
        tot = {k: float(totals.get(k) or 0) for k in MACROS}
    except (TypeError, ValueError, AttributeError):
        return False, "Servings and macros must be numbers.", None
    if not 0.5 <= servings <= 50:
        return False, "Servings must be between 0.5 and 50.", None
    if tot["calories"] <= 0 or tot["calories"] > 30000:
        return False, "Total calories look wrong.", None
    per = {k: round(v / servings, 1) for k, v in tot.items()}
    per["calories"] = round(per["calories"])
    doc = {"name": name, "ingredients": (ingredients or "")[:2000], "servings": servings,
           "totals": tot, "per_serving": per, "updated": int(time.time())}
    rid = _slug(name) or f"r{int(time.time())}"
    _col("recipes").update_one({"_id": rid}, {"$set": doc}, upsert=True)
    try:
        from foods import remember_food
        remember_food(name, per["calories"], per["protein_g"], per["carbs_g"], per["fat_g"],
                      unit="1 serving")
    except Exception as e:
        log.warning(f"could not cache recipe as food: {e}")
    return True, f"Saved “{name}” — {per['calories']} kcal, {per['protein_g']:g}g protein per serving.", {"id": rid, **doc}


def list_recipes() -> list[dict]:
    out = [{"id": d["_id"], **{k: d.get(k) for k in ("name", "servings", "per_serving", "ingredients")}}
           for d in _col("recipes").find()]
    return sorted(out, key=lambda r: (r.get("name") or "").lower())


def delete_recipe(rid: str) -> bool:
    if not _col("recipes").find_one({"_id": rid}):
        return False
    _col("recipes").delete_one({"_id": rid})
    return True


def log_recipe(rid: str, servings: float = 1.0) -> tuple[bool, str, dict | None]:
    from nutrition import log_meal
    doc = _col("recipes").find_one({"_id": rid})
    if not doc:
        return False, "Recipe not found.", None
    try:
        servings = float(servings)
    except (TypeError, ValueError):
        return False, "Servings must be a number.", None
    if not 0.25 <= servings <= 10:
        return False, "Servings must be between 0.25 and 10.", None
    p = doc["per_serving"]
    label = f"{doc['name']}" + ("" if servings == 1 else f" ×{servings:g}")
    entry = log_meal(label, p["calories"] * servings, p["protein_g"] * servings,
                     carbs=p["carbs_g"] * servings, fat=p["fat_g"] * servings,
                     note="recipe")
    return True, f"Logged {label}.", entry
