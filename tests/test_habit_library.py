"""The prebuilt habit library: browsing, adding, and how added habits behave."""

from datetime import timedelta

import pytest

import quests
from agent_core import today


@pytest.fixture
def setup(db, profile_doc):
    db["profile"].docs["user"] = dict(profile_doc)
    db["workout_log"].docs["log"] = {"_id": "log", "sessions": []}
    return db


def test_library_is_well_formed():
    ids = [h["id"] for h in quests.HABIT_LIBRARY]
    assert len(ids) == len(set(ids)), "library ids must be unique"
    names = [h["name"].lower() for h in quests.HABIT_LIBRARY]
    assert len(names) == len(set(names)), "library names must be unique"
    cats = {k for k, _ in quests.LIBRARY_CATEGORIES}
    default_names = {q["name"].lower() for q in quests.DEFAULT_QUESTS}
    for h in quests.HABIT_LIBRARY:
        assert h["category"] in cats and h["stat"] in quests.STATS
        assert 1 <= h["xp"] <= 50 and h["about"]
        assert h.get("rule") is None or h["rule"] in quests.RULES
        assert len(h["name"]) <= 40
        assert h["name"].lower() not in default_names
    for key in cats:
        assert sum(1 for h in quests.HABIT_LIBRARY if h["category"] == key) >= 5


def test_library_view_marks_added(setup):
    v = quests.library_view()
    assert [c["key"] for c in v["categories"]] == [k for k, _ in quests.LIBRARY_CATEGORIES]
    assert not any(h["added"] for c in v["categories"] for h in c["habits"])
    added, problems = quests.add_from_library(["read-10", "no caffeine after 4"])
    assert added == ["Read 10 pages", "No caffeine after 4 PM"] and problems == []
    flags = {h["id"]: h["added"] for c in quests.library_view()["categories"] for h in c["habits"]}
    assert flags["read-10"] and flags["no-caffeine-4pm"] and not flags["make-bed"]


def test_added_library_habit_is_due_today_even_in_week_one(setup):
    quests.start_program()
    quests.add_from_library(["read-10"])
    h = quests.find_habit("Read 10 pages")
    assert h["stat"] == "mind" and h["kind"] == "manual" and h["start_week"] == 1
    names = {i["name"] for i in quests.today_view()["items"]}
    assert "Read 10 pages" in names


def test_auto_library_habit_ticks_from_watch(setup):
    from health import record_health
    quests.add_from_library(["steps-10k"])
    record_health({"steps": 10400})
    item = next(i for i in quests.today_view()["items"] if i["name"] == "10,000 steps")
    assert item["status"] == "done" and item["source"] == "auto"


def test_add_rejects_unknown_and_duplicates(setup):
    added, problems = quests.add_from_library(["read-10", "read-10", "juggling"])
    assert added == ["Read 10 pages"]
    assert any("already tracked" in p for p in problems)
    assert any("isn't in the habit library" in p for p in problems)


def test_archived_library_habit_can_come_back(setup):
    quests.add_from_library(["make-bed"])
    quests.archive_habit("make the bed")
    assert quests.find_habit("Make the bed") is None
    added, _ = quests.add_from_library(["make-bed"])
    assert added == ["Make the bed"]
    assert quests.find_habit("Make the bed")["status"] == "active"


def test_mind_stat_scores(setup):
    setup["habit_program"].docs["program"] = {"_id": "program",
                                             "since": (today() - timedelta(days=1)).isoformat()}
    quests.add_from_library(["read-10"])
    setup["habits"].docs["Read 10 pages"]["created"] = (today() - timedelta(days=1)).isoformat()
    setup["habit_log"].insert_one({"date": (today() - timedelta(days=1)).isoformat(),
                                   "name": "Read 10 pages"})
    scores = {x["stat"]: x["score"] for x in quests.stats_view()["stats"]}
    assert scores["mind"] == 50                      # yesterday done, today still open


def test_library_endpoint(client, setup):
    d = client.get("/quests/library").get_json()
    assert len(d["categories"]) == 5
    d = client.post("/quests/library", json={"ids": ["gratitude", "cold-finish"]}).get_json()
    assert d["ok"] and d["added"] == ["Note one thing you're grateful for", "Finish the shower cold"]
    assert client.post("/quests/library", json={"ids": ["gratitude"]}).status_code == 400
    assert client.post("/quests/library", json={"ids": "gratitude"}).status_code == 400


def test_library_coach_tools(setup):
    import ask_core
    from write_tools import make_write_tools
    text = ask_core.TOOL_IMPLS["browse_habit_library"]()
    assert "Sleep and recovery:" in text and "Read 10 pages" in text
    t = make_write_tools({})
    assert t["add_library_habits"](["read 10 pages", "make the bed"]).startswith("SAVED")
    assert "already tracked" in t["add_library_habits"](["read 10 pages", "plan tomorrow"])
    assert t["add_library_habits"](["juggling"]).startswith("REJECTED")
    assert "[already tracked]" in ask_core.TOOL_IMPLS["browse_habit_library"]()
