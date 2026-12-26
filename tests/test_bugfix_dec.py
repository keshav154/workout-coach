"""Regression tests: coach pushes never dropped while the app is open,
small-hours alerts deferred to morning, oversized backups still sent."""

from datetime import datetime


def test_sw_only_skips_rest_timer_when_visible(client):
    js = client.get("/sw.js").get_data(as_text=True)
    assert "(d.tag || 'rest-timer') === 'rest-timer' && cs.some" in js


def test_night_alert_queued_for_morning(db, profile_doc, monkeypatch):
    import actions
    import notifier
    from agent_core import _APP_TZ
    db["profile"].docs["user"] = dict(profile_doc, morning_time="07:00")
    sent = []
    monkeypatch.setattr(notifier, "notify", lambda m, **kw: sent.append(m) or True)

    class _DT(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 26, 4, 15, tzinfo=_APP_TZ)
    import datetime as dtmod
    monkeypatch.setattr(dtmod, "datetime", _DT)
    assert actions.notify_in_morning("backup failed") is True
    assert sent == []                                   # nothing at 4:15 AM
    q = db["snoozes"].rows[-1]
    assert q["text"] == "backup failed"
    at = datetime.fromtimestamp(q["send_at"], _APP_TZ)
    assert (at.hour, at.minute) == (7, 0)
    # Delivered by the scheduler tick once morning arrives
    assert actions.send_due_snoozes(now=q["send_at"] + 1) == 1 and sent == ["backup failed"]


def test_backup_drops_photos_when_too_big(client, db, monkeypatch):
    import bot
    import notifier
    monkeypatch.setattr(notifier, "TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setattr(notifier, "TELEGRAM_CHAT_ID", "c")
    monkeypatch.setattr(bot, "TELEGRAM_MAX_BYTES", 2000)
    import os
    db["photos"].rows = [{"_id": f"p{i}", "date": "2026-12-01",
                          "b64": os.urandom(3000).hex()} for i in range(3)]
    got = {}

    def fake_send(data, fname, caption=""):
        got["size"], got["caption"] = len(data), caption
        return True
    monkeypatch.setattr(bot, "send_telegram_document", fake_send)
    r = client.get("/cron/backup?force=1").get_json()
    assert r["sent"] is True
    assert got["size"] < 2000 and "photos left out" in got["caption"]


def test_spend_days_backed_up():
    import trust
    assert "spend_days" in trust.BACKUP_COLLECTIONS
