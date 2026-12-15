# -*- coding: utf-8 -*-
"""本机凭据：用 Windows DPAPI 加密保存账号密码，只给「自动重登」用。

计划任务凌晨到点跑的时候，token 往往早就过期了。要换新 token 就得再登录一次，
也就得在本机留一份密码——明文摊在 `data/` 里不合适，所以过一层 DPAPI：

- 密文只有**同一个 Windows 用户**在这台机器上解得开；拷到别的电脑、换个账号都是一堆乱码；
- 解不开就当作没保存（返回 None），不会把计划跑挂。

对外只有四个动作：`save` / `load` / `clear` / `status`。
"""

from __future__ import annotations

import base64
import ctypes
import json
import logging
import os
import time
from ctypes import wintypes
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger("moli.secure")

CRED_PATH = Path(__file__).resolve().parent / "data" / "credentials.json"
CLI_SESSION_PATH = Path(__file__).resolve().parent / "data" / "cli_session.json"
_ENTROPY = b"moli-cloud-sports/credentials/v1"
_UI_FORBIDDEN = 0x1
_IS_WINDOWS = os.name == "nt"


class _Blob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _make_blob(data: bytes):
    buffer = ctypes.create_string_buffer(data, len(data))
    return _Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char))), buffer


def _blob_bytes(blob: "_Blob") -> bytes:
    return ctypes.string_at(blob.pbData, blob.cbData)


def _crypt32():
    if not _IS_WINDOWS:
        raise OSError("DPAPI 只在 Windows 上可用")
    lib = ctypes.windll.crypt32
    lib.CryptProtectData.argtypes = [
        ctypes.POINTER(_Blob), wintypes.LPCWSTR, ctypes.POINTER(_Blob),
        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_Blob),
    ]
    lib.CryptProtectData.restype = wintypes.BOOL
    lib.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_Blob), ctypes.POINTER(wintypes.LPWSTR), ctypes.POINTER(_Blob),
        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_Blob),
    ]
    lib.CryptUnprotectData.restype = wintypes.BOOL
    return lib


def protect(text: str) -> str:
    """明文 → DPAPI 密文（base64）。"""
    if not text:
        return ""
    data = text.encode("utf-8")
    blob_in, keep_in = _make_blob(data)
    blob_ent, keep_ent = _make_blob(_ENTROPY)
    blob_out = _Blob()
    ok = _crypt32().CryptProtectData(
        ctypes.byref(blob_in), "moli-cloud-sports", ctypes.byref(blob_ent),
        None, None, _UI_FORBIDDEN, ctypes.byref(blob_out),
    )
    if not ok:
        raise OSError(f"CryptProtectData 失败（错误码 {ctypes.GetLastError()}）")
    try:
        return base64.b64encode(_blob_bytes(blob_out)).decode("ascii")
    finally:
        ctypes.windll.kernel32.LocalFree(blob_out.pbData)


def unprotect(blob_b64: str) -> str:
    """DPAPI 密文（base64）→ 明文；解不开就抛 OSError（调用方按"没有凭据"处理）。"""
    if not blob_b64:
        return ""
    try:
        raw = base64.b64decode(blob_b64.encode("ascii"))
    except Exception as e:  # noqa: BLE001 - 文件被改坏
        raise OSError(f"密文不是合法 base64：{e}") from e
    blob_in, keep_in = _make_blob(raw)
    blob_ent, keep_ent = _make_blob(_ENTROPY)
    blob_out = _Blob()
    ok = _crypt32().CryptUnprotectData(
        ctypes.byref(blob_in), None, ctypes.byref(blob_ent),
        None, None, _UI_FORBIDDEN, ctypes.byref(blob_out),
    )
    if not ok:
        raise OSError(f"CryptUnprotectData 失败（错误码 {ctypes.GetLastError()}）")
    try:
        return _blob_bytes(blob_out).decode("utf-8", errors="replace")
    finally:
        ctypes.windll.kernel32.LocalFree(blob_out.pbData)


def save(user: str, school_code: str, password: str) -> dict[str, Any]:
    """保存凭据（密码走 DPAPI）。返回状态字典，写不进去也不抛给界面。"""
    user = (user or "").strip()
    school_code = (school_code or "").strip()
    if not user or not password:
        return {"saved": False, "message": "学号或密码为空，没有保存"}
    try:
        secret = protect(password)
    except OSError as e:
        logger.warning("[credentials] 加密失败，不保存：%s", e)
        return {"saved": False, "message": f"加密失败：{e}"}
    payload = {
        "version": 1,
        "user": user,
        "school_code": school_code,
        "secret": secret,
        "saved_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    try:
        CRED_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = CRED_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(CRED_PATH)
    except OSError as e:
        logger.warning("[credentials] 写盘失败：%s", e)
        return {"saved": False, "message": f"写盘失败：{e}"}
    logger.info("[credentials] 已保存 %s 的凭据（DPAPI 加密）", user)
    return {"saved": True, "user": user, "school_code": school_code,
            "saved_at": payload["saved_at"], "message": "已保存"}


def load() -> Optional[dict[str, Any]]:
    """读回明文凭据；没有/解不开/文件坏了都返回 None。"""
    if not CRED_PATH.is_file():
        return None
    try:
        raw = json.loads(CRED_PATH.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001 - 文件坏了不该挡住跑步
        logger.warning("[credentials] 读取失败：%s", e)
        return None
    user = str(raw.get("user") or "").strip()
    secret = str(raw.get("secret") or "")
    if not user or not secret:
        return None
    try:
        password = unprotect(secret)
    except OSError as e:
        logger.warning("[credentials] 解不开（可能换了 Windows 用户或换了机器）：%s", e)
        return None
    if not password:
        return None
    return {
        "user": user,
        "password": password,
        "school_code": str(raw.get("school_code") or ""),
        "saved_at": str(raw.get("saved_at") or ""),
    }


def clear() -> dict[str, Any]:
    existed = CRED_PATH.is_file()
    try:
        CRED_PATH.unlink(missing_ok=True)
    except OSError as e:
        logger.warning("[credentials] 删除失败：%s", e)
        return {"saved": False, "message": f"删除失败：{e}"}
    if existed:
        logger.info("[credentials] 已清除本机保存的凭据")
    return {"saved": False, "message": "已清除" if existed else "本机没有保存过凭据"}


def status() -> dict[str, Any]:
    """给界面看的状态：有没有、属于谁、什么时候存的、还能不能解开。"""
    if not CRED_PATH.is_file():
        return {"saved": False, "usable": False, "user": "", "saved_at": "", "message": ""}
    creds = load()
    if creds is None:
        return {"saved": True, "usable": False, "user": "", "saved_at": "",
                "message": "本机存了凭据，但当前 Windows 用户解不开（换过用户或机器）"}
    return {
        "saved": True, "usable": True, "user": creds["user"],
        "school_code": creds["school_code"], "saved_at": creds["saved_at"],
        "message": f"已保存 {creds['user']} 的凭据",
    }


def save_cli_session(data: dict[str, Any], path: Path | str | None = None) -> Path:
    """保存 CLI/SDK 会话；Windows 上 token 走 DPAPI，不写明文。"""
    p = Path(path) if path else CLI_SESSION_PATH
    payload = dict(data or {})
    token = str(payload.pop("token", "") or "")
    payload.pop("token_protected", None)
    if token:
        try:
            payload["token_protected"] = protect(token)
        except OSError:
            if os.name == "nt":
                raise
            # 非 Windows 仅用于开发调试，保留原有可用性。
            payload["token"] = token
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f"{p.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(p)
    return p


def load_cli_session(path: Path | str | None = None) -> dict[str, Any]:
    """读取 CLI/SDK 会话；旧明文 token 会在 Windows 上自动迁移为 DPAPI。"""
    p = Path(path) if path else CLI_SESSION_PATH
    if not p.is_file():
        return {}
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001 - 会话文件坏了按未登录处理
        logger.warning("[cli_session] 读取失败：%s", e)
        return {}
    if not isinstance(raw, dict):
        return {}
    token = ""
    if raw.get("token"):
        token = str(raw.get("token") or "")
        if os.name == "nt":
            try:
                save_cli_session({**raw, "token": token}, p)
            except OSError as e:
                logger.warning("[cli_session] 旧明文 token 迁移失败：%s", e)
    elif raw.get("token_protected"):
        try:
            token = unprotect(str(raw.get("token_protected") or ""))
        except OSError as e:
            logger.warning("[cli_session] token 解不开：%s", e)
    raw.pop("token_protected", None)
    if token:
        raw["token"] = token
    else:
        raw.pop("token", None)
    return raw
