"""Запасной журнал питания «Робот-питомец».

Журнал лежит отдельно от снимков хаба. Запись через /api/health/sync не используется:
снимок FatSecret полностью заменяет питание дня и затёр бы ручные строки.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_DEFAULT_PATH = Path(__file__).resolve().parent / "data" / "pet_food_journal.json"


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


class PetFoodJournal:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or _DEFAULT_PATH
        self._lock = threading.Lock()
        self._entries: list[dict[str, Any]] = []
        self._unreadable = False
        self._load()

    def use_path(self, path: Path) -> None:
        with self._lock:
            self.path = Path(path)
            self._unreadable = False
            self._load_unlocked()

    def _load(self) -> None:
        with self._lock:
            self._load_unlocked()

    def _load_unlocked(self) -> None:
        self._entries = []
        self._unreadable = False
        if not self.path.is_file():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.error("pet food journal is unreadable: %s", exc)
            self._unreadable = True
            return
        entries = raw.get("entries") if isinstance(raw, dict) else None
        if isinstance(entries, list):
            self._entries = [dict(item) for item in entries if isinstance(item, dict)]

    def _persist_unlocked(self) -> None:
        if self._unreadable:
            raise RuntimeError("Журнал питомца повреждён, запись остановлена")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps({"entries": self._entries}, ensure_ascii=False, indent=2)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, self.path)

    def add(self, fields: dict[str, Any]) -> dict[str, Any]:
        entry = {
            "id": uuid.uuid4().hex,
            "created_at": _utc_now(),
            "name": fields["name"],
            "grams": fields["grams"],
            "kcal": fields["kcal"],
            "protein": fields["protein"],
            "fat": fields["fat"],
            "carbs": fields["carbs"],
            "meal": fields["meal"],
            "date": fields["date"],
        }
        if fields.get("fatsecret_food_id") not in (None, ""):
            entry["fatsecret_food_id"] = str(fields["fatsecret_food_id"])
        if fields.get("fatsecret_food_entry_id") not in (None, ""):
            entry["fatsecret_food_entry_id"] = str(fields["fatsecret_food_entry_id"])
        if fields.get("error"):
            entry["error"] = str(fields["error"])[:500]
        with self._lock:
            self._entries.append(entry)
            self._persist_unlocked()
            return dict(entry)

    def get(self, entry_id: str) -> dict[str, Any] | None:
        with self._lock:
            for entry in self._entries:
                if entry.get("id") == entry_id:
                    return dict(entry)
        return None

    def delete(self, entry_id: str) -> dict[str, Any] | None:
        with self._lock:
            for index, entry in enumerate(self._entries):
                if entry.get("id") == entry_id:
                    removed = self._entries.pop(index)
                    self._persist_unlocked()
                    return dict(removed)
        return None

    def for_date(self, day: str) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(entry) for entry in self._entries if entry.get("date") == day]


journal = PetFoodJournal()
