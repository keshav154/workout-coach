"""Lifts stuck for a block get a variation-swap suggestion; one tap swaps it."""
from datetime import timedelta

from agent_core import get_program, today


def _sessions(name, weights, day="C"):
    t = today()
    return [{"day": day, "date": (t - timedelta(days=2 * (len(weights) - i))).isoformat(),
             "exercises": [{"name": name, "weight": w, "reps_done": 10}]} for i, w in enumerate(weights)]


def test_long_stall_suggests_variation_and_swap_persists(client, db, profile_doc):
    import progression
    db["profile"].docs["user"] = dict(profile_doc)
    # Best at session 2, then 7 sessions with no new best -> stuck.
    db["workout_log"].docs["log"] = {"_id": "log",
                                     "sessions": _sessions("Goblet Squat", [16, 18, 18, 18, 18, 18, 18, 18, 18])}
    v = progression.variation_suggestions(day_exercises=["Goblet Squat", "Dumbbell Reverse Lunge"])
    assert v["Goblet Squat"]["to"] == "Bulgarian Split Squat (bench)" and v["Goblet Squat"]["stalled_for"] >= 6

    r = client.post("/program/swap", json={"day": "C", "from": "Goblet Squat", "to": v["Goblet Squat"]["to"]})
    assert r.status_code == 200
    names = [e["name"] for e in get_program()["C"]["exercises"]]
    assert "Bulgarian Split Squat (bench)" in names and "Goblet Squat" not in names
    ex = next(e for e in get_program()["C"]["exercises"] if e["name"] == "Bulgarian Split Squat (bench)")
    assert ex["sets"] == 4 and ex["rep_range"] == "10-12"          # sets/reps kept
    assert get_program()["A"]["exercises"][0].get("form")          # other days untouched


def test_short_plateau_alone_does_not_suggest(db, profile_doc):
    import progression
    db["profile"].docs["user"] = dict(profile_doc)
    db["workout_log"].docs["log"] = {"_id": "log", "sessions": _sessions("Goblet Squat", [14, 16, 18, 18, 18])}
    assert progression.variation_suggestions() == {}


def test_failed_deload_triggers_suggestion_and_dismiss_hides_it(client, db, profile_doc):
    import progression
    db["profile"].docs["user"] = dict(profile_doc)
    db["workout_log"].docs["log"] = {"_id": "log", "sessions": _sessions("Goblet Squat", [14, 18, 18, 18, 18])}
    db["interventions"].rows.append({"_id": "i", "kind": "deload", "key": "Goblet Squat", "outcome": "worse"})
    assert "Goblet Squat" in progression.variation_suggestions()
    client.post("/program/variation_dismiss", json={"name": "Goblet Squat"})
    assert progression.variation_suggestions() == {}


def test_swap_validation(client, db, profile_doc):
    db["profile"].docs["user"] = dict(profile_doc)
    assert client.post("/program/swap", json={"day": "Z", "from": "a", "to": "b"}).status_code == 400
    assert client.post("/program/swap", json={"day": "C", "from": "Nope", "to": "b"}).status_code == 400
