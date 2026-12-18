"""Notification buttons: signed tokens, per-kind actions, snooze, quiet days."""
import time


def test_payload_carries_buttons_and_token(db, profile_doc, monkeypatch):
    import notifier
    import push
    db["profile"].docs["user"] = dict(profile_doc)
    push.save_subscription({"endpoint": "https://fcm.googleapis.com/fcm/send/q", "keys": {"p256dh": "k", "auth": "a"}},
                           "https://app.example")
    got = []
    monkeypatch.setattr(push, "send", lambda sub, origin, payload, **kw: got.append(payload) or True)
    monkeypatch.setattr(notifier, "TELEGRAM_BOT_TOKEN", "")
    monkeypatch.setattr(notifier, "TWILIO_ACCOUNT_SID", "")
    notifier.notify("💸 Log today's spending\nx", url="/?tab=money", kind="spend")
    p = got[0]
    assert [a["action"] for a in p["actions"]] == ["nospend", "open"] and p["act_token"]


def test_nospend_button_silences_todays_reminder(client, db, profile_doc, monkeypatch):
    import actions
    import bot
    db["profile"].docs["user"] = dict(profile_doc)
    tok = actions.extras("spend")["act_token"]
    r = client.post("/notify/action", json={"token": tok, "action": "nospend"})   # no password needed
    assert r.status_code == 200 and r.get_json()["ok"]
    sent = []
    monkeypatch.setattr(bot, "notify", lambda m, **kw: sent.append(m) or True)
    assert client.get("/cron/spend").get_json()["skipped"] and sent == []


def test_tokens_are_scoped_and_unforgeable(client, db, profile_doc):
    import actions
    db["profile"].docs["user"] = dict(profile_doc)
    tok = actions.extras("spend")["act_token"]
    assert client.post("/notify/action", json={"token": tok, "action": "good"}).status_code == 400   # wrong kind
    assert client.post("/notify/action", json={"token": tok + "x", "action": "nospend"}).status_code == 400
    assert client.post("/notify/action", json={"token": "", "action": "nospend"}).status_code == 400


def test_morning_buttons_record_checkin(client, db, profile_doc):
    import actions
    from checkin import get_checkin
    db["profile"].docs["user"] = dict(profile_doc)
    tok = actions.extras("daily")["act_token"]
    assert client.post("/notify/action", json={"token": tok, "action": "tired"}).get_json()["ok"]
    c = get_checkin()
    assert c["energy"] == 4 and c["soreness"] == 7


def test_snooze_resends_after_an_hour(client, db, profile_doc, monkeypatch):
    import actions
    import notifier
    db["profile"].docs["user"] = dict(profile_doc)
    tok = actions.extras("evening", "🌙 Evening check-in\nlog dinner", "/?tab=chat")["act_token"]
    assert client.post("/notify/action", json={"token": tok, "action": "snooze"}).get_json()["ok"]
    sent = []
    monkeypatch.setattr(notifier, "notify", lambda m, **kw: sent.append((m, kw)) or True)
    assert actions.send_due_snoozes() == 0                         # not yet
    assert actions.send_due_snoozes(time.time() + 3601) == 1
    assert sent[0][0].startswith("🌙 Evening check-in") and sent[0][1]["kind"] == "evening"
    assert actions.send_due_snoozes(time.time() + 7200) == 0       # only once


def test_quiet_days_skip_reminders(client, db, profile_doc, monkeypatch):
    import bot
    from agent_core import today
    db["profile"].docs["user"] = dict(profile_doc)
    client.post("/settings", json={"quiet_days": [today().weekday()]})
    sent = []
    monkeypatch.setattr(bot, "notify", lambda m, **kw: sent.append(m) or True)
    assert client.get("/cron/daily").get_json().get("skipped") == "quiet day"
    client.get("/cron/spend"); client.get("/cron/evening")
    assert sent == []
    assert client.post("/settings", json={"quiet_days": [9]}).status_code == 400
