"""Built-in scheduler: fires due slots once, in local time, with catch-up."""
from datetime import datetime

import scheduler
from agent_core import _APP_TZ


def _at(h, m, day=21):          # 2026-12-21 is a Monday
    return datetime(2026, 12, day, h, m, tzinfo=_APP_TZ)


def test_due_slots_respect_time_catchup_and_weekday(db, profile_doc):
    db["profile"].docs["user"] = dict(profile_doc)
    names = lambda now: {s["name"] for s in scheduler.due_slots(now)}
    assert "daily" not in names(_at(6, 59))
    assert "daily" in names(_at(7, 0)) and "daily" in names(_at(9, 30))     # catch-up window
    assert "daily" not in names(_at(10, 1))                                  # > 3 h late: skip
    assert "weekly" not in names(_at(20, 5))                                 # Monday
    assert "weekly" in names(_at(20, 5, day=27))                             # Sunday


def test_custom_times_from_settings(client, db, profile_doc):
    db["profile"].docs["user"] = dict(profile_doc)
    assert client.post("/settings", json={"morning_time": "06:15", "evening_time": "22:30"}).status_code == 200
    names = lambda now: {s["name"] for s in scheduler.due_slots(now)}
    assert "daily" in names(_at(6, 20)) and "evening" not in names(_at(21, 0))
    assert "evening" in names(_at(22, 31))
    assert client.post("/settings", json={"morning_time": "7am"}).status_code == 400


def test_run_due_calls_cron_once_and_marks_slot(client, db, profile_doc, monkeypatch):
    import bot
    db["profile"].docs["user"] = dict(profile_doc)
    sent = []
    monkeypatch.setattr(bot, "notify", lambda m, **kw: sent.append(m) or True)
    monkeypatch.setattr(bot, "CRON_SECRET", "s3cret")
    monkeypatch.setenv("CRON_SECRET", "s3cret")
    ran = scheduler.run_due(bot.flask_app, _at(12, 31))
    assert ran == ["check-am"]                       # earlier slots are > 3 h old by 12:31
    assert scheduler.run_due(bot.flask_app, _at(12, 40)) == []          # not again today
    assert db["scheduler_runs"].find_one({"_id": "2026-12-21:check-am"})["status"] == 200


def test_failed_slot_retries_later(client, db, profile_doc, monkeypatch):
    import bot
    db["profile"].docs["user"] = dict(profile_doc)
    monkeypatch.setattr(scheduler, "_failed_at", {})
    monkeypatch.setattr(bot, "run_checks", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    monkeypatch.setattr(bot, "alert_admin", lambda *a, **k: None)
    assert scheduler.run_due(bot.flask_app, _at(12, 31)) == []         # 500 -> not marked
    assert not db["scheduler_runs"].find_one({"_id": "2026-12-21:check-am"})
    assert scheduler.run_due(bot.flask_app, _at(12, 32)) == []         # backoff window


def test_lease_blocks_second_process(db, monkeypatch):
    import time
    db["settings"].docs["scheduler_lease"] = {"_id": "scheduler_lease", "owner": "other", "ts": time.time()}
    assert scheduler._have_lease() is False
    db["settings"].docs["scheduler_lease"]["ts"] = time.time() - 999        # stale lease
    assert scheduler._have_lease() is True


def test_disabled_by_env(monkeypatch):
    monkeypatch.setenv("BUILTIN_SCHEDULER", "0")
    assert scheduler.enabled() is False
