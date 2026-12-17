"""Merge daily health snapshots without losing auto-collected source data."""

from __future__ import annotations

from typing import Any


def _nutrition_item_count(nutrition: dict[str, Any] | None) -> int:
    if not nutrition:
        return 0
    total = 0
    for meal in nutrition.get("meals") or []:
        if isinstance(meal, dict):
            total += len(meal.get("items") or [])
    return total


def _merge_nutrition(
    existing: dict[str, Any] | None,
    incoming: dict[str, Any] | None,
) -> dict[str, Any] | None:
    if not incoming:
        return existing
    if not existing:
        return incoming

    incoming_count = _nutrition_item_count(incoming)
    existing_count = _nutrition_item_count(existing)
    incoming_source = incoming.get("source")
    existing_source = existing.get("source")

    if incoming_source == "fatsecret":
        return incoming
    # Hub client sync often rebuilds meals without source=fatsecret. Never let an
    # equal/smaller non-FatSecret payload replace a FatSecret diary.
    if existing_source == "fatsecret" and incoming_source != "fatsecret":
        if incoming_count > existing_count:
            return incoming
        return existing
    if incoming_count >= existing_count:
        return incoming
    return existing


def _merge_bp_reading_lists(*groups: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    seen: set[tuple[str, int, int]] = set()
    for group in groups:
        for item in group or []:
            if not item.get("systolic") or not item.get("diastolic"):
                continue
            key = (str(item.get("measured_at") or ""), int(item["systolic"]), int(item["diastolic"]))
            if key in seen:
                continue
            seen.add(key)
            merged.append(dict(item))
    # Drop date-only MedM stubs when a timed reading exists for the same day+values.
    timed_keys = {
        (str(r.get("measured_at") or "")[:10], int(r["systolic"]), int(r["diastolic"]))
        for r in merged
        if "T" in str(r.get("measured_at") or "")
    }
    if timed_keys:
        merged = [
            r
            for r in merged
            if "T" in str(r.get("measured_at") or "")
            or (str(r.get("measured_at") or "")[:10], int(r["systolic"]), int(r["diastolic"])) not in timed_keys
        ]
    merged.sort(key=lambda r: str(r.get("measured_at") or ""), reverse=True)
    return merged


def _bp_latest(readings: list[dict[str, Any]], fallback: dict[str, Any] | None = None) -> dict[str, Any] | None:
    if readings:
        return readings[0]
    return fallback


def _merge_blood_pressure(
    existing: dict[str, Any] | None,
    incoming: dict[str, Any] | None,
) -> dict[str, Any] | None:
    if not incoming:
        return existing
    if not existing:
        out = dict(incoming)
        out.pop("cleared_medm", None)
        if out.get("latest") is None and not (out.get("readings_today") or []):
            out.pop("latest", None)
        return out

    existing_list = list(existing.get("readings_today") or [])
    incoming_list = list(incoming.get("readings_today") or [])

    # Explicit empty MedM collect for the day — drop stale MedM / date-only stubs.
    if incoming.get("cleared_medm"):
        kept = [
            r
            for r in existing_list
            if str(r.get("source") or "") in {"manual", "csv"}
            or (
                str(r.get("source") or "") not in {"medm_bp", "auto"}
                and "T" in str(r.get("measured_at") or "")
            )
        ]
        readings = _merge_bp_reading_lists(kept)
        latest = _bp_latest(readings, None)
        merged = {**existing, "readings_today": readings}
        merged.pop("cleared_medm", None)
        if latest:
            merged["latest"] = latest
        else:
            merged.pop("latest", None)
        return merged

    # Timed MedM scrape is authoritative for that calendar day — drop prior MedM
    # rows for the same dates (including date-only stubs from the old parser).
    medm_dates = {
        str(r.get("measured_at") or "")[:10]
        for r in incoming_list
        if str(r.get("source") or "") == "medm_bp" and "T" in str(r.get("measured_at") or "")
    }
    if medm_dates:
        existing_list = [
            r
            for r in existing_list
            if not (
                str(r.get("source") or "") == "medm_bp"
                and str(r.get("measured_at") or "")[:10] in medm_dates
            )
        ]

    readings = _merge_bp_reading_lists(existing_list, incoming_list)
    latest = _bp_latest(readings, incoming.get("latest") or existing.get("latest"))
    merged = {**existing, **incoming, "readings_today": readings}
    merged.pop("cleared_medm", None)
    if latest:
        merged["latest"] = latest
    else:
        merged.pop("latest", None)
    return merged


def _merge_steps(existing: dict[str, Any] | None, incoming: dict[str, Any] | None) -> dict[str, Any] | None:
    if not incoming:
        return existing
    if not existing:
        return incoming
    # Cloud collect is authoritative — never keep a higher stale total.
    if incoming.get("source") == "mi_fitness":
        return incoming
    if existing.get("source") == "mi_fitness" and incoming.get("source") != "mi_fitness":
        return existing
    incoming_count = (incoming.get("count") if isinstance(incoming, dict) else None) or 0
    existing_count = (existing.get("count") if isinstance(existing, dict) else None) or 0
    if incoming_count >= existing_count:
        return incoming
    return existing


def _merge_activity(
    existing: dict[str, Any] | None,
    incoming: dict[str, Any] | None,
) -> dict[str, Any] | None:
    if not incoming:
        return existing
    if not existing:
        return incoming
    if incoming.get("source") == "mi_fitness":
        return incoming
    if existing.get("source") == "mi_fitness" and incoming.get("source") == "manual":
        return existing
    incoming_steps = incoming.get("steps")
    existing_steps = existing.get("steps")
    if incoming_steps is None:
        return existing
    if existing_steps is None:
        return incoming
    if int(incoming_steps) >= int(existing_steps):
        return incoming
    return existing


def _positive_minutes(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        minutes = int(value)
    except (TypeError, ValueError):
        return None
    if minutes <= 0:
        return None
    return minutes


def _sleep_minutes(value: Any) -> int | None:
    if not isinstance(value, dict):
        return None
    for key in ("total_min", "duration_min"):
        minutes = _positive_minutes(value.get(key))
        if minutes is not None:
            return minutes
    return None


def _merge_sleep(existing: Any, incoming: Any) -> dict[str, Any] | None:
    """Keep a saved night when this collect did not return one.

    Mi Fitness sometimes answers «Обновить» with an empty or failed sleep
    payload. That becomes ``None`` or ``{}`` and must not delete a night
    already stored. A newer payload that has a duration still replaces it,
    including when the new duration is shorter.
    """
    if isinstance(incoming, dict) and _sleep_minutes(incoming) is not None:
        return incoming
    if isinstance(existing, dict) and existing:
        return existing
    if isinstance(incoming, dict) and incoming:
        return incoming
    return None


def _nonempty_workouts(value: Any) -> list[dict[str, Any]] | None:
    if not isinstance(value, list):
        return None
    rows = [item for item in value if isinstance(item, dict) and item]
    return rows or None


def _merge_workouts(existing: Any, incoming: Any) -> list[Any] | None:
    """Keep saved workouts when the sport-record fetch is empty or failed.

    A non-empty incoming list is the cloud's current set and replaces the old one.
    """
    incoming_rows = _nonempty_workouts(incoming)
    if incoming_rows is not None:
        return incoming_rows
    existing_rows = _nonempty_workouts(existing)
    if existing_rows is not None:
        return existing if isinstance(existing, list) else existing_rows
    if isinstance(incoming, list):
        return []
    if isinstance(existing, list):
        return existing
    return None


def _is_blank_cloud_metric(key: str, value: Any) -> bool:
    """Client sync often sends {} for unset metrics — never wipe richer auto data."""
    if not isinstance(value, dict):
        return False
    if key == "weight":
        return value.get("kg") is None
    if key == "body_composition":
        return value.get("weight_kg") is None and value.get("kg") is None
    if key == "heart_rate":
        return (
            value.get("avg") is None
            and value.get("min") is None
            and value.get("max") is None
            and value.get("latest") is None
        )
    return False


def merge_snapshots(existing: dict[str, Any] | None, incoming: dict[str, Any]) -> dict[str, Any]:
    """Merge incoming snapshot into existing without dropping richer auto-collected fields."""
    if not existing:
        return {k: v for k, v in incoming.items() if v is not None or k == "weight"}

    out = dict(existing)
    for key, value in incoming.items():
        if key == "date":
            out["date"] = value
            continue
        # An explicit empty scale day may clear weight. Sleep and workouts must not:
        # a failed or empty Mi Fitness response is not "the user has no data".
        if key == "weight" and value is None:
            out.pop("weight", None)
            continue
        if key == "sleep":
            merged_sleep = _merge_sleep(existing.get("sleep"), value)
            if merged_sleep is None:
                out.pop("sleep", None)
            else:
                out["sleep"] = merged_sleep
            continue
        if key == "workouts":
            merged_workouts = _merge_workouts(existing.get("workouts"), value)
            if merged_workouts is None:
                out.pop("workouts", None)
            else:
                out["workouts"] = merged_workouts
            continue
        if value is None:
            continue
        if key in {"weight", "body_composition", "heart_rate"} and _is_blank_cloud_metric(key, value):
            continue
        if key == "nutrition":
            merged = _merge_nutrition(existing.get("nutrition"), value if isinstance(value, dict) else None)
            if merged is not None:
                out["nutrition"] = merged
        elif key == "blood_pressure":
            merged = _merge_blood_pressure(existing.get("blood_pressure"), value if isinstance(value, dict) else None)
            if merged is not None:
                out["blood_pressure"] = merged
        elif key == "steps":
            merged = _merge_steps(existing.get("steps"), value if isinstance(value, dict) else None)
            if merged is not None:
                out["steps"] = merged
        elif key == "activity":
            merged = _merge_activity(existing.get("activity"), value if isinstance(value, dict) else None)
            if merged is not None:
                out["activity"] = merged
        elif key == "notes" and not str(value).strip():
            continue
        else:
            out[key] = value

    if incoming.get("generated_at"):
        out["generated_at"] = incoming["generated_at"]
    if incoming.get("source"):
        out["source"] = incoming["source"]
    return out
