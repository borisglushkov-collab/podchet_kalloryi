from health_snapshot_merge import merge_snapshots


def test_merge_preserves_fatsecret_when_client_sync_empty():
    existing = {
        "date": "2026-08-19",
        "nutrition": {
            "calories": 1138,
            "source": "fatsecret",
            "meals": [
                {
                    "meal_type": "breakfast",
                    "items": [{"name": "Хлеб", "calories": 66, "protein_g": 1.9, "fat_g": 0.8, "carbs_g": 12.7}],
                }
            ],
        },
        "steps": {"count": 4034},
    }
    incoming = {
        "date": "2026-08-19",
        "nutrition": {"calories": 0, "meals": []},
        "activity": {"steps": 4034, "source": "manual"},
        "notes": "",
    }
    merged = merge_snapshots(existing, incoming)
    assert merged["nutrition"]["source"] == "fatsecret"
    assert len(merged["nutrition"]["meals"][0]["items"]) == 1
    assert merged["steps"]["count"] == 4034


def test_merge_preserves_fatsecret_when_hub_resyncs_same_count_without_source():
    """Pill-time full sync used to rebuild meals without source and wipe FatSecret tag."""
    existing = {
        "date": "2026-11-02",
        "nutrition": {
            "calories": 1603,
            "source": "fatsecret",
            "meals": [
                {"meal_type": "breakfast", "items": [{"name": "A"}, {"name": "B"}]},
                {"meal_type": "lunch", "items": [{"name": "C"}]},
            ],
        },
    }
    incoming = {
        "date": "2026-11-02",
        "nutrition": {
            "calories": 1603,
            "meals": [
                {"meal_type": "breakfast", "items": [{"name": "A"}, {"name": "B"}]},
                {"meal_type": "lunch", "items": [{"name": "C"}]},
            ],
        },
        "medications_taken": [{"name": "Эдарби АМ", "time": "08:30"}],
    }
    merged = merge_snapshots(existing, incoming)
    assert merged["nutrition"]["source"] == "fatsecret"
    assert merged["medications_taken"][0]["time"] == "08:30"


def test_merge_meds_only_patch_keeps_nutrition():
    existing = {
        "date": "2026-11-02",
        "nutrition": {
            "calories": 1603,
            "source": "fatsecret",
            "meals": [{"meal_type": "dinner", "items": [{"name": "Суп"}]}],
        },
    }
    merged = merge_snapshots(
        existing,
        {"date": "2026-11-02", "medications_taken": [{"name": "Магний", "time": "21:00"}]},
    )
    assert merged["nutrition"]["source"] == "fatsecret"
    assert merged["nutrition"]["meals"][0]["items"][0]["name"] == "Суп"
    assert merged["medications_taken"] == [{"name": "Магний", "time": "21:00"}]


def test_merge_prefers_new_fatsecret_payload():
    existing = {
        "date": "2026-08-19",
        "nutrition": {
            "calories": 500,
            "source": "fatsecret",
            "meals": [{"meal_type": "breakfast", "items": [{"name": "Old"}]}],
        },
    }
    incoming = {
        "date": "2026-08-19",
        "nutrition": {
            "calories": 1138,
            "source": "fatsecret",
            "meals": [
                {"meal_type": "breakfast", "items": [{"name": "A"}, {"name": "B"}]},
                {"meal_type": "lunch", "items": [{"name": "C"}]},
            ],
        },
    }
    merged = merge_snapshots(existing, incoming)
    assert merged["nutrition"]["calories"] == 1138
    assert len(merged["nutrition"]["meals"]) == 2


def test_merge_keeps_sleep_when_client_sends_empty_object():
    existing = {
        "date": "2026-08-19",
        "sleep": {"total_min": 394, "deep_min": 87, "source": "mi_fitness"},
        "weight": {"kg": 109.4, "source": "xiaomi_home"},
    }
    incoming = {
        "date": "2026-08-19",
        "sleep": {},
        "body_composition": {},
        "heart_rate": {},
        "notes": "",
    }
    merged = merge_snapshots(existing, incoming)
    assert merged["sleep"]["total_min"] == 394
    assert merged["weight"]["kg"] == 109.4


def test_merge_clears_weight_when_collect_sends_none():
    existing = {"date": "2026-08-19", "weight": {"kg": 109.4, "source": "xiaomi_home"}}
    merged = merge_snapshots(existing, {"date": "2026-08-19", "weight": None})
    assert "weight" not in merged


def test_merge_accepts_empty_fatsecret_collect():
    existing = {
        "date": "2026-08-19",
        "nutrition": {
            "calories": 500,
            "source": "fatsecret",
            "meals": [{"meal_type": "breakfast", "items": [{"name": "Old"}]}],
        },
    }
    incoming = {
        "date": "2026-08-19",
        "nutrition": {"calories": 0, "meals": [], "source": "fatsecret"},
    }
    merged = merge_snapshots(existing, incoming)
    assert merged["nutrition"]["meals"] == []
    assert merged["nutrition"]["calories"] == 0


def test_merge_keeps_sleep_when_collect_sends_none():
    """Empty/failed Mi Fitness sleep must not delete a night saved earlier the same day."""
    existing = {"date": "2026-12-08", "sleep": {"total_min": 419, "deep_min": 80, "rem_min": 90}}
    merged = merge_snapshots(
        existing,
        {"date": "2026-12-08", "sleep": None, "source": "mi_fitness_auto"},
    )
    assert merged["sleep"]["total_min"] == 419
    assert merged["sleep"]["deep_min"] == 80


def test_merge_keeps_sleep_duration_min_when_collect_sends_none():
    existing = {"date": "2026-12-07", "sleep": {"duration_min": 360, "deep_min": 40}}
    merged = merge_snapshots(existing, {"date": "2026-12-07", "sleep": None})
    assert merged["sleep"]["duration_min"] == 360


def test_merge_keeps_short_saved_sleep_when_collect_sends_none():
    existing = {"date": "2026-08-28", "sleep": {"total_min": 6, "deep_min": 0}}
    merged = merge_snapshots(existing, {"date": "2026-08-28", "sleep": None})
    assert merged["sleep"]["total_min"] == 6


def test_merge_none_sleep_stays_absent_when_nothing_saved():
    merged = merge_snapshots(
        {"date": "2026-12-08", "weight": {"kg": 90.0}},
        {"date": "2026-12-08", "sleep": None},
    )
    assert "sleep" not in merged
    assert merged["weight"]["kg"] == 90.0


def test_merge_replaces_sleep_with_newer_nonempty_value():
    existing = {"date": "2026-12-05", "sleep": {"total_min": 480, "deep_min": 100}}
    incoming_sleep = {"total_min": 390, "deep_min": 70, "light_min": 240, "rem_min": 80}
    merged = merge_snapshots(existing, {"date": "2026-12-05", "sleep": incoming_sleep})
    assert merged["sleep"] == incoming_sleep


def test_merge_keeps_workouts_when_collect_sends_empty_list():
    saved = [{"name": "Ходьба", "duration_min": 42, "source": "mi_fitness"}]
    existing = {"date": "2026-12-08", "workouts": saved}
    merged = merge_snapshots(
        existing,
        {"date": "2026-12-08", "workouts": [], "source": "mi_fitness_auto"},
    )
    assert merged["workouts"] == saved


def test_merge_replaces_workouts_with_newer_nonempty_list():
    existing = {
        "date": "2026-12-08",
        "workouts": [
            {"name": "Бег", "duration_min": 20, "source": "mi_fitness"},
            {"name": "Силовая", "duration_min": 30, "source": "mi_fitness"},
        ],
    }
    newer = [{"name": "Ходьба", "duration_min": 45, "source": "mi_fitness"}]
    merged = merge_snapshots(existing, {"date": "2026-12-08", "workouts": newer})
    assert merged["workouts"] == newer


def test_empty_mi_fitness_payload_keeps_saved_sleep_and_workouts():
    """The collector turns an empty cloud list into sleep=None and workouts=[]."""
    from datetime import date

    from data_collector import _normalize_snapshot

    existing = {
        "date": "2026-12-08",
        "sleep": {"total_min": 402, "deep_min": 77, "light_min": 240, "rem_min": 85},
        "workouts": [{"name": "Гребля", "duration_min": 25, "source": "mi_fitness"}],
        "weight": {"kg": 108.2, "source": "xiaomi_home"},
        "nutrition": {
            "calories": 640,
            "source": "fatsecret",
            "meals": [{"meal_type": "breakfast", "items": [{"name": "Творог"}]}],
        },
    }
    incoming = _normalize_snapshot(
        {
            "sleep": [],
            "workouts": [],
            "steps": [],
            "heart_rate": [],
            "blood_pressure": [],
            "weight": [],
        },
        date(2026, 12, 8),
    )
    assert incoming["sleep"] is None
    assert incoming["workouts"] == []
    merged = merge_snapshots(existing, incoming)
    assert merged["sleep"]["total_min"] == 402
    assert merged["workouts"][0]["name"] == "Гребля"
    assert merged["weight"]["kg"] == 108.2
    assert merged["nutrition"]["calories"] == 640


def test_merge_keeps_steps_and_heart_rate_when_fetch_failed():
    """A failed Mi Fitness fetch omits steps and pulse; the last good values stay."""
    from datetime import date

    from data_collector import _normalize_snapshot

    existing = {
        "date": "2026-12-09",
        "steps": {"count": 8500, "distance_m": 5000, "calories": 300, "source": "mi_fitness"},
        "activity": {"steps": 8500, "source": "mi_fitness"},
        "heart_rate": {"avg": 72, "min": 55, "max": 120, "latest": 68, "samples": 10},
        "sleep": {"total_min": 410, "deep_min": 80},
        "workouts": [{"name": "Ходьба", "duration_min": 30, "source": "mi_fitness"}],
    }
    incoming = _normalize_snapshot(
        {"sleep": [], "workouts": [], "weight": []},
        date(2026, 12, 9),
    )
    assert "steps" not in incoming
    assert "heart_rate" not in incoming
    assert "activity" not in incoming
    merged = merge_snapshots(existing, incoming)
    assert merged["steps"]["count"] == 8500
    assert merged["activity"]["steps"] == 8500
    assert merged["heart_rate"]["latest"] == 68
    assert merged["heart_rate"]["avg"] == 72
    assert merged["sleep"]["total_min"] == 410
    assert merged["workouts"][0]["name"] == "Ходьба"


def test_merge_mi_fitness_steps_replace_higher_stale():
    existing = {
        "date": "2026-08-27",
        "steps": {"count": 9000, "distance_m": 5000, "calories": 400},
        "activity": {"steps": 9000, "source": "mi_fitness"},
    }
    incoming = {
        "date": "2026-08-27",
        "steps": {"count": 4772, "distance_m": 2827, "calories": 297, "source": "mi_fitness"},
        "activity": {"steps": 4772, "source": "mi_fitness"},
    }
    merged = merge_snapshots(existing, incoming)
    assert merged["steps"]["count"] == 4772
    assert merged["activity"]["steps"] == 4772
