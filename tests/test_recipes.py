"""Saved recipes: DB for counted items, LLM for weighed ones; one-tap logging."""
import json


def test_calculate_mixes_db_and_estimates(client, db, profile_doc, monkeypatch):
    import llm
    db["profile"].docs["user"] = dict(profile_doc)
    calls = []

    def fake_chat(msgs, **kw):
        calls.append(msgs[-1]["content"])
        return json.dumps([{"line": "200g paneer", "calories": 530, "protein_g": 36, "carbs_g": 6, "fat_g": 40},
                           {"line": "1 tbsp ghee", "calories": 120, "protein_g": 0, "carbs_g": 0, "fat_g": 14}])
    monkeypatch.setattr(llm, "chat", fake_chat)
    r = client.post("/recipes/calculate", json={"ingredients": "2 roti\n200g paneer\n1 tbsp ghee"}).get_json()
    src = {l["line"]: l["source"] for l in r["lines"]}
    assert src == {"2 roti": "db", "200g paneer": "estimate", "1 tbsp ghee": "estimate"}
    assert "2 roti" not in calls[0]                     # DB items aren't sent to the LLM
    assert r["totals"]["calories"] > 650 and r["unknown"] == []


def test_save_log_and_food_cache(client, db, profile_doc):
    from agent_core import today_iso
    from foods import lookup_foods
    db["profile"].docs["user"] = dict(profile_doc)
    r = client.post("/recipes/save", json={"name": "Paneer Bhurji", "ingredients": "x", "servings": 4,
                                           "totals": {"calories": 1600, "protein_g": 100, "carbs_g": 40, "fat_g": 110}})
    assert r.status_code == 200
    rid = r.get_json()["recipe"]["id"]
    assert client.get("/recipes").get_json()["recipes"][0]["per_serving"]["calories"] == 400
    r = client.post("/recipes/log", json={"id": rid, "servings": 1.5}).get_json()
    assert r["ok"] and r["totals"]["calories"] == 600
    meal = db["meals"].rows[-1]
    assert meal["description"] == "Paneer Bhurji ×1.5" and meal["date"] == today_iso()
    # Chat logging now knows the recipe too.
    assert lookup_foods("paneer bhurji")["totals"]["calories"] == 400
    assert client.post("/recipes/delete", json={"id": rid}).get_json()["ok"] is True
    assert client.get("/recipes").get_json()["recipes"] == []


def test_save_validation(client, db):
    bad = [{"name": "", "servings": 1, "totals": {"calories": 100}},
           {"name": "x", "servings": 0, "totals": {"calories": 100}},
           {"name": "x", "servings": 2, "totals": {"calories": 0}}]
    for b in bad:
        assert client.post("/recipes/save", json=b).status_code == 400
