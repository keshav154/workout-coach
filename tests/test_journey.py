"""Journey report: whole-history training/strength/body/nutrition review."""

from datetime import timedelta

from agent_core import today


def _iso(days_ago):
    return (today() - timedelta(days=days_ago)).isoformat()


def _s(days_ago, w, r, name="Goblet Squat", day="C"):
    return {"day": day, "date": _iso(days_ago),
            "exercises": [{"name": name, "weight": w, "reps_done": r}]}


def test_empty(client, db, profile_doc):
    db["profile"].docs["user"] = dict(profile_doc)
    assert client.get("/journey").get_json() == {"empty": True}


def test_report_numbers(client, db, profile_doc):
    db["profile"].docs["user"] = dict(profile_doc)
    sessions = [_s(78, 10, 10), _s(77, 10, 12), _s(40, 16, 10), _s(2, 20.5, 10), _s(1, 20.5, 12),
                _s(60, 8, 12, name="Dumbbell Lateral Raise", day="D"),
                _s(30, 8, 12, name="Dumbbell Lateral Raise", day="D"),
                _s(3, 8, 11, name="Dumbbell Lateral Raise", day="D")]
    db["workout_log"].docs["log"] = {"_id": "log", "sessions": sessions}
    db["memory"].docs["mem"] = {"_id": "mem", "weight_log": [
        f"{_iso(78)}: 97.0 kg", f"{_iso(1)}: 93.5 kg"]}
    db["meals"].rows += [{"_id": "m1", "date": _iso(5), "calories": 2000, "protein_g": 180},
                         {"_id": "m2", "date": _iso(4), "calories": 1800, "protein_g": 120}]
    db["interventions"].rows += [
        {"_id": "i1", "kind": "deload", "key": "x", "evaluated": True, "outcome": "improved"},
        {"_id": "i2", "kind": "deload", "key": "y", "evaluated": True, "outcome": "worse"},
        {"_id": "i3", "kind": "deload", "key": "z", "evaluated": False}]
    r = client.get("/journey").get_json()
    t = r["training"]
    assert t["training_days"] == 8 and t["span_days"] == 79 and t["first_date"] == _iso(78)
    assert t["weeks"][0]["week"] <= _iso(78) and t["weeks"][-1]["partial"] is True
    squat = next(l for l in r["lifts"] if l["name"] == "Goblet Squat")
    assert squat["gain_pct"] > 80 and squat["best"]["weight"] == 20.5
    lat = next(l for l in r["lifts"] if l["name"] == "Dumbbell Lateral Raise")
    assert lat["gain_pct"] < 0
    assert r["lifts"][0]["name"] == "Goblet Squat"                     # sorted by gain
    assert r["deloads"]["improved"] == 1 and r["deloads"]["worse"] == 1 and r["deloads"]["pending"] == 1
    assert r["body"]["change_kg"] == -3.5
    assert r["nutrition"]["logged_days"] == 2 and r["nutrition"]["avg_kcal"] == 1900
    # 97 -> 93.5 kg while the squat went up: relative strength rises faster.
    assert squat["rel_now"] > squat["rel_start"] and squat["rel_gain_pct"] > squat["gain_pct"]
    hl = " ".join(r["highlights"])
    assert "Pound-for-pound" in hl
    assert "Goblet Squat" in hl and "1 of 2" in hl and "No net progress yet on: Dumbbell Lateral Raise" in hl


def test_coach_take_uses_deep_reasoning(client, db, profile_doc, monkeypatch):
    import llm
    db["profile"].docs["user"] = dict(profile_doc)
    db["workout_log"].docs["log"] = {"_id": "log", "sessions": [_s(9, 10, 10), _s(5, 12, 10), _s(1, 13.5, 10)]}
    seen = {}
    monkeypatch.setattr(llm, "chat", lambda msgs, **kw: seen.update(kw) or "- keep going")
    r = client.post("/journey/coach").get_json()
    assert r["text"] == "- keep going" and seen.get("think") is True
