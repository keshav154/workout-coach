"""Day switching, skipping, habit row details, per-habit streaks, tiles and achievements."""

from datetime import timedelta

import pytest

import quests
from agent_core import today


def _iso(n: int) -> str:
    return (today() + timedelta(days=n)).isoformat()


@pytest.fixture
def setup(db, profile_doc):
    db["profile"].docs["user"] = dict(profile_doc)
    db["workout_log"].docs["log"] = {"_id": "log", "sessions": []}
    return db


def _since(db, n):
    db["habit_program"].docs.setdefault("program", {"_id": "program"})["since"] = _iso(n)


def _habit(db, name, created=-30, **extra):
    db["habits"].docs[name] = dict({"_id": name, "created": _iso(created)}, **extra)


def _tick(db, name, n):
    db["habit_log"].insert_one({"date": _iso(n), "name": name})


def test_row_details(setup):
    _habit(setup, "Read", xp=5)
    _habit(setup, "Run", xp=15, days=[0, 2, 4])
    _habit(setup, "Walk", kind="auto", rule="steps_at_least", target=8000, xp=10)
    from health import record_health
    record_health({"steps": 6200})
    v = quests.today_view()
    by = {i["name"]: i for i in v["items"]}
    assert by["Read"]["difficulty"] == "Easy" and by["Read"]["frequency"] == "Daily"
    assert by["Walk"]["difficulty"] == "Medium"
    assert by["Walk"]["progress"] == {"value": 6200, "target": 8000, "unit": "steps"}
    assert by["Read"]["progress"] == {"value": 0, "target": 1, "unit": ""}
    assert quests.frequency_label({"days": [0, 2, 4]}) == "Mon Wed Fri"
    assert quests.frequency_label({"days": [0, 1, 2, 3, 4]}) == "Weekdays"
    assert quests.frequency_label({"days": [0, 1, 2, 3, 5]}) == "5x/week"
    assert quests.difficulty_label({"xp": 15}) == "Hard"


def test_skip_moves_to_skipped_without_helping_streak(setup):
    _since(setup, 0)
    _habit(setup, "Read")
    _habit(setup, "Stretch")
    ok, _ = quests.set_skip("read")
    assert ok
    v = quests.today_view()
    by = {i["name"]: i for i in v["items"]}
    assert by["Read"]["status"] == "skipped"
    assert v["counts"] == {"todo": 1, "done": 0, "skipped": 1}
    assert v["possible"] == 20                       # still counted as due
    quests.set_done("Read", True)                    # ticking clears the skip
    assert {i["name"]: i for i in quests.today_view()["items"]}["Read"]["status"] == "done"
    quests.set_skip("Read")                          # skipping clears the tick
    assert {i["name"]: i for i in quests.today_view()["items"]}["Read"]["status"] == "skipped"
    quests.set_skip("Read", False)
    assert {i["name"]: i for i in quests.today_view()["items"]}["Read"]["status"] == "open"
    assert not quests.set_skip("nothing")[0]


def test_day_switcher(setup, client):
    assert quests.start_program(_iso(-3))[0]
    v = quests.today_view()
    assert v["is_today"] and v["nav"]["prev"] == _iso(-1) and v["nav"]["next"] == _iso(1)
    d, _ = quests.parse_view_date(_iso(-3))
    first = quests.today_view(d)
    assert first["program"]["day"] == 1 and first["nav"]["prev"] is None
    assert all(i["status"] == "missed" for i in first["items"] if i["kind"] == "manual")
    assert quests.parse_view_date(_iso(-40))[0] is None
    assert quests.parse_view_date(_iso(8))[0] is None
    assert client.get("/quests?date=" + _iso(2)).get_json()["program"]["day"] == 6
    assert client.get("/quests?date=" + _iso(30)).status_code == 400
    assert client.get("/quests?date=bad").status_code == 400


def test_per_habit_streaks(setup):
    _since(setup, -5)
    _habit(setup, "Read")
    _habit(setup, "Run", days=[0, 1, 2, 3, 4, 5, 6])
    for n in (-3, -2, -1):
        _tick(setup, "Read", n)
    _tick(setup, "Run", -1)
    _tick(setup, "Run", -3)
    by = {i["name"]: i for i in quests.today_view()["items"]}
    assert by["Read"]["streak"] == 3                 # today still open doesn't break it
    assert by["Run"]["streak"] == 1
    _tick(setup, "Read", 0)
    by = {i["name"]: i for i in quests.today_view()["items"]}
    assert by["Read"]["streak"] == 4


def test_tiles_and_achievements(setup, client):
    _since(setup, -8)
    _habit(setup, "Read")
    for n in range(-8, 0):
        _tick(setup, "Read", n)
    s = quests.stats_view()
    assert s["tiles"]["streak"] == 8 and s["tiles"]["perfect_days"] == 8
    assert s["tiles"]["ticks"] == 8 and s["tiles"]["xp"] > 0
    got = {a["id"]: a["unlocked"] for a in s["achievements"]}
    assert got["first"] and got["perfect1"] and got["streak7"]
    assert not got["streak21"] and not got["grad"] and not got["ticks100"]
    assert s["achievements_unlocked"] == sum(got.values())
    assert len(s["achievements"]) == len(quests.ACHIEVEMENTS)
    d = client.get("/quests/stats").get_json()
    assert "tiles" in d and len(d["achievements"]) == len(quests.ACHIEVEMENTS)


def test_skip_endpoint_and_tool(setup, client):
    _habit(setup, "Read")
    d = client.post("/quest_skip", json={"name": "Read"}).get_json()
    assert d["ok"] and d["quests"]["counts"]["skipped"] == 1
    d = client.post("/quest_skip", json={"name": "Read", "skip": False}).get_json()
    assert d["quests"]["counts"]["todo"] == 1
    assert client.post("/quest_skip", json={"name": "zzz"}).status_code == 400
    from write_tools import make_write_tools
    t = make_write_tools({})
    assert "still counts" in t["skip_habit"]("read")
    assert "back on" in t["skip_habit"]("read", undo=True)
