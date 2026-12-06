"""Barcode lookup via Open Food Facts (mocked), caching, manual entry, logging."""


class _Resp:
    def __init__(self, status_code, data):
        self.status_code, self._d = status_code, data

    def json(self):
        return self._d


def test_lookup_caches_and_logs(client, db, profile_doc, monkeypatch):
    import barcode
    db["profile"].docs["user"] = dict(profile_doc)
    calls = []

    def fake_get(url, params=None, headers=None, timeout=None):
        calls.append((url, headers))
        return _Resp(200, {"status": 1, "product": {"product_name": "Whey Protein", "brands": "MuscleCo, X",
                     "serving_quantity": 33, "nutriments": {"energy-kcal_100g": 400, "proteins_100g": 75,
                     "carbohydrates_100g": 10, "fat_100g": 6}}})
    monkeypatch.setattr(barcode.requests, "get", fake_get)
    r = client.get("/barcode/8901234567890").get_json()
    assert r["name"] == "MuscleCo Whey Protein" and r["serving_g"] == 33
    assert "@" not in calls[0][1]["User-Agent"]               # no personal info sent
    client.get("/barcode/8901234567890")
    assert len(calls) == 1                                     # cached after first hit
    r = client.post("/barcode/log", json={"code": "8901234567890", "grams": 33}).get_json()
    assert r["ok"] and db["meals"].rows[-1]["calories"] == 132
    assert db["meals"].rows[-1]["protein_g"] == 24.8


def test_not_found_then_manual_entry(client, db, monkeypatch):
    import barcode
    monkeypatch.setattr(barcode.requests, "get", lambda *a, **k: _Resp(200, {"status": 0}))
    r = client.get("/barcode/89012345")
    assert r.status_code == 404 and r.get_json()["not_found"] is True
    r = client.post("/barcode/save", json={"code": "89012345", "name": "Local namkeen",
                                           "per100": {"calories": 520, "protein_g": 12, "carbs_g": 50, "fat_g": 30}})
    assert r.status_code == 200
    assert client.get("/barcode/89012345").get_json()["source"] == "manual"


def test_kj_only_products_and_validation(client, db, monkeypatch):
    import barcode
    monkeypatch.setattr(barcode.requests, "get", lambda *a, **k: _Resp(200, {"status": 1, "product": {
        "product_name": "Oats", "nutriments": {"energy_100g": 1600, "proteins_100g": 13}}}))
    assert round(client.get("/barcode/12345678").get_json()["per100"]["calories"]) == 382
    assert client.get("/barcode/12ab").status_code == 400
    assert client.post("/barcode/log", json={"code": "12345678", "grams": 0}).status_code == 400
