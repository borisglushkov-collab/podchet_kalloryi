"""Mi Fitness retries, failure logs, and omitted keys after a failed fetch."""

from __future__ import annotations

import asyncio
import logging
from datetime import date

import httpx
import pytest

import xiaomi_fitness
from xiaomi_auth import XiaomiTokens
from xiaomi_fitness import MiFitnessClient, _retry_transient, format_mi_failure


def _status_error(code: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://ru.hlth.io.mi.com/app/v1/data/get_fitness_data_by_time")
    response = httpx.Response(code, request=request)
    return httpx.HTTPStatusError(f"status {code}", request=request, response=response)


def test_timeout_repr_is_visible_when_str_is_empty():
    exc = httpx.ReadTimeout("")
    assert str(exc) == ""
    text = format_mi_failure(exc)
    assert "ReadTimeout" in text
    assert "ReadTimeout('')" in text


def test_format_mi_failure_redacts_secrets():
    exc = httpx.ConnectError("passToken=supersecret&userId=42&cookie=serviceToken=zzz")
    text = format_mi_failure(exc)
    assert "supersecret" not in text
    assert "serviceToken=zzz" not in text
    assert "passToken=<redacted>" in text
    assert "userId=<redacted>" in text


def test_retry_timeout_then_success(caplog: pytest.LogCaptureFixture):
    calls: list[float] = []

    async def operation(timeout: float) -> dict[str, bool]:
        calls.append(timeout)
        if len(calls) < 3:
            raise httpx.ReadTimeout("passToken=supersecret")
        return {"ok": True}

    with caplog.at_level(logging.WARNING, logger="xiaomi_fitness"):
        result = asyncio.run(
            _retry_transient(
                operation,
                kind="steps",
                on_date="2026-12-09",
                backoff_s=(0.0, 0.0),
                attempt_timeout_s=15.0,
                budget_s=30.0,
            )
        )

    assert result == {"ok": True}
    assert calls == [15.0, 15.0, 15.0]
    text = caplog.text
    assert "Mi Fitness fetch steps (2026-12-09) failed on attempt 1/3" in text
    assert "attempt 2/3" in text
    assert "ReadTimeout" in text
    assert "supersecret" not in text


def test_retry_stops_on_client_error():
    calls = {"n": 0}

    async def operation(timeout: float) -> dict[str, bool]:
        calls["n"] += 1
        raise _status_error(401)

    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(
            _retry_transient(
                operation,
                kind="heart_rate",
                on_date="2026-12-09",
                backoff_s=(0.0, 0.0),
                budget_s=30.0,
            )
        )
    assert calls["n"] == 1


def test_retry_http_500_then_success():
    calls = {"n": 0}

    async def operation(timeout: float) -> dict[str, int]:
        calls["n"] += 1
        if calls["n"] == 1:
            raise _status_error(503)
        return {"bpm": 70}

    result = asyncio.run(
        _retry_transient(
            operation,
            kind="heart_rate",
            on_date="2026-12-09",
            backoff_s=(0.0, 0.0),
            budget_s=30.0,
        )
    )
    assert result == {"bpm": 70}
    assert calls["n"] == 2


def test_retry_does_not_repeat_api_error():
    calls = {"n": 0}

    async def operation(timeout: float) -> dict[str, bool]:
        calls["n"] += 1
        raise RuntimeError("Mi Fitness API error: bad request")

    with pytest.raises(RuntimeError):
        asyncio.run(
            _retry_transient(
                operation,
                kind="steps",
                on_date="2026-12-09",
                backoff_s=(0.0, 0.0),
                budget_s=30.0,
            )
        )
    assert calls["n"] == 1


def test_retry_respects_time_budget():
    calls = {"n": 0}

    async def operation(timeout: float) -> dict[str, bool]:
        calls["n"] += 1
        raise httpx.ConnectError("reset")

    with pytest.raises(httpx.ConnectError):
        asyncio.run(
            _retry_transient(
                operation,
                kind="steps",
                on_date="2026-12-09",
                backoff_s=(5.0, 5.0),
                attempt_timeout_s=15.0,
                budget_s=0.2,
            )
        )
    assert calls["n"] == 1


def test_request_retries_read_timeout(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture):
    monkeypatch.setattr(xiaomi_fitness, "_BACKOFF_S", (0.0, 0.0))
    client = MiFitnessClient(XiaomiTokens("1", "pass-token", "c2VjcmV0"))
    client._connected = True
    calls: list[float] = []

    async def fake_post(path: str, payload: dict, *, timeout: float, region: str | None = None) -> dict:
        calls.append(timeout)
        if len(calls) < 3:
            raise httpx.ReadTimeout("")
        return {"data_list": [{"marker": "steps"}]}

    client._post = fake_post  # type: ignore[method-assign]

    with caplog.at_level(logging.WARNING, logger="xiaomi_fitness"):
        result = asyncio.run(
            client._request(
                "/app/v1/data/get_fitness_data_by_time",
                {"key": "steps"},
                kind="steps",
                on_date="2026-12-09",
            )
        )

    assert result == {"data_list": [{"marker": "steps"}]}
    assert len(calls) == 3
    assert "steps" in caplog.text
    assert "2026-12-09" in caplog.text
    assert "attempt 1/3" in caplog.text
    assert "ReadTimeout" in caplog.text
    assert "pass-token" not in caplog.text


def test_failed_steps_heart_rate_and_workouts_are_omitted(caplog: pytest.LogCaptureFixture):
    client = MiFitnessClient.__new__(MiFitnessClient)

    async def fetch_key(key: str, start_date: date, end_date: date) -> list[dict]:
        if key in {"steps", "heart_rate", "sleep"}:
            raise httpx.ReadTimeout("")
        return []

    async def fetch_sport_records(start_date: date, end_date: date, limit: int = 50) -> list[dict]:
        raise httpx.ConnectError("connection reset")

    client.fetch_key = fetch_key  # type: ignore[method-assign]
    client.fetch_sport_records = fetch_sport_records  # type: ignore[method-assign]

    with caplog.at_level(logging.WARNING, logger="xiaomi_fitness"):
        result = asyncio.run(client.get_day_summary(date(2026, 12, 9)))

    assert "steps" not in result
    assert "heart_rate" not in result
    assert "sleep" not in result
    assert "workouts" not in result
    assert result["weight"] == []
    assert "ReadTimeout" in caplog.text
    assert "steps" in caplog.text
    assert "2026-12-09" in caplog.text
    assert "ConnectError" in caplog.text
