"""Set types: warm-ups don't count for top set / PRs / volume; drop/AMRAP kept."""

from agent_core import load_log


def test_warmup_never_becomes_top_set_and_types_persist(client, db, profile_doc):
    db["profile"].docs["user"] = dict(profile_doc)
    r = client.post("/log_workout", json={"day": "A", "exercises": [{"name": "Goblet Squat", "sets": [
        {"weight": 24, "reps": 15, "type": "warmup"},       # heavier-looking warm-up (bad data)
        {"weight": 20.5, "reps": 10},
        {"weight": 20.5, "reps": 9, "type": "amrap"},
        {"weight": 16, "reps": 10, "type": "drop"},
        {"weight": 10, "reps": 5, "type": "bogus"},
    ]}]})
    assert r.status_code == 200
    e = load_log()["sessions"][-1]["exercises"][0]
    assert e["weight"] == 20.5 and e["reps_done"] == 10
    types = [s.get("type") for s in e["sets"]]
    assert types == ["warmup", None, "amrap", "drop", None]


def test_warmups_excluded_from_volume_and_muscle_sets():
    from muscles import _sets_in
    from progression import _exercise_best_and_volume, session_volume
    ex = {"name": "Goblet Squat", "sets": [{"weight": 10, "reps": 10, "type": "warmup"},
                                           {"weight": 20, "reps": 10}, {"weight": 20, "reps": 8}]}
    assert session_volume({"exercises": [ex]}) == 360
    e1, w, r, vol = _exercise_best_and_volume(ex)
    assert w == 20 and vol == 360
    assert _sets_in(ex, {}) == 2
