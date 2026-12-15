# -*- coding: utf-8 -*-
"""多账号本机仓库：会话 token 与可选密码分别用 Windows DPAPI 加密。"""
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
    """生成与登录校验一致的 64 位十六进制设备 ID。"""
    return hashlib.sha256(os.urandom(32)).hexdigest()


def _plain(text: Any) -> str:
    value = str(text or "")
    return unprotect(value) if value else ""


class Store:
    """一个小型 JSON 仓库；每次都重读，兼容界面与静默进程交替写入。"""

    def __init__(self, path: str | Path | None = None):
        self.path = Path(path) if path else ACCOUNTS_PATH
        self._lock = threading.RLock()

    def _read(self) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            rows = raw.get("accounts", []) if isinstance(raw, dict) else raw
            out = [dict(row) for row in rows if isinstance(row, dict) and row.get("id")]
            # v2.7 前没有 enabled 字段：旧账号的勾选状态是唯一迁移依据。
            changed = False
            for row in out:
                if "enabled" not in row:
                    row["enabled"] = bool(row.get("sync_selected")) if "sync_selected" in row else True
                    changed = True
            if changed:
                try:
                    self._write(out)
                except OSError:
                    pass
            return out
        except (OSError, ValueError, TypeError):
            return []

    def _write(self, rows: list[dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(f"{self.path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(
            {"version": 1, "accounts": rows}, ensure_ascii=False, indent=2,
        ), encoding="utf-8")
        tmp.replace(self.path)

    @staticmethod
    def _public(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": str(row.get("id") or ""),
            "user": str(row.get("user") or ""),
            "school_code": str(row.get("school_code") or ""),
            "school": str(row.get("school") or ""),
            "real_name": str(row.get("realName") or row.get("real_name") or ""),
            "sex": str(row.get("sex") or ""),
            "device_name": str(row.get("device_name") or ""),
            "uuid": str(row.get("uuid") or ""),
            "has_password": bool(row.get("password_protected")),
            "face_profile": str(row.get("face_profile") or ""),
            "sync_selected": bool(row.get("sync_selected")),
            "enabled": bool(row.get("enabled", True)),
            "bound_ra_name": str(row.get("bound_ra_name") or ""),
            "distance_m": int(row.get("distance_m") or 0),
            "run_areas": [
                {"raName": str(a.get("raName") or ""), "id": str(a.get("id") or "")}
                for a in (row.get("run_areas") or []) if isinstance(a, dict)
            ],
            "updated_at": str(row.get("updated_at") or ""),
        }

    @staticmethod
    def _find(rows: list[dict[str, Any]], key: str) -> dict[str, Any]:
        wanted = str(key or "").strip()
        exact = [row for row in rows if str(row.get("id")) == wanted]
        if not exact:
            exact = [row for row in rows if str(row.get("user")) == wanted]
        if not exact:
            raise ValueError("账号不存在")
        if len(exact) > 1:
            raise ValueError("这个学号在多个学校使用，请按账号 ID 选择")
        return exact[0]

    def list(self) -> list[dict[str, Any]]:
        with self._lock:
            return [self._public(row) for row in self._read()]

    def device_for_login(self, user: str, school_code: str, requested_uuid: str = "", have_password: bool = True) -> str:
        """给出本次登录应使用的设备 ID，保证一个账号一个。

        - 登录页显式填了新 UUID：优先采用；
        - 已有账号的 UUID 独占且没填新值：一直沿用；
        - 已有账号还和别人共用：有密码登录时换新 UUID；
        - 新账号：优先用传入的 UUID，被占用则自动生成；
        - token 接管（没有密码）不改 UUID，避免旧会话失效。
        """
        target_id = account_id({"user": user, "school_code": school_code})
        with self._lock:
            rows = self._read()
            target = None
            for row in rows:
                if str(row.get("id") or "") == target_id:
                    target = row
                    break
            used = {str(row.get("uuid") or "").strip().lower() for row in rows if row is not target}
            requested = str(requested_uuid or "").strip().lower()
            current = str((target or {}).get("uuid") or "").strip()
            # 显式传入的 UUID 优先：登录页手动填了新 ID 就要用它。
            if requested and requested not in used:
                return requested
            if current:
                shared = sum(1 for row in rows
                             if str(row.get("uuid") or "").strip().lower() == current.lower())
                if not have_password or shared <= 1:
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
            "face_profile": "",
            "sync_selected": False,
            "enabled": True,
            "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        for key in _PROFILE_KEYS:
            row[key] = str(session.get(key) or "")
        if not all(row[key] for key in ("user", "school_code", "uuid", "device_name", "token_protected")):
            raise ValueError("会话缺少学号、学校、设备身份或 token")
        with self._lock:
            rows = self._read()
            try:
                old = self._find(rows, row["id"])
            except ValueError:
                old = None
            if old is not None:
                if password is None:
                    row["password_protected"] = old.get("password_protected") or ""
                # 登录/切换只刷新会话，不覆盖账号级的绑定与勾选
                row["face_profile"] = str(old.get("face_profile") or "")
                row["sync_selected"] = bool(old.get("sync_selected"))
                row["enabled"] = bool(old.get("enabled", True))
                row["bound_ra_name"] = str(old.get("bound_ra_name") or "")
                row["distance_m"] = int(old.get("distance_m") or 0)
                rows[rows.index(old)] = row
            else:
                rows.append(row)
            self._write(rows)
        return self.get_session(row["id"])

    def get_session(self, key: str) -> dict[str, Any]:
        with self._lock:
            row = self._find(self._read(), key)
        try:
            token = _plain(row.get("token_protected"))
        except OSError as e:
            raise ValueError(f"这个账号的会话无法解密：{e}") from e
        if not token:
            raise ValueError("这个账号没有可用会话，请重新登录")
        session = {
            "user": row.get("user") or "",
            "school_code": row.get("school_code") or "",
            "uuid": row.get("uuid") or "",
            "device_name": row.get("device_name") or "",
            "token": token,
            "run_areas": row.get("run_areas") or [],
            "face_profile": str(row.get("face_profile") or ""),
            "bound_ra_name": str(row.get("bound_ra_name") or ""),
            "distance_m": int(row.get("distance_m") or 0),
            "enabled": bool(row.get("enabled", True)),
        }
        for key_name in _PROFILE_KEYS:
            session[key_name] = row.get(key_name) or ""
        return session

    def get_password(self, key: str) -> str | None:
        with self._lock:
            row = self._find(self._read(), key)
        try:
            return _plain(row.get("password_protected")) or None
        except OSError:
            return None

    def credentials(self, user: str, school_code: str = "") -> dict[str, Any] | None:
        """给自动重登用：按学号+学校取密码，不借用别的账号凭据。"""
        with self._lock:
            matches = [row for row in self._read()
                       if str(row.get("user")) == str(user)
                       and (not school_code or str(row.get("school_code")) == str(school_code))]
        if len(matches) != 1:
            return None
        password = self.get_password(str(matches[0]["id"]))
        if not password:
            return None
        return {"user": str(matches[0].get("user") or ""),
                "school_code": str(matches[0].get("school_code") or ""),
                "password": password}

    def set_face_profile(self, key: str, profile: str) -> dict[str, Any]:
        """给账号绑定一个人脸方案；空字符串表示解绑。"""
        with self._lock:
            rows = self._read()
            row = self._find(rows, key)
            row["face_profile"] = str(profile or "").strip()
            self._write(rows)
            return {"ok": True, "id": row["id"], "face_profile": row["face_profile"]}

    def set_run_config(self, key: str, ra_name: str, distance_m: int) -> dict[str, Any]:
        """绑定账号跑区与单次距离；ra_name 为空=随机跑区，distance=0=跟随主页。"""
        ra_name = str(ra_name or "").strip()
        try:
            distance = int(distance_m or 0)
        except (TypeError, ValueError) as exc:
            raise ValueError("单账号距离必须是 0~5000 的整数") from exc
        if not 0 <= distance <= 5000:
            raise ValueError("单账号距离必须是 0~5000 的整数")
        with self._lock:
            rows = self._read()
            row = self._find(rows, key)
            areas = row.get("run_areas") if isinstance(row.get("run_areas"), list) else []
            names = {str(a.get("raName") or "") for a in areas if isinstance(a, dict)}
            if ra_name and ra_name not in names:
                raise ValueError("这个账号没有该跑区，请先切换账号刷新跑区列表")
            row["bound_ra_name"] = ra_name
            row["distance_m"] = distance
            row["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            self._write(rows)
            return {"ok": True, "id": row["id"], "bound_ra_name": ra_name, "distance_m": distance}

    def rename_face_profile(self, old: str, new: str) -> int:
        """人脸方案改名后同步账号绑定，返回改动数量。"""
        old, new = str(old or ""), str(new or "")
        changed = 0
        with self._lock:
            rows = self._read()
            for row in rows:
                if str(row.get("face_profile") or "") == old:
                    row["face_profile"] = new
                    changed += 1
            if changed:
                self._write(rows)
        return changed

    def clear_face_profile(self, name: str) -> int:
        """方案删除后清掉账号上的悬空绑定。"""
        name = str(name or "")
        changed = 0
        with self._lock:
            rows = self._read()
            for row in rows:
                if str(row.get("face_profile") or "") == name:
                    row["face_profile"] = ""
                    changed += 1
            if changed:
                self._write(rows)
        return changed

    def selected_ids(self) -> list[str]:
        with self._lock:
            return [str(row.get("id")) for row in self._read() if row.get("sync_selected")]

    def set_selected(self, ids: list[str]) -> list[str]:
        wanted = {str(x) for x in (ids or []) if str(x)}
        with self._lock:
            rows = self._read()
            for row in rows:
                row["sync_selected"] = str(row.get("id")) in wanted
            self._write(rows)
        return [str(row.get("id")) for row in rows if row.get("sync_selected")]

    def set_enabled(self, keys: list[str], enabled: bool) -> list[str]:
        """启用 / 停用账号；停用的账号不参与批量、主页切换和跑步。"""
        keys = [str(k) for k in (keys or []) if str(k)]
        if not keys:
            raise ValueError("没有指定账号")
        with self._lock:
            rows = self._read()
            for key in keys:
                row = self._find(rows, key)
                row["enabled"] = bool(enabled)
                row["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            self._write(rows)
            return [str(row.get("id")) for row in rows if bool(row.get("enabled", True))]

    def enabled_ids(self) -> list[str]:
        with self._lock:
            return [str(row.get("id")) for row in self._read() if bool(row.get("enabled", True))]

    def identity_enabled(self, school_code: str, user: str) -> bool | None:
        """按学校 + 学号查启用状态；账号库里没有这个账号时返回 None（不拦截）。"""
        wanted = account_id({"school_code": school_code, "user": user})
        with self._lock:
            for row in self._read():
                if str(row.get("id") or "") == wanted:
                    return bool(row.get("enabled", True))
        return None

    def remove(self, key: str) -> dict[str, Any]:
        with self._lock:
            rows = self._read()
            row = self._find(rows, key)
            rows.remove(row)
            self._write(rows)
        return {"ok": True, "id": row["id"], "user": row.get("user") or ""}


_default = Store()


def list_accounts() -> list[dict[str, Any]]:
    return _default.list()


def device_for_login(user: str, school_code: str, requested_uuid: str = "", have_password: bool = True) -> str:
    return _default.device_for_login(user, school_code, requested_uuid, have_password)


def remember_session(session: dict[str, Any], password: str | None = None) -> dict[str, Any]:
    return _default.upsert(session, password)


def get_session(key: str) -> dict[str, Any]:
    return _default.get_session(key)


def get_password(key: str) -> str | None:
    return _default.get_password(key)


def credentials(user: str, school_code: str = "") -> dict[str, Any] | None:
    return _default.credentials(user, school_code)


def remove(key: str) -> dict[str, Any]:
    return _default.remove(key)


def set_face_profile(key: str, profile: str) -> dict[str, Any]:
    return _default.set_face_profile(key, profile)


def set_run_config(key: str, ra_name: str, distance_m: int) -> dict[str, Any]:
    return _default.set_run_config(key, ra_name, distance_m)


def rename_face_profile(old: str, new: str) -> int:
    return _default.rename_face_profile(old, new)


def clear_face_profile(name: str) -> int:
    return _default.clear_face_profile(name)


def selected_ids() -> list[str]:
    return _default.selected_ids()


def set_selected(ids: list[str]) -> list[str]:
    return _default.set_selected(ids)


def set_enabled(keys: list[str], enabled: bool) -> list[str]:
    return _default.set_enabled(keys, enabled)


def enabled_ids() -> list[str]:
    return _default.enabled_ids()


def identity_enabled(school_code: str, user: str) -> bool | None:
    return _default.identity_enabled(school_code, user)
