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
from datetime import date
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

_cache_lock = threading.Lock()
_carrier_cache: dict[str, dict[str, Any]] = {}


class PetFatSecretError(Exception):
    def __init__(self, message: str, *, fallback: bool, planned: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.fallback = fallback
        self.planned = planned


def clear_carrier_cache() -> None:
    with _cache_lock:
        _carrier_cache.clear()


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


def _score_hit(hit: dict[str, Any], macro: str, kcal_per_gram: float) -> float:
    parsed = _parse_description(str(hit.get("food_description") or ""))
    if not parsed:
        return -1.0
    amount = parsed.get(macro) or 0.0
    total = parsed["protein"] + parsed["fat"] + parsed["carbohydrate"]
    if amount <= 0 or total <= 0:
        return -1.0
    purity = amount / total
    density_error = abs((parsed["kcal"] / amount) - kcal_per_gram) / kcal_per_gram
    generic = 0.05 if str(hit.get("food_type") or "").strip().lower() == "generic" else 0.0
    per_100 = 0.05 if "100" in str(hit.get("food_description") or "") else 0.0
    return purity - 0.25 * density_error + generic + per_100


def _pick_serving(food: dict[str, Any], macro: str) -> dict[str, Any] | None:
    best: dict[str, Any] | None = None
    best_score: float | None = None
    for serving in _serving_list(food):
        sid = serving.get("serving_id")
        if sid in (None, "", 0, "0"):
            continue
        unit = str(serving.get("metric_serving_unit") or "").strip().lower()
        amount = _num(serving.get("metric_serving_amount"))
        if unit not in {"g", "ml", "г", "мл"} or amount <= 0:
            continue
        per = _num(serving.get(macro))
        if per <= 0:
            continue
        total = _num(serving.get("protein")) + _num(serving.get("fat")) + _num(serving.get("carbohydrate"))
        purity = per / total if total > 0 else 0.0
        closeness = -abs(amount - 100.0) / 100.0
        score = purity + 0.01 * closeness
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


def _api(client: Any, params: dict[str, Any], *, http: str) -> Any:
    call = getattr(client, "_call", None)
    if call is None:
        raise PetFatSecretError("Клиент FatSecret не умеет вызывать методы Platform API", fallback=True)
    try:
        return call(dict(params), method=http)
    except TypeError:
        return call(dict(params))


def _call_record(params: dict[str, Any], *, http: str, executed: bool) -> dict[str, Any]:
    return {
        "method": params["method"],
        "http": http,
        "executed": executed,
        "params": dict(params),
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
    ideal = float(spec["kcal_per_gram"])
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
        hits = [hit for hit in _food_list(payload) if _score_hit(hit, macro, ideal) > 0]
        ranked.extend(hits)
        if hits:
            best_hit = max(hits, key=lambda hit: _score_hit(hit, macro, ideal))
            if _score_hit(best_hit, macro, ideal) >= 0.9:
                break
    ranked.sort(key=lambda hit: _score_hit(hit, macro, ideal), reverse=True)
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
        serving = _pick_serving(food, str(spec["macro"]))
        if serving is None:
            continue
        carrier = {
            "role": role,
            "query": spec["queries"][0],
            "macro": spec["macro"],
            "food_id": food_id,
            "food_name": str(food.get("food_name") or hit.get("food_name") or spec["queries"][0]),
            "serving_id": _as_api_id(serving.get("serving_id")),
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
        if kcal > 0 and carrier["kcal"] > 0:
            units = kcal / carrier["kcal"]
        elif carrier["metric_grams"] > 0 and grams > 0:
            units = grams / carrier["metric_grams"]
        else:
            units = 1.0
        return [{**carrier, "units": round(units, 4)}]
    chosen: list[dict[str, Any]] = []
    for role in order:
        carrier = by_role[role]
        macro = str(carrier["macro"])
        per = _num(carrier.get(macro))
        if per <= 0 or remaining[macro] <= 0.05:
            continue
        units = round(remaining[macro] / per, 4)
        if units <= 0:
            continue
        for key in ("protein", "fat", "carbohydrate"):
            remaining[key] = max(0.0, remaining[key] - units * _num(carrier.get(key)))
        chosen.append({**carrier, "units": units})
    if not chosen:
        raise PetFatSecretError("Не удалось подобрать порции FatSecret под переданные КБЖУ", fallback=True)
    return chosen


def _totals(portions: list[dict[str, Any]]) -> dict[str, float]:
    kcal = protein = fat = carbs = 0.0
    for portion in portions:
        units = _num(portion.get("units"))
        kcal += units * _num(portion.get("kcal"))
        protein += units * _num(portion.get("protein"))
        fat += units * _num(portion.get("fat"))
        carbs += units * _num(portion.get("carbohydrate"))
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
        "Белки, жиры и углеводы подгоняются граммами number_of_units. "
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


def plan_log(client: Any, fields: dict[str, Any], *, execute_writes: bool) -> dict[str, Any]:
    """Собрать вызовы Platform API. При execute_writes=False дневник не меняется."""
    day = fields["date"] if isinstance(fields["date"], date) else date.fromisoformat(str(fields["date"]))
    calls: list[dict[str, Any]] = []
    try:
        carriers = [_resolve_carrier(client, spec, calls) for spec in _needed_roles(fields)]
        portions = _allocate(carriers, fields)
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
            for params in create_params:
                try:
                    payload = _api(client, params, http="POST")
                except PetFatSecretError:
                    raise
                except Exception as exc:
                    raise _guard(exc) from exc
                calls.append(_call_record(params, http="POST", executed=True))
                created_ids.append(_entry_id(payload))
                food_ids.append(str(params["food_id"]))
        except PetFatSecretError as exc:
            exc.orphans = _rollback(client, created_ids)
            exc.planned = {"calls": calls}
            raise
    else:
        for params in create_params:
            calls.append(_call_record(params, http="POST", executed=False))
            food_ids.append(str(params["food_id"]))
    logged = _totals(portions)
    deviation = _deviation(logged, fields)
    logged_out = {"name": fields["name"], **logged}
    result: dict[str, Any] = {
        "calls": calls,
        "logged": logged_out,
        "requested": _requested(fields),
        "deviation_percent": deviation,
        "note": _note(deviation),
    }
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


def entry_ids_of(row: dict[str, Any]) -> list[str]:
    found: list[str] = []
    raw = row.get("fatsecret_food_entry_ids")
    if isinstance(raw, list):
        found.extend(str(item).strip() for item in raw if str(item).strip())
    single = str(row.get("fatsecret_food_entry_id") or "").strip()
    if single and single not in found:
        found.insert(0, single)
    return found
