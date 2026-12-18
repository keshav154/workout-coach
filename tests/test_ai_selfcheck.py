"""Daily AI self-check: alert once per day when the model stops answering."""


def test_selfcheck_alerts_once_per_day(client, db, monkeypatch):
    import bot
    import llm

    def dead(*a, **k):
        raise RuntimeError("Error code: 404 - model_not_found")
    monkeypatch.setattr(llm, "chat", dead)
    sent = []
    monkeypatch.setattr(bot, "notify", lambda m, **kw: sent.append(m) or True)
    monkeypatch.setattr(bot, "run_checks", lambda: [])
    r = client.get("/cron/check").get_json()
    assert r["ai_ok"] is False
    assert len(sent) == 1 and "AI coach is down" in sent[0] and "model_not_found" in sent[0]
    client.get("/cron/check")
    assert len(sent) == 1                                   # not repeated the same day


def test_selfcheck_healthy_is_silent(client, db, monkeypatch):
    import bot
    import llm
    monkeypatch.setattr(llm, "chat", lambda *a, **k: "OK")
    sent = []
    monkeypatch.setattr(bot, "notify", lambda m, **kw: sent.append(m) or True)
    monkeypatch.setattr(bot, "run_checks", lambda: [])
    assert client.get("/cron/check").get_json()["ai_ok"] is True
    assert sent == []
