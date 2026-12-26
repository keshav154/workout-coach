"""Photo retention keeps the 'before' photo; DB storage is monitored."""

from datetime import timedelta

import agent_core


def _ph(i, days_ago):
    return {"_id": f"p{i}", "date": (agent_core.today() - timedelta(days=days_ago)).isoformat()}


def test_first_photo_is_never_pruned_and_old_ones_thin_monthly():
    import bot
    # one photo a week for ~2 years (105 photos)
    docs = [_ph(i, 7 * (104 - i)) for i in range(105)]
    drop = set(bot.photos_to_prune(docs))
    kept = [d for d in docs if d["_id"] not in drop]
    assert "p0" not in drop                                   # day-1 photo survives
    recent = [d for d in docs if d["date"] >= (agent_core.today() - timedelta(days=90)).isoformat()]
    assert all(d["_id"] not in drop for d in recent)          # last 90 days untouched
    old_months = [d["date"][:7] for d in kept if d not in recent and d["_id"] != "p0"]
    assert len(old_months) == len(set(old_months))            # <= 1 per month when older
    assert len(kept) <= bot.PHOTO_MAX


def test_hard_cap_still_keeps_first_photo(monkeypatch):
    import bot
    monkeypatch.setattr(bot, "PHOTO_MAX", 5)
    docs = [_ph(i, 20 - i) for i in range(20)]                # all recent
    drop = set(bot.photos_to_prune(docs))
    assert "p0" not in drop and len(docs) - len(drop) == 5
    assert "p19" not in drop                                  # newest kept


def test_storage_alert_weekly(monkeypatch, db):
    import monitor
    monkeypatch.setattr(monitor, "db_usage",
                        lambda: {"used_mb": 430.0, "limit_mb": 512, "pct": 84, "warn": True})
    msg = monitor.storage_alert()
    assert msg and "84% full" in msg
    assert monitor.storage_alert() is None                    # once a week
    monkeypatch.setattr(monitor, "db_usage",
                        lambda: {"used_mb": 40.0, "limit_mb": 512, "pct": 8, "warn": False})
    db["system"].docs.clear()
    assert monitor.storage_alert() is None
