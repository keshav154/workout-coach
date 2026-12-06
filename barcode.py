"""
Packaged-food lookup by barcode via Open Food Facts (free, open database).
Results are cached in Mongo so a product you buy often costs one lookup
ever, and a product OFF doesn't know can be saved by hand once and reused.
Only the barcode is sent — no personal data; generic User-Agent.
"""

import logging
import re
import time

import requests

from agent_core import _col

log = logging.getLogger(__name__)

OFF_URL = "https://world.openfoodfacts.org/api/v2/product/{code}.json"
FIELDS = "product_name,brands,nutriments,serving_size,serving_quantity,quantity"
UA = "WorkoutCoach/1.0 (personal fitness tracker)"


def valid_code(code: str) -> bool:
    return bool(re.fullmatch(r"\d{8,14}", code or ""))


def _num(v):
    try:
        f = float(v)
        return f if f >= 0 else None
    except (TypeError, ValueError):
        return None


def _shape(code: str, p: dict, source: str) -> dict | None:
    n = p.get("nutriments") or {}
    per100 = {"calories": _num(n.get("energy-kcal_100g")),
              "protein_g": _num(n.get("proteins_100g")),
              "carbs_g": _num(n.get("carbohydrates_100g")),
              "fat_g": _num(n.get("fat_100g"))}
    if per100["calories"] is None and _num(n.get("energy_100g")) is not None:
        per100["calories"] = round(_num(n.get("energy_100g")) / 4.184, 1)   # kJ -> kcal
    if per100["calories"] is None:
        return None
    per100 = {k: (v if v is not None else 0.0) for k, v in per100.items()}
    name = " ".join(x for x in [(p.get("brands") or "").split(",")[0].strip(),
                                (p.get("product_name") or "").strip()] if x) or f"Product {code}"
    return {"code": code, "name": name[:80], "per100": per100,
            "serving_g": _num(p.get("serving_quantity")),
            "serving_label": (p.get("serving_size") or "")[:40], "source": source}


def lookup(code: str) -> dict:
    code = (code or "").strip()
    if not valid_code(code):
        return {"error": "That doesn't look like a barcode (8–14 digits)."}
    cached = _col("barcodes").find_one({"_id": code})
    if cached:
        cached.pop("_id", None)
        return cached
    try:
        r = requests.get(OFF_URL.format(code=code), params={"fields": FIELDS},
                         headers={"User-Agent": UA}, timeout=12)
        d = r.json() if r.status_code == 200 else {}
    except Exception as e:
        log.warning(f"Open Food Facts lookup failed: {e}")
        return {"error": "Couldn't reach the food database — try again, or enter it manually."}
    if d.get("status") != 1:
        return {"error": "Not found in Open Food Facts.", "not_found": True, "code": code}
    shaped = _shape(code, d.get("product") or {}, "openfoodfacts")
    if not shaped:
        return {"error": "Found the product but it has no nutrition data — enter it manually.",
                "not_found": True, "code": code}
    _col("barcodes").update_one({"_id": code}, {"$set": {**shaped, "ts": int(time.time())}}, upsert=True)
    return shaped


def save_manual(code: str, name: str, per100: dict, serving_g=None) -> tuple[bool, str, dict | None]:
    if not valid_code(code):
        return False, "Invalid barcode.", None
    name = (name or "").strip()[:80]
    if not name:
        return False, "Name the product.", None
    try:
        p = {k: float(per100.get(k) or 0) for k in ("calories", "protein_g", "carbs_g", "fat_g")}
    except (TypeError, ValueError, AttributeError):
        return False, "Nutrition values must be numbers.", None
    if not 0 < p["calories"] <= 950:
        return False, "Calories per 100 g must be between 0 and 950.", None
    doc = {"code": code, "name": name, "per100": p, "serving_g": _num(serving_g),
           "serving_label": "", "source": "manual"}
    _col("barcodes").update_one({"_id": code}, {"$set": {**doc, "ts": int(time.time())}}, upsert=True)
    return True, "Saved.", doc


def macros_for(product: dict, grams: float) -> dict:
    f = grams / 100.0
    m = {k: round(v * f, 1) for k, v in product["per100"].items()}
    m["calories"] = round(m["calories"])
    return m
