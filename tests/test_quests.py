"""Daily quests: auto habits, XP, streaks, the 66-day program, pause and hard mode."""

from datetime import timedelta

import pytest

import quests
from agent_core import today


def _iso(n: int) -> str:
    """ISO date n days from today (negative = past)."""
    return (today() + timedelta(days=n)).isoformat()


@pytest.fixture
def setup(db, profile_doc):
    db["profile"].docs["user"] = dict(profile_doc)
    db["workout_log"].docs["log"] = {"_id": "log", "sessions": []}
    return db


def _since(db, n: int):
    db["habit_program"].docs.setdefault("program", {"_id": "program"})["since"] = _iso(n)


def _manual(db, name: str, created_days_ago: int = 30, **extra):
    db["habits"].docs[name] = dict({"_id": name, "created": _iso(-created_days_ago)}, **extra)


def _tick(db, name: str, n: int):
    db["habit_log"].insert_one({"date": _iso(n), "name": name})


# ── Levels ────────────────────────────────────────────────────────────────────
def test_level_curve():
    assert quests.level_for_xp(0) == 1
    assert quests.level_for_xp(99) == 1
    assert quests.level_for_xp(100) == 2
    assert quests.level_for_xp(999) == 4
    assert quests.level_for_xp(1000) == 5
    assert quests.level_for_xp(6600) == 12
    info = quests.level_info(150)
    assert info["level"] == 2 and info["next_level_at"] == 300 and info["into_level"] == 50


# ── Old habits keep working ───────────────────────────────────────────────────
def test_existing_habit_defaults_to_manual_discipline(setup):
    _manual(setup, "Stretch")
    h = quests.find_habit("stretch")
    assert h["kind"] == "manual" and h["stat"] == "discipline" and h["xp"] == 10
    assert h["days"] == list(range(7))


def test_legacy_habits_endpoint_unchanged(client, setup):
    _manual(setup, "3L water")
    d = client.get("/habits").get_json()
    assert d["habits"][0] == {"name": "3L water", "done_today": False, "streak": 0}


# ── Auto rules ────────────────────────────────────────────────────────────────
def test_auto_habits_tick_from_logged_data(setup):
    quests.start_program()
    v = quests.today_view()
    by = {i["name"]: i for i in v["items"]}
    # Week 1 shows only the first three habits.
    assert set(by) == {"Train or rest as planned", "Hit protein", "Drink water"}
    assert by["Hit protein"]["status"] == "no_data"

    from nutrition import log_meal
    from water import add_water
    log_meal("paneer", calories=600, protein=500)          # way over any target
    add_water(5000)
    setup["workout_log"].docs["log"]["sessions"].append({"date": _iso(0), "day": "A"})
    v = quests.today_view()
    by = {i["name"]: i for i in v["items"]}
    assert all(i["status"] == "done" and i["source"] == "auto" for i in by.values())
    assert v["perfect"] and v["counted"]
    assert "of" in by["Hit protein"]["detail"]


def test_rest_day_counts_training_habit(setup):
    from agent_core import mark_rest_day
    quests.start_program()
    mark_rest_day()
    by = {i["name"]: i for i in quests.today_view()["items"]}
    assert by["Train or rest as planned"]["status"] == "done"
    assert by["Train or rest as planned"]["detail"] == "rest day"


def test_steps_and_sleep_from_watch(setup):
    from health import record_health
    setup["habits"].docs["Walk"] = {"_id": "Walk", "kind": "auto", "rule": "steps_at_least",
                                   "target": 8000, "stat": "recovery", "created": _iso(-1)}
    setup["habits"].docs["Sleep"] = {"_id": "Sleep", "kind": "auto", "rule": "sleep_at_least_hours",
                                    "target": 7, "stat": "recovery", "created": _iso(-1)}
    by = {i["name"]: i for i in quests.today_view()["items"]}
    assert by["Walk"]["status"] == "no_data"
    record_health({"steps": 9100, "sleep_hours": 6.5})
    by = {i["name"]: i for i in quests.today_view()["items"]}
    assert by["Walk"]["status"] == "done"
    assert by["Sleep"]["status"] == "open"


def test_manual_tick_overrides_missing_auto_data(setup):
    setup["habits"].docs["Walk"] = {"_id": "Walk", "kind": "auto", "rule": "steps_at_least",
                                   "created": _iso(-1)}
    ok, _ = quests.set_done("walk", True)
    assert ok
    item = quests.today_view()["items"][0]
    assert item["status"] == "done" and item["source"] == "manual"


# ── Settlement, streaks and XP ────────────────────────────────────────────────
def test_settlement_is_idempotent_and_builds_streak(setup):
    _since(setup, -5)
    _manual(setup, "Stretch")
    for n in (-3, -2, -1):
        _tick(setup, "Stretch", n)
    assert quests.ensure_settled() == 5
    assert quests.ensure_settled() == 0                  # second run writes nothing
    v = quests.today_view()
    assert v["streak"] == 3
    # 3 ticked days x (10 XP + 20 perfect-day XP)
    assert v["level"]["xp"] == 90


def test_missed_day_breaks_streak(setup):
    _since(setup, -4)
    _manual(setup, "Stretch")
    for n in (-4, -3, -1):
        _tick(setup, "Stretch", n)
    assert quests.today_view()["streak"] == 1


def test_streak_needs_seventy_percent_of_xp(setup):
    _since(setup, -1)
    _manual(setup, "Big", xp=30)
    _manual(setup, "Small", xp=10)
    _tick(setup, "Big", -1)                              # 30 of 40 = 75%
    v = quests.today_view()
    assert v["streak"] == 1
    doc = setup["habit_days"].docs[_iso(-1)]
    assert doc["counted"] and not doc["perfect"]


def test_late_tick_for_yesterday_resettles(setup):
    _since(setup, -2)
    _manual(setup, "Stretch")
    assert quests.today_view()["streak"] == 0
    ok, _ = quests.set_done("Stretch", True, "yesterday")
    assert ok
    assert quests.today_view()["streak"] == 1
    ok, msg = quests.set_done("Stretch", True, _iso(-3))
    assert not ok and "today or yesterday" in msg


def test_weigh_in_bonus_once_per_week(setup):
    monday = today() - timedelta(days=today().weekday() + 7)     # last week's Monday
    days_ago = (today() - monday).days
    _since(setup, -days_ago)
    mem = {"_id": "mem", "weight_log": [
        {"date": monday.isoformat(), "kg": 97},
        {"date": (monday + timedelta(days=2)).isoformat(), "kg": 96.8}]}
    setup["memory"].docs["mem"] = mem
    quests.ensure_settled()
    bonuses = [x for doc in setup["habit_days"].docs.values() for x in doc["xp"]
               if x["reason"] == "weigh_in"]
    assert len(bonuses) == 1


# ── 66-day program ────────────────────────────────────────────────────────────
def test_start_program_seeds_defaults_and_converts_log_meals(setup):
    setup["habits"].docs["Log meals"] = {"_id": "Log meals", "created": _iso(-40)}
    _tick(setup, "Log meals", 0)
    ok, msg = quests.start_program()
    assert ok and "Started" in msg
    names = {h["name"] for h in quests.active_habits()}
    assert {q["name"] for q in quests.DEFAULT_QUESTS} <= names
    lm = quests.find_habit("Log meals")
    assert lm["kind"] == "auto" and lm["rule"] == "meals_logged"
    assert lm["start_week"] == 1                     # already being done, so no ramp
    # The legacy streak still reads from habit_log.
    import bot
    rows = {r["name"]: r for r in bot._habit_rows()}
    assert rows["Log meals"]["done_today"]


def test_ramp_adds_habits_by_week(setup):
    assert quests.start_program(_iso(-7))[0]         # today is day 8, week 2
    names = {i["name"] for i in quests.today_view()["items"]}
    assert "Stay in calorie range" in names and "Log meals" in names
    assert "Walk" not in names                       # week 3


def test_program_day_and_end_date_skip_pauses(setup):
    quests.start_program(_iso(0))
    ok, _ = quests.add_pause(_iso(3), _iso(5))
    assert ok
    prog = quests.get_program()
    assert quests.program_day(today() + timedelta(days=6), prog) == 4
    end = quests.program_end_date(prog)
    assert (end - today()).days == 65 + 3


def test_milestone_and_graduation(setup):
    quests.start_program(_iso(-7))
    quests.ensure_settled()
    day7 = setup["habit_days"].docs[_iso(-1)]
    assert day7["program_day"] == 7 and day7["milestone"] == 7
    assert any(x["reason"] == "milestone" for x in day7["xp"])
    assert quests.graduation_summary() is None


def test_start_date_limits(setup):
    ok, msg = quests.start_program(_iso(-30))
    assert not ok and "within" in msg


# ── Pause mode ────────────────────────────────────────────────────────────────
def test_pause_freezes_streak_and_hides_habits(setup):
    _since(setup, -3)
    _manual(setup, "Stretch")
    _tick(setup, "Stretch", -3)
    _tick(setup, "Stretch", -2)
    # A pause written for yesterday (as if set before it started).
    setup["habit_program"].docs["program"]["pauses"] = [{"start": _iso(-1), "end": _iso(0)}]
    v = quests.today_view()
    assert v["paused"] and v["items"] == []
    assert v["streak"] == 2                          # paused day neither counts nor breaks
    assert quests.pending_manual_names() == []


def test_pause_validation(setup):
    assert not quests.add_pause(_iso(-1), _iso(2))[0]
    assert not quests.add_pause(_iso(5), _iso(2))[0]
    assert not quests.add_pause(_iso(1), _iso(30))[0]
    assert quests.add_pause(_iso(1), _iso(4))[0]
    assert not quests.add_pause(_iso(3), _iso(6))[0]         # overlaps
    ok, msg = quests.end_pause()
    assert ok and "Cancelled" in msg
    assert quests.get_program()["pauses"] == []


def test_paused_day_still_earns_xp_for_logged_training(setup):
    _since(setup, -1)
    setup["habits"].docs["Train"] = {"_id": "Train", "kind": "auto",
                                    "rule": "workout_logged_or_rest", "xp": 20,
                                    "stat": "strength", "created": _iso(-5)}
    setup["habit_program"].docs["program"]["pauses"] = [{"start": _iso(-1), "end": _iso(-1)}]
    setup["workout_log"].docs["log"]["sessions"].append({"date": _iso(-1), "day": "A"})
    quests.ensure_settled()
    doc = setup["habit_days"].docs[_iso(-1)]
    assert doc["paused"] and doc["possible"] == 0 and doc["xp_total"] == 20


# ── Hard mode ─────────────────────────────────────────────────────────────────
def test_hard_mode_penalty_floors_at_level_start(setup):
    _since(setup, -3)
    _manual(setup, "Stretch", xp=50)
    _tick(setup, "Stretch", -3)
    _tick(setup, "Stretch", -2)                      # 2 x (50 + 20) = 140 XP, level 2 (from 100)
    quests.set_hard_mode(True)
    v = quests.today_view()
    assert v["streak"] == 0
    assert v["level"]["xp"] == 100                   # lost 40, not 50: floor of level 2
    doc = setup["habit_days"].docs[_iso(-1)]
    assert doc["penalty"] == 40


def test_hard_mode_spends_shield_first(setup):
    _since(setup, -16)
    _manual(setup, "Stretch")
    for n in range(-16, -2):                          # 14 days in a row -> 1 shield
        _tick(setup, "Stretch", n)
    quests.set_hard_mode(True)
    quests.ensure_settled()
    missed = setup["habit_days"].docs[_iso(-2)]
    assert missed["shield_used"] == 1 and missed["penalty"] == 0
    assert missed["streak_after"] == 14
    second_miss = setup["habit_days"].docs[_iso(-1)]
    assert second_miss["penalty"] > 0 and second_miss["streak_after"] == 0


# ── Editing and stats ─────────────────────────────────────────────────────────
def test_save_and_archive_habit(setup):
    ok, name = quests.save_habit("Evening walk", stat="recovery", xp=12, days="weekdays")
    assert ok
    h = quests.find_habit("evening walk")
    assert h["stat"] == "recovery" and h["xp"] == 12 and h["days"] == [0, 1, 2, 3, 4]
    assert not quests.save_habit("Bad", stat="luck")[0]
    assert not quests.save_habit("Bad", xp=500)[0]
    assert quests.save_habit("Evening walk", target=20)[0]
    assert quests.find_habit("evening walk")["target"] == 20
    ok, _ = quests.archive_habit("evening walk")
    assert ok and quests.find_habit("evening walk") is None
    assert quests.find_habit("evening walk", include_archived=True)["status"] == "archived"


def test_stats_view_scores(setup):
    _since(setup, -2)
    _manual(setup, "Stretch", stat="recovery")
    _manual(setup, "No sweets", stat="discipline")
    _tick(setup, "Stretch", -2)
    _tick(setup, "Stretch", -1)
    s = quests.stats_view()
    scores = {x["stat"]: x["score"] for x in s["stats"]}
    # Recovery: 2 of 3 days (today still open); Discipline: 0 of 3.
    assert scores["recovery"] == 67 and scores["discipline"] == 0
    assert scores["fuel"] is None
    assert s["weakest_stat"] == "Discipline"
    cal = {c["name"]: c for c in s["calendars"]}
    assert len(cal["Stretch"]["days"]) == 30
    assert cal["Stretch"]["days"][-2]["status"] == "done"


def test_format_today_text(setup):
    quests.start_program()
    txt = quests.format_today()
    assert "Day 1 of 66" in txt and "Train or rest as planned" in txt


# ── Endpoints, coach tools and nudges ─────────────────────────────────────────
def test_quest_endpoints(client, setup):
    d = client.post("/quests/program", json={"action": "start"}).get_json()
    assert d["ok"] and d["quests"]["program"]["day"] == 1
    d = client.get("/quests").get_json()
    assert d["program"]["length"] == 66 and len(d["habits"]) == 10
    assert client.post("/quest_toggle", json={"name": "Drink water"}).get_json()["ok"]
    assert client.post("/quest_toggle", json={"name": "nope"}).status_code == 400
    d = client.post("/quests/program", json={"action": "pause",
                                             "start": _iso(2), "end": _iso(4)}).get_json()
    assert d["ok"] and d["quests"]["upcoming_pause"]["start"] == _iso(2)
    assert client.post("/quests/program", json={"action": "pause", "start": _iso(-2),
                                                "end": _iso(1)}).status_code == 400
    assert client.post("/quests/program", json={"action": "resume"}).get_json()["ok"]
    assert client.post("/quests/program", json={"action": "hard_mode", "on": True}).get_json()["quests"]["hard_mode"]
    assert client.post("/quests/habit", json={"name": "Read 10 pages", "stat": "discipline",
                                              "xp": 5}).get_json()["ok"]
    assert client.post("/quests/habit", json={"name": "Read 10 pages", "archive": True}).get_json()["ok"]
    s = client.get("/quests/stats").get_json()
    assert {x["stat"] for x in s["stats"]} == set(quests.STATS)
    dash = client.get("/dashboard").get_json()
    assert dash["quests"]["program"]["started"]


def test_coach_tools(setup):
    from write_tools import make_write_tools
    ctx: dict = {}
    t = make_write_tools(ctx)
    assert t["start_habit_program"]().startswith("SAVED")
    assert t["add_habit"]("Evening walk", stat="recovery", xp=10, days="weekdays").startswith("SAVED")
    assert "REJECTED" in t["add_habit"]("Bad", stat="luck")
    assert t["update_habit"]("walk", target=10000).startswith("SAVED")
    assert quests.find_habit("Walk")["target"] == 10000
    assert t["log_habit_done"]("mobility").startswith("SAVED")
    assert "Already" in t["log_habit_done"]("mobility")
    assert t["log_habit_done"]("mobility", undo=True).startswith("SAVED")
    assert t["log_habit_done"]("screens", day="yesterday").startswith("SAVED")
    assert t["pause_habits"](start=_iso(1), end=_iso(3)).startswith("SAVED")
    assert t["pause_habits"](resume=True).startswith("SAVED")
    assert t["set_hard_mode"](True).startswith("SAVED")
    assert t["archive_habit"]("evening walk").startswith("SAVED")
    import ask_core
    assert "Day 1 of 66" in ask_core.TOOL_IMPLS["query_habits_today"]()
    assert "Level 1" in ask_core.TOOL_IMPLS["query_habit_stats"]()


def test_evening_checkin_lists_only_open_manual_habits(setup):
    import reports
    quests.start_program(_iso(-7))                   # week 2
    setup["habits"].docs["Stretch"] = {"_id": "Stretch", "created": _iso(-1)}
    msg = reports.build_evening_checkin() or ""
    assert "Stretch" in msg
    assert "Hit protein" not in msg                  # auto habits aren't nagged about
    quests.set_done("Stretch", True)
    assert "Stretch" not in (reports.build_evening_checkin() or "")


def test_weekly_summary_includes_habits(setup):
    import reports
    _since(setup, -10)
    _manual(setup, "Stretch")
    for n in range(-10, 0):
        _tick(setup, "Stretch", n)
    data = reports.weekly_summary_data(week_offset=1)
    assert data["habits"]["xp"] > 0 and data["habits"]["perfect_days"] >= 1
