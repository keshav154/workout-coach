"""Daily spend-logging reminder: wording adapts, opens Money tab, schedulable."""
from datetime import datetime

from agent_core import _APP_TZ, today_iso


def test_reminder_when_nothing_logged(client, db, profile_doc, monkeypatch):
    import bot
    db["profile"].docs["user"] = dict(profile_doc)
    db["budget"].docs["monthly"] = {"_id": "monthly", "Food": 8000, "Travel": 2000}
    sent = []
    monkeypatch.setattr(bot, "notify", lambda m, **kw: sent.append((m, kw)) or True)
    r = client.get("/cron/spend").get_json()
    assert r["sent"] is True
    msg, kw = sent[0]
    assert msg.startswith("💸 Log today's spending") and "of Rs 10,000 budget" in msg
    assert kw["url"] == "/?tab=money&focus=expense" and kw["tag"] == "spend"
    assert client.get("/cron/spend").get_json()["skipped"]          # once a day


def test_reminder_when_some_spend_logged(db, profile_doc):
    from reports import build_spend_reminder
    db["profile"].docs["user"] = dict(profile_doc)
    db["expenses"].rows += [{"_id": "e1", "date": today_iso(), "amount": 250, "category": "Food"},
                            {"_id": "e2", "date": today_iso(), "amount": 120, "category": "Travel"}]
    msg = build_spend_reminder()
    assert msg.startswith("💸 Anything else") and "Rs 370 across 2 items" in msg


def test_reminder_can_be_turned_off_and_rescheduled(client, db, profile_doc):
    import scheduler
    db["profile"].docs["user"] = dict(profile_doc)
    at = lambda h, m: datetime(2026, 12, 21, h, m, tzinfo=_APP_TZ)
    names = lambda now: {s["name"] for s in scheduler.due_slots(now)}
    assert "spend" in names(at(20, 31))                               # default 20:30
    client.post("/settings", json={"spend_time": "19:45"})
    assert "spend" in names(at(19, 50))
    client.post("/settings", json={"spend_reminder": False})
    assert "spend" not in names(at(20, 31))
    from reports import build_spend_reminder
    assert build_spend_reminder() is None


def test_push_carries_money_deep_link(db, profile_doc, monkeypatch):
    import notifier
    import push
    db["profile"].docs["user"] = dict(profile_doc)
    push.save_subscription({"endpoint": "https://fcm.googleapis.com/fcm/send/z", "keys": {"p256dh": "k", "auth": "a"}},
                           "https://app.example")
    got = []
    monkeypatch.setattr(push, "send", lambda sub, origin, payload, **kw: got.append(payload) or True)
    monkeypatch.setattr(notifier, "TELEGRAM_BOT_TOKEN", "")
    monkeypatch.setattr(notifier, "TWILIO_ACCOUNT_SID", "")
    notifier.notify("💸 Log today's spending\nx", url="/?tab=money&focus=expense", tag="spend")
    assert got[0]["url"] == "/?tab=money&focus=expense" and got[0]["tag"] == "spend"
