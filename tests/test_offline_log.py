"""Offline workout sync: queued workouts keep their date, and a retry with
the same client id is never logged twice."""

from datetime import timedelta

import agent_core


def _payload(**kw):
    p = {"day": "A", "exercises": [{"name": "Goblet Squat", "sets": [{"weight": 20, "reps": 10}]}]}
    p.update(kw)
    return p


def test_offline_workout_keeps_its_date(client, db, profile_doc):
    db["profile"].docs["user"] = dict(profile_doc)
    db["workout_log"].docs["log"] = {"_id": "log", "sessions": []}
    yday = (agent_core.today() - timedelta(days=1)).isoformat()
    assert client.post("/log_workout", json=_payload(date=yday)).status_code == 200
    assert db["workout_log"].docs["log"]["sessions"][-1]["date"] == yday


def test_bad_or_far_dates_fall_back_to_today(client, db, profile_doc):
    db["profile"].docs["user"] = dict(profile_doc)
    db["workout_log"].docs["log"] = {"_id": "log", "sessions": []}
    old = (agent_core.today() - timedelta(days=30)).isoformat()
    future = (agent_core.today() + timedelta(days=2)).isoformat()
    for d in (old, future, "nonsense"):
        client.post("/log_workout", json=_payload(date=d))
    assert {s["date"] for s in db["workout_log"].docs["log"]["sessions"]} == {agent_core.today_iso()}


def test_retry_with_same_client_id_is_not_duplicated(client, db, profile_doc):
    db["profile"].docs["user"] = dict(profile_doc)
    db["workout_log"].docs["log"] = {"_id": "log", "sessions": []}
    r1 = client.post("/log_workout", json=_payload(client_id="abc-123")).get_json()
    r2 = client.post("/log_workout", json=_payload(client_id="abc-123")).get_json()
    assert r1["ok"] and r2["ok"] and r2.get("duplicate") is True
    assert len(db["workout_log"].docs["log"]["sessions"]) == 1
    client.post("/log_workout", json=_payload(client_id="other", day="B"))
    assert len(db["workout_log"].docs["log"]["sessions"]) == 2


def test_frontend_sends_date_and_client_id(client):
    html = open("templates/index.html", encoding="utf-8").read()
    assert "date: localISODate(), client_id: newClientId()" in html
    assert "fetchTimeout('/log_workout'" in html
    assert "restoreWorkoutDraft()" in html
