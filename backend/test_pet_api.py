"""Pet API tests. FatSecret is mocked; these tests must not write the user's diary."""

from __future__ import annotations

from datetime import date

import pytest
import requests
from fastapi.testclient import TestClient
from fatsecret.errors import GeneralError, ParameterError, PremierRequiredError

import health_day_store
import pet_fatsecret_write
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


class _Diary:
    def __init__(self) -> None:
        self.created: list[dict] = []
        self.deleted: list = []

    def entry_create_v1(self, **kwargs):
        self.created.append(kwargs)
        raise AssertionError("diary writes go through food_entry.create, not a second client path")

    def entry_delete_v1(self, food_entry_id=None, **kwargs):
        self.deleted.append(food_entry_id)
        return True


def _described(food_id: str, name: str, calories: str, fat: str, carbs: str, protein: str) -> dict:
    return {
        "food_id": food_id,
        "food_name": name,
        "food_type": "Generic",
        "food_description": (
            f"Per 100g - Calories: {calories}kcal | Fat: {fat}g | Carbs: {carbs}g | Protein: {protein}g"
        ),
    }


_CATALOG = {
    "whey protein isolate": _described("501", "Whey Protein Isolate", "40", "0.00", "0.00", "10.00"),
    "egg white": _described("511", "Egg White", "52", "0.20", "0.70", "11.00"),
    "olive oil": _described("502", "Olive Oil", "90", "10.00", "0.00", "0.00"),
    "granulated sugar": _described("503", "Granulated Sugar", "40", "0.00", "10.00", "0.00"),
    "white sugar": _described("513", "White Sugar", "39", "0.00", "10.00", "0.00"),
}

_DISTRACTOR = _described("900", "Milk", "60", "3.20", "4.80", "3.20")

_SERVINGS = {
    "501": {"serving_id": "901", "calories": "40", "protein": "10", "fat": "0", "carbohydrate": "0"},
    "502": {"serving_id": "902", "calories": "90", "protein": "0", "fat": "10", "carbohydrate": "0"},
    "503": {"serving_id": "903", "calories": "40", "protein": "0", "fat": "0", "carbohydrate": "10"},
}


class FakeFatSecret:
    """Platform API stand-in. Responses mimic foods.search, food.get.v2 and food_entry.create."""

    def __init__(self, fail: BaseException | None = None, fail_on: str | None = None) -> None:
        self.fail = fail
        self.fail_on = fail_on
        self.fail_create_on = 1
        self.calls: list[dict] = []
        self.diary = _Diary()
        self._next_entry = 333

    def _call(self, params, method="GET", **kwargs):
        recorded = {"method": method, "params": dict(params)}
        self.calls.append(recorded)
        api = params.get("method")
        if api in {"food.create", "food.create.v2"}:
            raise AssertionError(api)
        creates = [item for item in self.calls if item["params"].get("method") == "food_entry.create"]
        if self.fail is not None and (self.fail_on is None or api == self.fail_on):
            if self.fail_on == "food_entry.create" and len(creates) != self.fail_create_on:
                pass
            else:
                raise self.fail
        if api == "foods.search":
            query = params.get("search_expression")
            if query not in _CATALOG:
                return {"foods": {"food": [], "total_results": "0"}}
            return {"foods": {"food": [_CATALOG[query], _DISTRACTOR], "total_results": "2"}}
        if api == "food.get.v2":
            food_id = str(params.get("food_id"))
            serving = _SERVINGS[food_id]
            return {
                "food": {
                    "food_id": food_id,
                    "food_name": "carrier",
                    "servings": {
                        "serving": [
                            {
                                "serving_id": "0",
                                "metric_serving_amount": "100",
                                "metric_serving_unit": "g",
                                **{key: serving[key] for key in ("calories", "protein", "fat", "carbohydrate")},
                            },
                            {
                                "serving_id": serving["serving_id"],
                                "metric_serving_amount": "100",
                                "metric_serving_unit": "g",
                                "calories": serving["calories"],
                                "protein": serving["protein"],
                                "fat": serving["fat"],
                                "carbohydrate": serving["carbohydrate"],
                            },
                        ]
                    },
                }
            }
        if api == "food_entry.create":
            entry_id = self._next_entry
            self._next_entry += 1
            return {"food_entry_id": {"value": str(entry_id)}}
        raise AssertionError(f"unexpected method {api}")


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
    pet_fatsecret_write.clear_carrier_cache()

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
    assert body["version"] == "1.4.73"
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


def _wire_methods(fake: FakeFatSecret) -> list[str]:
    return [call["params"]["method"] for call in fake.calls]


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
    assert body["fatsecret_food_id"] == "501"
    assert body["fatsecret_food_entry_id"] == "333"
    assert body["fatsecret_food_entry_ids"] == ["333", "334", "335"]
    assert body["journal_id"]
    assert "error" not in body
    assert body["logged"]["name"] == "Творог"
    assert body["logged"]["protein"] == 28
    assert body["logged"]["fat"] == 5
    assert body["logged"]["carbs"] == 6
    assert body["logged"]["kcal"] == 181
    assert body["deviation_percent"]["protein"] == 0
    assert body["deviation_percent"]["kcal"] == 0.56
    assert "food.create" in body["note"]
    assert seen["day"] == date(2026, 12, 15)

    assert "food.create" not in _wire_methods(fake)
    assert "food.create.v2" not in _wire_methods(fake)
    creates = [call for call in fake.calls if call["params"]["method"] == "food_entry.create"]
    assert [call["method"] for call in creates] == ["POST", "POST", "POST"]
    assert [call["params"]["food_entry_name"] for call in creates] == ["Творог", "Творог", "Творог"]
    assert [call["params"]["serving_id"] for call in creates] == [901, 902, 903]
    assert [call["params"]["number_of_units"] for call in creates] == [2.8, 0.5, 0.6]
    assert creates[0]["params"]["meal"] == "lunch"
    assert creates[0]["params"]["date"] == (date(2026, 12, 15) - date(1970, 1, 1)).days
    assert all("region" not in call["params"] and "language" not in call["params"] for call in fake.calls)
    assert fake.diary.deleted == []

    saved = journal.get(body["journal_id"])
    assert saved["fatsecret_food_entry_ids"] == ["333", "334", "335"]
    assert saved["grams"] == 150
    assert saved["kcal"] == 180


def test_error_10_unknown_method_keeps_hub_journal(monkeypatch):
    fake = FakeFatSecret(GeneralError(10, "Unknown method: please refer to the documentation"))
    monkeypatch.setattr(pet_router, "build_client", lambda: fake)
    monkeypatch.setattr("fatsecret_client.load_tokens", lambda: ("tok", "sec"))

    response = _log({**FOOD, "name": "уха с лососем", "target": "auto"})
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["target_used"] == "hub"
    assert body["journal_id"]
    assert "Error 10" in body["error"]
    assert "Unknown method" in body["error"]
    assert "food.create" in body["error"]
    assert "fatsecret_food_entry_id" not in body
    assert _wire_methods(fake) == ["foods.search"]
    saved = journal.get(body["journal_id"])
    assert saved["name"] == "уха с лососем"
    assert saved["grams"] == 150
    assert "fatsecret_food_entry_id" not in saved


def test_cyrillic_name_is_food_entry_name_not_search(monkeypatch):
    fake = FakeFatSecret()
    monkeypatch.setattr(pet_router, "build_client", lambda: fake)
    monkeypatch.setattr("fatsecret_client.load_tokens", lambda: ("tok", "sec"))

    response = _log({**FOOD, "name": "уха с лососем", "target": "fatsecret"})
    body = response.json()
    assert body["ok"] is True
    assert body["target_used"] == "fatsecret"
    assert body["logged"]["name"] == "уха с лососем"
    searches = [call for call in fake.calls if call["params"]["method"] == "foods.search"]
    expressions = [call["params"]["search_expression"] for call in searches]
    assert expressions == ["whey protein isolate", "olive oil", "granulated sugar"]
    assert all("уха" not in expression for expression in expressions)
    assert all("region" not in call["params"] and "language" not in call["params"] for call in searches)
    creates = [call for call in fake.calls if call["params"]["method"] == "food_entry.create"]
    assert [call["params"]["food_entry_name"] for call in creates] == [
        "уха с лососем",
        "уха с лососем",
        "уха с лососем",
    ]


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
    assert "premier" in body["error"].lower()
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


def test_parameter_error_is_kept_in_journal(monkeypatch):
    fake = FakeFatSecret(ParameterError(101, "Missing required parameter: food_name"))
    monkeypatch.setattr(pet_router, "build_client", lambda: fake)
    monkeypatch.setattr("fatsecret_client.load_tokens", lambda: ("tok", "sec"))
    response = _log({**FOOD, "target": "auto"})
    body = response.json()
    assert body["ok"] is True
    assert body["target_used"] == "hub"
    assert body["journal_id"]
    assert "food_name" in body["error"]
    assert journal.get(body["journal_id"])["name"] == "Творог"


def test_explicit_fatsecret_failure_keeps_journal(monkeypatch):
    fake = FakeFatSecret(PremierRequiredError(21, "premier scope required"))
    monkeypatch.setattr(pet_router, "build_client", lambda: fake)
    monkeypatch.setattr("fatsecret_client.load_tokens", lambda: ("tok", "sec"))
    response = _log({**FOOD, "target": "fatsecret"})
    body = response.json()
    assert body["ok"] is False
    assert body["target_used"] == "fatsecret"
    assert body["journal_id"]
    saved = journal.get(body["journal_id"])
    assert saved["name"] == "Творог"
    assert "fatsecret_food_entry_id" not in saved


def test_partial_create_rolls_back_then_keeps_journal(monkeypatch):
    fake = FakeFatSecret(
        GeneralError(10, "Unknown method: please refer to the documentation"),
        fail_on="food_entry.create",
    )
    fake.fail_create_on = 2
    monkeypatch.setattr(pet_router, "build_client", lambda: fake)
    monkeypatch.setattr("fatsecret_client.load_tokens", lambda: ("tok", "sec"))
    response = _log({**FOOD, "target": "auto"})
    body = response.json()
    assert body["ok"] is True
    assert body["target_used"] == "hub"
    assert "Error 10" in body["error"]
    assert fake.diary.deleted == [333]
    saved = journal.get(body["journal_id"])
    assert "fatsecret_food_entry_id" not in saved


def test_dry_run_shows_exact_calls_without_writing(monkeypatch):
    fake = FakeFatSecret()
    monkeypatch.setattr(pet_router, "build_client", lambda: fake)
    monkeypatch.setattr("fatsecret_client.load_tokens", lambda: ("tok", "sec"))
    response = _log({**FOOD, "name": "уха с лососем", "target": "auto", "dry_run": True})
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["target_used"] == "dry_run"
    assert body["would_target"] == "fatsecret"
    planned = body["planned"]["calls"]
    writes = [call for call in planned if call["method"] == "food_entry.create"]
    assert [call["executed"] for call in writes] == [False, False, False]
    assert [call["http"] for call in writes] == ["POST", "POST", "POST"]
    assert [call["params"]["food_entry_name"] for call in writes] == [
        "уха с лососем",
        "уха с лососем",
        "уха с лососем",
    ]
    assert [call["params"]["food_id"] for call in writes] == [501, 502, 503]
    assert [call["params"]["serving_id"] for call in writes] == [901, 902, 903]
    assert [call["params"]["number_of_units"] for call in writes] == [2.8, 0.5, 0.6]
    assert writes[0]["params"]["meal"] == "lunch"
    assert writes[0]["params"]["date"] == (date(2026, 12, 15) - date(1970, 1, 1)).days
    assert writes[0]["params"]["method"] == "food_entry.create"
    assert "food_entry.create" not in _wire_methods(fake)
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


def test_day_does_not_double_count_split_fatsecret_lines():
    health_day_store.day_store.upsert(
        {
            "date": DAY,
            "nutrition": {
                "source": "fatsecret",
                "meals": [
                    {
                        "meal_type": "lunch",
                        "items": [
                            {
                                "name": "уха с лососем",
                                "calories": 112,
                                "protein": 28,
                                "fat": 0,
                                "carbs": 0,
                                "food_entry_id": "333",
                            },
                            {
                                "name": "уха с лососем",
                                "calories": 45,
                                "protein": 0,
                                "fat": 5,
                                "carbs": 0,
                                "food_entry_id": "334",
                            },
                            {
                                "name": "уха с лососем",
                                "calories": 24,
                                "protein": 0,
                                "fat": 0,
                                "carbs": 6,
                                "food_entry_id": "335",
                            },
                        ],
                    }
                ],
            },
        }
    )
    journal.add(
        {
            "name": "уха с лососем",
            "grams": 150,
            "kcal": 180,
            "protein": 28,
            "fat": 5,
            "carbs": 6,
            "meal": "lunch",
            "date": DAY,
            "fatsecret_food_entry_id": "333",
            "fatsecret_food_entry_ids": ["333", "334", "335"],
        }
    )
    body = client.get(f"/api/pet/day/{DAY}").json()
    assert body["kcal"] == 181
    assert body["protein"] == 28
    assert body["fat"] == 5
    assert body["carbs"] == 6
    items = body["meals"][0]["items"]
    assert len(items) == 3
    assert {item["source"] for item in items} == {"fatsecret"}


def test_delete_removes_every_fatsecret_component(monkeypatch):
    fake = FakeFatSecret()
    monkeypatch.setattr(pet_router, "build_client", lambda: fake)
    monkeypatch.setattr("fatsecret_client.load_tokens", lambda: ("tok", "sec"))
    created = _log({**FOOD, "target": "fatsecret"}).json()
    response = client.delete(f"/api/pet/food/log/{created['journal_id']}")
    assert response.status_code == 200
    assert response.json()["fatsecret_food_entry_ids"] == ["333", "334", "335"]
    assert fake.diary.deleted == [333, 334, 335]
    assert journal.get(created["journal_id"]) is None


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
