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
        # fatsecret 6 maps {"success": {"value": "1"}} to False. The real delete still happens.
        self.deleted.append(food_entry_id)
        return False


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
    "whey protein isolate": _described("501", "Whey Protein Isolate", "370", "1.00", "3.00", "90.00"),
    "egg white": _described("511", "Egg White", "52", "0.20", "0.70", "11.00"),
    "olive oil": _described("502", "Olive Oil", "884", "100.00", "0.00", "0.00"),
    "granulated sugar": _described("503", "Granulated Sugar", "387", "0.00", "100.00", "0.00"),
    "white sugar": _described("513", "White Sugar", "387", "0.00", "100.00", "0.00"),
}

_POPSICLE = _described("39659", "Popsicle (sugar-free)", "4", "0.00", "1.00", "0.00")
_DISTRACTOR = _described("900", "Milk", "60", "3.20", "4.80", "3.20")

_SERVINGS = {
    "501": {
        "food_name": "Whey Protein Isolate",
        "serving_id": "901",
        "serving_description": "1 serving",
        "measurement_description": "serving",
        "number_of_units": "1",
        "metric_serving_amount": "100",
        "calories": "370",
        "protein": "90",
        "fat": "1",
        "carbohydrate": "3",
    },
    "502": {
        "food_name": "Olive Oil",
        "serving_id": "902",
        "serving_description": "100 g",
        "measurement_description": "g",
        "number_of_units": "100",
        "metric_serving_amount": "100",
        "calories": "884",
        "protein": "0",
        "fat": "100",
        "carbohydrate": "0",
    },
    "503": {
        "food_name": "Granulated Sugar",
        "serving_id": "903",
        "serving_description": "100 g",
        "measurement_description": "g",
        "number_of_units": "100",
        "metric_serving_amount": "100",
        "calories": "387",
        "protein": "0",
        "fat": "0",
        "carbohydrate": "100",
    },
    "39659": {
        "food_name": "Popsicle (sugar-free)",
        "serving_id": "959",
        "serving_description": "100 g",
        "measurement_description": "g",
        "number_of_units": "100",
        "metric_serving_amount": "100",
        "calories": "4",
        "protein": "0",
        "fat": "0",
        "carbohydrate": "1",
    },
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
        self.read_back_rows: list[dict] | None = None
        self.present_ids: set[str] | None = None
        self.sticky_ids: set[str] = set()
        self.missing_ids: set[str] = set()
        self.fail_delete_ids: set[str] = set()
        self.diary_by_date: dict[int, list] | None = None
        self.history_served = 0
        self.error12_left = 0
        self.premier_lists = False
        self.extra_foods: dict[str, dict] = {}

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
            foods = [_CATALOG[query], _DISTRACTOR]
            if query == "granulated sugar":
                foods = [_POPSICLE, _CATALOG[query], _DISTRACTOR]
            return {"foods": {"food": foods, "total_results": str(len(foods))}}
        if api == "food.get.v2":
            food_id = str(params.get("food_id"))
            serving = self.extra_foods.get(food_id) or _SERVINGS[food_id]
            nutrients = {key: serving[key] for key in ("calories", "protein", "fat", "carbohydrate")}
            return {
                "food": {
                    "food_id": food_id,
                    "food_name": serving["food_name"],
                    "servings": {
                        "serving": [
                            {
                                "serving_id": "0",
                                "metric_serving_amount": "100",
                                "metric_serving_unit": "g",
                                "measurement_description": "g",
                                **nutrients,
                            },
                            {
                                "serving_id": serving["serving_id"],
                                "serving_description": serving["serving_description"],
                                "measurement_description": serving["measurement_description"],
                                "number_of_units": serving["number_of_units"],
                                "metric_serving_amount": serving["metric_serving_amount"],
                                "metric_serving_unit": "g",
                                **nutrients,
                            },
                        ]
                    },
                }
            }
        if api == "food_entry.create":
            entry_id = self._next_entry
            self._next_entry += 1
            if self.present_ids is not None:
                self.present_ids.add(str(entry_id))
            return {"food_entry_id": {"value": str(entry_id)}}
        if api in {"foods.get_recently_eaten", "foods.get_most_eaten", "foods.get_favorites"}:
            if self.error12_left and api == "foods.get_recently_eaten":
                self.error12_left -= 1
                raise GeneralError(12, "User is performing too many actions")
            if self.premier_lists:
                raise GeneralError(10, "Unknown method: please refer to the documentation")
            return {"foods": {"food": []}}
        if api == "food_entry.delete":
            entry_id = str(params.get("food_entry_id"))
            if entry_id in self.fail_delete_ids:
                raise PremierRequiredError(21, "premier scope required")
            if entry_id in self.missing_ids:
                raise ParameterError(106, "Invalid ID: food_entry_id")
            if self.present_ids is not None and entry_id not in self.sticky_ids:
                self.present_ids.discard(entry_id)
            return {"success": {"value": "1"}}
        if api in {"food_entries.get", "food_entries.get.v2"}:
            if self.diary_by_date is not None and self.history_served < 1:
                self.history_served += 1
                day = params.get("date")
                try:
                    day_key = int(day)
                except (TypeError, ValueError):
                    day_key = -1
                return {"food_entries": {"food_entry": list(self.diary_by_date.get(day_key, []))}}
            if self.read_back_rows is not None:
                return {"food_entries": {"food_entry": list(self.read_back_rows)}}
            if self.diary_by_date is not None:
                day = params.get("date")
                try:
                    day_key = int(day)
                except (TypeError, ValueError):
                    day_key = -1
                return {"food_entries": {"food_entry": list(self.diary_by_date.get(day_key, []))}}
            if self.read_back_rows is not None:
                return {"food_entries": {"food_entry": list(self.read_back_rows)}}
            if self.present_ids is not None:
                rows = [
                    {"food_entry_id": entry_id, "calories": "1", "protein": "0", "fat": "0", "carbohydrate": "0"}
                    for entry_id in sorted(self.present_ids)
                ]
                return {"food_entries": {"food_entry": rows}}
            return {"food_entries": {"food_entry": list(self.read_back_rows or [])}}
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
    pet_fatsecret_write.set_min_gap(0)
    pet_fatsecret_write.set_history_days(60)
    pet_fatsecret_write.clear_user_food_cache()
    pet_fatsecret_write.remember_user_foods([])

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
    assert body["version"] == "1.4.77"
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
    fake.read_back_rows = [
        {"food_entry_id": "333", "calories": "115", "protein": "28", "fat": "0", "carbohydrate": "0"},
        {"food_entry_id": "334", "calories": "45", "protein": "0", "fat": "5", "carbohydrate": "0"},
        {"food_entry_id": "335", "calories": "20", "protein": "0", "fat": "0", "carbohydrate": "6"},
    ]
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
    assert body["logged_source"] == "food_entries.get"
    assert body["logged"]["protein"] == 28
    assert body["logged"]["fat"] == 5
    assert body["logged"]["carbs"] == 6
    assert body["logged"]["kcal"] == 180
    assert body["planned_logged"]["kcal"] == 176.17
    assert body["deviation_percent"]["protein"] == 0
    assert body["deviation_percent"]["kcal"] == 0
    assert "food.create" in body["note"]
    assert seen["day"] == date(2026, 12, 15)

    assert "food.create" not in _wire_methods(fake)
    assert "food.create.v2" not in _wire_methods(fake)
    creates = [call for call in fake.calls if call["params"]["method"] == "food_entry.create"]
    assert [call["method"] for call in creates] == ["POST", "POST", "POST"]
    assert [call["params"]["food_entry_name"] for call in creates] == ["Творог", "Творог", "Творог"]
    assert [call["params"]["serving_id"] for call in creates] == [901, 902, 903]
    assert [call["params"]["food_id"] for call in creates] == [501, 502, 503]
    assert 39659 not in [call["params"]["food_id"] for call in creates]
    assert [call["params"]["number_of_units"] for call in creates] == [0.3111, 4.6889, 5.0667]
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
    deletes = [call["params"]["food_entry_id"] for call in fake.calls if call["params"].get("method") == "food_entry.delete"]
    assert deletes == [333]
    assert fake.diary.deleted == []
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
    assert [call["params"]["number_of_units"] for call in writes] == [0.3111, 4.6889, 5.0667]
    assert [call["serving_measurement"] for call in writes] == ["serving", "g", "g"]
    assert body["planned"]["logged"]["kcal"] == body["planned"]["planned_logged"]["kcal"] == 176.17
    assert "food_entries.get" not in _wire_methods(fake)
    assert writes[0]["params"]["meal"] == "lunch"
    assert writes[0]["params"]["date"] == (date(2026, 12, 15) - date(1970, 1, 1)).days
    assert writes[0]["params"]["method"] == "food_entry.create"
    assert "food_entry.create" not in _wire_methods(fake)
    assert journal.for_date(DAY) == []


def test_gram_measurement_units_are_grams_and_dry_run_matches(monkeypatch):
    """Olive oil 100 g serving: 22.8 g of fat is number_of_units 22.8, not 0.228."""
    fake = FakeFatSecret()
    monkeypatch.setattr(pet_router, "build_client", lambda: fake)
    monkeypatch.setattr("fatsecret_client.load_tokens", lambda: ("tok", "sec"))
    payload = {**FOOD, "protein": 0, "carbs": 0, "fat": 22.8, "kcal": 202, "target": "fatsecret"}
    preview = _log({**payload, "dry_run": True}).json()
    preview_units = [
        call["params"]["number_of_units"]
        for call in preview["planned"]["calls"]
        if call["method"] == "food_entry.create"
    ]
    assert preview_units == [22.8]
    assert preview["planned"]["calls"][-1]["serving_measurement"] == "g"
    assert preview["planned"]["calls"][-1]["unit_basis"] == 100
    assert "food_entries.get" not in _wire_methods(fake)

    written = _log(payload).json()
    assert written["ok"] is True
    creates = [call for call in fake.calls if call["params"]["method"] == "food_entry.create"]
    assert [call["params"]["number_of_units"] for call in creates] == [22.8]
    assert creates[0]["params"]["food_id"] == 502
    assert written["logged_source"] == "planned"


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
    fake.present_ids = set()
    monkeypatch.setattr(pet_router, "build_client", lambda: fake)
    monkeypatch.setattr("fatsecret_client.load_tokens", lambda: ("tok", "sec"))
    created = _log({**FOOD, "target": "fatsecret"}).json()
    response = client.delete(f"/api/pet/food/log/{created['journal_id']}")
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["deleted_ids"] == ["333", "334", "335"]
    assert body["already_missing_ids"] == []
    assert body["still_present_ids"] == []
    assert body["fatsecret_food_entry_ids"] == ["333", "334", "335"]
    assert fake.diary.deleted == []
    assert journal.get(created["journal_id"]) is None


def test_delete_journal_and_fatsecret_entry(monkeypatch):
    fake = FakeFatSecret()
    fake.present_ids = {"333"}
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
    assert response.json()["deleted_ids"] == ["333"]
    assert fake.diary.deleted == []
    assert seen["day"] == date(2026, 12, 15)
    assert journal.get(saved["id"]) is None
    missing = client.delete(f"/api/pet/food/log/{saved['id']}")
    assert missing.status_code == 404


def test_delete_success_value_object_removes_every_id(monkeypatch):
    """entry_delete_v1 would return False for {"success": {"value": "1"}}; the raw call must not stop."""
    fake = FakeFatSecret()
    fake.present_ids = {"333", "334", "335"}
    monkeypatch.setattr(pet_router, "build_client", lambda: fake)
    monkeypatch.setattr("fatsecret_client.load_tokens", lambda: ("tok", "sec"))
    saved = journal.add(
        {
            "name": "Стейк",
            "grams": 200,
            "kcal": 437,
            "protein": 40,
            "fat": 28,
            "carbs": 0,
            "meal": "dinner",
            "date": DAY,
            "fatsecret_food_entry_id": "333",
            "fatsecret_food_entry_ids": ["333", "334", "335"],
        }
    )
    response = client.delete(f"/api/pet/food/log/{saved['id']}")
    body = response.json()
    assert response.status_code == 200
    assert body["ok"] is True
    assert body["deleted_ids"] == ["333", "334", "335"]
    assert body["already_missing_ids"] == []
    assert body["still_present_ids"] == []
    wire = [call["params"]["food_entry_id"] for call in fake.calls if call["params"].get("method") == "food_entry.delete"]
    assert wire == [333, 334, 335]
    assert fake.diary.deleted == []
    assert journal.get(saved["id"]) is None


def test_delete_continues_past_already_missing_id(monkeypatch):
    fake = FakeFatSecret()
    fake.present_ids = {"334", "335"}
    fake.missing_ids = {"333"}
    monkeypatch.setattr(pet_router, "build_client", lambda: fake)
    monkeypatch.setattr("fatsecret_client.load_tokens", lambda: ("tok", "sec"))
    saved = journal.add(
        {
            "name": "Стейк",
            "grams": 200,
            "kcal": 437,
            "protein": 40,
            "fat": 28,
            "carbs": 0,
            "meal": "dinner",
            "date": DAY,
            "fatsecret_food_entry_ids": ["333", "334", "335"],
        }
    )
    response = client.delete(f"/api/pet/food/log/{saved['id']}")
    body = response.json()
    assert body["ok"] is True
    assert body["already_missing_ids"] == ["333"]
    assert body["deleted_ids"] == ["334", "335"]
    assert body["still_present_ids"] == []
    assert journal.get(saved["id"]) is None


def test_delete_keeps_ids_still_on_the_day(monkeypatch):
    fake = FakeFatSecret()
    fake.present_ids = {"333", "334", "335"}
    fake.sticky_ids = {"335"}
    monkeypatch.setattr(pet_router, "build_client", lambda: fake)
    monkeypatch.setattr("fatsecret_client.load_tokens", lambda: ("tok", "sec"))
    saved = journal.add(
        {
            "name": "Стейк",
            "grams": 200,
            "kcal": 437,
            "protein": 40,
            "fat": 28,
            "carbs": 0,
            "meal": "dinner",
            "date": DAY,
            "fatsecret_food_entry_ids": ["333", "334", "335"],
        }
    )
    response = client.delete(f"/api/pet/food/log/{saved['id']}")
    body = response.json()
    assert response.status_code == 200
    assert body["ok"] is False
    assert body["deleted_ids"] == ["333", "334"]
    assert body["still_present_ids"] == ["335"]
    kept = journal.get(saved["id"])
    assert kept["fatsecret_food_entry_ids"] == ["335"]


def test_delete_keeps_journal_when_fatsecret_delete_fails(monkeypatch):
    fake = FakeFatSecret()
    fake.present_ids = {"333"}
    fake.fail_delete_ids = {"333"}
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
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is False
    assert body["deleted_ids"] == []
    assert body["still_present_ids"] == ["333"]
    assert journal.get(saved["id"])["fatsecret_food_entry_id"] == "333"


def test_explicit_food_id_is_one_diary_line(monkeypatch):
    fake = FakeFatSecret()
    fake.read_back_rows = [
        {"food_entry_id": "333", "calories": "180", "protein": "14", "fat": "8", "carbohydrate": "10"}
    ]
    monkeypatch.setattr(pet_router, "build_client", lambda: fake)
    monkeypatch.setattr("fatsecret_client.load_tokens", lambda: ("tok", "sec"))
    response = _log(
        {
            **FOOD,
            "name": "Милти Уха с Лососем",
            "food_id": 32564525,
            "serving_id": 29443488,
            "number_of_units": 1,
            "target": "fatsecret",
        }
    )
    body = response.json()
    assert body["ok"] is True
    assert body["line_count"] == 1
    assert body["logged_source"] == "food_entries.get"
    assert body["logged"]["kcal"] == 180
    assert body.get("hint") in (None, "")
    creates = [call for call in fake.calls if call["params"]["method"] == "food_entry.create"]
    assert len(creates) == 1
    assert creates[0]["params"]["food_id"] == 32564525
    assert creates[0]["params"]["serving_id"] == 29443488
    assert creates[0]["params"]["number_of_units"] == 1
    assert creates[0]["params"]["food_entry_name"] == "Милти Уха с Лососем"
    assert "foods.search" not in _wire_methods(fake)


def test_diary_name_match_is_one_line_and_mine_lists_it(monkeypatch):
    pet_fatsecret_write.clear_user_food_cache()
    pet_fatsecret_write.set_history_days(1)
    fake = FakeFatSecret()
    fake.premier_lists = True
    day_int = (date(2026, 12, 15) - date(1970, 1, 1)).days
    fake.diary_by_date = {
        day_int: [
            {
                "food_id": "32564525",
                "serving_id": "29443488",
                "food_entry_name": "Милти Уха с Лососём",
                "number_of_units": "1",
                "food_entry_description": "250 g",
                "calories": "180",
                "protein": "14",
                "fat": "8",
                "carbohydrate": "10",
            }
        ]
    }
    fake.read_back_rows = [
        {"food_entry_id": "333", "calories": "90", "protein": "7", "fat": "4", "carbohydrate": "5"}
    ]
    monkeypatch.setattr(pet_router, "build_client", lambda: fake)
    monkeypatch.setattr("fatsecret_client.load_tokens", lambda: ("tok", "sec"))
    logged = _log({**FOOD, "name": "уха с лососем", "grams": 125, "target": "fatsecret"}).json()
    assert logged["ok"] is True
    assert logged["line_count"] == 1
    assert logged["matched_food"]["food_id"] == "32564525"
    assert logged["matched_food"]["serving_id"] == "29443488"
    assert logged["logged"]["kcal"] == 90
    creates = [call for call in fake.calls if call["params"]["method"] == "food_entry.create"]
    assert len(creates) == 1
    assert creates[0]["params"]["number_of_units"] == 0.5
    assert creates[0]["params"]["food_entry_name"] == "уха с лососем"
    mine = client.get("/api/pet/food/mine", params={"q": "Лососем"}).json()
    assert mine["ok"] is True
    assert mine["items"][0]["food_id"] == "32564525"
    assert mine["items"][0]["serving_id"] == "29443488"


def test_gram_diary_entry_uses_gram_units(monkeypatch):
    pet_fatsecret_write.clear_user_food_cache()
    pet_fatsecret_write.set_history_days(1)
    fake = FakeFatSecret()
    fake.premier_lists = True
    day_int = (date(2026, 12, 15) - date(1970, 1, 1)).days
    fake.diary_by_date = {
        day_int: [
            {
                "food_id": "34212",
                "serving_id": "56943",
                "food_entry_name": "Olive Oil",
                "number_of_units": "22.8",
                "food_entry_description": "100 g",
                "calories": "201.6",
                "protein": "0",
                "fat": "22.8",
                "carbohydrate": "0",
            }
        ]
    }
    monkeypatch.setattr(pet_router, "build_client", lambda: fake)
    monkeypatch.setattr("fatsecret_client.load_tokens", lambda: ("tok", "sec"))
    body = _log({**FOOD, "name": "olive oil", "grams": 10, "protein": 0, "carbs": 0, "fat": 10, "target": "fatsecret", "dry_run": True}).json()
    creates = [call for call in body["planned"]["calls"] if call["method"] == "food_entry.create"]
    assert len(creates) == 1
    assert creates[0]["params"]["number_of_units"] == 10
    assert creates[0]["params"]["food_id"] == 34212


def test_unknown_name_falls_back_to_three_lines_with_hint(monkeypatch):
    fake = FakeFatSecret()
    monkeypatch.setattr(pet_router, "build_client", lambda: fake)
    monkeypatch.setattr("fatsecret_client.load_tokens", lambda: ("tok", "sec"))
    response = _log({**FOOD, "target": "auto", "dry_run": True})
    body = response.json()
    writes = [call for call in body["planned"]["calls"] if call["method"] == "food_entry.create"]
    assert len(writes) == 3
    assert "одной строкой" in body["planned"]["hint"].lower()


def test_error_12_is_retried(monkeypatch):
    pet_fatsecret_write.clear_user_food_cache()
    pet_fatsecret_write.set_history_days(1)
    monkeypatch.setattr(pet_fatsecret_write.time, "sleep", lambda *_args, **_kwargs: None)
    fake = FakeFatSecret()
    fake.error12_left = 1
    fake.premier_lists = False
    monkeypatch.setattr(pet_router, "build_client", lambda: fake)
    monkeypatch.setattr("fatsecret_client.load_tokens", lambda: ("tok", "sec"))
    response = _log({**FOOD, "target": "auto", "dry_run": True})
    assert response.status_code == 200
    recent = [call for call in fake.calls if call["params"].get("method") == "foods.get_recently_eaten"]
    assert len(recent) == 2


def _ukha_row() -> dict:
    return {
        "food_id": "32564525",
        "serving_id": "29443488",
        "food_entry_name": "Милти Уха с Лососем",
        "number_of_units": "4",
        "calories": "120",
        "protein": "12",
        "fat": "4",
        "carbohydrate": "16",
    }


def test_unknown_serving_grams_uses_food_get_metric(monkeypatch):
    pet_fatsecret_write.clear_user_food_cache()
    pet_fatsecret_write.set_history_days(1)
    fake = FakeFatSecret()
    fake.premier_lists = True
    day_int = (date(2026, 12, 15) - date(1970, 1, 1)).days
    fake.diary_by_date = {day_int: [_ukha_row()]}
    fake.extra_foods["32564525"] = {
        "food_name": "Милти Уха с Лососем",
        "serving_id": "29443488",
        "serving_description": "100 g",
        "measurement_description": "serving",
        "number_of_units": "1",
        "metric_serving_amount": "100",
        "metric_serving_unit": "g",
        "calories": "30",
        "protein": "3",
        "fat": "1",
        "carbohydrate": "4",
    }
    monkeypatch.setattr(pet_router, "build_client", lambda: fake)
    monkeypatch.setattr("fatsecret_client.load_tokens", lambda: ("tok", "sec"))
    body = _log(
        {
            **FOOD,
            "name": "Милти Уха с Лососем",
            "grams": 400,
            "kcal": 244,
            "protein": 12,
            "fat": 4,
            "carbs": 16,
            "target": "fatsecret",
            "dry_run": True,
        }
    ).json()
    assert body["number_of_units"] == 4
    assert body["expected_kcal"] == 120
    assert body["planned"]["line_count"] == 1
    creates = [call for call in body["planned"]["calls"] if call["method"] == "food_entry.create"]
    assert len(creates) == 1
    assert creates[0]["params"]["food_id"] == 32564525
    assert creates[0]["params"]["serving_id"] == 29443488
    assert creates[0]["params"]["number_of_units"] == 4
    assert "food.get.v2" in _wire_methods(fake)
    mine = client.get("/api/pet/food/mine", params={"q": "уха"}).json()
    assert mine["items"][0]["grams"] == 100
    assert mine["items"][0]["kcal"] == 30


def test_serving_description_100_g_sets_units(monkeypatch):
    pet_fatsecret_write.clear_user_food_cache()
    pet_fatsecret_write.set_history_days(1)
    fake = FakeFatSecret()
    fake.premier_lists = True
    day_int = (date(2026, 12, 15) - date(1970, 1, 1)).days
    fake.diary_by_date = {day_int: [_ukha_row()]}
    fake.extra_foods["32564525"] = {
        "food_name": "Милти Уха с Лососем",
        "serving_id": "29443488",
        "serving_description": "100 г",
        "measurement_description": "serving",
        "number_of_units": "1",
        "metric_serving_amount": "0",
        "metric_serving_unit": "",
        "calories": "30",
        "protein": "3",
        "fat": "1",
        "carbohydrate": "4",
    }
    monkeypatch.setattr(pet_router, "build_client", lambda: fake)
    monkeypatch.setattr("fatsecret_client.load_tokens", lambda: ("tok", "sec"))
    body = _log({**FOOD, "name": "Милти Уха с Лососем", "grams": 400, "target": "fatsecret", "dry_run": True}).json()
    assert body["number_of_units"] == 4
    assert body["expected_kcal"] == 120


def test_unknown_serving_size_uses_three_lines(monkeypatch):
    pet_fatsecret_write.clear_user_food_cache()
    pet_fatsecret_write.set_history_days(1)
    fake = FakeFatSecret()
    fake.premier_lists = True
    day_int = (date(2026, 12, 15) - date(1970, 1, 1)).days
    fake.diary_by_date = {day_int: [_ukha_row()]}
    fake.extra_foods["32564525"] = {
        "food_name": "Милти Уха с Лососем",
        "serving_id": "29443488",
        "serving_description": "1 serving",
        "measurement_description": "serving",
        "number_of_units": "1",
        "metric_serving_amount": "0",
        "metric_serving_unit": "",
        "calories": "30",
        "protein": "3",
        "fat": "1",
        "carbohydrate": "4",
    }
    monkeypatch.setattr(pet_router, "build_client", lambda: fake)
    monkeypatch.setattr("fatsecret_client.load_tokens", lambda: ("tok", "sec"))
    body = _log({**FOOD, "name": "Милти Уха с Лососем", "grams": 400, "target": "fatsecret", "dry_run": True}).json()
    assert body["planned"]["line_count"] == 3
    assert body["planned"]["hint"]
    creates = [call for call in body["planned"]["calls"] if call["method"] == "food_entry.create"]
    assert len(creates) == 3
    assert all(call["params"]["food_id"] != 32564525 for call in creates)


def test_log_validation():
    response = _log({**FOOD, "meal": "brunch", "target": "hub"})
    assert response.status_code == 400
    response = _log({**FOOD, "date": "15.12.2026", "target": "hub"})
    assert response.status_code == 400
    response = _log({**FOOD, "grams": 0, "target": "hub"})
    assert response.status_code == 400
