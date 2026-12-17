"""Запись в дневник FatSecret для «Робот-питомец».

Ключ хаба — Basic, не Premier. Это проверено по ответу прода и по документации
Platform API (platform.fatsecret.com), а не по догадке:

- ``food.create`` и ``food.create.v2`` создают свой продукт с заданным КБЖУ.
  Оба помечены библиотекой как Premier. На этом ключе ``food.create.v2``
  возвращает Error 10 «Unknown method» — метод для ключа не включён
  (для OAuth2 тот же отказ был бы 207 Premier scope).
- ``foods.search`` v1 (параметр method = ``foods.search``) на Basic есть.
  ``region`` и ``language`` у этой версии в документации стоят в блоке
  Premier Exclusive, а тариф Basic — только база US и английский
  (platform.fatsecret.com/api-editions). Поэтому ``region=RU`` не переключает
  каталог, а кириллица ищется по американским названиям и возвращает чужие
  продукты (milk, picadillo). Это не ошибка подписи: битая подпись была бы
  Error 8, а поиск ответил списком продуктов. ``foods.search.v2`` и новее
  на Basic тоже дают Error 10.
- ``food.get.v2`` и ``food_entry.create`` / ``food_entry.delete`` на Basic
  работают. Калории строки дневника считаются из продукта и ``number_of_units``,
  отдельного поля «калории записи» у ``food_entry.create`` нет.
  Имя, которое видно в дневнике, задаёт ``food_entry_name`` — туда пишется
  название блюда как его прислал бот.

Точное КБЖУ одним своим продуктом поэтому недоступно. Запись собирается
из трёх готовых US-продуктов (белок, жир, углеводы) с одним и тем же
``food_entry_name``. Белки, жиры и углеводы попадают в граммы запроса;
калории выходят из таблиц этих продуктов и могут отличаться на несколько
процентов. Отклонение возвращается в ответе.

Тесты подставляют клиент и не ходят в сеть.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from datetime import date, timedelta
from typing import Any

logger = logging.getLogger(__name__)

_FALLBACK_MARKERS = (
    "premier",
    "unknown method",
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

# English queries on purpose: Basic search is the US catalog. Cyrillic is only
# stored as food_entry_name, never sent as search_expression.
# Several English queries per macro. The first hit that is both pure and close
# to 4/9/4 kcal per gram wins, so calories stay near the requested total.
# Egg white is only the backup: it is ~4.7 kcal per gram of protein.
_CARRIERS: tuple[dict[str, Any], ...] = (
    {
        "role": "protein",
        "queries": ("whey protein isolate", "egg white"),
        "macro": "protein",
        "kcal_per_gram": 4.0,
    },
    {"role": "fat", "queries": ("olive oil",), "macro": "fat", "kcal_per_gram": 9.0},
    {
        "role": "carb",
        "queries": ("granulated sugar", "white sugar"),
        "macro": "carbohydrate",
        "kcal_per_gram": 4.0,
    },
)

_DESC_NUTRIENTS = re.compile(
    r"Calories:\s*([0-9]+(?:\.[0-9]+)?)\s*kcal\s*\|\s*"
    r"Fat:\s*([0-9]+(?:\.[0-9]+)?)\s*g\s*\|\s*"
    r"Carbs:\s*([0-9]+(?:\.[0-9]+)?)\s*g\s*\|\s*"
    r"Protein:\s*([0-9]+(?:\.[0-9]+)?)\s*g",
    re.IGNORECASE,
)
_PER_100 = re.compile(r"per\s+100\s*g", re.IGNORECASE)
# "sugar-free popsicle" matches a sugar query and can look pure on a 4 kcal / 1 g carb ratio.
_NAME_REJECT = (
    "free",
    "popsicle",
    "cookie",
    "candy",
    "cereal",
    "chocolate",
    "drink",
    "soda",
    "bar",
    "syrup",
    "sauce",
    "yogurt",
    "yoghurt",
)
_METRIC_UNITS = {"g", "ml", "г", "мл"}

_cache_lock = threading.Lock()
_carrier_cache: dict[str, dict[str, Any]] = {}
_throttle_lock = threading.Lock()
_last_call_at = 0.0
_MIN_GAP = 0.35
_USER_LOCK = threading.Lock()
_USER_FOODS: list[dict[str, Any]] = []
_USER_FETCHED_AT = 0.0
_USER_TTL = 6 * 60 * 60
_HISTORY_DAYS = 60
_UNAVAILABLE_METHODS: set[str] = set()
_LIST_METHODS = (
    "foods.get_recently_eaten",
    "foods.get_most_eaten",
    "foods.get_favorites",
)
_ONE_LINE_HINT = (
    "Одной строкой это блюдо не найдено в дневнике FatSecret. "
    "Запись собрана из трёх продуктов. "
    "Добавьте блюдо один раз в приложении FatSecret — следующие такие записи будут одной строкой."
)
_GRAMS_IN_TEXT = re.compile(r"(\d+(?:[.,]\d+)?)\s*(?:g|гр|г)\b", re.IGNORECASE)


class PetFatSecretError(Exception):
    def __init__(self, message: str, *, fallback: bool, planned: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.fallback = fallback
        self.planned = planned


def clear_carrier_cache() -> None:
    with _cache_lock:
        _carrier_cache.clear()


def set_min_gap(seconds: float) -> None:
    global _MIN_GAP
    _MIN_GAP = max(0.0, float(seconds))


def set_history_days(days: int) -> None:
    global _HISTORY_DAYS
    _HISTORY_DAYS = max(0, int(days))


def clear_user_food_cache() -> None:
    global _USER_FETCHED_AT
    with _USER_LOCK:
        _USER_FOODS.clear()
        _USER_FETCHED_AT = 0.0
        _UNAVAILABLE_METHODS.clear()


def remember_user_foods(foods: list[dict[str, Any]]) -> None:
    """Mark the in-memory catalog fresh. Tests use this so a log does not scan 60 days."""
    global _USER_FETCHED_AT
    with _USER_LOCK:
        _USER_FOODS.clear()
        _USER_FOODS.extend(foods)
        _USER_FETCHED_AT = time.monotonic()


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
    """Ошибки прав, тарифа и сети — повод сохранить строку в журнале хаба."""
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
    if code_i is not None and 2 <= code_i <= 12:
        return True
    if code_i is not None and 101 <= code_i <= 109:
        return True
    status = getattr(exc, "status_code", None)
    if status in {401, 402, 403, 408, 429}:
        return True
    if isinstance(status, int) and status >= 500:
        return True
    return False


def explain_fatsecret_error(exc: BaseException) -> str:
    """Текст для оператора: почему дневник не принял запись и что с ней стало."""
    text = str(exc).strip() or exc.__class__.__name__
    code = getattr(exc, "code", None)
    try:
        code_i = int(code) if code is not None else None
    except (TypeError, ValueError):
        code_i = None
    low = text.lower()
    if code_i == 10 or "unknown method" in low:
        return (
            "FatSecret Error 10 (Unknown method): метод не входит в тариф этого ключа. "
            "food.create и food.create.v2 создают свой продукт и доступны только на Premier, "
            "поэтому точные калории отдельным полем записать нельзя. "
            "Строка сохранена в журнале хаба и в дневник FatSecret не попала. "
            f"Ответ API: {text}"
        )
    if code_i == 207 or "premier" in low:
        return (
            "FatSecret требует Premier для этого метода. "
            "Строка сохранена в журнале хаба и в дневник не попала. "
            f"Ответ API: {text}"
        )
    if is_fallback_error(exc):
        return f"FatSecret не принял запись, строка сохранена в журнале хаба. Ответ API: {text}"
    return text


def _guard(exc: Exception, planned: dict[str, Any] | None = None) -> PetFatSecretError:
    if isinstance(exc, PetFatSecretError):
        if planned and exc.planned is None:
            exc.planned = planned
        return exc
    return PetFatSecretError(
        explain_fatsecret_error(exc),
        fallback=is_fallback_error(exc),
        planned=planned,
    )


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


def _num(value: Any) -> float:
    try:
        if value in (None, ""):
            return 0.0
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _as_api_id(value: Any) -> int | str:
    text = str(value).strip()
    if text.isdigit():
        return int(text)
    return text


def _food_list(payload: Any) -> list[dict[str, Any]]:
    data = _as_dict(payload)
    foods = data.get("foods", data)
    foods = _as_dict(foods) if not isinstance(foods, list) else {"food": foods}
    raw = foods.get("food") if isinstance(foods, dict) else None
    if raw is None and isinstance(payload, list):
        raw = payload
    if raw is None:
        return []
    if isinstance(raw, list):
        return [_as_dict(item) for item in raw if _as_dict(item)]
    item = _as_dict(raw)
    return [item] if item else []


def _serving_list(food: Any) -> list[dict[str, Any]]:
    data = _as_dict(food)
    servings = data.get("servings")
    raw = _as_dict(servings).get("serving") if not isinstance(servings, list) else servings
    if raw is None:
        return []
    if isinstance(raw, list):
        return [_as_dict(item) for item in raw if _as_dict(item)]
    item = _as_dict(raw)
    return [item] if item else []


def _parse_description(text: str) -> dict[str, float] | None:
    match = _DESC_NUTRIENTS.search(text or "")
    if not match:
        return None
    return {
        "kcal": float(match.group(1)),
        "fat": float(match.group(2)),
        "carbohydrate": float(match.group(3)),
        "protein": float(match.group(4)),
    }


def _folded_name(name: str) -> str:
    return " ".join(str(name or "").casefold().split())


def _name_ok(role: str, name: str) -> bool:
    folded = _folded_name(name)
    if not folded or any(bad in folded for bad in _NAME_REJECT):
        return False
    if role == "carb":
        if folded in {"sugar", "sugars"}:
            return True
        return any(
            token in folded
            for token in ("granulated sugar", "sugar, granulated", "sugars, granulated", "white sugar")
        )
    if role == "fat":
        return "oil" in folded
    if role == "protein":
        return any(token in folded for token in ("whey", "egg white", "protein isolate"))
    return False


def _per100_ok(role: str, per: dict[str, float]) -> bool:
    """Reject foods whose per-100 g table is not the carrier we asked for.

    A sugar-free popsicle can be ~4 kcal and ~1 g carb per 100 g, which is a
    perfect 4 kcal/g carb ratio and still not sugar (~100 g carb, ~387 kcal).
    """
    kcal = per["kcal"]
    protein = per["protein"]
    fat = per["fat"]
    carbs = per["carbohydrate"]
    if role == "carb":
        return carbs >= 95 and 360 <= kcal <= 420 and fat <= 1 and protein <= 1
    if role == "fat":
        return fat >= 95 and 800 <= kcal <= 920 and protein <= 1 and carbs <= 1
    if role == "protein":
        if "egg white" in _folded_name(per.get("name") or ""):
            ratio = kcal / protein if protein else 99.0
            return protein >= 10 and fat <= 2 and carbs <= 2 and 4.0 <= ratio <= 5.2
        if protein < 75:
            return False
        ratio = kcal / protein if protein else 99.0
        return 3.6 <= ratio <= 4.6 and fat <= 8 and carbs <= 10
    return False


def _description_per100(hit: dict[str, Any]) -> dict[str, float] | None:
    text = str(hit.get("food_description") or "")
    if not _PER_100.search(text):
        return None
    parsed = _parse_description(text)
    if not parsed:
        return None
    parsed["name"] = str(hit.get("food_name") or "")
    return parsed


def _serving_per100(serving: dict[str, Any], name: str) -> dict[str, float] | None:
    metric = _num(serving.get("metric_serving_amount"))
    if metric <= 0:
        return None
    scale = 100.0 / metric
    return {
        "kcal": _num(serving.get("calories")) * scale,
        "protein": _num(serving.get("protein")) * scale,
        "fat": _num(serving.get("fat")) * scale,
        "carbohydrate": _num(serving.get("carbohydrate")) * scale,
        "name": name,
    }


def _serving_basis(serving: dict[str, Any]) -> float:
    """How many ``number_of_units`` the serving's nutrition stands for.

    When ``measurement_description`` is ``g`` or ``ml``, FatSecret treats
    ``number_of_units`` as grams/ml, not as a multiple of the 100 g serving.
    0.228 on a 100 g olive-oil serving was stored as 0.228 g. The nutrition
    block is for ``metric_serving_amount`` of those units (usually 100).
    A named portion (``measurement_description`` ``serving``) uses the
    serving's own ``number_of_units``, usually 1.
    """
    measurement = str(serving.get("measurement_description") or "").strip().lower()
    metric = _num(serving.get("metric_serving_amount"))
    declared = _num(serving.get("number_of_units"))
    if measurement in _METRIC_UNITS:
        if metric > 0:
            return metric
        if declared > 0:
            return declared
        return 0.0
    if declared > 0:
        return declared
    return 1.0


def _hit_acceptable(hit: dict[str, Any], role: str) -> bool:
    if not _name_ok(role, str(hit.get("food_name") or "")):
        return False
    per = _description_per100(hit)
    if per is None:
        return False
    return _per100_ok(role, per)


def _pick_serving(food: dict[str, Any], role: str, macro: str, name: str) -> dict[str, Any] | None:
    best: dict[str, Any] | None = None
    best_score: float | None = None
    for serving in _serving_list(food):
        sid = serving.get("serving_id")
        if sid in (None, "", 0, "0"):
            continue
        unit = str(serving.get("metric_serving_unit") or "").strip().lower()
        if unit not in _METRIC_UNITS:
            continue
        per100 = _serving_per100(serving, name)
        if per100 is None or not _per100_ok(role, per100):
            continue
        if _num(serving.get(macro)) <= 0 or _serving_basis(serving) <= 0:
            continue
        measurement = str(serving.get("measurement_description") or "").strip().lower()
        metric = _num(serving.get("metric_serving_amount"))
        score = 0.0
        if measurement in _METRIC_UNITS:
            score += 2.0
        score -= abs(metric - 100.0) / 100.0
        if best is None or best_score is None or score > best_score:
            best = serving
            best_score = score
    return best


def _entry_id(payload: Any) -> str:
    """Документированный ответ — ``food_entry_id.value``. Библиотека иногда ждёт список."""
    if isinstance(payload, list):
        for item in payload:
            try:
                return _entry_id(item)
            except PetFatSecretError:
                continue
        raise PetFatSecretError("FatSecret не вернул food_entry_id", fallback=True)
    data = _as_dict(payload)
    raw = data.get("food_entry_id", data.get("value"))
    if isinstance(raw, dict):
        raw = raw.get("value", raw.get("food_entry_id"))
    if raw not in (None, ""):
        return str(raw).strip()
    entries = data.get("food_entries")
    nested = _as_dict(entries).get("food_entry") if not isinstance(entries, list) else entries
    if isinstance(nested, list):
        for item in nested:
            found = _as_dict(item).get("food_entry_id")
            if found not in (None, ""):
                return str(found).strip()
    elif isinstance(nested, dict) and nested.get("food_entry_id") not in (None, ""):
        return str(nested["food_entry_id"]).strip()
    raise PetFatSecretError("FatSecret не вернул food_entry_id", fallback=True)


def _error_code(exc: BaseException) -> int | None:
    code = getattr(exc, "code", None)
    try:
        return int(code) if code is not None else None
    except (TypeError, ValueError):
        return None


def _is_too_many(exc: BaseException) -> bool:
    if _error_code(exc) == 12:
        return True
    text = str(exc).lower()
    return "too many actions" in text or "error 12" in text


def _is_unknown_method(exc: BaseException) -> bool:
    if _error_code(exc) == 10:
        return True
    return "unknown method" in str(exc).lower()


def _wait_gap() -> None:
    global _last_call_at
    with _throttle_lock:
        now = time.monotonic()
        wait = _MIN_GAP - (now - _last_call_at)
        if wait < 0:
            wait = 0.0
        _last_call_at = now + wait
    if wait > 0:
        time.sleep(wait)


def _raw_call(call: Any, params: dict[str, Any], http: str) -> Any:
    try:
        return call(dict(params), method=http)
    except TypeError:
        return call(dict(params))


def _api(client: Any, params: dict[str, Any], *, http: str) -> Any:
    call = getattr(client, "_call", None)
    if call is None:
        raise PetFatSecretError("Клиент FatSecret не умеет вызывать методы Platform API", fallback=True)
    delay = 0.5
    for attempt in range(5):
        _wait_gap()
        try:
            return _raw_call(call, params, http)
        except Exception as exc:
            if _is_too_many(exc) and attempt < 4:
                time.sleep(delay)
                delay = min(8.0, delay * 2)
                continue
            raise


def _call_record(params: dict[str, Any], *, http: str, executed: bool, **extra: Any) -> dict[str, Any]:
    record = {
        "method": params["method"],
        "http": http,
        "executed": executed,
        "params": dict(params),
    }
    record.update(extra)
    return record


def _food_entry_rows(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [_as_dict(item) for item in payload if _as_dict(item)]
    data = _as_dict(payload)
    raw = data.get("food_entries", data)
    block = _as_dict(raw) if not isinstance(raw, list) else {"food_entry": raw}
    entries = block.get("food_entry") if isinstance(block, dict) else None
    if isinstance(entries, dict):
        entries = [entries]
    if not isinstance(entries, list):
        return []
    return [_as_dict(item) for item in entries if _as_dict(item)]


def _read_stored(
    client: Any,
    day: date,
    entry_ids: list[str],
    calls: list[dict[str, Any]],
) -> dict[str, float] | None:
    """Sum calories and macros FatSecret actually stored for these entry ids."""
    wanted = {str(item) for item in entry_ids}
    last_error: Exception | None = None
    payload: Any = None
    used: dict[str, Any] | None = None
    for method in ("food_entries.get", "food_entries.get.v2"):
        params = {"method": method, "date": date_int(day), "format": "json"}
        try:
            payload = _api(client, params, http="GET")
        except PetFatSecretError as exc:
            last_error = exc
            continue
        except Exception as exc:
            last_error = exc
            continue
        used = params
        break
    if used is None:
        if last_error is not None:
            raise _guard(last_error) from last_error
        return None
    calls.append(_call_record(used, http="GET", executed=True))
    rows = [row for row in _food_entry_rows(payload) if str(row.get("food_entry_id") or "") in wanted]
    if len(rows) < len(wanted):
        return None
    return {
        "kcal": round(sum(_num(row.get("calories")) for row in rows), 2),
        "protein": round(sum(_num(row.get("protein")) for row in rows), 2),
        "fat": round(sum(_num(row.get("fat")) for row in rows), 2),
        "carbs": round(sum(_num(row.get("carbohydrate") if row.get("carbohydrate") not in (None, "") else row.get("carbs")) for row in rows), 2),
    }


def _search_params(query: str) -> dict[str, Any]:
    # No region and no language: both are Premier Exclusive on foods.search v1
    # and Basic ignores them, staying on the US English catalog.
    return {
        "method": "foods.search",
        "search_expression": query,
        "page_number": 0,
        "max_results": 20,
        "format": "json",
    }


def _get_params(food_id: int | str) -> dict[str, Any]:
    return {"method": "food.get.v2", "food_id": food_id, "format": "json"}


def _create_params(
    *,
    food_id: int | str,
    serving_id: int | str,
    name: str,
    units: float,
    meal: str,
    day: date,
) -> dict[str, Any]:
    return {
        "method": "food_entry.create",
        "food_id": food_id,
        "food_entry_name": name,
        "serving_id": serving_id,
        "number_of_units": units,
        "meal": meal,
        "date": date_int(day),
        "format": "json",
    }


def _resolve_carrier(client: Any, spec: dict[str, Any], calls: list[dict[str, Any]]) -> dict[str, Any]:
    role = str(spec["role"])
    with _cache_lock:
        cached = _carrier_cache.get(role)
    if cached is not None:
        return dict(cached)
    macro = str(spec["macro"])
    ranked: list[dict[str, Any]] = []
    for query in spec["queries"]:
        params = _search_params(str(query))
        try:
            payload = _api(client, params, http="GET")
        except PetFatSecretError:
            raise
        except Exception as exc:
            raise _guard(exc) from exc
        calls.append(_call_record(params, http="GET", executed=True))
        hits = [hit for hit in _food_list(payload) if _hit_acceptable(hit, role)]
        ranked.extend(hits)
        if hits:
            break
    if not ranked:
        quoted = ", ".join(str(query) for query in spec["queries"])
        raise PetFatSecretError(
            f"foods.search не нашёл US-продукт для запроса «{quoted}». "
            "Без него Basic-ключ не может набрать КБЖУ: свой продукт (food.create) этому ключу недоступен.",
            fallback=True,
        )
    last_error: Exception | None = None
    for hit in ranked[:3]:
        food_id = _as_api_id(hit.get("food_id"))
        get_params = _get_params(food_id)
        try:
            food_payload = _api(client, get_params, http="GET")
        except PetFatSecretError:
            raise
        except Exception as exc:
            last_error = exc
            continue
        calls.append(_call_record(get_params, http="GET", executed=True))
        food = _as_dict(food_payload.get("food") if isinstance(food_payload, dict) else food_payload)
        if not food:
            food = _as_dict(food_payload)
        food_name = str(food.get("food_name") or hit.get("food_name") or "")
        if not _name_ok(role, food_name):
            continue
        serving = _pick_serving(food, role, macro, food_name)
        if serving is None:
            continue
        basis = _serving_basis(serving)
        if basis <= 0:
            continue
        carrier = {
            "role": role,
            "query": spec["queries"][0],
            "macro": spec["macro"],
            "food_id": food_id,
            "food_name": food_name,
            "serving_id": _as_api_id(serving.get("serving_id")),
            "measurement": str(serving.get("measurement_description") or "").strip().lower(),
            "basis": basis,
            "protein": _num(serving.get("protein")),
            "fat": _num(serving.get("fat")),
            "carbohydrate": _num(serving.get("carbohydrate")),
            "kcal": _num(serving.get("calories")),
            "metric_grams": _num(serving.get("metric_serving_amount")),
        }
        with _cache_lock:
            _carrier_cache[role] = dict(carrier)
        return carrier
    if last_error is not None:
        raise _guard(last_error) from last_error
    raise PetFatSecretError(
        f"food.get.v2 не вернул порцию в граммах для «{spec['queries'][0]}» "
        "(serving_id 0 в дневник ставить нельзя).",
        fallback=True,
    )


def _needed_roles(fields: dict[str, Any]) -> list[dict[str, Any]]:
    wanted = {
        "protein": _num(fields.get("protein")),
        "fat": _num(fields.get("fat")),
        "carbohydrate": _num(fields.get("carbs")),
    }
    if sum(wanted.values()) <= 0 and _num(fields.get("kcal")) <= 0 and _num(fields.get("grams")) > 0:
        return [spec for spec in _CARRIERS if spec["role"] == "carb"]
    return [spec for spec in _CARRIERS if wanted[str(spec["macro"])] > 0.05 or (
        sum(wanted.values()) <= 0 and _num(fields.get("kcal")) > 0 and spec["role"] == "carb"
    )]


def _allocate(carriers: list[dict[str, Any]], fields: dict[str, Any]) -> list[dict[str, Any]]:
    remaining = {
        "protein": _num(fields.get("protein")),
        "fat": _num(fields.get("fat")),
        "carbohydrate": _num(fields.get("carbs")),
    }
    by_role = {str(item["role"]): item for item in carriers}
    order = [spec["role"] for spec in _CARRIERS if spec["role"] in by_role]
    if sum(remaining.values()) <= 0:
        carrier = by_role.get("carb") or next(iter(by_role.values()))
        kcal = _num(fields.get("kcal"))
        grams = _num(fields.get("grams"))
        basis = _num(carrier.get("basis")) or 1.0
        if kcal > 0 and carrier["kcal"] > 0:
            units = kcal * basis / carrier["kcal"]
        elif carrier.get("measurement") in _METRIC_UNITS and grams > 0:
            units = grams
        elif carrier["metric_grams"] > 0 and grams > 0:
            units = grams / carrier["metric_grams"] * basis
        else:
            units = basis
        return [{**carrier, "units": round(units, 4)}]
    chosen: list[dict[str, Any]] = []
    for role in order:
        carrier = by_role[role]
        macro = str(carrier["macro"])
        per = _num(carrier.get(macro))
        basis = _num(carrier.get("basis")) or 1.0
        if per <= 0 or basis <= 0 or remaining[macro] <= 0.05:
            continue
        units = round(remaining[macro] * basis / per, 4)
        if units <= 0:
            continue
        for key in ("protein", "fat", "carbohydrate"):
            remaining[key] = max(0.0, remaining[key] - units / basis * _num(carrier.get(key)))
        chosen.append({**carrier, "units": units})
    if not chosen:
        raise PetFatSecretError("Не удалось подобрать порции FatSecret под переданные КБЖУ", fallback=True)
    return chosen


def _portion_scale(portion: dict[str, Any]) -> float:
    basis = _num(portion.get("basis")) or 1.0
    return _num(portion.get("units")) / basis


def _totals(portions: list[dict[str, Any]]) -> dict[str, float]:
    kcal = protein = fat = carbs = 0.0
    for portion in portions:
        scale = _portion_scale(portion)
        kcal += scale * _num(portion.get("kcal"))
        protein += scale * _num(portion.get("protein"))
        fat += scale * _num(portion.get("fat"))
        carbs += scale * _num(portion.get("carbohydrate"))
    return {
        "kcal": round(kcal, 2),
        "protein": round(protein, 2),
        "fat": round(fat, 2),
        "carbs": round(carbs, 2),
    }


def _deviation(actual: dict[str, float], fields: dict[str, Any]) -> dict[str, float]:
    requested = {
        "kcal": _num(fields.get("kcal")),
        "protein": _num(fields.get("protein")),
        "fat": _num(fields.get("fat")),
        "carbs": _num(fields.get("carbs")),
    }

    def percent(key: str) -> float:
        target = requested[key]
        got = actual[key]
        if target == 0:
            return 0.0 if got == 0 else 100.0
        return round((got - target) / target * 100.0, 2)

    return {key: percent(key) for key in requested}


def _note(deviation: dict[str, float]) -> str:
    return (
        "Имя блюда записано в food_entry_name без перевода. "
        "food.create и food.create.v2 на этом ключе недоступны (Premier, ответ Error 10 Unknown method), "
        "поэтому КБЖУ набраны отдельными строками дневника из готовых продуктов US-базы: "
        "белок, жир и углеводы, у каждой строки то же имя блюда. "
        f"Калории отличаются от присланных на {deviation['kcal']:+.2f}%: "
        "у food_entry.create нет поля калорий, они считаются из таблицы продукта. "
        "Для порции с measurement_description g/ml number_of_units — это граммы, не доли от 100 г. "
        "Белки, жиры и углеводы подгоняются этим числом. "
        "foods.search вызывается как method=foods.search без region и language: "
        "на Basic это US/English, кириллический запрос возвращает чужие продукты."
    )


def _requested(fields: dict[str, Any]) -> dict[str, float]:
    return {
        "kcal": _num(fields.get("kcal")),
        "protein": _num(fields.get("protein")),
        "fat": _num(fields.get("fat")),
        "carbs": _num(fields.get("carbs")),
    }


def normalize_food_name(name: str) -> str:
    text = str(name or "").casefold().replace("ё", "е").replace("Ё", "е")
    text = re.sub(r"[^0-9a-zа-я]+", " ", text)
    return " ".join(text.split())


def _grams_in_text(text: str) -> float:
    match = _GRAMS_IN_TEXT.search(text or "")
    if not match:
        return 0.0
    try:
        return float(match.group(1).replace(",", "."))
    except ValueError:
        return 0.0


def _food_from_diary_row(row: dict[str, Any], *, source: str) -> dict[str, Any] | None:
    food_id = str(row.get("food_id") or "").strip()
    serving_id = str(row.get("serving_id") or "").strip()
    name = str(row.get("food_entry_name") or row.get("food_name") or "").strip()
    if not food_id or not serving_id or not name:
        return None
    units = _num(row.get("number_of_units")) or 1.0
    if units <= 0:
        units = 1.0
    desc = str(row.get("food_entry_description") or row.get("serving_description") or "")
    grams = _grams_in_text(desc)
    measurement = ""
    metric = 0.0
    grams_per_unit = 0.0
    if units >= 20:
        measurement = "g"
        grams_per_unit = 1.0
        metric = 100.0
    elif grams > 0:
        measurement = "serving"
        grams_per_unit = grams
        metric = grams
    per = 1.0 / units
    return {
        "name": name,
        "key": normalize_food_name(name),
        "food_id": food_id,
        "serving_id": serving_id,
        "kcal": _num(row.get("calories")) * per,
        "protein": _num(row.get("protein")) * per,
        "fat": _num(row.get("fat")) * per,
        "carbohydrate": _num(row.get("carbohydrate") if row.get("carbohydrate") not in (None, "") else row.get("carbs")) * per,
        "grams_per_unit": grams_per_unit,
        "measurement": measurement,
        "metric_grams": metric,
        "basis": 1.0,
        "description": desc,
        "source": source,
    }


def _absorb_rows(found: dict[str, dict[str, Any]], rows: list[dict[str, Any]], *, source: str) -> None:
    for row in rows:
        food = _food_from_diary_row(row, source=source)
        if food is None:
            serving = _serving_list(row)
            if serving and not row.get("serving_id"):
                row = {**row, "serving_id": serving[0].get("serving_id")}
                food = _food_from_diary_row(row, source=source)
        if food is None:
            continue
        found[food["key"]] = food


def _list_user_methods(client: Any, calls: list[dict[str, Any]], found: dict[str, dict[str, Any]]) -> None:
    """Favorites, recent and most-eaten are Premier on this key and usually Error 10.

    Diary history below is the Basic path that already contains the RU food ids.
    """
    for method in _LIST_METHODS:
        if method in _UNAVAILABLE_METHODS:
            continue
        params = {"method": method, "format": "json"}
        try:
            payload = _api(client, params, http="GET")
        except Exception as exc:
            if _is_unknown_method(exc):
                _UNAVAILABLE_METHODS.add(method)
            else:
                logger.warning("pet: %s skipped: %s", method, exc)
            continue
        calls.append(_call_record(params, http="GET", executed=True))
        _absorb_rows(found, _food_list(payload), source=method)


def _scan_diary(client: Any, calls: list[dict[str, Any]], found: dict[str, dict[str, Any]], today: date) -> None:
    for offset in range(_HISTORY_DAYS):
        day = today - timedelta(days=offset)
        params = {"method": "food_entries.get", "date": date_int(day), "format": "json"}
        try:
            payload = _api(client, params, http="GET")
        except Exception as exc:
            logger.warning("pet: diary scan stopped at %s: %s", day.isoformat(), exc)
            break
        calls.append(_call_record(params, http="GET", executed=True))
        _absorb_rows(found, _food_entry_rows(payload), source="diary")


def _ensure_user_foods(client: Any, calls: list[dict[str, Any]], today: date) -> list[dict[str, Any]]:
    global _USER_FETCHED_AT
    with _USER_LOCK:
        fresh = _USER_FETCHED_AT > 0 and (time.monotonic() - _USER_FETCHED_AT) < _USER_TTL
        if fresh:
            return list(_USER_FOODS)
    found: dict[str, dict[str, Any]] = {}
    _list_user_methods(client, calls, found)
    _scan_diary(client, calls, found, today)
    with _USER_LOCK:
        _USER_FOODS.clear()
        _USER_FOODS.extend(found.values())
        _USER_FETCHED_AT = time.monotonic()
        return list(_USER_FOODS)


def match_user_food(foods: list[dict[str, Any]], name: str) -> dict[str, Any] | None:
    key = normalize_food_name(name)
    if not key:
        return None
    exact = [food for food in foods if food.get("key") == key]
    if exact:
        return exact[0]
    phrase = [food for food in foods if key in str(food.get("key") or "")]
    if not phrase:
        tokens = key.split()
        phrase = [food for food in foods if tokens and all(token in str(food.get("key") or "") for token in tokens)]
    if not phrase:
        return None
    phrase.sort(key=lambda food: len(str(food.get("key") or "")))
    return phrase[0]


def _grams_known(food: dict[str, Any]) -> bool:
    if str(food.get("measurement") or "") in _METRIC_UNITS:
        return True
    return _num(food.get("grams_per_unit")) > 0


def _apply_serving_size(food: dict[str, Any], serving: dict[str, Any]) -> dict[str, Any] | None:
    """Serving size in grams, or None when food.get still does not say.

    measurement_description g/ml means number_of_units is already grams.
    Otherwise a metric amount (or a description like "100 г") is one serving.
    """
    measurement = str(serving.get("measurement_description") or "").strip().lower()
    metric = _num(serving.get("metric_serving_amount"))
    metric_unit = str(serving.get("metric_serving_unit") or "").strip().lower()
    description = str(serving.get("serving_description") or food.get("description") or "")
    parsed = _grams_in_text(description)
    updated = dict(food)
    updated["description"] = description or str(food.get("description") or "")

    def _copy_nutrients(per: float) -> None:
        updated["kcal"] = _num(serving.get("calories")) * per
        updated["protein"] = _num(serving.get("protein")) * per
        updated["fat"] = _num(serving.get("fat")) * per
        updated["carbohydrate"] = _num(serving.get("carbohydrate")) * per

    if measurement in _METRIC_UNITS and metric > 0:
        updated["measurement"] = measurement
        updated["metric_grams"] = metric
        updated["grams_per_unit"] = 1.0
        updated["basis"] = 1.0
        _copy_nutrients(1.0 / metric)
        return updated
    if metric_unit in _METRIC_UNITS and metric > 0:
        updated["measurement"] = measurement or "serving"
        updated["metric_grams"] = metric
        updated["grams_per_unit"] = metric
        updated["basis"] = 1.0
        _copy_nutrients(1.0)
        return updated
    if parsed > 0:
        updated["measurement"] = measurement or "serving"
        updated["metric_grams"] = parsed
        updated["grams_per_unit"] = parsed
        updated["basis"] = 1.0
        _copy_nutrients(1.0)
        return updated
    return None


def _remember_enriched(food: dict[str, Any]) -> None:
    with _USER_LOCK:
        for index, item in enumerate(_USER_FOODS):
            if item.get("food_id") == food.get("food_id") and item.get("serving_id") == food.get("serving_id"):
                _USER_FOODS[index] = food
                return


def _enrich_measurement(client: Any, food: dict[str, Any], calls: list[dict[str, Any]]) -> dict[str, Any]:
    if _grams_known(food):
        return food
    params = _get_params(_as_api_id(food["food_id"]))
    try:
        payload = _api(client, params, http="GET")
    except Exception as exc:
        logger.warning("pet: food.get for %s skipped: %s", food.get("food_id"), exc)
        described = _grams_in_text(str(food.get("description") or ""))
        if described == 100:
            guessed = dict(food)
            guessed["grams_per_unit"] = 100.0
            guessed["metric_grams"] = 100.0
            guessed["measurement"] = "serving"
            guessed["basis"] = 1.0
            return guessed
        return food
    calls.append(_call_record(params, http="GET", executed=True))
    body = _as_dict(payload.get("food") if isinstance(payload, dict) else payload)
    if not body:
        body = _as_dict(payload)
    wanted = str(food.get("serving_id") or "")
    servings = [item for item in _serving_list(body) if str(item.get("serving_id") or "") not in {"", "0"}]
    chosen = next((item for item in servings if str(item.get("serving_id") or "") == wanted), None)
    if chosen is None and len(servings) == 1:
        chosen = servings[0]
    if chosen is None:
        return food
    applied = _apply_serving_size(food, chosen)
    if applied is None:
        return food
    _remember_enriched(applied)
    return applied


def units_for_grams(food: dict[str, Any], grams: float, number_of_units: float | None = None) -> float | None:
    """How many servings make `grams`, or None if that would be a guess.

    g/ml measurements count grams directly. A sized serving uses
    grams / metric_serving_amount (400 g of 100 g is 4). One serving is
    not assumed when the size is unknown.
    """
    if number_of_units is not None and number_of_units > 0:
        return round(float(number_of_units), 2)
    measurement = str(food.get("measurement") or "")
    if measurement in _METRIC_UNITS:
        return round(float(grams), 2)
    per = _num(food.get("grams_per_unit")) or _num(food.get("metric_grams"))
    if per > 0:
        return round(float(grams) / per, 2)
    if _grams_in_text(str(food.get("description") or "")) == 100:
        return round(float(grams) / 100.0, 2)
    return None


def _portion_from_food(food: dict[str, Any], fields: dict[str, Any]) -> dict[str, Any]:
    units = units_for_grams(food, _num(fields.get("grams")), fields.get("number_of_units"))
    return {
        "food_id": _as_api_id(food["food_id"]),
        "serving_id": _as_api_id(food["serving_id"]),
        "units": units,
        "basis": _num(food.get("basis")) or 1.0,
        "measurement": food.get("measurement") or "",
        "kcal": _num(food.get("kcal")),
        "protein": _num(food.get("protein")),
        "fat": _num(food.get("fat")),
        "carbohydrate": _num(food.get("carbohydrate")),
    }


def _explicit_food(fields: dict[str, Any]) -> dict[str, Any] | None:
    food_id = str(fields.get("food_id") or "").strip()
    serving_id = str(fields.get("serving_id") or "").strip()
    if not food_id and not serving_id:
        return None
    if not food_id or not serving_id:
        raise PetFatSecretError("food_id и serving_id указываются вместе", fallback=False)
    return {
        "name": fields["name"],
        "key": normalize_food_name(fields["name"]),
        "food_id": food_id,
        "serving_id": serving_id,
        "kcal": 0.0,
        "protein": 0.0,
        "fat": 0.0,
        "carbohydrate": 0.0,
        "grams_per_unit": 0.0,
        "measurement": "",
        "metric_grams": 0.0,
        "basis": 1.0,
        "source": "request",
    }


def _try_one_line(
    client: Any,
    fields: dict[str, Any],
    calls: list[dict[str, Any]],
    today: date,
) -> dict[str, Any] | None:
    explicit = _explicit_food(fields)
    if explicit is not None:
        if fields.get("number_of_units") in (None, "", 0):
            explicit = _enrich_measurement(client, explicit, calls)
            if units_for_grams(explicit, _num(fields.get("grams")), None) is None:
                return None
        return {"portion": _portion_from_food(explicit, fields), "matched": explicit}
    foods = _ensure_user_foods(client, calls, today)
    found = match_user_food(foods, str(fields.get("name") or ""))
    if found is None:
        return None
    found = _enrich_measurement(client, found, calls)
    if units_for_grams(found, _num(fields.get("grams")), fields.get("number_of_units")) is None:
        return None
    return {"portion": _portion_from_food(found, fields), "matched": found}


def list_user_foods(client: Any, query: str, today: date | None = None) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    foods = _ensure_user_foods(client, calls, today or date.today())
    key = normalize_food_name(query)
    if key:
        foods = [
            food
            for food in foods
            if key == food.get("key") or key in str(food.get("key") or "") or all(
                token in str(food.get("key") or "") for token in key.split()
            )
        ]
    foods = sorted(foods, key=lambda food: str(food.get("name") or ""))[:50]
    return [
        {
            "name": food["name"],
            "food_id": food["food_id"],
            "serving_id": food["serving_id"],
            "kcal": round(_num(food.get("kcal")), 2),
            "protein": round(_num(food.get("protein")), 2),
            "fat": round(_num(food.get("fat")), 2),
            "carbs": round(_num(food.get("carbohydrate")), 2),
            "grams": round(_num(food.get("grams_per_unit")), 2) or None,
            "measurement": food.get("measurement") or "",
            "source": food.get("source") or "",
        }
        for food in foods
    ]


def plan_log(client: Any, fields: dict[str, Any], *, execute_writes: bool) -> dict[str, Any]:
    """Собрать вызовы Platform API. При execute_writes=False дневник не меняется."""
    day = fields["date"] if isinstance(fields["date"], date) else date.fromisoformat(str(fields["date"]))
    calls: list[dict[str, Any]] = []
    hint: str | None = None
    matched: dict[str, Any] | None = None
    try:
        one = _try_one_line(client, fields, calls, day)
        if one is not None:
            portions = [one["portion"]]
            matched = one["matched"]
        else:
            carriers = [_resolve_carrier(client, spec, calls) for spec in _needed_roles(fields)]
            portions = _allocate(carriers, fields)
            hint = _ONE_LINE_HINT
    except PetFatSecretError as exc:
        exc.planned = {"calls": calls}
        raise
    create_params = [
        _create_params(
            food_id=portion["food_id"],
            serving_id=portion["serving_id"],
            name=str(fields["name"]),
            units=_num(portion["units"]),
            meal=str(fields["meal"]),
            day=day,
        )
        for portion in portions
    ]
    created_ids: list[str] = []
    food_ids: list[str] = []
    if execute_writes:
        try:
            for params, portion in zip(create_params, portions):
                try:
                    payload = _api(client, params, http="POST")
                except PetFatSecretError:
                    raise
                except Exception as exc:
                    raise _guard(exc) from exc
                calls.append(
                    _call_record(
                        params,
                        http="POST",
                        executed=True,
                        serving_measurement=portion.get("measurement") or "",
                        unit_basis=portion.get("basis"),
                    )
                )
                created_ids.append(_entry_id(payload))
                food_ids.append(str(params["food_id"]))
        except PetFatSecretError as exc:
            exc.orphans = _rollback(client, created_ids)
            exc.planned = {"calls": calls}
            raise
    else:
        for params, portion in zip(create_params, portions):
            calls.append(
                _call_record(
                    params,
                    http="POST",
                    executed=False,
                    serving_measurement=portion.get("measurement") or "",
                    unit_basis=portion.get("basis"),
                )
            )
            food_ids.append(str(params["food_id"]))
    planned = _totals(portions)
    actual: dict[str, float] | None = None
    read_error: str | None = None
    if execute_writes and created_ids:
        try:
            actual = _read_stored(client, day, created_ids, calls)
        except PetFatSecretError as exc:
            read_error = exc.message
        except Exception as exc:
            read_error = explain_fatsecret_error(exc)
    logged = actual if actual is not None else planned
    deviation = _deviation(logged, fields)
    logged_out = {"name": fields["name"], **logged}
    result: dict[str, Any] = {
        "calls": calls,
        "logged": logged_out,
        "planned_logged": {"name": fields["name"], **planned},
        "logged_source": "food_entries.get" if actual is not None else "planned",
        "requested": _requested(fields),
        "deviation_percent": deviation,
        "note": _note(deviation),
        "line_count": len(portions),
        "expected_kcal": round(_num(planned.get("kcal")), 2),
        "number_of_units": portions[0]["units"] if len(portions) == 1 else [item["units"] for item in portions],
    }
    if hint:
        result["hint"] = hint
    if matched:
        result["matched_food"] = {
            "name": matched.get("name"),
            "food_id": str(matched.get("food_id") or ""),
            "serving_id": str(matched.get("serving_id") or ""),
            "source": matched.get("source") or "",
        }
    if read_error:
        result["read_back_error"] = read_error
    if execute_writes:
        result["fatsecret_food_id"] = food_ids[0]
        result["fatsecret_food_ids"] = food_ids
        result["fatsecret_food_entry_id"] = created_ids[0]
        result["fatsecret_food_entry_ids"] = created_ids
    return result


def _rollback(client: Any, entry_ids: list[str]) -> list[str]:
    stuck: list[str] = []
    for entry_id in entry_ids:
        try:
            delete_food_entry(client, entry_id)
        except Exception:
            logger.warning("pet: failed to roll back FatSecret entry %s", entry_id, exc_info=True)
            stuck.append(str(entry_id))
    return stuck


def log_custom_food(client: Any, fields: dict[str, Any]) -> dict[str, Any]:
    """Записать блюдо в дневник. Сеть — только через client._call."""
    return plan_log(client, fields, execute_writes=True)


def _success_flag(payload: Any) -> bool | None:
    """True/False from a food_entry.delete body. None when the body is not a success flag.

    ``diary.entry_delete_v1`` collapses the real reply ``{"success": {"value": "1"}}``
    to False, because it only accepts ``success == 1``. The entry is already gone.
    """
    if payload is True:
        return True
    if payload is False or payload is None:
        return None
    data = _as_dict(payload)
    if not data or "success" not in data:
        return None
    success = data["success"]
    if isinstance(success, dict):
        success = success.get("value", success.get("success"))
    if success in (1, "1", True, "true", "True"):
        return True
    if success in (0, "0", False, "false", "False"):
        return False
    return None


def _missing_entry(exc: BaseException) -> bool:
    code = getattr(exc, "code", None)
    try:
        code_i = int(code) if code is not None else None
    except (TypeError, ValueError):
        code_i = None
    text = str(exc).lower()
    return code_i == 106 or "invalid id" in text or "could not be found" in text


def _day_entry_ids(client: Any, day: date) -> set[str] | None:
    last_error: Exception | None = None
    for method in ("food_entries.get", "food_entries.get.v2"):
        params = {"method": method, "date": date_int(day), "format": "json"}
        try:
            payload = _api(client, params, http="GET")
        except Exception as exc:
            last_error = exc
            continue
        return {
            str(row.get("food_entry_id")).strip()
            for row in _food_entry_rows(payload)
            if str(row.get("food_entry_id") or "").strip()
        }
    if last_error is not None:
        logger.warning("pet: food_entries.get after delete failed: %s", last_error)
    return None


def _post_delete(client: Any, food_entry_id: str) -> str:
    """Return api_ok, api_missing, or api_fail. Does not stop the caller."""
    params = {
        "method": "food_entry.delete",
        "food_entry_id": _as_api_id(food_entry_id),
        "format": "json",
    }
    try:
        payload = _api(client, params, http="POST")
    except PetFatSecretError as exc:
        return "api_missing" if _missing_entry(exc) else "api_fail"
    except Exception as exc:
        return "api_missing" if _missing_entry(exc) else "api_fail"
    flag = _success_flag(payload)
    if flag is True:
        return "api_ok"
    if flag is False:
        return "api_fail"
    return "api_unknown"


def delete_food_entry(client: Any, food_entry_id: str) -> None:
    """Delete one diary line. A nested success value counts as deleted; a missing id does too."""
    status = _post_delete(client, food_entry_id)
    if status == "api_fail":
        raise PetFatSecretError("FatSecret не удалил запись дневника", fallback=True)


def delete_journal_entries(client: Any, entry_ids: list[str], day: date) -> dict[str, list[str]]:
    """Delete every id. Already-missing ids are not an error. The day re-read wins over the flag."""
    ids = [str(item).strip() for item in entry_ids if str(item).strip()]
    before = _day_entry_ids(client, day)
    outcomes = {entry_id: _post_delete(client, entry_id) for entry_id in ids}
    after = _day_entry_ids(client, day)
    deleted: list[str] = []
    already_missing: list[str] = []
    still_present: list[str] = []
    for entry_id in ids:
        if after is not None:
            if entry_id in after:
                still_present.append(entry_id)
            elif before is not None and entry_id not in before:
                already_missing.append(entry_id)
            else:
                deleted.append(entry_id)
            continue
        if outcomes[entry_id] == "api_missing":
            already_missing.append(entry_id)
        elif outcomes[entry_id] == "api_ok":
            deleted.append(entry_id)
        else:
            still_present.append(entry_id)
    return {
        "deleted_ids": deleted,
        "already_missing_ids": already_missing,
        "still_present_ids": still_present,
    }


def entry_ids_of(row: dict[str, Any]) -> list[str]:
    found: list[str] = []
    raw = row.get("fatsecret_food_entry_ids")
    if isinstance(raw, list):
        found.extend(str(item).strip() for item in raw if str(item).strip())
    single = str(row.get("fatsecret_food_entry_id") or "").strip()
    if single and single not in found:
        found.insert(0, single)
    return found
