"""Запись в дневник FatSecret для «Робот-питомец».

Вызывает food.create.v2 и food_entry.create через уже сохранённый токен хаба.
Чтение дневника и OAuth-ключи не меняются. Тесты подставляют клиент и не ходят в сеть.
"""

from __future__ import annotations

import logging
from datetime import date
from typing import Any

logger = logging.getLogger(__name__)

_FALLBACK_MARKERS = (
    "premier",
    "permission",
    "not authorized",
    "not authorised",
    "invalid token",
    "invalid access",
    "invalid signature",
    "subscription",
    "upgrade",
    "tariff",
    "quota",
    "rate limit",
    "too many requests",
    "forbidden",
    "timed out",
    "timeout",
    "connection",
    "network",
    "temporarily unavailable",
    "max retries",
    "name resolution",
)


class PetFatSecretError(Exception):
    def __init__(self, message: str, *, fallback: bool) -> None:
        super().__init__(message)
        self.message = message
        self.fallback = fallback


def tokens_present() -> bool:
    try:
        from fatsecret_client import load_tokens
    except Exception:
        logger.warning("FatSecret client import failed", exc_info=True)
        return False
    try:
        tokens = load_tokens()
    except Exception:
        logger.warning("FatSecret tokens are unreadable", exc_info=True)
        return False
    return bool(tokens and tokens[0] and tokens[1])


def build_client() -> Any | None:
    """OAuth-клиент пользователя хаба. None, если токен не сохранён. Сеть не вызывает."""
    try:
        from fatsecret import Fatsecret
        from fatsecret_client import CONSUMER_KEY, CONSUMER_SECRET, load_tokens
    except Exception as exc:
        raise PetFatSecretError(f"FatSecret клиент недоступен: {exc}", fallback=True) from exc
    try:
        tokens = load_tokens()
    except Exception as exc:
        raise PetFatSecretError(f"Не удалось прочитать токен FatSecret: {exc}", fallback=True) from exc
    if not tokens or not tokens[0] or not tokens[1]:
        return None
    return Fatsecret(
        CONSUMER_KEY,
        CONSUMER_SECRET,
        session_token=(tokens[0], tokens[1]),
        auth="oauth1",
    )


def is_fallback_error(exc: BaseException) -> bool:
    """Ошибки прав, тарифа и сети — повод для отката в журнал при target=auto."""
    try:
        from fatsecret.errors import AuthenticationError, PremierRequiredError, ScopeRequiredError

        if isinstance(exc, (AuthenticationError, PremierRequiredError, ScopeRequiredError)):
            return True
    except Exception:
        pass
    try:
        import requests

        if isinstance(exc, requests.RequestException):
            return True
    except Exception:
        pass
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return True
    text = str(exc).lower()
    if any(marker in text for marker in _FALLBACK_MARKERS):
        return True
    code = getattr(exc, "code", None)
    try:
        code_i = int(code) if code is not None else None
    except (TypeError, ValueError):
        code_i = None
    if code_i is not None and 2 <= code_i <= 10:
        return True
    status = getattr(exc, "status_code", None)
    if status in {401, 402, 403, 408, 429}:
        return True
    if isinstance(status, int) and status >= 500:
        return True
    return False


def _guard(exc: Exception) -> PetFatSecretError:
    if isinstance(exc, PetFatSecretError):
        return exc
    return PetFatSecretError(str(exc) or exc.__class__.__name__, fallback=is_fallback_error(exc))


def format_amount(grams: float) -> str:
    rounded = round(float(grams), 3)
    if rounded == int(rounded):
        return str(int(rounded))
    return f"{rounded:.3f}".rstrip("0").rstrip(".")


def date_int(day: date) -> int:
    """Дни с 1970-01-01 — то, что FatSecret ждёт в food_entry.create."""
    return (day - date(1970, 1, 1)).days


def _as_dict(obj: Any) -> dict[str, Any]:
    if obj is None:
        return {}
    if isinstance(obj, dict):
        return obj
    if hasattr(obj, "model_dump"):
        dumped = obj.model_dump()
        if isinstance(dumped, dict):
            return dumped
    if hasattr(obj, "to_dict"):
        dumped = obj.to_dict()
        if isinstance(dumped, dict):
            return dumped
    return {}


def _food_id(payload: Any) -> str:
    if isinstance(payload, bool) or payload is None:
        raise PetFatSecretError("FatSecret не вернул food_id", fallback=True)
    if isinstance(payload, int):
        return str(payload)
    if isinstance(payload, float) and payload.is_integer():
        return str(int(payload))
    if isinstance(payload, str) and payload.strip():
        return payload.strip()
    data = _as_dict(payload)
    raw = data.get("value", data.get("food_id"))
    if isinstance(raw, dict):
        raw = raw.get("value", raw.get("food_id"))
    if raw not in (None, ""):
        return str(raw).strip()
    raise PetFatSecretError("FatSecret не вернул food_id", fallback=True)


def _as_api_id(value: str) -> int | str:
    text = str(value).strip()
    if text.isdigit():
        return int(text)
    return text


def _num(value: Any) -> float:
    try:
        if value in (None, ""):
            return 0.0
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _serving_list(food: Any) -> list[Any]:
    servings = getattr(food, "servings", None)
    if servings is None and isinstance(food, dict):
        servings = food.get("servings")
    raw = getattr(servings, "serving", None)
    if raw is None:
        raw = _as_dict(servings).get("serving")
    if raw is None:
        return []
    if isinstance(raw, list):
        return raw
    return [raw]


def _serving_id(food: Any, grams: float) -> str:
    best: str | None = None
    best_score: float | None = None
    for serving in _serving_list(food):
        data = _as_dict(serving)
        sid = data.get("serving_id")
        if sid in (None, ""):
            continue
        unit = str(data.get("metric_serving_unit") or "").strip().lower()
        amount = _num(data.get("metric_serving_amount"))
        if unit in {"g", "ml", "г", "мл"} and amount > 0:
            score = abs(amount - grams)
        else:
            score = 10_000.0
        if best is None or best_score is None or score < best_score:
            best = str(sid)
            best_score = score
    if not best:
        raise PetFatSecretError("FatSecret не вернул serving_id", fallback=True)
    return best


def _create_food(client: Any, **kwargs: Any) -> Any:
    profile = getattr(client, "profile_foods", None)
    if profile is not None and hasattr(profile, "create_v2"):
        return profile.create_v2(**kwargs)
    foods = getattr(client, "foods", None)
    if foods is not None and hasattr(foods, "create_v2"):
        return foods.create_v2(**kwargs)
    if hasattr(client, "food_create_v2"):
        return client.food_create_v2(**kwargs)
    raise PetFatSecretError("Клиент FatSecret не умеет food.create.v2", fallback=True)


def _get_food(client: Any, food_id: str) -> Any:
    foods = getattr(client, "foods", None)
    if foods is None or not hasattr(foods, "get_v2"):
        raise PetFatSecretError("Клиент FatSecret не умеет food.get.v2", fallback=True)
    try:
        return foods.get_v2(food_id=food_id)
    except TypeError:
        return foods.get_v2(food_id)


def _entry_id(payload: Any) -> str:
    items = payload if isinstance(payload, list) else [payload]
    for item in items:
        if item is None:
            continue
        raw = getattr(item, "food_entry_id", None)
        if raw in (None, ""):
            raw = _as_dict(item).get("food_entry_id")
        if raw not in (None, ""):
            return str(raw)
    raise PetFatSecretError("FatSecret не вернул food_entry_id", fallback=True)


def planned_food_call(fields: dict[str, Any]) -> dict[str, Any]:
    day = fields["date"] if isinstance(fields["date"], date) else date.fromisoformat(str(fields["date"]))
    amount = format_amount(float(fields["grams"]))
    return {
        "method": "food.create.v2",
        "food_name": fields["name"],
        "serving_size": f"{amount} g",
        "serving_amount": amount,
        "serving_amount_unit": "g",
        "calories": fields["kcal"],
        "protein": fields["protein"],
        "fat": fields["fat"],
        "carbohydrate": fields["carbs"],
        "meal": fields["meal"],
        "date": day.isoformat(),
        "date_int": date_int(day),
        "number_of_units": 1,
        "entry_method": "food_entry.create",
    }


def log_custom_food(client: Any, fields: dict[str, Any]) -> dict[str, str]:
    """Свой продукт food.create.v2 и одна порция food_entry.create. Сеть — только через client."""
    plan = planned_food_call(fields)
    day = date.fromisoformat(plan["date"])
    create_kwargs = {
        "brand_name": "custom",
        "food_name": plan["food_name"],
        "serving_size": plan["serving_size"],
        "calories": float(plan["calories"]),
        "fat": float(plan["fat"]),
        "carbohydrate": float(plan["carbohydrate"]),
        "protein": float(plan["protein"]),
        "serving_amount": plan["serving_amount"],
        "serving_amount_unit": "g",
    }
    try:
        created = _create_food(client, **create_kwargs)
    except Exception as exc:
        raise _guard(exc) from exc
    try:
        food_id = _food_id(created)
    except PetFatSecretError:
        raise
    try:
        food = _get_food(client, food_id)
        serving_id = _serving_id(food, float(fields["grams"]))
        diary = client.diary
        entries = diary.entry_create_v1(
            food_id=_as_api_id(food_id),
            food_entry_name=plan["food_name"],
            serving_id=_as_api_id(serving_id),
            number_of_units=1,
            meal=plan["meal"],
            date=day,
        )
        entry_id = _entry_id(entries)
    except PetFatSecretError:
        raise
    except Exception as exc:
        err = _guard(exc)
        raise PetFatSecretError(f"{err.message} (food_id={food_id})", fallback=err.fallback) from exc
    return {"fatsecret_food_id": food_id, "fatsecret_food_entry_id": entry_id}


def delete_food_entry(client: Any, food_entry_id: str) -> None:
    diary = getattr(client, "diary", None)
    if diary is None or not hasattr(diary, "entry_delete_v1"):
        raise PetFatSecretError("Клиент FatSecret не умеет food_entry.delete", fallback=True)
    try:
        result = diary.entry_delete_v1(food_entry_id=_as_api_id(food_entry_id))
    except TypeError:
        try:
            result = diary.entry_delete_v1(food_entry_id)
        except Exception as exc:
            raise _guard(exc) from exc
    except Exception as exc:
        raise _guard(exc) from exc
    if result is False:
        raise PetFatSecretError("FatSecret не удалил запись дневника", fallback=True)
