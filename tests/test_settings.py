"""Settings: owned dumbbells drive every suggestion; auto-rest durations."""

import progression as P
from agent_core import build_onboarding_prompt, get_dumbbells, warmup_weight_for


def test_default_dumbbells(db):
    assert get_dumbbells()[-1] == 24


def test_saving_dumbbells_lifts_the_ceiling(client, db, profile_doc):
    db["profile"].docs["user"] = dict(profile_doc)
    # At the old max, the top of the range used to be a dead end.
    assert P.next_dumbbell_up(24) is None
    r = client.post("/settings", json={"dumbbells": "4.5, 8, 10, 24, 26, 28.5, 30"})
    assert r.status_code == 200 and r.get_json()["settings"]["dumbbells"][-1] == 30
    assert P.next_dumbbell_up(24) == 26
    assert P.suggest_next("8-12", 24, 12)["weight"] == 26          # moves up now
    assert warmup_weight_for(30) == 10                              # snapped to owned set
    assert "28.5" in build_onboarding_prompt()


def test_bad_dumbbells_rejected(client, db, profile_doc):
    db["profile"].docs["user"] = dict(profile_doc)
    for bad in ("", "abc", "0, 10", "150"):
        assert client.post("/settings", json={"dumbbells": bad}).status_code == 400
    assert get_dumbbells()[-1] == 24                                # unchanged


def test_rest_classification_and_settings(client, db, profile_doc):
    from settings import rest_seconds_for
    db["profile"].docs["user"] = dict(profile_doc)
    s = client.get("/settings").get_json()
    assert s["auto_rest"] is True and s["rest_compound"] == 120 and s["rest_isolation"] == 75
    assert rest_seconds_for("Dumbbell Incline Bench Press") == 120
    assert rest_seconds_for("Goblet Squat") == 120
    assert rest_seconds_for("Dumbbell Flat Chest Fly") == 75       # fly beats 'bench'
    assert rest_seconds_for("Dumbbell Lateral Raise") == 75
    assert rest_seconds_for("Dumbbell Pullover (on bench)") == 75
    r = client.post("/settings", json={"auto_rest": False, "rest_compound": 150})
    assert r.get_json()["settings"]["auto_rest"] is False
    assert rest_seconds_for("Goblet Squat") == 150
    assert client.post("/settings", json={"rest_isolation": 5}).status_code == 400


def test_today_program_carries_rest_and_settings(client, db, profile_doc):
    db["profile"].docs["user"] = dict(profile_doc)
    d = client.get("/today_program").get_json()
    assert d["settings"]["dumbbells"][-1] == 24
    assert all(isinstance(e["rest_s"], int) for e in d["exercises"])
