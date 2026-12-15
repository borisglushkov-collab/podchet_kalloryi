"""Pet API tests. FatSecret is mocked; these tests must not write the user's diary."""

from __future__ import annotations

from datetime import date

import pytest
import requests
from fastapi.testclient import TestClient
from fatsecret.errors import ParameterError, PremierRequiredError

import health_day_store
import pet_router
from main import app
from pet_food_journal import journal

client = TestClient(app)

DAY = "2026-12-15"
FOOD = {
    "name": "Творог",
    "grams": 150,
    "kcal": 180,
    "protein": 28,
    "fat": 5,
    "carbs": 6,
    "meal": "lunch",
    "date": DAY,
}


class _ProfileFoods:
    def __init__(self, fail: BaseException | None = None) -> None:
        self.fail = fail
        self.calls: list[dict] = []

    def create_v2(self, **kwargs):
        self.calls.append(kwargs)
        if self.fail:
            raise self.fail
        return {"value": "111"}


class _Foods:
    def __init__(self) -> None:
        self.got = None

    def create_v2(self, **kwargs):
        raise AssertionError("profile_foods.create_v2 is the food.create.v2 wrapper")

    def get_v2(self, food_id=None, **kwargs):
        self.got = food_id
        return {
            "servings": {
                "serving": [
                    {"serving_id": 999, "metric_serving_amount": 100, "metric_serving_unit": "g"},
                    {"serving_id": 222, "metric_serving_amount": 150, "metric_serving_unit": "g"},
                ]
            }
        }


class _Diary:
    def __init__(self) -> None:
        self.created: list[dict] = []
        self.deleted: list = []

    def entry_create_v1(self, **kwargs):
        self.created.append(kwargs)
        return [{"food_entry_id": 333}]

    def entry_delete_v1(self, food_entry_id=None, **kwargs):
        self.deleted.append(food_entry_id)
        return True


class FakeFatSecret:
    def __init__(self, fail: BaseException | None = None) -> None:
        self.profile_foods = _ProfileFoods(fail)
        self.foods = _Foods()
        self.diary = _Diary()


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    store = health_day_store.day_store
    previous_days = store.path
    previous_journal = journal.path
    store.path = tmp_path / "health_days.json"
    store.reset()
    journal.use_path(tmp_path / "pet_food_journal.json")
    monkeypatch.setattr("fatsecret_client.load_tokens", lambda: None)

    async def _no_collect(_target):
        return None

    monkeypatch.setattr(pet_router, "collect_after_fatsecret_write", _no_collect)

    class _Boom:
        def __init__(self, *args, **kwargs):
            raise AssertionError("live FatSecret client is not allowed in tests")

    monkeypatch.setattr("fatsecret.Fatsecret", _Boom)
    yield
    store.path = previous_days
    store._days = {}
    store._load()
    journal.use_path(previous_journal)


def _log(payload: dict, **kwargs):
    return client.post("/api/pet/food/log", json=payload, **kwargs)


def test_pet_health_version_and_open_when_token_unset():
    response = client.get("/api/pet/health")
    assert response.status_code == 200
    body = response.json()
    hub = client.get("/health").json()
    assert body["ok"] is True
    assert body["version"] == "1.4.72"
    assert body["version"] == hub["version"]
    assert body["fatsecret_connected"] is False
    assert body["fatsecret_write_available"] is False


def test_pet_token_does_not_change_hub_auth(monkeypatch):
    monkeypatch.setenv("HUB_PIN", "1234")
    monkeypatch.setenv("PET_API_TOKEN", "pet-secret")
    assert client.get("/api/health/collector-status").status_code == 401
    assert client.get("/api/pet/health").status_code == 401
    ok = client.get("/api/pet/health", headers={"X-Pet-Token": "pet-secret"})
    assert ok.status_code == 200
    assert client.get("/api/pet/health", headers={"X-Pet-Token": "wrong"}).status_code == 401


def test_food_search_reuses_search_items(monkeypatch):
    items = [
        {
            "name": "Творог",
            "brand": None,
            "kcal_per_100g": 121,
            "protein_per_100g": 17,
            "fat_per_100g": 5,
            "carbs_per_100g": 1.8,
            "suggested_grams": 100,
            "source": "local",
        }
    ]

    async def fake_search(query: str, page_size: int = 20):
        assert query == "творог"
        assert page_size == 20
        return {"items": items, "source": "local"}

    monkeypatch.setattr(pet_router, "search_food", fake_search)
    response = client.get("/api/pet/food/search", params={"q": "творог"})
    assert response.status_code == 200
    assert response.json()["items"] == items


def test_log_fatsecret_success_then_collect(monkeypatch):
    fake = FakeFatSecret()
    seen: dict = {}

    async def _collect(target):
        seen["day"] = target
        return None

    monkeypatch.setattr(pet_router, "build_client", lambda: fake)
    monkeypatch.setattr(pet_router, "collect_after_fatsecret_write", _collect)
    monkeypatch.setattr("fatsecret_client.load_tokens", lambda: ("tok", "sec"))

    response = _log({**FOOD, "target": "auto"})
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["target_used"] == "fatsecret"
    assert body["fatsecret_food_id"] == "111"
    assert body["fatsecret_food_entry_id"] == "333"
    assert body["journal_id"]
    assert "error" not in body

    created = fake.profile_foods.calls[0]
    assert created["food_name"] == "Творог"
    assert created["serving_size"] == "150 g"
    assert created["serving_amount"] == "150"
    assert created["serving_amount_unit"] == "g"
    assert created["calories"] == 180
    assert created["protein"] == 28
    assert created["fat"] == 5
    assert created["carbohydrate"] == 6
    assert fake.foods.got == "111"
    entry = fake.diary.created[0]
    assert entry["food_id"] == 111
    assert entry["serving_id"] == 222
    assert entry["number_of_units"] == 1
    assert entry["meal"] == "lunch"
    assert entry["date"] == date(2026, 12, 15)
    assert not isinstance(entry["date"], int)
    assert seen["day"] == date(2026, 12, 15)

    saved = journal.get(body["journal_id"])
    assert saved["fatsecret_food_entry_id"] == "333"
    assert saved["grams"] == 150
    assert saved["kcal"] == 180


def test_permission_error_falls_back_to_journal(monkeypatch):
    fake = FakeFatSecret(PremierRequiredError(21, "This method requires the premier scope"))
    monkeypatch.setattr(pet_router, "build_client", lambda: fake)
    monkeypatch.setattr("fatsecret_client.load_tokens", lambda: ("tok", "sec"))

    response = _log({**FOOD, "target": "auto"})
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["target_used"] == "hub"
    assert body["journal_id"]
    assert "premier" in body["error"]
    assert "fatsecret_food_entry_id" not in body
    assert fake.diary.created == []
    saved = journal.get(body["journal_id"])
    assert saved["name"] == "Творог"
    assert saved["meal"] == "lunch"
    assert saved["date"] == DAY
    assert "fatsecret_food_entry_id" not in saved
    assert saved["created_at"]


def test_network_error_falls_back_to_journal(monkeypatch):
    fake = FakeFatSecret(requests.ConnectionError("network down"))
    monkeypatch.setattr(pet_router, "build_client", lambda: fake)
    monkeypatch.setattr("fatsecret_client.load_tokens", lambda: ("tok", "sec"))
    response = _log({**FOOD, "target": "auto"})
    body = response.json()
    assert body["ok"] is True
    assert body["target_used"] == "hub"
    assert journal.get(body["journal_id"])["grams"] == 150


def test_parameter_error_does_not_use_journal(monkeypatch):
    fake = FakeFatSecret(ParameterError(101, "Missing required parameter: food_name"))
    monkeypatch.setattr(pet_router, "build_client", lambda: fake)
    monkeypatch.setattr("fatsecret_client.load_tokens", lambda: ("tok", "sec"))
    response = _log({**FOOD, "target": "auto"})
    body = response.json()
    assert body["ok"] is False
    assert body["target_used"] == "fatsecret"
    assert "journal_id" not in body
    assert journal.for_date(DAY) == []


def test_explicit_fatsecret_failure_does_not_use_journal(monkeypatch):
    fake = FakeFatSecret(PremierRequiredError(21, "premier scope required"))
    monkeypatch.setattr(pet_router, "build_client", lambda: fake)
    monkeypatch.setattr("fatsecret_client.load_tokens", lambda: ("tok", "sec"))
    response = _log({**FOOD, "target": "fatsecret"})
    body = response.json()
    assert body["ok"] is False
    assert body["target_used"] == "fatsecret"
    assert journal.for_date(DAY) == []


def test_dry_run_writes_nothing(monkeypatch):
    def boom():
        raise AssertionError("dry_run must not call FatSecret")

    monkeypatch.setattr(pet_router, "build_client", boom)
    monkeypatch.setattr("fatsecret_client.load_tokens", lambda: ("tok", "sec"))
    response = _log({**FOOD, "target": "auto", "dry_run": True})
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["target_used"] == "dry_run"
    assert body["would_target"] == "fatsecret"
    planned = body["planned"]
    assert planned["method"] == "food.create.v2"
    assert planned["entry_method"] == "food_entry.create"
    assert planned["food_name"] == "Творог"
    assert planned["serving_amount"] == "150"
    assert planned["serving_amount_unit"] == "g"
    assert planned["calories"] == 180
    assert planned["carbohydrate"] == 6
    assert planned["number_of_units"] == 1
    assert planned["meal"] == "lunch"
    assert planned["date_int"] == (date(2026, 12, 15) - date(1970, 1, 1)).days
    assert journal.for_date(DAY) == []


def test_dry_run_hub_when_fatsecret_disconnected():
    response = _log({**FOOD, "target": "auto", "dry_run": True})
    body = response.json()
    assert body["target_used"] == "dry_run"
    assert body["would_target"] == "hub"
    assert journal.for_date(DAY) == []


def test_target_hub_skips_fatsecret(monkeypatch):
    def boom():
        raise AssertionError("hub target must not call FatSecret")

    monkeypatch.setattr(pet_router, "build_client", boom)
    monkeypatch.setattr("fatsecret_client.load_tokens", lambda: ("tok", "sec"))
    response = _log({**FOOD, "target": "hub"})
    body = response.json()
    assert body["ok"] is True
    assert body["target_used"] == "hub"
    saved = journal.get(body["journal_id"])
    assert saved["kcal"] == 180
    deleted = client.delete(f"/api/pet/food/log/{body['journal_id']}")
    assert deleted.status_code == 200
    assert journal.get(body["journal_id"]) is None
    health = client.get(f"/api/health/day/{DAY}")
    assert health.status_code == 200
    snapshot = health.json()["snapshot"]
    assert "Творог" not in str(snapshot.get("nutrition") or "")


def test_day_sums_hub_and_journal_without_duplicates():
    health_day_store.day_store.upsert(
        {
            "date": DAY,
            "nutrition": {
                "source": "fatsecret",
                "calories": 180,
                "meals": [
                    {
                        "meal_type": "lunch",
                        "items": [
                            {
                                "name": "Творог",
                                "grams": 1,
                                "calories": 180,
                                "protein": 28,
                                "fat": 5,
                                "carbs": 6,
                                "grams_estimated": 150,
                            }
                        ],
                    },
                    {
                        "meal_type": "snack",
                        "items": [
                            {
                                "name": "Яблоко",
                                "grams": 120,
                                "calories": 60,
                                "protein": 0.3,
                                "fat": 0.2,
                                "carbs": 14,
                            }
                        ],
                    },
                ],
            },
        }
    )
    journal.add(
        {
            "name": "Творог",
            "grams": 150,
            "kcal": 180,
            "protein": 28,
            "fat": 5,
            "carbs": 6,
            "meal": "lunch",
            "date": DAY,
            "fatsecret_food_entry_id": "333",
        }
    )
    journal.add(
        {
            "name": "Кефир",
            "grams": 200,
            "kcal": 80,
            "protein": 6,
            "fat": 2,
            "carbs": 8,
            "meal": "other",
            "date": DAY,
        }
    )
    response = client.get(f"/api/pet/day/{DAY}")
    assert response.status_code == 200
    body = response.json()
    assert body["date"] == DAY
    assert body["kcal"] == 320
    assert body["protein"] == 34.3
    assert body["fat"] == 7.2
    assert body["carbs"] == 28
    meals = {block["meal"]: block["items"] for block in body["meals"]}
    assert [item["name"] for item in meals["lunch"]] == ["Творог"]
    assert meals["lunch"][0]["source"] == "fatsecret"
    assert meals["lunch"][0]["grams"] == 150
    assert meals["other"][0]["name"] == "Яблоко"
    assert meals["other"][0]["source"] == "fatsecret"
    assert meals["other"][1]["name"] == "Кефир"
    assert meals["other"][1]["source"] == "pet_journal"
    health = client.get(f"/api/health/day/{DAY}")
    assert "Кефир" not in health.json()["report"]


def test_delete_journal_and_fatsecret_entry(monkeypatch):
    fake = FakeFatSecret()
    seen: dict = {}

    async def _collect(target):
        seen["day"] = target
        return None

    monkeypatch.setattr(pet_router, "build_client", lambda: fake)
    monkeypatch.setattr(pet_router, "collect_after_fatsecret_write", _collect)
    saved = journal.add(
        {
            "name": "Творог",
            "grams": 150,
            "kcal": 180,
            "protein": 28,
            "fat": 5,
            "carbs": 6,
            "meal": "lunch",
            "date": DAY,
            "fatsecret_food_id": "111",
            "fatsecret_food_entry_id": "333",
        }
    )
    response = client.delete(f"/api/pet/food/log/{saved['id']}")
    assert response.status_code == 200
    assert response.json()["ok"] is True
    assert fake.diary.deleted == [333]
    assert seen["day"] == date(2026, 12, 15)
    assert journal.get(saved["id"]) is None
    missing = client.delete(f"/api/pet/food/log/{saved['id']}")
    assert missing.status_code == 404


def test_delete_keeps_journal_when_fatsecret_delete_fails(monkeypatch):
    class _BrokenDiary(_Diary):
        def entry_delete_v1(self, food_entry_id=None, **kwargs):
            raise PremierRequiredError(21, "premier scope required")

    fake = FakeFatSecret()
    fake.diary = _BrokenDiary()
    monkeypatch.setattr(pet_router, "build_client", lambda: fake)
    monkeypatch.setattr("fatsecret_client.load_tokens", lambda: ("tok", "sec"))
    saved = journal.add(
        {
            "name": "Творог",
            "grams": 150,
            "kcal": 180,
            "protein": 28,
            "fat": 5,
            "carbs": 6,
            "meal": "lunch",
            "date": DAY,
            "fatsecret_food_entry_id": "333",
        }
    )
    response = client.delete(f"/api/pet/food/log/{saved['id']}")
    assert response.status_code == 502
    assert journal.get(saved["id"]) is not None


def test_log_validation():
    response = _log({**FOOD, "meal": "brunch", "target": "hub"})
    assert response.status_code == 400
    response = _log({**FOOD, "date": "15.12.2026", "target": "hub"})
    assert response.status_code == 400
    response = _log({**FOOD, "grams": 0, "target": "hub"})
    assert response.status_code == 400
