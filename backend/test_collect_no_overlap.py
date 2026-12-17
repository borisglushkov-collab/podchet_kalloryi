"""Concurrent collects must not call Xiaomi in parallel, and failures keep saved data."""

from __future__ import annotations

import asyncio
from datetime import date

import pytest

import data_collector
from health_day_store import HealthDayStore


class _FakeMi:
    entered = 0
    active = 0
    peak = 0
    calls: list[date] = []
    started: asyncio.Event | None = None
    release: asyncio.Event | None = None

    def __init__(self, *args: object, **kwargs: object) -> None:
        pass

    async def connect(self) -> None:
        return None

    async def get_day_summary(self, day: date) -> dict:
        type(self).entered += 1
        type(self).active += 1
        type(self).peak = max(type(self).peak, type(self).active)
        type(self).calls.append(day)
        try:
            if type(self).started is not None:
                type(self).started.set()
            if type(self).release is not None:
                await type(self).release.wait()
            # steps and heart_rate omitted: that is a failed fetch.
            return {"date": day.isoformat(), "sleep": [], "workouts": []}
        finally:
            type(self).active -= 1


class _FakeHome:
    fail = False

    def __init__(self, *args: object, **kwargs: object) -> None:
        pass

    async def connect(self) -> None:
        return None

    async def get_scale_data(self) -> list:
        if type(self).fail:
            raise RuntimeError("scale offline")
        return []


def _install_fakes(monkeypatch: pytest.MonkeyPatch, tmp_path) -> HealthDayStore:
    store = HealthDayStore(tmp_path / "health_days.json")
    monkeypatch.setattr(data_collector, "day_store", store)

    async def tokens() -> object:
        return object()

    monkeypatch.setattr(data_collector, "_get_tokens", tokens)
    monkeypatch.setattr(data_collector, "MiFitnessClient", _FakeMi)
    monkeypatch.setattr(data_collector, "XiaomiHomeClient", _FakeHome)
    monkeypatch.setattr("medm_bp.load_creds", lambda: None)
    monkeypatch.setattr("fatsecret_client.load_tokens", lambda: None)
    monkeypatch.setattr("picooc_client.is_connected", lambda: False)
    data_collector._collect_inflight.clear()
    data_collector._collect_lock = None
    data_collector._collect_guard = None
    _FakeMi.entered = 0
    _FakeMi.active = 0
    _FakeMi.peak = 0
    _FakeMi.calls = []
    _FakeMi.started = None
    _FakeMi.release = None
    _FakeHome.fail = False
    return store


def test_different_days_do_not_hit_xiaomi_together(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    _install_fakes(monkeypatch, tmp_path)
    started = asyncio.Event()
    release = asyncio.Event()
    _FakeMi.started = started
    _FakeMi.release = release
    day_a = date(2026, 12, 8)
    day_b = date(2026, 12, 9)

    async def scenario():
        first = asyncio.create_task(data_collector.collect_for_date(day_a))
        await asyncio.wait_for(started.wait(), timeout=2)
        second = asyncio.create_task(data_collector.collect_for_date(day_b))
        await asyncio.sleep(0)
        assert _FakeMi.entered == 1
        assert data_collector._collect_lock is not None
        assert data_collector._collect_lock.locked()
        release.set()
        saved_a, saved_b = await asyncio.wait_for(asyncio.gather(first, second), timeout=2)
        return saved_a, saved_b

    saved_a, saved_b = asyncio.run(scenario())
    assert _FakeMi.peak == 1
    assert _FakeMi.entered == 2
    assert _FakeMi.calls == [day_a, day_b]
    assert saved_a["date"] == "2026-12-08"
    assert saved_b["date"] == "2026-12-09"
    assert "error" not in saved_a
    assert "error" not in saved_b
    assert data_collector._collect_inflight == {}


def test_same_day_collect_reuses_inflight_run(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    _install_fakes(monkeypatch, tmp_path)
    started = asyncio.Event()
    release = asyncio.Event()
    _FakeMi.started = started
    _FakeMi.release = release
    day = date(2026, 12, 9)

    async def scenario():
        first = asyncio.create_task(data_collector.collect_for_date(day))
        await asyncio.wait_for(started.wait(), timeout=2)
        second = asyncio.create_task(data_collector.collect_for_date(day))
        await asyncio.sleep(0)
        assert _FakeMi.entered == 1
        release.set()
        return await asyncio.wait_for(asyncio.gather(first, second), timeout=2)

    saved_a, saved_b = asyncio.run(scenario())
    assert _FakeMi.entered == 1
    assert saved_a["date"] == saved_b["date"] == "2026-12-09"
    assert "error" not in saved_a
    assert "error" not in saved_b
    assert saved_a is not saved_b


def test_waiter_receives_owner_failure(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    store = _install_fakes(monkeypatch, tmp_path)
    started = asyncio.Event()
    release = asyncio.Event()
    _FakeMi.started = started
    _FakeMi.release = release

    def explode(snapshot: dict, merge: bool = False) -> dict:
        raise RuntimeError("store exploded")

    monkeypatch.setattr(store, "upsert", explode)
    day = date(2026, 12, 9)

    async def scenario():
        first = asyncio.create_task(data_collector.collect_for_date(day))
        await asyncio.wait_for(started.wait(), timeout=2)
        second = asyncio.create_task(data_collector.collect_for_date(day))
        await asyncio.sleep(0)
        release.set()
        return await asyncio.wait_for(asyncio.gather(first, second, return_exceptions=True), timeout=2)

    owner, waiter = asyncio.run(scenario())
    assert _FakeMi.entered == 1
    assert isinstance(owner, RuntimeError)
    assert isinstance(waiter, RuntimeError)
    assert "store exploded" in str(owner)
    assert "store exploded" in str(waiter)
    assert data_collector._collect_inflight == {}


def test_failed_mi_fitness_keeps_steps_heart_rate_sleep_and_workouts(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    store = _install_fakes(monkeypatch, tmp_path)
    _FakeHome.fail = True
    day = date(2026, 12, 9)
    store.upsert(
        {
            "date": day.isoformat(),
            "steps": {"count": 8500, "distance_m": 5000, "calories": 300, "source": "mi_fitness"},
            "activity": {"steps": 8500, "source": "mi_fitness"},
            "heart_rate": {"avg": 72, "min": 55, "max": 120, "latest": 68, "samples": 10},
            "sleep": {"total_min": 410, "deep_min": 80},
            "workouts": [{"name": "Ходьба", "duration_min": 30, "source": "mi_fitness"}],
            "weight": {"kg": 108.2, "source": "xiaomi_home"},
        }
    )

    saved = asyncio.run(data_collector.collect_for_date(day))
    assert saved["steps"]["count"] == 8500
    assert saved["activity"]["steps"] == 8500
    assert saved["heart_rate"]["latest"] == 68
    assert saved["sleep"]["total_min"] == 410
    assert saved["workouts"][0]["name"] == "Ходьба"
    stored = store.get(day.isoformat())
    assert stored is not None
    assert stored["steps"]["count"] == 8500
    assert stored["heart_rate"]["avg"] == 72
    assert stored["weight"]["kg"] == 108.2
