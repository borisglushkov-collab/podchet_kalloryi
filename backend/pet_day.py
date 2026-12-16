"""День питания для питомца: снимок хаба плюс журнал, без двойного учёта."""

from __future__ import annotations

from typing import Any

MEAL_ORDER = ("breakfast", "lunch", "dinner", "other")

_MEAL_ALIASES = {
    "breakfast": "breakfast",
    "завтрак": "breakfast",
    "lunch": "lunch",
    "обед": "lunch",
    "dinner": "dinner",
    "ужин": "dinner",
    "snack": "other",
    "перекус": "other",
    "other": "other",
}


def meal_key(raw: Any) -> str:
    key = str(raw or "").strip().lower()
    return _MEAL_ALIASES.get(key, "other")


def _num(value: Any, default: float = 0.0) -> float:
    try:
        if value in (None, ""):
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _name(value: Any) -> str:
    return " ".join(str(value or "").split()).casefold()


def _out(value: float) -> int | float:
    rounded = round(float(value), 1)
    if rounded == int(rounded):
        return int(rounded)
    return rounded


def _item_grams(item: dict[str, Any]) -> float:
    estimated = _num(item.get("grams_estimated"), default=-1)
    if estimated > 0:
        return estimated
    metric = _num(item.get("metric_serving_grams"))
    units = item.get("units")
    if units in (None, ""):
        units = item.get("number_of_units")
    units_n = _num(units)
    if metric > 0 and 0 < units_n < 20:
        return metric * units_n
    return _num(item.get("grams"))


def _item_kcal(item: dict[str, Any]) -> float:
    if "kcal" in item and item.get("kcal") not in (None, ""):
        return _num(item.get("kcal"))
    return _num(item.get("calories"))


def _macro(item: dict[str, Any], *keys: str) -> float:
    for key in keys:
        if item.get(key) not in (None, ""):
            return _num(item.get(key))
    return 0.0


def _public_item(item: dict[str, Any], *, source: str) -> dict[str, Any]:
    return {
        "name": str(item.get("name") or "").strip(),
        "grams": _out(_item_grams(item) if source == "fatsecret" else _num(item.get("grams"))),
        "kcal": _out(_item_kcal(item)),
        "protein": _out(_macro(item, "protein", "protein_g")),
        "fat": _out(_macro(item, "fat", "fat_g")),
        "carbs": _out(_macro(item, "carbs", "carbs_g")),
        "source": source,
    }


def _entry_ids(entry: dict[str, Any]) -> set[str]:
    found: list[str] = []
    raw = entry.get("fatsecret_food_entry_ids")
    if isinstance(raw, list):
        found.extend(str(item).strip() for item in raw if str(item).strip())
    single = str(entry.get("fatsecret_food_entry_id") or "").strip()
    if single:
        found.append(single)
    return set(found)


def _snap_entry_id(item: dict[str, Any]) -> str:
    return str(item.get("food_entry_id") or item.get("fatsecret_food_entry_id") or "").strip()


def _same_food(snapshot_item: dict[str, Any], journal_entry: dict[str, Any], meal: str) -> bool:
    if meal_key(journal_entry.get("meal")) != meal:
        return False
    snap_entry = str(snapshot_item.get("food_entry_id") or snapshot_item.get("fatsecret_food_entry_id") or "")
    journal_entry_id = str(journal_entry.get("fatsecret_food_entry_id") or "")
    if snap_entry and journal_entry_id and snap_entry == journal_entry_id:
        return True
    if _name(snapshot_item.get("name")) != _name(journal_entry.get("name")):
        return False
    kcal_close = abs(_item_kcal(snapshot_item) - _num(journal_entry.get("kcal"))) <= 1.0
    grams_close = abs(_item_grams(snapshot_item) - _num(journal_entry.get("grams"))) <= 0.6
    return kcal_close or grams_close


def build_pet_day(day: str, snapshot: dict[str, Any] | None, journal_entries: list[dict[str, Any]]) -> dict[str, Any]:
    nutrition = {}
    if isinstance(snapshot, dict):
        raw = snapshot.get("nutrition")
        if isinstance(raw, dict):
            nutrition = raw
    grouped: dict[str, list[dict[str, Any]]] = {meal: [] for meal in MEAL_ORDER}
    pool: list[tuple[str, dict[str, Any]]] = []
    for block in nutrition.get("meals") or []:
        if not isinstance(block, dict):
            continue
        meal = meal_key(block.get("meal") or block.get("meal_type"))
        for item in block.get("items") or []:
            if not isinstance(item, dict):
                continue
            if not str(item.get("name") or "").strip():
                continue
            public = _public_item(item, source="fatsecret")
            grouped[meal].append(public)
            pool.append((meal, item))

    used = [False] * len(pool)
    for entry in journal_entries:
        if not isinstance(entry, dict):
            continue
        if str(entry.get("date") or day) != day:
            continue
        if not str(entry.get("name") or "").strip():
            continue
        ids = _entry_ids(entry)
        meal_of_entry = meal_key(entry.get("meal"))
        id_hits = [
            index
            for index, (meal, snap_item) in enumerate(pool)
            if not used[index] and meal == meal_of_entry and _snap_entry_id(snap_item) in ids
        ]
        if id_hits:
            for index in id_hits:
                used[index] = True
            continue
        same_name = [
            index
            for index, (meal, snap_item) in enumerate(pool)
            if not used[index]
            and meal == meal_of_entry
            and _name(snap_item.get("name")) == _name(entry.get("name"))
        ]
        # Basic-tier log is up to three diary lines with the dish name. Their
        # calories sum to the journal row; one line's calories do not.
        if ids and same_name:
            total_kcal = sum(_item_kcal(pool[index][1]) for index in same_name)
            journal_kcal = _num(entry.get("kcal"))
            tolerance = max(5.0, abs(journal_kcal) * 0.08)
            if abs(total_kcal - journal_kcal) <= tolerance:
                for index in same_name:
                    used[index] = True
                continue
        matched = False
        for index, (meal, snap_item) in enumerate(pool):
            if used[index]:
                continue
            if _same_food(snap_item, entry, meal):
                used[index] = True
                matched = True
                break
        if matched:
            continue
        meal = meal_key(entry.get("meal"))
        grouped[meal].append(_public_item(entry, source="pet_journal"))

    meals = [{"meal": meal, "items": items} for meal, items in grouped.items() if items]
    flat = [item for block in meals for item in block["items"]]
    return {
        "date": day,
        "kcal": _out(sum(_num(item["kcal"]) for item in flat)),
        "protein": _out(sum(_num(item["protein"]) for item in flat)),
        "fat": _out(sum(_num(item["fat"]) for item in flat)),
        "carbs": _out(sum(_num(item["carbs"]) for item in flat)),
        "meals": meals,
    }
