"""Picooc cloud client (unofficial private API).

Russian accounts use api2.picoocru.com. There is no public OAuth/refresh token —
each sync logs in with email/phone + password (same as the Picooc mobile app).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import uuid
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx

logger = logging.getLogger(__name__)

_CREDS_PATH = Path(__file__).resolve().parent / "data" / "picooc_creds.json"
_USER_TZ = ZoneInfo(os.getenv("USER_TZ", "Europe/Moscow"))
_APP_VER = "i4.1.11.0"

_REGION_HOSTS = {
    "ru": "https://api2.picoocru.com/v1/api/",
    "intl": "https://api2.picooc-int.com/v1/api/",
    "cn": "https://api2.picooc.com/v1/api/",
}


def _region() -> str:
    return (os.getenv("PICOOC_REGION") or "ru").strip().lower()


def _api_base() -> str:
    override = (os.getenv("PICOOC_API_BASE") or "").strip()
    if override:
        return override if override.endswith("/") else f"{override}/"
    return _REGION_HOSTS.get(_region(), _REGION_HOSTS["ru"])


def _upper_md5(text: str) -> str:
    return hashlib.md5(text.encode("utf-8")).hexdigest().upper()


def _looks_like_phone(login: str) -> bool:
    s = login.strip()
    if s.startswith("+"):
        return True
    digits = re.sub(r"\D+", "", s)
    return len(digits) >= 10 and "@" not in s


def save_creds(login: str, password: str, *, role_name: str | None = None) -> None:
    _CREDS_PATH.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {"login": login, "password": password, "region": _region()}
    if role_name:
        payload["role_name"] = role_name
    _CREDS_PATH.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def load_creds() -> dict[str, str] | None:
    env_login = (os.getenv("PICOOC_EMAIL") or os.getenv("PICOOC_LOGIN") or "").strip()
    env_pass = (os.getenv("PICOOC_PASSWORD") or os.getenv("PICOOC_PASS") or "").strip()
    if env_login and env_pass:
        out = {"login": env_login, "password": env_pass, "region": _region()}
        role = (os.getenv("PICOOC_ROLE") or "").strip()
        if role:
            out["role_name"] = role
        return out
    if not _CREDS_PATH.is_file():
        return None
    try:
        data = json.loads(_CREDS_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    login = str(data.get("login") or data.get("email") or "").strip()
    password = str(data.get("password") or "").strip()
    if not login or not password:
        return None
    out = {
        "login": login,
        "password": password,
        "region": str(data.get("region") or _region()),
    }
    if data.get("role_name"):
        out["role_name"] = str(data["role_name"])
    return out


def clear_creds() -> bool:
    if _CREDS_PATH.is_file():
        _CREDS_PATH.unlink()
        return True
    return False


def is_connected() -> bool:
    creds = load_creds()
    return bool(creds and creds.get("login") and creds.get("password"))


class PicoocClient:
    """Minimal read-only Picooc client for body composition history."""

    def __init__(self, login: str, password: str, *, region: str | None = None, role_name: str | None = None):
        # Keep account id on `username` — never shadow the `login()` method.
        self.username = login.strip()
        self.password = password
        self.region = (region or _region()).strip().lower()
        self.role_name = (role_name or "").strip()
        self.device_id = str(uuid.uuid4()).upper()
        self.user_id: str | None = None
        self.role_ids: dict[str, str] = {}
        host = _REGION_HOSTS.get(self.region, _REGION_HOSTS["ru"])
        if os.getenv("PICOOC_API_BASE"):
            host = _api_base()
        self.api = host

    def _values(self, method: str) -> dict[str, str]:
        timestamp = str(int(datetime.now(tz=timezone.utc).timestamp()))
        sign = _upper_md5(
            self.device_id + _upper_md5(timestamp + _upper_md5(method) + _upper_md5(_APP_VER))
        )
        return {
            "appver": _APP_VER,
            "timestamp": timestamp,
            "lang": "ru" if self.region == "ru" else "en",
            "method": method,
            "timezone": "",
            "sign": sign,
            "push_token": f"android::{self.device_id}",
            "device_id": self.device_id,
        }

    async def login(self) -> dict[str, Any]:
        form = self._values("user_login_new")
        email = ""
        phone = ""
        if _looks_like_phone(self.username):
            phone = self.username
        else:
            email = self.username
        req = {
            "appver": form["appver"],
            "timestamp": form["timestamp"],
            "lang": form["lang"],
            "method": form["method"],
            "timezone": form["timezone"],
            "sign": form["sign"],
            "push_token": form["push_token"],
            "device_id": form["device_id"],
            "req": {
                "app_channel": "",
                "app_version": form["appver"],
                "email": email,
                "password": self.password,
                "phone": phone,
                "phone_system": "android",
                "phone_type": "hub",
            },
        }
        data = dict(form)
        data["reqData"] = json.dumps(req, ensure_ascii=False)
        async with httpx.AsyncClient(timeout=30) as client:
            r = await client.post(
                f"{self.api}account/login",
                data=data,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            r.raise_for_status()
            body = r.json()
        if int(body.get("code") or 0) != 0:
            raise RuntimeError(str(body.get("msg") or "Picooc login failed"))
        resp = body.get("resp") or {}
        self.user_id = str(resp.get("user_id") or "")
        primary_role = str(resp.get("role_id") or "")
        self.role_ids = {"": primary_role}
        for role in resp.get("roles") or []:
            name = str(role.get("role_name") or "").strip()
            rid = str(role.get("role_id") or "").strip()
            if name and rid:
                self.role_ids[name] = rid
        if not self.user_id or not primary_role:
            raise RuntimeError("Picooc login: empty user/role")
        return {
            "user_id": self.user_id,
            "role_id": primary_role,
            "roles": list(self.role_ids.keys()),
        }

    def _active_role_id(self) -> str:
        if self.role_name and self.role_name in self.role_ids:
            return self.role_ids[self.role_name]
        return self.role_ids.get("") or next(iter(self.role_ids.values()))

    async def fetch_body_index(self, *, page_size: int = 200, max_pages: int = 5) -> list[dict[str, Any]]:
        if not self.user_id:
            await self.login()
        role_id = self._active_role_id()
        out: list[dict[str, Any]] = []
        params = self._values("bodyIndexList")
        params["pageSize"] = str(page_size)
        params["time"] = params["timestamp"]
        params["userId"] = str(self.user_id)
        params["roleId"] = str(role_id)
        async with httpx.AsyncClient(timeout=45) as client:
            for _ in range(max_pages):
                r = await client.get(f"{self.api}bodyIndex/bodyIndexList", params=params)
                r.raise_for_status()
                body = r.json()
                resp = body.get("resp") or {}
                records = resp.get("records") or []
                for row in records:
                    if int(row.get("abnormal_flag") or 0) != 0:
                        continue
                    if int(row.get("is_del") or 0) != 0:
                        continue
                    out.append(row)
                if not resp.get("continue"):
                    break
                last_time = resp.get("lastTime")
                if last_time is None:
                    break
                params["time"] = str(last_time)
        return out


def _row_timestamp(row: dict[str, Any]) -> float:
    for key in ("bodyTime", "local_time", "server_time"):
        val = row.get(key)
        if val is None:
            continue
        try:
            ts = float(val)
            if ts > 1_000_000_000_000:
                ts /= 1000.0
            return ts
        except (TypeError, ValueError):
            continue
    return 0.0


def normalize_picooc_row(row: dict[str, Any]) -> dict[str, Any] | None:
    """Convert a Picooc bodyIndex row into Xiaomi-home-like weight fields."""
    try:
        weight = float(row.get("weight"))
    except (TypeError, ValueError):
        return None
    if weight <= 0:
        return None
    ts = _row_timestamp(row)
    measured_at = None
    if ts > 0:
        measured_at = (
            datetime.fromtimestamp(ts, tz=timezone.utc)
            .astimezone(_USER_TZ)
            .replace(microsecond=0, tzinfo=None)
            .isoformat()
        )
    out: dict[str, Any] = {
        "weight": round(weight, 1),
        "source": "picooc",
        "measured_at": measured_at,
        "createTime": int(ts * 1000) if ts else None,
    }

    def _num(src: str, dst: str, *, as_int: bool = False) -> None:
        val = row.get(src)
        if val is None or val == "":
            return
        try:
            n = float(val)
        except (TypeError, ValueError):
            return
        if n == 0:
            return
        out[dst] = int(n) if as_int else round(n, 1)

    _num("bmi", "bmi")
    _num("body_fat", "bodyFat")
    _num("water_race", "water")
    _num("bone_mass", "bone")
    _num("visceral_fat_level", "visceralFat", as_int=True)
    _num("body_age", "bodyAge", as_int=True)
    _num("basic_metabolism", "bmr", as_int=True)
    _num("skeletal_muscle", "skeletalMuscle")
    _num("muscle_race", "muscle")
    return out


async def fetch_scale_rows_for_date(target_date: date) -> list[dict[str, Any]]:
    """Login and return normalized Picooc readings for the local calendar day."""
    creds = load_creds()
    if not creds:
        return []
    client = PicoocClient(
        creds["login"],
        creds["password"],
        region=creds.get("region"),
        role_name=creds.get("role_name"),
    )
    rows = await client.fetch_body_index()
    iso = target_date.isoformat()
    matched: list[dict[str, Any]] = []
    for row in rows:
        norm = normalize_picooc_row(row)
        if not norm or not norm.get("measured_at"):
            continue
        if str(norm["measured_at"])[:10] != iso:
            continue
        matched.append(norm)
    matched.sort(key=lambda r: float(r.get("createTime") or 0), reverse=True)
    return matched


async def picooc_login(login: str, password: str, *, role_name: str | None = None) -> dict[str, Any]:
    """Validate credentials, persist them, return role summary."""
    client = PicoocClient(login, password, role_name=role_name)
    info = await client.login()
    save_creds(login, password, role_name=role_name)
    logger.info("Picooc login OK, user_id=%s roles=%s", info.get("user_id"), info.get("roles"))
    return info
