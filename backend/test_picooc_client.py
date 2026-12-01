from datetime import date

from data_collector import _normalize_snapshot
from picooc_client import PicoocClient, normalize_picooc_row


def test_picooc_client_login_method_not_shadowed_by_username():
    client = PicoocClient("user@example.com", "secret")
    assert client.username == "user@example.com"
    assert callable(client.login)


def test_normalize_picooc_row_maps_body_fields():
    row = {
        "bodyTime": 1764567790,
        "weight": 110.4,
        "bmi": 40.5,
        "body_fat": 36.8,
        "water_race": 43.7,
        "bone_mass": 3.7,
        "visceral_fat_level": 21,
        "body_age": 40,
        "basic_metabolism": 1870,
        "skeletal_muscle": 35.1,
        "muscle_race": 65.8,
        "abnormal_flag": 0,
        "is_del": 0,
    }
    out = normalize_picooc_row(row)
    assert out is not None
    assert out["weight"] == 110.4
    assert out["source"] == "picooc"
    assert out["bmi"] == 40.5
    assert out["bodyFat"] == 36.8
    assert out["measured_at"].startswith("2025-12-01T") or out["measured_at"].startswith("2025-11-30T")


def test_normalize_snapshot_prefers_newer_picooc_over_xiaomi():
    # Xiaomi morning, Picooc evening — keep evening.
    snap = _normalize_snapshot(
        {
            "weight_home": [
                {
                    "createTime": int(__import__("datetime").datetime(2026, 8, 20, 5, 0, tzinfo=__import__("datetime").timezone.utc).timestamp() * 1000),
                    "weight": 111.0,
                    "bmi": 40.7,
                }
            ],
            "weight_picooc": [
                {
                    "createTime": int(__import__("datetime").datetime(2026, 8, 20, 16, 0, tzinfo=__import__("datetime").timezone.utc).timestamp() * 1000),
                    "weight": 110.2,
                    "bmi": 40.4,
                    "bodyFat": 36.5,
                    "measured_at": "2026-08-20T19:00:00",
                    "source": "picooc",
                }
            ],
        },
        date(2026, 8, 20),
    )
    assert snap["weight"]["kg"] == 110.2
    assert snap["weight"]["source"] == "picooc"
    assert snap["weight"]["bodyFat"] == 36.5


def test_normalize_snapshot_keeps_picooc_when_xiaomi_empty():
    snap = _normalize_snapshot(
        {
            "weight_home": [],
            "weight_picooc": [
                {
                    "createTime": 1787241600000,
                    "weight": 109.9,
                    "measured_at": "2026-08-20T12:00:00",
                    "source": "picooc",
                    "bmi": 40.3,
                }
            ],
        },
        date(2026, 8, 20),
    )
    assert snap["weight"]["kg"] == 109.9
    assert snap["weight"]["source"] == "picooc"
