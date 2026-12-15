# -*- coding: utf-8 -*-
"""单账号本机会话：token 与可选密码分别用 Windows DPAPI 加密。

公开版只保留当前登录的个人账号。再次登录会替换旧账号，不提供账号库、
账号切换或批量账号能力。
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from pathlib import Path
from typing import Any

from secure_store import protect, unprotect

ROOT = Path(__file__).resolve().parent
ACCOUNTS_PATH = ROOT / "data" / "accounts.json"
_PROFILE_KEYS = (
    "realName", "nickName", "studentId", "school", "campus", "faculty",
    "major", "className", "sex",
)


def account_id(session: dict[str, Any]) -> str:
    raw = f"{str(session.get('school_code') or '').strip()}\0{str(session.get('user') or '').strip()}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]


def _secret(text: Any) -> str:
    value = str(text or "")
    return protect(value) if value else ""


def _new_device_id() -> str:
    return hashlib.sha256(os.urandom(32)).hexdigest()


def _plain(text: Any) -> str:
    value = str(text or "")
    return unprotect(value) if value else ""


class Store:
    """只保存一个账号；旧版账号库首次读取时收敛为当前这一条。"""

    def __init__(self, path: str | Path | None = None):
        self.path = Path(path) if path else ACCOUNTS_PATH
        self._lock = threading.RLock()

    def _read_rows(self) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            rows = raw.get("accounts", []) if isinstance(raw, dict) else raw
            return [dict(row) for row in rows if isinstance(row, dict) and row.get("id")]
        except (OSError, ValueError, TypeError):
            return []

    def _write(self, rows: list[dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(f"{self.path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(
            {"version": 1, "accounts": rows}, ensure_ascii=False, indent=2,
        ), encoding="utf-8")
        tmp.replace(self.path)

    def _choose(
        self,
        rows: list[dict[str, Any]],
        key: str = "",
        user: str = "",
        school_code: str = "",
    ) -> dict[str, Any]:
        wanted_id = str(key or "").strip()
        wanted_user = str(user or "").strip()
        wanted_school = str(school_code or "").strip()
        matches = rows
        if wanted_id:
            matches = [row for row in matches if str(row.get("id") or "") == wanted_id]
        if wanted_user:
            matches = [row for row in matches if str(row.get("user") or "") == wanted_user]
        if wanted_school:
            matches = [row for row in matches if str(row.get("school_code") or "") == wanted_school]
        if not matches:
            raise ValueError("本机没有当前账号的保存会话，请重新登录")
        # 旧版可能剩多个账号：只保留最匹配/最新的一条，之后不再累积。
        if len(rows) != 1:
            row = max(matches, key=lambda x: str(x.get("updated_at") or ""))
            self._write([row])
            return row
        return matches[0]

    @staticmethod
    def _session(row: dict[str, Any]) -> dict[str, Any]:
        try:
            token = _plain(row.get("token_protected"))
        except OSError as e:
            raise ValueError(f"当前账号的会话无法解密：{e}") from e
        if not token:
            raise ValueError("当前账号没有可用会话，请重新登录")
        session = {
            "user": row.get("user") or "",
            "school_code": row.get("school_code") or "",
            "uuid": row.get("uuid") or "",
            "device_name": row.get("device_name") or "",
            "token": token,
            "run_areas": row.get("run_areas") if isinstance(row.get("run_areas"), list) else [],
        }
        for name in _PROFILE_KEYS:
            session[name] = row.get(name) or ""
        return session

    def device_for_login(
        self,
        user: str,
        school_code: str,
        requested_uuid: str = "",
        have_password: bool = True,
    ) -> str:
        """同一账号沿用原设备 ID；换账号登录时重新生成，不复用别人的身份。"""
        del have_password
        requested = str(requested_uuid or "").strip()
        if requested:
            return requested
        with self._lock:
            rows = self._read_rows()
        target_id = account_id({"user": user, "school_code": school_code})
        for row in rows:
            if str(row.get("id") or "") == target_id:
                current = str(row.get("uuid") or "").strip()
                if current:
                    return current
        return _new_device_id()

    def upsert(self, session: dict[str, Any], password: str | None = None) -> dict[str, Any]:
        if not isinstance(session, dict):
            raise ValueError("会话格式错误")
        row = {
            "id": account_id(session),
            "user": str(session.get("user") or "").strip(),
            "school_code": str(session.get("school_code") or "").strip(),
            "uuid": str(session.get("uuid") or "").strip(),
            "device_name": str(session.get("device_name") or "").strip(),
            "token_protected": _secret(session.get("token")),
            "password_protected": _secret(password),
            "run_areas": session.get("run_areas") if isinstance(session.get("run_areas"), list) else [],
            "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        for name in _PROFILE_KEYS:
            row[name] = str(session.get(name) or "")
        if not all(row[name] for name in ("user", "school_code", "uuid", "device_name", "token_protected")):
            raise ValueError("会话缺少学号、学校、设备身份或 token")
        with self._lock:
            old_rows = self._read_rows()
            old = old_rows[0] if len(old_rows) == 1 and old_rows[0].get("id") == row["id"] else None
            if old is not None and password is None:
                row["password_protected"] = old.get("password_protected") or ""
            # 新登录直接替换旧账号；公开版不保留第二个账号。
            self._write([row])
        return self.get_session(row["id"])

    def get_session(self, key: str = "") -> dict[str, Any]:
        with self._lock:
            row = self._choose(self._read_rows(), key=key)
        return self._session(row)

    def get_password(self, key: str = "") -> str | None:
        with self._lock:
            row = self._choose(self._read_rows(), key=key)
        try:
            return _plain(row.get("password_protected")) or None
        except OSError:
            return None

    def restore(self, user: str = "", school_code: str = "") -> dict[str, Any]:
        """按当前本地会话恢复；旧版多账号文件只保留匹配的一条。"""
        with self._lock:
            row = self._choose(self._read_rows(), user=user, school_code=school_code)
        return self._session(row)

    def clear(self) -> bool:
        with self._lock:
            try:
                self.path.unlink()
            except FileNotFoundError:
                return False
            return True


_default = Store()


def device_for_login(user: str, school_code: str, requested_uuid: str = "", have_password: bool = True) -> str:
    return _default.device_for_login(user, school_code, requested_uuid, have_password)


def remember_session(session: dict[str, Any], password: str | None = None) -> dict[str, Any]:
    return _default.upsert(session, password)


def get_session(key: str = "") -> dict[str, Any]:
    return _default.get_session(key)


def get_password(key: str = "") -> str | None:
    return _default.get_password(key)


def restore(user: str = "", school_code: str = "") -> dict[str, Any]:
    return _default.restore(user, school_code)


def clear() -> bool:
    return _default.clear()
