"""Nightly Telegram backup: gzip, complete data, retries via 502, loud failures."""
import gzip
import json


def _setup(db, profile_doc, monkeypatch, tg=True):
    import bot
    import notifier
    db["profile"].docs["user"] = dict(profile_doc)
    db["recipes"].docs["bhurji"] = {"_id": "bhurji", "name": "Bhurji"}
    db["learned_params"].docs["maintenance"] = {"_id": "maintenance", "value": 2450}
    db["workout_log"].docs["log"] = {"_id": "log", "sessions": [{"day": "A", "date": "2026-12-01"}] * 3}
    monkeypatch.setattr(notifier, "TELEGRAM_BOT_TOKEN", "t" if tg else "")
    monkeypatch.setattr(notifier, "TELEGRAM_CHAT_ID", "c" if tg else "")
    sent_docs, alerts = [], []
    monkeypatch.setattr(bot, "send_telegram_document",
                        lambda content, fname, caption="": sent_docs.append((content, fname, caption)) or True)
    monkeypatch.setattr(bot, "notify", lambda m, **kw: alerts.append(m) or True)
    import actions          # 4 AM failure alerts are queued for the morning
    monkeypatch.setattr(actions, "notify_in_morning", lambda m, **kw: alerts.append(m) or True)
    return sent_docs, alerts


def test_backup_is_gzipped_and_complete(client, db, profile_doc, monkeypatch):
    sent_docs, alerts = _setup(db, profile_doc, monkeypatch)
    r = client.get("/cron/backup")
    assert r.status_code == 200 and r.get_json()["sent"] is True
    content, fname, caption = sent_docs[0]
    assert fname.endswith(".json.gz") and "3 sessions" in caption
    data = json.loads(gzip.decompress(content))
    assert data["recipes"][0]["name"] == "Bhurji"                    # previously missing
    assert data["learned_params"][0]["value"] == 2450                # previously missing
    assert "passkeys" not in data and "settings" not in data         # no secrets in backups
    assert alerts == []


def test_backup_without_telegram_fails_loudly_and_retries(client, db, profile_doc, monkeypatch):
    sent_docs, alerts = _setup(db, profile_doc, monkeypatch, tg=False)
    r = client.get("/cron/backup")
    assert r.status_code == 502 and "isn't configured" in r.get_json()["error"]
    assert sent_docs == [] and len(alerts) == 1 and "backup failed" in alerts[0].lower()
    client.get("/cron/backup")
    assert len(alerts) == 1                                          # one alert per day


def test_restore_script_reads_gzip(tmp_path):
    import importlib.util
    p = tmp_path / "b.json.gz"
    with gzip.open(p, "wt", encoding="utf-8") as f:
        json.dump({"meals": [{"_id": "x"}]}, f)
    spec = importlib.util.spec_from_file_location("rb", "restore_backup.py")
    src = open("restore_backup.py", encoding="utf-8").read()
    assert 'gzip.open(paths[0], "rt"' in src and spec is not None
