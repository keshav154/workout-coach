"""Error tracking: ERROR logs and 500s are stored, grouped, and digested."""
import logging


def test_error_logs_are_grouped_and_reported(client, db, monkeypatch):
    import errors
    errors.install()
    log = logging.getLogger("x")
    log.error("Barcode lookup failed for 8901234567890")
    log.error("Barcode lookup failed for 8909999999999")      # same signature
    log.warning("not stored")
    rows = errors.recent()
    assert len(rows) == 1 and rows[0]["count"] == 2
    assert "Barcode lookup failed" in errors.daily_digest()
    status = client.get("/status").get_json()["status"]
    assert "Errors (last 24 h):" in status and "×2 Barcode lookup failed" in status


def test_unhandled_500_is_recorded(db):
    import bot
    import errors
    try:
        raise RuntimeError("kaboom")
    except RuntimeError as exc:
        with bot.flask_app.test_request_context("/stats"):
            resp, code = bot.on_500(exc)
    assert code == 500
    hit = [e for e in errors.recent() if "kaboom" in e["message"]]
    assert hit and "GET /stats" in hit[0]["message"]


def test_digest_sent_once_a_day(client, db, monkeypatch):
    import bot
    import errors
    import llm
    monkeypatch.setattr(llm, "chat", lambda *a, **k: "OK")
    errors.record("Recipe estimate failed: timeout", "recipes:42")
    sent = []
    monkeypatch.setattr(bot, "notify", lambda m, **kw: sent.append(m) or True)
    monkeypatch.setattr(bot, "run_checks", lambda: [])
    client.get("/cron/check"); client.get("/cron/check")
    digests = [m for m in sent if m.startswith("🐞")]
    assert len(digests) == 1 and "Recipe estimate failed" in digests[0]
