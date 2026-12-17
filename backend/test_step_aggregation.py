from datetime import date

from data_collector import _aggregate_metric_values, _aggregate_steps_for_day, _normalize_snapshot


def test_aggregate_metric_values_incremental():
    assert _aggregate_metric_values([1500, 1300, 1234]) == 4034


def test_aggregate_metric_values_cumulative():
    assert _aggregate_metric_values([1500, 2800, 4034]) == 4034


def test_aggregate_steps_for_day_filters_by_local_date():
    target = date(2026, 8, 19)
    items = [
        {"time": 1787122800, "zone_offset": 10800, "value": '{"steps":1500,"distance":800,"calories":90}'},
        {"time": 1787130000, "zone_offset": 10800, "value": '{"steps":1300,"distance":700,"calories":80}'},
        {"time": 1787036400, "zone_offset": 10800, "value": '{"steps":9999,"distance":1,"calories":1}'},
    ]
    result = _aggregate_steps_for_day(items, target)
    assert result is not None
    assert result["count"] == 2800
    assert result["source"] == "mi_fitness"


def test_aggregate_steps_dedupes_same_timestamp():
    target = date(2026, 8, 19)
    items = [
        {"time": 1787122800, "zone_offset": 10800, "value": '{"steps":1500,"distance":800,"calories":90}'},
        {"time": 1787122800, "zone_offset": 10800, "value": '{"steps":1500,"distance":800,"calories":90}'},
        {"time": 1787130000, "zone_offset": 10800, "value": '{"steps":1300,"distance":700,"calories":80}'},
    ]
    result = _aggregate_steps_for_day(items, target)
    assert result is not None
    assert result["count"] == 2800


def test_aggregate_steps_exposes_xiaomi_upload_time():
    target = date(2026, 8, 19)
    items = [
        {
            "time": 1787122800,
            "update_time": 1787122900,
            "zone_offset": 10800,
            "value": '{"steps":1500,"distance":800,"calories":90}',
        },
        {
            "time": 1787130000,
            "update_time": 1787131200,
            "zone_offset": 10800,
            "value": '{"steps":1300,"distance":700,"calories":80}',
        },
    ]
    result = _aggregate_steps_for_day(items, target)
    assert result is not None
    assert result["count"] == 2800
    assert result["samples"] == 2
    assert result["updated_at"].startswith("2026-08-19T")
    assert result["sample_at"].startswith("2026-08-19T")


def test_normalize_heart_rate_keeps_latest_and_time():
    snap = _normalize_snapshot(
        {
            "heart_rate": [
                {
                    "time": 1787122800,
                    "update_time": 1787122900,
                    "zone_offset": 10800,
                    "value": '{"bpm": 68, "type": 0}',
                },
                {
                    "time": 1787130000,
                    "update_time": 1787131200,
                    "zone_offset": 10800,
                    "value": '{"bpm": 82, "type": 0}',
                },
                {
                    "time": 1787126400,
                    "update_time": 1787126500,
                    "zone_offset": 10800,
                    "value": '{"bpm": 74, "type": 0}',
                },
            ]
        },
        date(2026, 8, 19),
    )
    hr = snap["heart_rate"]
    assert hr["latest"] == 82
    assert hr["min"] == 68
    assert hr["max"] == 82
    assert hr["avg"] == 75
    assert hr["samples"] == 3
    assert hr["sample_at"].startswith("2026-08-19T")
    assert hr["updated_at"].startswith("2026-08-19T")


def test_normalize_workouts_sorted_newest_first():
    snap = _normalize_snapshot(
        {
            "workouts": [
                {"value": '{"sport_type":1,"duration":600,"start_time":1787120000,"calories":40}'},
                {"value": '{"sport_type":16,"duration":1200,"start_time":1787130000,"calories":90}'},
            ]
        },
        date(2026, 8, 19),
    )
    assert len(snap["workouts"]) == 2
    assert snap["workouts"][0]["start_at"] >= snap["workouts"][1]["start_at"]
