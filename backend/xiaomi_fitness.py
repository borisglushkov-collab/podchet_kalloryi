"""Fetch health data from Mi Fitness Cloud using encrypted API.

Uses the same protocol as mi-fitness-mcp: RC4-encrypted requests
with signed nonces against hlth.io.mi.com.
"""

from __future__ import annotations

import asyncio
import base64
import contextvars
import hashlib
import json
import logging
import os
import re
import struct
import time as _time
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Awaitable, Callable
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import httpx

from xiaomi_auth import XiaomiTokens

logger = logging.getLogger(__name__)

# httpx timeouts are raised as ReadTimeout("") — str(exc) is empty, which is
# why production logged "Mi Fitness fetch steps (...) failed:" with no reason.
#
# A hung call used to sit for the full 30s client timeout. Retrying that three
# times for steps and heart rate, on yesterday and today, would hold «Обновить»
# for minutes and can pass nginx proxy_read_timeout (200s). Each attempt waits
# at most 20s. One call is capped at 42s, so a timeout is retried once and a
# third try happens only when earlier attempts failed quickly. One day summary
# shares 60s, and «Обновить» also collects yesterday.
_MAX_ATTEMPTS = 3
_ATTEMPT_TIMEOUT_S = 20.0
_BACKOFF_S = (0.5, 1.0)
_CALL_BUDGET_S = 42.0
_DAY_BUDGET_S = 60.0
_MIN_RETRY_S = 2.0

_mi_deadline: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "mi_fitness_deadline", default=None
)

_SECRET_RE = re.compile(
    r"(?i)\b(passToken|pass_token|serviceToken|service_token|ssecurity|password|pwd|"
    r"cookie|userId|user_id|_nonce|signature|nonce)=([^&\s'\"<>]+)"
)

# ── RC4 + crypto (adapted from mi-fitness-mcp xiaomi_crypto.py) ──


def _rc4_crypt(key: bytes, payload: bytes) -> bytes:
    state = list(range(256))
    j = 0
    kl = len(key)
    for i in range(256):
        j = (j + state[i] + key[i % kl]) % 256
        state[i], state[j] = state[j], state[i]
    i = j = 0

    def _next() -> int:
        nonlocal i, j
        i = (i + 1) % 256
        j = (j + state[i]) % 256
        state[i], state[j] = state[j], state[i]
        return state[(state[i] + state[j]) % 256]

    for _ in range(1024):
        _next()
    return bytes(v ^ _next() for v in payload)


def _gen_nonce() -> bytes:
    raw = bytearray(os.urandom(8))
    raw.extend(struct.pack(">I", int(_time.time() // 60)))
    return bytes(raw)


def _signed_nonce(ssecurity: bytes, nonce: bytes) -> bytes:
    return hashlib.sha256(ssecurity + nonce).digest()


def _signature(method: str, path: str, values: dict[str, str], snonce: bytes) -> str:
    base = method + "&" + path + "&data=" + values["data"]
    if "rc4_hash__" in values:
        base += "&rc4_hash__=" + values["rc4_hash__"]
    base += "&" + base64.b64encode(snonce).decode()
    return base64.b64encode(hashlib.sha1(base.encode()).digest()).decode()


def _encrypt_form(
    method: str, path: str, payload: dict[str, Any], ssecurity: bytes, nonce: bytes
) -> str:
    snonce = _signed_nonce(ssecurity, nonce)
    form = {"data": json.dumps(payload, separators=(",", ":"))}
    form["rc4_hash__"] = _signature(method, path, form, snonce)
    encrypted = {
        k: base64.b64encode(_rc4_crypt(snonce, v.encode())).decode()
        for k, v in form.items()
    }
    encrypted["signature"] = _signature(method, path, encrypted, snonce)
    encrypted["_nonce"] = base64.b64encode(nonce).decode()
    return urlencode(encrypted)


# ── Login + API ──

_KNOWN_REGIONS = ["ru", "cn", "de", "i2", "sg", "us"]
_LOGIN_PREFIX = b"&&&START&&&"
_DEFAULT_TZ = "Europe/Moscow"


def _api_window(start_date: date, end_date: date, tz_name: str = _DEFAULT_TZ) -> tuple[int, int]:
    """Inclusive date range using [start 00:00, next-day 00:00) in local timezone."""
    zone = ZoneInfo(tz_name)
    start = datetime.combine(start_date, time.min, zone)
    end = datetime.combine(end_date + timedelta(days=1), time.min, zone)
    return int(start.timestamp()), int(end.timestamp())


def _parse_login(text: str) -> dict[str, Any]:
    raw = text.encode()
    if raw.startswith(_LOGIN_PREFIX):
        raw = raw[len(_LOGIN_PREFIX):]
    return json.loads(raw)


def format_mi_failure(exc: BaseException) -> str:
    """Exception type plus repr, with credentials stripped."""
    text = f"{type(exc).__name__}: {exc!r}"
    text = _SECRET_RE.sub(lambda match: f"{match.group(1)}=<redacted>", text)
    if len(text) > 400:
        text = text[:400] + "…"
    return text


def _mark_fetch_logged(exc: BaseException) -> BaseException:
    try:
        exc.mi_fetch_logged = True  # type: ignore[attr-defined]
    except Exception:
        pass
    return exc


def _is_transient_mi_error(exc: BaseException) -> bool:
    if isinstance(exc, (httpx.TimeoutException, httpx.TransportError)):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        return code in {408, 429} or code >= 500
    return False


def _span_label(start: date, end: date) -> str:
    if start == end:
        return start.isoformat()
    return f"{start.isoformat()}..{end.isoformat()}"


def _log_attempt(kind: str, on_date: str, attempt: int, attempts: int, exc: BaseException) -> None:
    logger.warning(
        "Mi Fitness fetch %s (%s) failed on attempt %d/%d: %s",
        kind,
        on_date,
        attempt,
        attempts,
        format_mi_failure(exc),
    )


def _log_final_failure(kind: str, on_date: str, exc: BaseException) -> None:
    if getattr(exc, "mi_fetch_logged", False):
        return
    logger.warning("Mi Fitness fetch %s (%s) failed: %s", kind, on_date, format_mi_failure(exc))


class _MiBudget:
    """Shared wall-clock cap for every Mi Fitness call in one day summary."""

    def __init__(self, seconds: float) -> None:
        self._seconds = seconds
        self._token: contextvars.Token[float | None] | None = None

    def __enter__(self) -> None:
        parent = _mi_deadline.get()
        child = _time.monotonic() + self._seconds
        if parent is not None:
            child = min(parent, child)
        self._token = _mi_deadline.set(child)

    def __exit__(self, *args: object) -> None:
        if self._token is not None:
            _mi_deadline.reset(self._token)


async def _retry_transient(
    operation: Callable[[float], Awaitable[Any]],
    *,
    kind: str,
    on_date: str,
    max_attempts: int | None = None,
    backoff_s: tuple[float, ...] | None = None,
    attempt_timeout_s: float | None = None,
    budget_s: float | None = None,
) -> Any:
    """Retry timeouts, connection errors and 5xx within a short time budget."""
    attempts = _MAX_ATTEMPTS if max_attempts is None else max_attempts
    pauses = _BACKOFF_S if backoff_s is None else backoff_s
    attempt_timeout = _ATTEMPT_TIMEOUT_S if attempt_timeout_s is None else attempt_timeout_s
    allowance = _CALL_BUDGET_S if budget_s is None else budget_s
    deadline = _time.monotonic() + allowance
    shared = _mi_deadline.get()
    if shared is not None:
        deadline = min(deadline, shared)

    last_exc: BaseException | None = None
    for attempt in range(1, attempts + 1):
        remaining = deadline - _time.monotonic()
        if attempt == 1 and remaining <= 0:
            exc = TimeoutError("Mi Fitness time budget exhausted")
            _log_attempt(kind, on_date, attempt, attempts, exc)
            raise _mark_fetch_logged(exc)
        if attempt > 1 and remaining < _MIN_RETRY_S:
            logger.warning(
                "Mi Fitness fetch %s (%s) stopped after attempt %d/%d: time budget exhausted",
                kind,
                on_date,
                attempt - 1,
                attempts,
            )
            break
        timeout = min(attempt_timeout, max(0.1, remaining))
        try:
            result = await operation(timeout)
        except Exception as exc:
            last_exc = exc
            _log_attempt(kind, on_date, attempt, attempts, exc)
            _mark_fetch_logged(exc)
            if not _is_transient_mi_error(exc) or attempt >= attempts:
                raise
            remaining = deadline - _time.monotonic()
            if remaining < _MIN_RETRY_S:
                logger.warning(
                    "Mi Fitness fetch %s (%s) stopped after attempt %d/%d: time budget exhausted",
                    kind,
                    on_date,
                    attempt,
                    attempts,
                )
                break
            pause = pauses[min(attempt - 1, len(pauses) - 1)] if pauses else 0.0
            sleep_for = min(pause, max(0.0, remaining - _MIN_RETRY_S))
            if sleep_for > 0:
                await asyncio.sleep(sleep_for)
            continue
        if attempt > 1:
            logger.info(
                "Mi Fitness fetch %s (%s) succeeded on attempt %d/%d",
                kind,
                on_date,
                attempt,
                attempts,
            )
        return result

    assert last_exc is not None
    raise last_exc


class MiFitnessClient:
    """Async client for Mi Fitness Cloud (encrypted API)."""

    def __init__(self, tokens: XiaomiTokens, *, region: str = "ru"):
        self._user_id = tokens.user_id
        self._pass_token = tokens.pass_token
        self._ssecurity = base64.b64decode(tokens.ssecurity) if tokens.ssecurity else b""
        self._cookies = ""
        self._region = region
        self._connected = False

    def _base_url(self, region: str | None = None) -> str:
        r = region or self._region
        if r in ("", "cn"):
            return "https://hlth.io.mi.com"
        return f"https://{r}.hlth.io.mi.com"

    async def connect(self) -> None:
        """Authenticate using passToken and get session cookies."""
        async with httpx.AsyncClient(timeout=30, follow_redirects=False) as c:
            r = await c.get(
                "https://account.xiaomi.com/pass/serviceLogin?_json=true&sid=miothealth",
                headers={"Cookie": f"userId={self._user_id}; passToken={self._pass_token}"},
            )
            r.raise_for_status()
            j = _parse_login(r.text)

            pt = j.get("passToken")
            uid = j.get("userId")
            ss = j.get("ssecurity")
            loc = j.get("location")
            if not pt or not uid or not ss or not loc:
                raise RuntimeError(f"Mi Fitness login failed: {j.get('description', 'unknown')}")

            self._user_id = str(uid)
            self._pass_token = str(pt)
            self._ssecurity = base64.b64decode(str(ss))

            redir = await c.get(str(loc))
            redir.raise_for_status()
            cookie_parts = [v.split(";", 1)[0] for v in redir.headers.get_list("set-cookie")]
            self._cookies = "; ".join(cookie_parts)
            if not self._cookies:
                raise RuntimeError("Mi Fitness login: no session cookies returned")
            self._connected = True
            logger.info("Mi Fitness connected, userId=%s", self._user_id)

    async def _post(
        self,
        path: str,
        payload: dict[str, Any],
        *,
        timeout: float,
        region: str | None = None,
    ) -> Any:
        base = self._base_url(region)
        nonce = _gen_nonce()
        snonce = _signed_nonce(self._ssecurity, nonce)
        content = _encrypt_form("POST", path, payload, self._ssecurity, nonce)
        http_timeout = httpx.Timeout(timeout, connect=min(5.0, timeout))

        async with httpx.AsyncClient(timeout=http_timeout) as c:
            r = await c.post(
                base + path,
                headers={
                    "Cookie": self._cookies,
                    "Content-Type": "application/x-www-form-urlencoded",
                },
                content=content,
            )
            r.raise_for_status()
            plaintext = _rc4_crypt(snonce, base64.b64decode(r.text))
            body = json.loads(plaintext)
            if body.get("code") != 0:
                raise RuntimeError(f"Mi Fitness API error: {body.get('message', body)}")
            return body.get("result", {})

    async def _request(
        self,
        path: str,
        payload: dict[str, Any],
        *,
        region: str | None = None,
        kind: str = "",
        on_date: str = "",
    ) -> Any:
        if not self._connected:
            await self.connect()

        async def attempt(timeout: float) -> Any:
            return await self._post(path, payload, timeout=timeout, region=region)

        return await _retry_transient(
            attempt,
            kind=kind or path,
            on_date=on_date or "-",
        )

    async def fetch_key(
        self, key: str, start_date: date, end_date: date
    ) -> list[dict[str, Any]]:
        start_ts, end_ts = _api_window(start_date, end_date)

        items: list[dict[str, Any]] = []
        next_key: str | None = None
        seen_cursors: set[str] = set()

        for _ in range(20):
            payload: dict[str, Any] = {
                "start_time": start_ts,
                "end_time": end_ts,
                "key": key,
            }
            if next_key:
                payload["next_key"] = next_key

            result = await self._request(
                "/app/v1/data/get_fitness_data_by_time",
                payload,
                kind=key,
                on_date=_span_label(start_date, end_date),
            )
            items.extend(result.get("data_list", []))
            if not result.get("has_more"):
                break
            next_key = result.get("next_key")
            if not next_key:
                break
            if next_key in seen_cursors:
                logger.warning("Mi Fitness pagination cursor repeated for key=%s", key)
                break
            seen_cursors.add(next_key)

        return items

    async def fetch_sport_records(
        self, start_date: date, end_date: date, *, limit: int = 50
    ) -> list[dict[str, Any]]:
        start_ts, end_ts = _api_window(start_date, end_date)

        items: list[dict[str, Any]] = []
        next_key: str | None = None
        for _ in range(10):
            payload: dict[str, Any] = {
                "start_time": start_ts,
                "end_time": end_ts,
                "limit": limit,
            }
            if next_key:
                payload["next_key"] = next_key
            result = await self._request(
                "/app/v1/data/get_sport_records_by_time",
                payload,
                kind="workouts",
                on_date=_span_label(start_date, end_date),
            )
            items.extend(result.get("sport_records") or [])
            if not result.get("has_more"):
                break
            next_key = result.get("next_key")
            if not next_key:
                break
        return items

    async def get_today_summary(self) -> dict[str, Any]:
        return await self.get_day_summary(date.today())

    async def get_day_summary(self, target_date: date) -> dict[str, Any]:
        """Fetch Mi Fitness metrics for a specific calendar day."""
        prev = target_date - timedelta(days=2)
        result: dict[str, Any] = {"date": target_date.isoformat()}
        day = target_date.isoformat()

        with _MiBudget(_DAY_BUDGET_S):
            for key in ("steps", "sleep", "weight", "heart_rate", "blood_pressure"):
                try:
                    # Sleep often spans midnight: include prior nights when querying a day.
                    start = prev if key == "sleep" else target_date
                    items = await self.fetch_key(key, start, target_date)
                    result[key] = items
                    logger.info("Mi Fitness %s (%s): %d items", key, day, len(items))
                except Exception as exc:
                    # Leave the key out. [] means "cloud returned no records"; a failed
                    # call is unknown and must not clear steps, pulse, sleep or workouts.
                    _log_final_failure(key, day, exc)

            try:
                result["workouts"] = await self.fetch_sport_records(target_date, target_date)
                logger.info("Mi Fitness workouts (%s): %d items", day, len(result["workouts"]))
            except Exception as exc:
                _log_final_failure("workouts", day, exc)

        return result

    async def get_range_summary(self, start_date: date, end_date: date) -> dict[str, Any]:
        result: dict[str, Any] = {"start": start_date.isoformat(), "end": end_date.isoformat()}
        label = _span_label(start_date, end_date)
        with _MiBudget(_DAY_BUDGET_S):
            for key in ("steps", "sleep", "weight", "heart_rate", "blood_pressure"):
                try:
                    items = await self.fetch_key(key, start_date, end_date)
                    result[key] = items
                except Exception as exc:
                    _log_final_failure(key, label, exc)
        return result
