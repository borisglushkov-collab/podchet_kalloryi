"""Новые адреса /api/pet для Android-приложения «Робот-питомец».

Авторизация только здесь: заголовок X-Pet-Token сверяется с PET_API_TOKEN.
Если переменная пустая, маршруты открыты, чтобы деплой без токена ничего не сломал.
Остальной хаб, слияние снимков и коллектор не затрагиваются.
"""

from __future__ import annotations

import hmac
import logging
import math
import os
from datetime import date as Date
from datetime import timedelta
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import BaseModel

from food_search_service import search_food
from health_day_store import day_store
from pet_day import build_pet_day
from pet_fatsecret_write import (
    PetFatSecretError,
    build_client,
    delete_journal_entries,
    entry_ids_of,
    explain_fatsecret_error,
    list_user_foods,
    log_custom_food,
    plan_log,
    tokens_present,
)
from pet_food_journal import journal

logger = logging.getLogger(__name__)

_MEALS = {"breakfast", "lunch", "dinner", "other"}
_TARGETS = {"auto", "fatsecret", "hub"}


def api_version() -> str:
    path = Path(__file__).resolve().parent / "VERSION"
    if path.is_file():
        text = path.read_text(encoding="utf-8").strip()
        if text:
            return text.splitlines()[0].strip()
    return "0.0.0"


def require_pet_token(x_pet_token: Annotated[str | None, Header()] = None) -> None:
    expected = (os.getenv("PET_API_TOKEN") or "").strip()
    if not expected:
        return
    provided = (x_pet_token or "").strip().encode("utf-8")
    if not hmac.compare_digest(provided, expected.encode("utf-8")):
        raise HTTPException(status_code=401, detail="Invalid pet token")


router = APIRouter(prefix="/api/pet", dependencies=[Depends(require_pet_token)])


class PetFoodLogIn(BaseModel):
    name: str = ""
    grams: float = 0
    kcal: float = 0
    protein: float = 0
    fat: float = 0
    carbs: float = 0
    meal: str = ""
    date: str = ""
    target: str = "auto"
    dry_run: bool = False
    food_id: str | int | None = None
    serving_id: str | int | None = None
    number_of_units: float | None = None


def _finite(value: float, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        raise HTTPException(status_code=400, detail=f"{field} must be a number")
    if float(value) < 0:
        raise HTTPException(status_code=400, detail=f"{field} must be >= 0")
    return float(value)


def _validated(body: PetFoodLogIn) -> dict[str, Any]:
    name = (body.name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="name is required")
    if len(name) > 200:
        raise HTTPException(status_code=400, detail="name is too long")
    grams = _finite(body.grams, "grams")
    if grams <= 0:
        raise HTTPException(status_code=400, detail="grams must be > 0")
    meal = (body.meal or "").strip().lower()
    if meal not in _MEALS:
        raise HTTPException(status_code=400, detail="meal must be breakfast|lunch|dinner|other")
    target = (body.target or "auto").strip().lower()
    if target not in _TARGETS:
        raise HTTPException(status_code=400, detail="target must be auto|fatsecret|hub")
    try:
        day = Date.fromisoformat((body.date or "").strip())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="date must be YYYY-MM-DD") from exc
    return {
        "name": name,
        "grams": grams,
        "kcal": _finite(body.kcal, "kcal"),
        "protein": _finite(body.protein, "protein"),
        "fat": _finite(body.fat, "fat"),
        "carbs": _finite(body.carbs, "carbs"),
        "meal": meal,
        "date": day.isoformat(),
        "target": target,
        "dry_run": bool(body.dry_run),
        "food_id": str(body.food_id).strip() if body.food_id not in (None, "") else "",
        "serving_id": str(body.serving_id).strip() if body.serving_id not in (None, "") else "",
        "number_of_units": None
        if body.number_of_units is None
        else _finite(body.number_of_units, "number_of_units"),
    }


def _journal_fields(fields: dict[str, Any], **extra: Any) -> dict[str, Any]:
    payload = {
        "name": fields["name"],
        "grams": fields["grams"],
        "kcal": fields["kcal"],
        "protein": fields["protein"],
        "fat": fields["fat"],
        "carbs": fields["carbs"],
        "meal": fields["meal"],
        "date": fields["date"],
    }
    payload.update(extra)
    return payload


def resolve_would_target(target: str, connected: bool) -> str:
    if target == "hub":
        return "hub"
    if target == "fatsecret":
        return "fatsecret"
    return "fatsecret" if connected else "hub"


async def collect_after_fatsecret_write(target: Date) -> str | None:
    """Тот же сбор, что POST /api/health/collect-now, без изменения коллектора."""
    from data_collector import collect_for_date, user_local_date

    if target == user_local_date():
        try:
            await collect_for_date(target - timedelta(days=1))
        except Exception:
            logger.exception("pet: yesterday collect failed")
    try:
        result = await collect_for_date(target)
    except Exception as exc:
        logger.exception("pet: collect failed")
        return str(exc)
    if isinstance(result, dict) and result.get("error"):
        return str(result["error"])
    return None


def _save_journal(fields: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return journal.add(_journal_fields(fields, **extra))


def _kept_in_journal(fields: dict[str, Any], message: str, **extra: Any) -> dict[str, Any]:
    """FatSecret отказал — строка всё равно остаётся в журнале хаба."""
    saved = _save_journal(fields, error=message, **extra)
    if fields["target"] == "fatsecret":
        response: dict[str, Any] = {
            "ok": False,
            "target_used": "fatsecret",
            "journal_id": saved["id"],
            "error": message,
        }
    else:
        response = {
            "ok": True,
            "target_used": "hub",
            "journal_id": saved["id"],
            "error": message,
        }
    if saved.get("fatsecret_food_entry_ids"):
        response["fatsecret_food_entry_id"] = saved.get("fatsecret_food_entry_id")
        response["fatsecret_food_entry_ids"] = saved["fatsecret_food_entry_ids"]
    return response


def _public_write(created: dict[str, Any]) -> dict[str, Any]:
    public = {
        "logged": created.get("logged"),
        "planned_logged": created.get("planned_logged"),
        "logged_source": created.get("logged_source"),
        "requested": created.get("requested"),
        "deviation_percent": created.get("deviation_percent"),
        "note": created.get("note"),
        "line_count": created.get("line_count"),
        "hint": created.get("hint"),
        "matched_food": created.get("matched_food"),
        "fatsecret_food_ids": created.get("fatsecret_food_ids"),
        "fatsecret_food_entry_ids": created.get("fatsecret_food_entry_ids"),
    }
    if created.get("read_back_error"):
        public["read_back_error"] = created["read_back_error"]
    return public


@router.get("/health")
async def pet_health() -> dict[str, Any]:
    connected = tokens_present()
    return {
        "ok": True,
        "version": api_version(),
        "fatsecret_connected": connected,
        "fatsecret_write_available": connected,
    }


@router.get("/food/search")
async def pet_food_search(q: str = Query("")) -> dict[str, Any]:
    try:
        return await search_food(q)
    except Exception as exc:
        logger.exception("Pet food search error")
        raise HTTPException(status_code=502, detail=f"Ошибка поиска продуктов: {exc}") from exc


@router.get("/food/mine")
async def pet_food_mine(q: str = Query("")) -> dict[str, Any]:
    try:
        client = build_client()
    except PetFatSecretError as exc:
        raise HTTPException(status_code=502, detail=exc.message) from exc
    if client is None:
        return {"ok": True, "items": [], "error": "FatSecret не подключён"}
    try:
        items = list_user_foods(client, q)
    except PetFatSecretError as exc:
        raise HTTPException(status_code=502, detail=exc.message) from exc
    return {"ok": True, "items": items}


@router.post("/food/log")
async def pet_food_log(body: PetFoodLogIn) -> dict[str, Any]:
    fields = _validated(body)
    connected = tokens_present()
    would = resolve_would_target(fields["target"], connected)
    if fields["dry_run"]:
        if would != "fatsecret":
            return {
                "ok": True,
                "target_used": "dry_run",
                "would_target": would,
                "planned": {"calls": [], "storage": "hub_journal"},
            }
        try:
            client = build_client()
        except PetFatSecretError as exc:
            return {
                "ok": False,
                "target_used": "dry_run",
                "would_target": would,
                "error": exc.message,
                "planned": exc.planned or {"calls": []},
            }
        if client is None:
            return {
                "ok": False,
                "target_used": "dry_run",
                "would_target": "hub",
                "error": "FatSecret не подключён",
                "planned": {"calls": [], "storage": "hub_journal"},
            }
        try:
            planned = plan_log(client, fields, execute_writes=False)
        except PetFatSecretError as exc:
            return {
                "ok": False,
                "target_used": "dry_run",
                "would_target": would,
                "error": exc.message,
                "planned": exc.planned or {"calls": []},
            }
        return {
            "ok": True,
            "target_used": "dry_run",
            "would_target": would,
            "planned": planned,
            "number_of_units": planned.get("number_of_units"),
            "expected_kcal": planned.get("expected_kcal"),
        }

    if would == "hub":
        offline = fields["target"] == "auto" and not connected
        saved = _save_journal(fields, error="FatSecret не подключён" if offline else None)
        response = {"ok": True, "target_used": "hub", "journal_id": saved["id"]}
        if offline:
            response["error"] = "FatSecret не подключён"
        return response

    try:
        client = build_client()
    except PetFatSecretError as exc:
        return _kept_in_journal(fields, explain_fatsecret_error(exc))
    if client is None:
        return _kept_in_journal(fields, "FatSecret не подключён")

    try:
        created = log_custom_food(client, fields)
    except PetFatSecretError as exc:
        orphans = [str(item) for item in (getattr(exc, "orphans", None) or []) if str(item).strip()]
        extra: dict[str, Any] = {}
        if orphans:
            extra["fatsecret_food_entry_id"] = orphans[0]
            extra["fatsecret_food_entry_ids"] = orphans
        return _kept_in_journal(fields, exc.message, **extra)

    saved = _save_journal(
        fields,
        fatsecret_food_id=created["fatsecret_food_id"],
        fatsecret_food_ids=created.get("fatsecret_food_ids"),
        fatsecret_food_entry_id=created["fatsecret_food_entry_id"],
        fatsecret_food_entry_ids=created.get("fatsecret_food_entry_ids"),
    )
    response: dict[str, Any] = {
        "ok": True,
        "target_used": "fatsecret",
        "fatsecret_food_id": created["fatsecret_food_id"],
        "fatsecret_food_entry_id": created["fatsecret_food_entry_id"],
        "journal_id": saved["id"],
    }
    response.update(_public_write(created))
    collect_error = await collect_after_fatsecret_write(Date.fromisoformat(fields["date"]))
    if collect_error:
        response["collect_error"] = collect_error
    return response


@router.delete("/food/log/{journal_id}")
async def pet_food_log_delete(journal_id: str) -> dict[str, Any]:
    existing = journal.get(journal_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="journal entry not found")
    entry_ids = entry_ids_of(existing)
    deleted: list[str] = []
    already_missing: list[str] = []
    still_present: list[str] = []
    if entry_ids:
        try:
            client = build_client()
        except PetFatSecretError as exc:
            raise HTTPException(status_code=502, detail=exc.message) from exc
        if client is None:
            raise HTTPException(status_code=502, detail="FatSecret не подключён")
        report = delete_journal_entries(client, entry_ids, Date.fromisoformat(str(existing["date"])))
        deleted = report["deleted_ids"]
        already_missing = report["already_missing_ids"]
        still_present = report["still_present_ids"]
        if still_present:
            journal.set_fatsecret_entry_ids(journal_id, still_present)
            result = {
                "ok": False,
                "journal_id": journal_id,
                "deleted_ids": deleted,
                "already_missing_ids": already_missing,
                "still_present_ids": still_present,
                "error": "Часть строк дневника осталась в FatSecret",
            }
            if deleted:
                result["fatsecret_food_entry_id"] = deleted[0]
                result["fatsecret_food_entry_ids"] = deleted
            collect_error = await collect_after_fatsecret_write(Date.fromisoformat(str(existing["date"])))
            if collect_error:
                result["collect_error"] = collect_error
            return result
        collect_error = await collect_after_fatsecret_write(Date.fromisoformat(str(existing["date"])))
    else:
        collect_error = None
    removed = journal.delete(journal_id)
    if removed is None:
        raise HTTPException(status_code=404, detail="journal entry not found")
    result = {
        "ok": True,
        "journal_id": journal_id,
        "deleted_ids": deleted,
        "already_missing_ids": already_missing,
        "still_present_ids": still_present,
    }
    if deleted:
        result["fatsecret_food_entry_id"] = deleted[0]
        result["fatsecret_food_entry_ids"] = deleted
    if collect_error:
        result["collect_error"] = collect_error
    return result


@router.get("/day/{date}")
async def pet_day(date: str) -> dict[str, Any]:
    try:
        parsed = Date.fromisoformat(date)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="date must be YYYY-MM-DD") from exc
    iso = parsed.isoformat()
    snapshot = day_store.get(iso)
    return build_pet_day(iso, snapshot, journal.for_date(iso))
