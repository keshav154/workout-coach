"""Video form check: frame validation, cue injection, deep reasoning."""

FRAME = "data:image/jpeg;base64," + "A" * 200


def test_form_check_sends_frames_with_cue(client, db, monkeypatch):
    import llm
    seen = {}

    def fake(frames, prompt, think=False, **kw):
        seen.update(n=len(frames), prompt=prompt, think=think)
        return "✅ Good: depth\n⚠️ Fix: knees cave (frame 5)\n📷 Confidence: medium"
    monkeypatch.setattr(llm, "vision_frames", fake)
    r = client.post("/form_check", json={"exercise": "Goblet Squat", "frames": [FRAME] * 8})
    assert r.status_code == 200 and "knees cave" in r.get_json()["text"]
    assert seen["n"] == 8 and seen["think"] is True
    assert "chest up" in seen["prompt"]                       # program form cue included


def test_form_check_validation(client, db):
    assert client.post("/form_check", json={"exercise": "", "frames": [FRAME] * 5}).status_code == 400
    assert client.post("/form_check", json={"exercise": "Squat", "frames": [FRAME] * 2}).status_code == 400
    bad = ["https://evil.example/x.jpg"] * 5
    assert client.post("/form_check", json={"exercise": "Squat", "frames": bad}).status_code == 400
    huge = ["data:image/jpeg;base64," + "A" * 500_000] * 4
    assert client.post("/form_check", json={"exercise": "Squat", "frames": huge}).status_code == 400


def test_vision_frames_builds_multi_image_message(monkeypatch):
    import llm
    from types import SimpleNamespace
    got = {}

    def create(model, **kw):
        got.update(kw)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="ok", tool_calls=None))])
    fake = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setattr(llm, "_client", fake)
    monkeypatch.setattr(llm, "_BRAIN_IS_VL", True)
    assert llm.vision_frames([FRAME] * 3, "review") == "ok"
    parts = got["messages"][0]["content"]
    assert sum(1 for p in parts if p["type"] == "image_url") == 3
    assert got["timeout"] == llm.LLM_THINK_TIMEOUT
