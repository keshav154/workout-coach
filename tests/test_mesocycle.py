"""Periodization: training-week counting, phase, volume ramp, deload week,
and the block actually driving the workout screen."""

from datetime import timedelta

import mesocycle
from agent_core import today


def _monday():
    t = today()
    return t - timedelta(days=t.weekday())


def _log_weeks(n, skip=()):
    """One session in each of the `n` previous calendar weeks (oldest first),
    except week offsets in `skip` (1 = last week)."""
    sessions = []
    for wk in range(n, 0, -1):
        if wk in skip:
            continue
        d = (_monday() - timedelta(weeks=wk) + timedelta(days=1)).isoformat()
        sessions.append({"day": "A", "date": d,
                         "exercises": [{"name": "Row", "weight": 18, "reps_done": 10}]})
    return {"_id": "log", "sessions": sessions}


def test_no_history_is_base_week(db):
    db["workout_log"].docs["log"] = {"_id": "log", "sessions": []}
    m = mesocycle.mesocycle_status()
    assert m["week"] == 1 and m["phase"] == "base" and m["extra_sets"] == 0


def test_accumulation_ramps_sets(db):
    db["workout_log"].docs["log"] = _log_weeks(2)         # week 3 of block
    m = mesocycle.mesocycle_status()
    assert m["week"] == 3 and m["phase"] == "accumulation"
    assert m["extra_sets"] == 2


def test_deload_on_last_week(db):
    db["workout_log"].docs["log"] = _log_weeks(4)         # default 5-week block -> week 5
    m = mesocycle.mesocycle_status()
    assert m["is_deload_week"] is True and m["phase"] == "deload"
    assert m["extra_sets"] == 0 and m["weeks_to_deload"] == 0


def test_cycle_wraps_after_block(db):
    db["workout_log"].docs["log"] = _log_weeks(5)         # week 6 -> wraps to week 1
    m = mesocycle.mesocycle_status()
    assert m["week"] == 1 and m["phase"] == "base"


def test_untrained_week_does_not_advance_block(db):
    # 4 weeks back, but one of them skipped -> only 3 training weeks -> week 4
    db["workout_log"].docs["log"] = _log_weeks(4, skip=(2,))
    m = mesocycle.mesocycle_status()
    assert m["week"] == 4 and not m["is_deload_week"]


def test_long_break_restarts_block(db):
    # Trained for 3 weeks, then 3 weeks off -> back at base, not mid-block
    log = _log_weeks(6, skip=(1, 2, 3))
    db["workout_log"].docs["log"] = log
    assert mesocycle.mesocycle_status()["week"] == 1
    # ...and the first week back after the break counts from there
    log["sessions"].append({"day": "A", "date": today().isoformat(), "exercises": []})
    assert mesocycle.mesocycle_status()["week"] == 1


def test_extra_sets_capped(db):
    import learned_params as lp
    lp.set_param("mesocycle_weeks", 8, "long block")
    db["workout_log"].docs["log"] = _log_weeks(6)         # week 7 of 8
    m = mesocycle.mesocycle_status()
    assert m["extra_sets"] == mesocycle.MAX_EXTRA_SETS


def test_learned_block_length_respected(db):
    import learned_params as lp
    lp.set_param("mesocycle_weeks", 4, "shorter")
    db["workout_log"].docs["log"] = _log_weeks(3)         # week 4 of 4 -> deload
    assert mesocycle.mesocycle_status()["is_deload_week"] is True


def test_block_string_warns_before_deload(db):
    db["workout_log"].docs["log"] = _log_weeks(3)         # week 4 of 5 -> deload next
    assert "deload comes next week" in mesocycle.format_mesocycle_block()


def test_apply_block_sets_targets_main_compounds_only():
    exs = [{"name": "Goblet Squat", "sets": 3}, {"name": "Lateral Raise", "sets": 3},
           {"name": "Dumbbell Bench Press", "sets": 4}, {"name": "Dumbbell Row", "sets": 3},
           {"name": "Plank", "scheme": "3x45s"}]
    # squat & bench get it (bench capped at 5 total); row is the 3rd compound
    assert mesocycle.apply_block_sets(exs, 2) == [2, 0, 1, 0, 0]
    assert mesocycle.apply_block_sets(exs, 0) == [0, 0, 0, 0, 0]


def test_endpoint(client, db):
    db["workout_log"].docs["log"] = _log_weeks(1)
    r = client.get("/mesocycle").get_json()
    assert r["week"] == 2 and "focus" in r


def test_workout_screen_follows_block(client, db, profile_doc):
    db["profile"].docs["user"] = dict(profile_doc)
    db["workout_log"].docs["log"] = _log_weeks(2)         # week 3: +2 sets on main lifts
    d = client.get("/today_program").get_json()
    assert d["block"]["week"] == 3 and d["deload"] is False
    extra = [e["block_extra_sets"] for e in d["exercises"]]
    assert sum(1 for x in extra if x) >= 1
    for e in d["exercises"]:
        assert e["sets"] <= max(mesocycle.MAX_TOTAL_SETS, e["sets"] - e["block_extra_sets"])

    db["workout_log"].docs["log"] = _log_weeks(4)         # deload week: whole week, lighter
    d = client.get("/today_program").get_json()
    assert d["deload"] is True and all(e["block_extra_sets"] == 0 for e in d["exercises"])
