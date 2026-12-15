"""
services.py
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import logging.handlers
import os
import random
import re
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional, Tuple
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict

import track_gen
import secure_store
import accounts
import face_profiles
import track_tags


_LOG_DIR = Path(__file__).resolve().parent / "logs"
_LOG_DIR.mkdir(exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s %(message)s",
    handlers=[
        logging.handlers.RotatingFileHandler(
            _LOG_DIR / "app.log", encoding="utf-8", maxBytes=5 * 1024 * 1024, backupCount=2,
        ),
        logging.StreamHandler(),
    ],
    force=True,
)
logger = logging.getLogger(__name__)


class AppError(Exception):
    """业务错误。"""

    def __init__(self, detail: str):
        super().__init__(detail)
        self.detail = detail


_tasks: dict[str, dict] = {}
_running_users: set[str] = set()  # 仅防同一账号重复提交，单事件循环内无需锁
_RUN_TASKS: dict[str, "asyncio.Task"] = {}
_TASK_ACCOUNTS: dict[str, str] = {}
_MULTI_PLANS: dict[str, dict] = {}
_MULTI_PLAN_TTL_S = 600.0


def _prune_multi_plans() -> None:
    now = time.monotonic()
    for pid, plan in list(_MULTI_PLANS.items()):
        if now - float(plan.get("ts") or 0) > _MULTI_PLAN_TTL_S:
            _MULTI_PLANS.pop(pid, None)
_DAILY_RUN_PATH = Path(__file__).resolve().parent / "data" / "daily_runs.json"


def _run_key(school_code: str, user: str) -> str:
    """同校同学号才算同一个账号；不同学校相同学号可以同时跑。"""
    return f"{str(school_code or '').strip()}:{str(user or '').strip()}"


def cancel_tasks_for_accounts(ids: list[str]) -> int:
    """停用账号时取消它在延迟队列/执行中的后台任务，返回取消数量。"""
    wanted = {str(x) for x in (ids or []) if str(x)}
    if not wanted:
        return 0
    keys = {
        _run_key(row.get("school_code", ""), row.get("user", ""))
        for row in accounts.list_accounts()
        if str(row.get("id")) in wanted
    }
    cancelled = 0
    for task_id, run_key in list(_TASK_ACCOUNTS.items()):
        if run_key not in keys:
            continue
        task = _RUN_TASKS.get(task_id)
        if task is not None and not task.done():
            task.cancel()
            cancelled += 1
    return cancelled


def _batch_lane_offset(slot: int, total: int, max_lane_m: float = 1.6) -> float:
    """批量跑时给每个账号分配一条**以 0 为中心对称**的车道偏移。

    单个账号 = 0（完全不偏）；多个账号在 ±max_lane_m 之间等距排开且均值为 0，
    整批走线仍然压在手绘轨迹两侧，不会整体偏一边。
    """
    total = max(1, int(total))
    if total <= 1:
        return 0.0
    step = (2.0 * max_lane_m) / (total - 1)
    return round(-max_lane_m + step * max(0, min(total - 1, int(slot))), 3)


def _narrow_account_range(
    pair: Tuple[float, float], user: str, school_code: str, label: str,
    *, min_width: float, width_frac: float, digits: int,
    slot: int = -1, total: int = 0,
) -> Tuple[float, float]:
    """把一个公共区间按账号收窄成小区间。

    多账号同时跑时，所有人都从同一个大区间随机，仍可能撞出相同配速/步频/步幅；
    这里用 学校:学号 的哈希在区间内选一个稳定的小窗口，窗口仍落在用户设置的原区间内，
    账号之间窗口不同，轨迹生成再用这个窗口取具体值，上报的步频/步幅/配速就和轨迹一致。
    多账号调用时还会按账号序号把窗口排开，保证同批账号不会挤在同一小段里。
    """
    low, high = sorted((float(pair[0]), float(pair[1])))
    span = high - low
    if span <= 0 or span <= min_width:
        return (low, high)
    if total > 0 and 0 <= slot < total:
        q = (slot + 0.5) / total
        center = low + span * (0.15 + 0.7 * q)
        width = min(span, max(span * 0.7 / total * 0.5, 1e-6))
    else:
        digest = hashlib.blake2s(
            f"{school_code}:{user}:{label}:moli-account-metrics".encode("utf-8"),
            digest_size=8,
        ).digest()
        q = int.from_bytes(digest[:4], "big") / 0xFFFFFFFF
        center = low + span * (0.25 + 0.5 * q)
        width = min(span, max(min_width, span * width_frac))
    start = max(low, center - width / 2.0)
    end = min(high, start + width)
    if end - start < width:
        start = max(low, end - width)
    return (round(start, digits), round(end, digits))


def _account_metric_ranges(
    pace: Tuple[float, float], cadence: Tuple[float, float], stride: Tuple[float, float],
    user: str, school_code: str, slot: int = -1, total: int = 0,
) -> Tuple[Tuple[float, float], Tuple[float, float], Tuple[float, float]]:
    """多账号各自的跑姿小区间；三项都留在用户设置的区间内。"""
    return (
        _narrow_account_range(pace, user, school_code, "pace",
                              min_width=0.08, width_frac=0.12, digits=3, slot=slot, total=total),
        _narrow_account_range(cadence, user, school_code, "cadence",
                              min_width=3.0, width_frac=0.10, digits=1, slot=slot, total=total),
        _narrow_account_range(stride, user, school_code, "stride",
                              min_width=0.02, width_frac=0.10, digits=3, slot=slot, total=total),
    )




_school_cache: dict[str, dict] = {}
_cache_loaded: bool = False
_cache_lock = asyncio.Lock()
_cache_last_refresh: str = ""
_cache_last_error: str = ""
_cache_summary: str = ""
_cache_last_diff: dict = {}
SCHOOL_REFRESH_MIN_INTERVAL_S = 15
# 拉取失败后的冷却时间：既不会一次失败就锁死 15 秒，也不会把上游打成压测
SCHOOL_REFRESH_FAIL_BACKOFF_S = 5
_refresh_backoff_until: float = 0.0
_refresh_last_mono: float = -1e9

# 学校列表服务不可用时的兜底，保证核心学校仍可登录
_FALLBACK_SCHOOLS: dict[str, dict] = {
    "106": {"schoolName": "滁州学院", "schoolUrl": "https://tiyu.chzu.edu.cn:8010/m-api", "schoolId": "106"},
    # 上游 125 号被「安徽农业大学（内网 192.168.5.134）」占用过一次，导致三联学院从列表里消失
    "125": {"schoolName": "安徽三联学院", "schoolUrl": "https://sports.aiyyd.com:8000/", "schoolId": "125"},
}

# 学校信息本地覆盖：data/school_override.json
# 典型用途：上游给的是内网地址（如 192.168.5.134:8080），拿到公网地址后写在这里即可，不用改代码。
# 例：{"安徽农业大学": {"schoolUrl": "http://1.2.3.4:8080/"}}
_SCHOOL_OVERRIDE_FILE = Path(__file__).resolve().parent / "data" / "school_override.json"

# 手动剔除的学校：安徽农业大学与安徽三联学院共用 schoolCode/schoolId=125，
# 平台只给它一条 192.168.5.134 内网地址，校外根本连不上，按使用要求直接不显示。
_SKIP_SCHOOL_NAMES: set[str] = {"安徽农业大学"}

# 内网 / 保留地址：校外访问不到，不能拿它覆盖同编码的云端学校
_PRIVATE_HOST_RE = re.compile(
    r"^(10\.|127\.|0\.|169\.254\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.)"
)


def _usable_school_url(url: str) -> bool:
    """判断学校站点地址是否可用（过滤内网、本机、空值）。"""
    try:
        host = (urlparse(url).hostname or "").strip().lower()
    except Exception:
        return False
    if not host or host == "localhost":
        return False
    return _PRIVATE_HOST_RE.match(host) is None


def _apply_school_overrides(cache: dict[str, dict]) -> None:
    """按本地编码或学校名覆盖 schoolUrl/schoolName/schoolId，缺文件则什么都不做。"""
    try:
        if not _SCHOOL_OVERRIDE_FILE.exists():
            return
        overrides = json.loads(_SCHOOL_OVERRIDE_FILE.read_text(encoding="utf-8")) or {}
    except Exception as e:  # noqa: BLE001 - 配置坏了不能把整个列表拖下去
        logger.warning("[cache] 学校覆盖配置读取失败：%s", e)
        return
    if not isinstance(overrides, dict):
        logger.warning("[cache] 学校覆盖配置必须是 {编码或校名: {...}} 的字典")
        return
    for key, patch in overrides.items():
        if not isinstance(patch, dict):
            continue
        target = cache.get(str(key))
        if target is None:
            target = next((v for v in cache.values() if v.get("schoolName") == str(key)), None)
        if target is None:
            logger.warning("[cache] 覆盖配置里的 %s 不在当前列表里，已忽略", key)
            continue
        if patch.get("schoolUrl"):
            target["schoolUrl"] = str(patch["schoolUrl"]).strip()
        if patch.get("schoolName"):
            target["schoolName"] = str(patch["schoolName"]).strip()
        if patch.get("schoolId"):
            target["schoolId"] = str(patch["schoolId"]).strip()
        logger.info("[cache] 本地覆盖生效：%s -> %s", key, target)


# 启动即带兜底学校：上游首次拉取失败时，下拉框也不会整个空掉
_school_cache.update({k: dict(v) for k, v in _FALLBACK_SCHOOLS.items()})


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _diff_school_cache(old: dict, new: dict) -> dict:
    """比出新增/下线/地址变更，只用于提示与日志，不据此改任何本机数据。"""
    added = sorted(set(new) - set(old))
    removed = sorted(set(old) - set(new))
    moved = sorted(c for c in set(old) & set(new) if old[c]["schoolUrl"] != new[c]["schoolUrl"])
    if not old:
        summary = f"；首次装载 {len(new)} 所"
    else:
        parts = []
        if added:
            parts.append(f"新增 {len(added)} 所")
        if removed:
            parts.append(f"下线 {len(removed)} 所")
        if moved:
            parts.append(f"地址变更 {len(moved)} 所")
            for c in moved[:10]:
                logger.warning("[cache] 学校 %s 地址变更 %s → %s", c, old[c]["schoolUrl"], new[c]["schoolUrl"])
        summary = ("；" + "，".join(parts)) if parts else "；无变化"
    return {"added": added, "removed": removed, "moved": moved, "summary": summary}


async def refresh_school_cache(force: bool = False) -> dict:
    """刷新学校内存缓存，返回本次变更摘要 {added, removed, moved, skipped, summary}。
    """
    global _school_cache, _cache_loaded, _cache_last_refresh, _cache_last_error
    global _cache_summary, _cache_last_diff, _refresh_last_mono, _refresh_backoff_until

    now = time.monotonic()
    # 只在"已经成功装载过"的情况下按 15 秒节流；没装载过就一定要拿到锁去联网，
    # 否则界面启动阶段的那次查询会拿着兜底 2 所直接返回，界面就再也不刷新了。
    if not force and (now < _refresh_backoff_until
                      or (_cache_loaded and now - _refresh_last_mono < SCHOOL_REFRESH_MIN_INTERVAL_S)):
        return {"skipped": True, "throttled": True, "kept": len(_school_cache),
                "added": [], "removed": [], "moved": [], "summary": _cache_summary}
    _refresh_last_mono = now

    # 整段刷新（含联网）都放在锁里：界面在启动阶段就会来问一次学校列表，
    # 以前只锁"写缓存"，第二次调用会拿着兜底的 2 所直接返回并被界面渲染，
    # 等真正的 100 所回来界面也不再刷新 —— 表现就是只剩滁州学院和三联学院。
    async with _cache_lock:
        now = time.monotonic()
        if not force and (now < _refresh_backoff_until
                          or (_cache_loaded and now - _refresh_last_mono < SCHOOL_REFRESH_MIN_INTERVAL_S)):
            return {"skipped": True, "throttled": True, "kept": len(_school_cache),
                    "added": [], "removed": [], "moved": [], "summary": _cache_summary}
        _refresh_last_mono = now

        temp_uuid = gen_device_id()
        device_name = have_device_name()
        # 上游偶发抖动（网关限速/DNS 抽风）时不要一次失败就把下拉框清空，重试三次再说
        schools: list[dict] = []
        for attempt in range(1, 4):
            schools = await list_schools(uuid=temp_uuid, device_name=device_name)
            if schools:
                break
            logger.warning("[cache] 学校列表第 %d 次拉取为空，%.1f 秒后重试", attempt, 0.8 * attempt)
            await asyncio.sleep(0.8 * attempt)
        if not schools:
            _refresh_backoff_until = time.monotonic() + SCHOOL_REFRESH_FAIL_BACKOFF_S
            _cache_last_error = _now_str() + " 上游返回空列表，已保留旧缓存"
            logger.warning("[cache] 学校列表返回空，跳过本轮覆盖（当前仍用 %d 所）", len(_school_cache))
            return {"skipped": True, "kept": len(_school_cache),
                    "added": [], "removed": [], "moved": [], "summary": _cache_summary}

        # 上游 schoolCode 会重复（125 同时给了安徽三联学院和安徽农业大学），
        # 直接用 dict 推导会让后出现的一条把先出现的整条覆盖掉，
        # 于是三联学院这种"先出现"的学校从在线列表里凭空消失。
        # 现在的做法：同编码的多条记录全都保留，第 2 条起挂本机别名
        # （125、125-2……），entry.schoolId 记住真正的平台 schoolId，
        # 登录/跑步回包仍然发 125，两所学校可以并存且互不干扰。
        candidates: dict[str, list[dict]] = {}
        for s in schools:
            code = str(s.get("schoolCode") or "").strip()
            url = str(s.get("schoolUrl") or "").strip()
            name = str(s.get("schoolName") or "").strip()
            if not code or not url:
                continue
            if name in _SKIP_SCHOOL_NAMES:
                logger.info("[cache] 按本地配置剔除学校：%s（%s）", name, url)
                continue
            candidates.setdefault(code, []).append(
                {"schoolName": name, "schoolUrl": url}
            )

        online: dict[str, dict] = {}
        for code, items in candidates.items():
            # 公网可达的排前面，保证"正牌"编码留给能直接用的那所
            ordered = [i for i in items if _usable_school_url(i["schoolUrl"])]
            ordered += [i for i in items if not _usable_school_url(i["schoolUrl"])]
            for index, item in enumerate(ordered, start=1):
                local_code = code if index == 1 else f"{code}-{index}"
                online[local_code] = {
                    "schoolName": item["schoolName"],
                    "schoolUrl": item["schoolUrl"],
                    "schoolId": code,
                }
                if index > 1:
                    logger.warning(
                        "[cache] 学校编码 %s 重号：%s（%s）挂到本机别名 %s，上游 schoolId 仍为 %s",
                        code, item["schoolName"], item["schoolUrl"], local_code, code,
                    )
        if not online:
            _cache_last_error = _now_str() + " 上游列表里没有任何带 schoolUrl 的记录，已保留旧缓存"
            logger.warning("[cache] %s（当前仍用 %d 所）", _cache_last_error, len(_school_cache))
            return {"skipped": True, "kept": len(_school_cache),
                    "added": [], "removed": [], "moved": [], "summary": _cache_summary}

        new_cache = {**_FALLBACK_SCHOOLS, **online}
        _apply_school_overrides(new_cache)
        diff = _diff_school_cache(_school_cache, new_cache)
        _school_cache = new_cache
        _cache_loaded = True
        _cache_last_refresh = _now_str()
        _cache_last_error = ""
        _cache_summary = diff["summary"]
        _cache_last_diff = diff
    logger.info("[cache] 学校缓存刷新完成，共 %d 所（在线 %d 所）%s",
                len(_school_cache), len(online), diff["summary"])
    return diff


def school_cache_status() -> dict:
    return {
        "count": len(_school_cache),
        "loaded": _cache_loaded,
        "last_refresh": _cache_last_refresh,
        "last_error": _cache_last_error,
        "summary": _cache_summary,
        "moved": list(_cache_last_diff.get("moved") or []),
        "added": list(_cache_last_diff.get("added") or []),
        "removed": list(_cache_last_diff.get("removed") or []),
        "refresh_seconds": SCHOOL_REFRESH_MIN_INTERVAL_S,
    }


def get_school_info(school_code: str) -> dict | None:
    """从内存缓存获取学校信息。"""
    return _school_cache.get(school_code)


def school_upstream_id(school_code: str) -> str:
    """本机学校编码 → 平台 schoolId。

    正常学校两者相同；重号学校（125-2）本地带别名，发给平台的仍是 125。
    """
    code = str(school_code or "").strip()
    info = _school_cache.get(code)
    return str((info or {}).get("schoolId") or code).strip()


def _school_code_sort_key(code: str) -> tuple:
    """学校编码排序键：数字升序；重号别名（如 125-2）紧跟在本体 125 后面。"""
    text = str(code or "").strip()
    head, _, tail = text.partition("-")
    try:
        num = int(head)
    except ValueError:
        num = 10 ** 9
    sub = int(tail) if tail.isdigit() else 0
    return (num, sub, text)


def get_all_school_names() -> list[dict]:
    """返回所有学校名称列表（含重号学校别名），按 schoolCode 升序。"""
    rows = [
        {
            "schoolName": v["schoolName"],
            "schoolCode": code,
            "schoolId": v.get("schoolId") or code,
            "alias": bool(v.get("schoolId")) and v.get("schoolId") != code,
        }
        for code, v in _school_cache.items()
    ]
    return sorted(rows, key=lambda item: _school_code_sort_key(item["schoolCode"]))


from upstream import (
    have_device_name,
    login,
    get_student_info,
    get_home_run_info,
    yun_run,
    have_yd_info,
    get_sport_detail,
    close_http_client,
    list_schools,
    creat_request_async,
    crs_reocord_info_list,
    list_xn_year_xq_by_student_id,
    _endpoint,
)
from track_gen import normalize_style


async def startup():
    # 学校列表只保存在内存；但轨迹仍从 data/tracks 目录读取
    await refresh_school_cache(force=True)


async def shutdown():
    await close_http_client()
    logger.info("内存状态已释放")
 


import json as _json  # 防止顶部同名冲突，此处显式引入

def gen_device_id() -> str:
    """生成一个随机设备 ID（16 位十六进制），并返回其 SHA256 哈希值。"""
    while True:
        android_id = "".join(random.choices("0123456789abcdef", k=16))
        if android_id != "9774d56d682e549c":
            return hashlib.sha256(android_id.encode("utf-8")).hexdigest()


_HEX64_RE = re.compile(r"^[0-9a-f]{64}$", re.IGNORECASE)


def normalize_device_id(value: str | None) -> str:
    """校验并规范化登录用的设备 ID（上游 header 里的 deviceId，64 位十六进制）。

    留空返回 ""，由调用方决定是否现场生成；给了但不合格式就直接报错，
    免得把一个攒不出来的 header 发上去、换来一句看不懂的上游异常。
    """
    text = (value or "").strip()
    if not text:
        return ""
    if not _HEX64_RE.match(text):
        hint = "（这是 32 位，看起来像 md5）" if len(text) == 32 else f"（收到 {len(text)} 位）"
        raise AppError(f"设备 ID 格式不对：应为 64 位十六进制 0-9a-f{hint}")
    return text.lower()


def is_valid_token(value: str) -> bool:
    pattern = r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
    return bool(re.match(pattern, str(value), re.IGNORECASE))


def _login_token_or_raise(raw) -> str:
    """提取 token；失败时透传服务端真实 msg 并抛 401。"""
    token = raw.get("token") if isinstance(raw, dict) else str(raw)
    if not is_valid_token(token):
        detail = raw.get("msg") if isinstance(raw, dict) else "登录失败"
        raise AppError(detail or "用户名或密码错误")
    return token


def _daily_run_read() -> dict:
    try:
        raw = _json.loads(_DAILY_RUN_PATH.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def daily_run_status(school_code: str, user: str) -> dict:
    """本机记录的当天完成标记（离线兜底用；界面优先看 `api_daily_run` 的服务器结果）。"""
    today = datetime.now().strftime("%Y-%m-%d")
    key = f"{str(school_code or '').strip()}:{str(user or '').strip()}"
    row = _daily_run_read().get(key)
    done = isinstance(row, dict) and row.get("date") == today
    return {"school_code": str(school_code or ""), "user": str(user or ""),
            "date": today, "done": done, "source": "local"}


_DAILY_CACHE: dict[str, tuple[float, dict]] = {}
_DAILY_CACHE_TTL_S = 45.0


def _rows_of_today(rows: list, today: str) -> list:
    """从摊平后的记录里挑出今天的那些。

    优先用 `exporter.record_date` 归一出来的 `date`（能应付 "06日 16:35" / "12-06 16:35"
    这类写法），没有才退回 `when[:10]`。
    """
    out = []
    for row in rows or []:
        day = str(row.get("date") or "") or str(row.get("when") or "")[:10]
        if day == today:
            out.append(row)
    return out


def _row_qualified(row) -> bool:
    value = row.get("qualified")
    if isinstance(value, bool):
        return value
    return str(value or "").strip() in ("1", "Y", "y", "true", "True")


async def api_daily_run(req: "DailyRunRequest"):
    """今日是否已跑：以**服务器记录**为准，本机标记只在断网时兜底。

    以前这里只读本机 `data/daily_runs.json`：换设备、清数据、或者用命令行跑完，
    界面都会显示"今日未跑"，本质上只是程序自己记的一笔账。现在改成拉本学期的
    运动记录，按日期比对今天有没有合格记录。

    - 45 秒内的重复调用直接走缓存（界面每 60 秒轮询一次，不会把上游打爆）；
    - 服务器拿不到数据时回落到本机标记，并在 `note` 里说明原因，不假装"未跑"。
    """
    school_code = str(req.school_code or "").strip()
    user = str(req.user or "").strip()
    today = datetime.now().strftime("%Y-%m-%d")
    key = f"{school_code}:{user}"
    now_mono = time.monotonic()
    cache = _DAILY_CACHE.get(key)
    if cache and not req.force and now_mono - cache[0] < _DAILY_CACHE_TTL_S:
        return {**cache[1], "cached": True}

    local = daily_run_status(school_code, user)
    result = {**local, "date": today, "count": 0, "qualified_count": 0,
              "source": "local", "note": ""}
    try:
        school_url = await resolve_school_url(school_code)
        token, uuid_used, device_used = _prefer_stored_tokens(
            school_code, user, req.token, req.uuid, req.device_name)
        xn_list = await list_xn_year_xq_by_student_id(
            school_url=school_url, token=token, uuid=uuid_used,
            device_name=device_used,
        )
        if not xn_list:
            token, uuid_used, device_used, refreshed = await _refresh_tokens_if_invalid(
                school_code, user, token, uuid_used, device_used, reason="daily_run")
            if refreshed:
                xn_list = await list_xn_year_xq_by_student_id(
                    school_url=school_url, token=token, uuid=uuid_used,
                    device_name=device_used,
                )
        if not xn_list:
            raise AppError("服务器没有返回可用学期")
        table_name = str(xn_list[0].get("value") or "")
        raw = await crs_reocord_info_list(
            school_url=school_url, token=token, uuid=uuid_used,
            device_name=device_used, table_name=table_name,
        )
        import exporter
        rows = exporter.extract_rows(raw or {})
        today_rows = _rows_of_today(rows, today)
        qualified = [row for row in today_rows if _row_qualified(row)]
        result.update({
            # 今天有记录就算"已跑"，合格与否单独给；以前要求"合格"才算，跑完但没判合格也会显示未跑
            "done": bool(today_rows),
            "count": len(today_rows),
            "qualified_count": len(qualified),
            "source": "server",
            "table_name": table_name,
            "km": round(sum(float(row.get("km") or 0) for row in today_rows), 2),
            "latest": (str(today_rows[0].get("when") or "") if today_rows else ""),
        })
        # 服务器说今天跑过了，就把本机标记补上，断网时也能显示"已跑"
        if qualified:
            _daily_run_done(school_code, user)
        logger.info(
            "[daily_run] %s 今日记录=%d 合格=%d（服务器 today=%s 共%d条，样本=%s）",
            user or "-", len(today_rows), len(qualified), today, len(rows),
            [(row.get("date"), row.get("when")) for row in rows[:3]])
    except Exception as e:      # noqa: BLE001 - 网络/上游异常都退回本机标记
        result["note"] = f"服务器记录读取失败，暂用本机标记：{getattr(e, 'detail', None) or e}"
        logger.warning("[daily_run] 拉服务器记录失败 user=%s err=%s", user, e)

    _DAILY_CACHE[key] = (now_mono, result)
    return result


def _daily_run_done(school_code: str, user: str) -> None:
    """只有任务真正 done 才由后台写入；关客户端后完成也能记住。"""
    key = f"{str(school_code or '').strip()}:{str(user or '').strip()}"
    if key == ":":
        return
    # 刚跑完就别再拿"45 秒前的缓存"糊弄界面了：下一次查询必须回服务器确认
    _DAILY_CACHE.pop(key, None)
    # 批量今日状态 / 目标进度也一起失效，界面刷新能立刻看到变化
    _DAILY_ALL_CACHE["ts"] = 0.0
    _GOAL_CACHE["ts"] = 0.0
    data = _daily_run_read()
    today = datetime.now().strftime("%Y-%m-%d")
    row = data.get(key)
    if isinstance(row, dict) and row.get("date") == today:
        return
    data[key] = {"date": today, "done": True}
    try:
        _DAILY_RUN_PATH.parent.mkdir(parents=True, exist_ok=True)
        _DAILY_RUN_PATH.write_text(_json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        logger.exception("[daily_run] 保存完成标记失败 user=%s", user)


_DAILY_ALL_CACHE: dict = {"ts": 0.0, "ids": "", "data": None}
_DAILY_ALL_TTL_S = 45.0
_GOAL_CACHE: dict = {"ts": 0.0, "ids": "", "data": None}
_GOAL_TTL_S = 60.0


async def api_daily_run_all(force: bool = False) -> dict:
    """所有已启用账号的「今日是否已跑」：服务器记录优先，失败退回本机标记。"""
    today = datetime.now().strftime("%Y-%m-%d")
    rows = [a for a in accounts.list_accounts() if a.get("enabled", True)]
    ids_key = ",".join(str(a.get("id") or "") for a in rows)
    now_mono = time.monotonic()
    cached = _DAILY_ALL_CACHE.get("data")
    if (not force and cached is not None
            and _DAILY_ALL_CACHE.get("ids") == ids_key
            and now_mono - float(_DAILY_ALL_CACHE.get("ts") or 0) < _DAILY_ALL_TTL_S):
        return {**cached, "cached": True}

    sem = asyncio.Semaphore(4)

    async def _one(row: dict) -> dict:
        account_id = str(row.get("id") or "")
        item = {"id": account_id, "user": str(row.get("user") or ""), "done": False,
                "date": today, "source": "local", "note": "", "error": ""}
        async with sem:
            try:
                session = await asyncio.to_thread(accounts.get_session, account_id)
                req = DailyRunRequest(
                    school_code=str(session.get("school_code") or ""),
                    uuid=str(session.get("uuid") or ""),
                    device_name=str(session.get("device_name") or ""),
                    token=str(session.get("token") or ""),
                    user=str(session.get("user") or ""),
                    force=bool(force),
                )
                got = await api_daily_run(req)
                item.update({
                    "done": bool(got.get("done")),
                    "date": str(got.get("date") or today),
                    "source": str(got.get("source") or ""),
                    "note": str(got.get("note") or ""),
                    "count": int(got.get("count") or 0),
                    "qualified_count": int(got.get("qualified_count") or 0),
                })
            except Exception as exc:  # noqa: BLE001 - 单账号失败不影响其它账号
                item["error"] = getattr(exc, "detail", None) or str(exc)
        return item

    items = await asyncio.gather(*[_one(row) for row in rows]) if rows else []
    result = {"date": today, "items": list(items)}
    _DAILY_ALL_CACHE.update({"ts": now_mono, "ids": ids_key, "data": result})
    return result


async def api_account_goals(force: bool = False) -> dict:
    """已启用账号的本学期目标进度（平台下发的达标次数 / 里程）。"""
    today = datetime.now().strftime("%Y-%m-%d")
    rows = [a for a in accounts.list_accounts() if a.get("enabled", True)]
    ids_key = ",".join(str(a.get("id") or "") for a in rows)
    now_mono = time.monotonic()
    cached = _GOAL_CACHE.get("data")
    if (not force and cached is not None and _GOAL_CACHE.get("ids") == ids_key
            and now_mono - float(_GOAL_CACHE.get("ts") or 0) < _GOAL_TTL_S):
        # 返回副本，避免 bridge 合并自定义目标字段时污染缓存里的 items。
        return {**cached, "items": [dict(x) for x in (cached.get("items") or [])], "cached": True}

    sem = asyncio.Semaphore(4)

    async def _one(row: dict) -> dict:
        account_id = str(row.get("id") or "")
        item = {
            "id": account_id, "user": str(row.get("user") or ""),
            "name": str(row.get("real_name") or row.get("user") or ""),
            "school_code": str(row.get("school_code") or ""),
            "ok": False, "error": "",
            "current_km": 0.0, "current_count": 0,
            "server_km_target": 0.0, "server_count_target": 0,
            "term": "",
        }
        async with sem:
            try:
                session = await asyncio.to_thread(accounts.get_session, account_id)
                raw = await api_sport_info(HaveYdInfoRequest(
                    school_code=item["school_code"],
                    uuid=str(session.get("uuid") or ""),
                    device_name=str(session.get("device_name") or ""),
                    token=str(session.get("token") or ""),
                    user=str(session.get("user") or item["user"] or ""),
                ))
                raw = raw if isinstance(raw, dict) else {}
                stat = raw.get("stat") if isinstance(raw.get("stat"), dict) else {}
                if not stat:
                    stat = raw.get("data") if isinstance(raw.get("data"), dict) else {}
                records = raw.get("records") if isinstance(raw.get("records"), dict) else {}
                if isinstance(records.get("data"), dict):
                    records = records["data"]

                def _num(value, default=0.0):
                    try:
                        return float(value)
                    except (TypeError, ValueError):
                        return default

                current_km = _num(stat.get("distance"), -1.0)
                if current_km < 0:
                    current_km = _num(records.get("sumKm"), -1.0)
                if current_km < 0:
                    current_km = _num(stat.get("totalMileage"), 0.0)
                qualified = int(_num(stat.get("qualifiedCount"), 0))
                server_count = int(_num(stat.get("raTargetNum"), 0))
                server_km = _num(stat.get("raMileageNum"), 0.0)
                if server_km <= 0:
                    areas = [a for a in (session.get("run_areas") or []) if isinstance(a, dict)]
                    bound = str(session.get("bound_ra_name") or "")
                    area = next((a for a in areas if str(a.get("raName") or "") == bound), None)
                    if area is None:
                        area = areas[0] if areas else {}
                    server_km = _num((area or {}).get("raMileageNum"), 0.0)
                item.update({
                    "ok": True,
                    "current_km": round(current_km, 3),
                    "current_count": qualified,
                    "server_km_target": round(server_km, 3),
                    "server_count_target": server_count,
                    "term": str(raw.get("term") or ""),
                })
            except Exception as exc:  # noqa: BLE001
                item["error"] = getattr(exc, "detail", None) or str(exc)
        return item

    items = await asyncio.gather(*[_one(row) for row in rows]) if rows else []
    result = {"date": today, "items": list(items),
              "term": next((str(x.get("term") or "") for x in items if x.get("term")), "")}
    _GOAL_CACHE.update({"ts": now_mono, "ids": ids_key, "data": result})
    # 首次返回也给副本，防止调用方合并自定义目标字段污染缓存。
    return {**result, "items": [dict(x) for x in result["items"]]}


async def _mark_task(task_id: str, status: str, result: str):
    if task_id in _tasks:
        _tasks[task_id].update(status=status, result=result, updated_at=datetime.now())


def api_route_health() -> dict:
    """检查本机所有轨迹有没有"窄口/自交"——那种地方所有圈都会挤成一束。"""
    root = Path(track_gen.DEFAULT_TRACKS_DIR)
    bad: list[dict] = []
    if root.is_dir():
        for path in sorted(root.glob("*/*.json")):
            try:
                pts = track_gen.load_track_points_from_json(str(path))
                if len(pts) < 8:
                    continue
                closed, _ = track_gen.prepare_route_points(pts, route_mode="auto")
            except Exception:      # noqa: BLE001 - 坏文件跳过，不让它拖垮界面
                continue
            defects = track_gen.analyze_route_defects(closed, min_gap_m=0.0)
            if defects:
                bad.append({"school": path.parent.name, "name": path.stem,
                            "defects": defects})
    return {"tracks": bad}


async def api_preflight(req: PreflightRequest) -> dict:
    """跑前自检：用当前参数在本机生成一次，按平台口径逐项核对。

    全程只读本地轨迹文件，不发任何请求——验证参数、跑区、成绩区间是不是自洽的，
    比真跑一次再被平台判异常划算。
    """
    options = load_run_options(req.school_code)
    distance = max(400, min(5000, int(req.distance or 2000)))
    seed = int(req.seed) if req.seed is not None else random.randint(1, 2**31 - 1)
    pace_range = tuple(options["pace_range_min_per_km"])
    cadence_range = tuple(options["cadence_range_spm"])
    stride_range = tuple(options["stride_range_m"])
    # 自检必须用"这次真要跑的那条轨迹"，否则自检挑的是目录里随便一条，
    # 勾选状态和真实提交对不上（以前不传 track_files，等于在全校池子里瞎抽）。
    picked = track_tags.selected(req.school_code, req.ra_name or "")
    try:
        payloads = await asyncio.to_thread(
            track_gen.generate_run_data,
            target_distance=distance, record_id="preflight", user="preflight",
            ra_name=req.ra_name or "", school_id=school_upstream_id(req.school_code),
            pace_range_min_per_km=pace_range, cadence_range_spm=cadence_range,
            stride_range=stride_range, random_seed=seed,
            style=dict(options["style"]),
            track_files=picked or None,
        )
    except FileNotFoundError as e:
        raise AppError(f"先给这个学校画一条跑区轨迹再自检：{e}") from e
    except ValueError as e:
        raise AppError(f"自检生成失败：{e}") from e
    points = [point for batch in payloads for point in batch["cardPointList"]]
    report = track_gen.preflight_report(
        points, distance, pace_range, cadence_range, stride_range,
    )
    report.update({"seed": seed, "distance": distance, "ra_name": req.ra_name or ""})
    logger.info(
        "[/preflight] ok=%s 点数=%s 平均配速=%s 平均步频=%s 分段=%s",
        report["ok"], report["metrics"].get("points"),
        report["metrics"].get("avg_pace_min_per_km"),
        report["metrics"].get("avg_cadence_spm"),
        report["metrics"].get("km_paces"),
    )
    return report


def _mark_progress(task_id: str, payload: dict) -> None:
    """记下这一次跑步的进度：只更新本机任务表，供界面轮询读取。"""
    row = _tasks.get(task_id)
    if row is None:
        return
    try:
        row["progress"] = dict(payload or {})
        row["updated_at"] = datetime.now()
    except Exception:  # noqa: BLE001 - 进度坏了不能影响跑步
        pass


def has_active_tasks() -> bool:
    """本进程里是否还有排队/进行中的跑步任务（worker 退出前要等它们跑完）。"""
    return any(
        str(row.get("status") or "") not in ("done", "failed")
        for row in _tasks.values()
    )


def _prune_tasks(keep_minutes: int = 180) -> None:
    """界面可以开一整天，跑完的任务表别无限长：三小时前的已结束任务清掉。"""
    if len(_tasks) < 50:
        return
    cutoff = datetime.now() - timedelta(minutes=keep_minutes)
    for tid in [t for t, row in _tasks.items()
                if row.get("status") in ("done", "failed")
                and row.get("updated_at", row.get("created_at")) < cutoff]:
        _tasks.pop(tid, None)



class LoginRequest(BaseModel):
    user: str
    password: str
    school_code: str = "106"
    uuid: Optional[str] = None
    device_name: Optional[str] = None
    remember: bool = False          # 勾了就本机加密存一份，供计划任务自动重登


# 真机回放是临时数据：只放在进程内存里（key = 学校:学号），
# 进程重启就没了，也不会污染 data/tracks 里的轨迹池。
_REPLAY_CACHE: dict[str, dict] = {}


def _replay_key(school_code: Any, user: Any) -> str:
    return f"{str(school_code or '').strip()}:{str(user or '').strip()}"


def replay_points_for(school_code: Any, user: Any) -> Optional[list]:
    item = _REPLAY_CACHE.get(_replay_key(school_code, user))
    return list(item.get("points") or []) if item else None


def replay_clear(school_code: Any, user: Any) -> None:
    _REPLAY_CACHE.pop(_replay_key(school_code, user), None)


def _purge_legacy_replay_tracks(school_code: str) -> int:
    """删掉旧版留在轨迹池里的「真机回放 ...*」文件（那版会持久化，属于历史包袱）。"""
    folder = Path(track_gen.DEFAULT_TRACKS_DIR) / str(school_code or "").strip()
    if not folder.is_dir():
        return 0
    removed = 0
    for path in folder.glob("真机回放*"):
        try:
            if path.is_file():
                path.unlink()
                removed += 1
        except OSError:
            pass
    if removed:
        logger.info("[/record/import] 清掉 %d 个旧版遗留的回放轨迹文件（%s）", removed, folder)
    return removed


class YunRunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user: str
    school_code: str
    uuid: str
    device_name: str
    token: str
    target_distance: int
    pace_range_min_per_km: Optional[Tuple[float, float]] = None
    cadence_range_spm: Optional[Tuple[float, float]] = None
    stride_range_m: Optional[Tuple[float, float]] = None
    style: Optional[dict] = None      # 拟真风格，见 track_gen.DEFAULT_STYLE
    fast: Optional[bool] = None
    ra_name: str
    face_base64: Optional[str] = None
    face_profile: Optional[str] = None  # 账号绑定的人脸方案；空 = 用全局当前方案
    track_files: Optional[list[str]] = None   # 界面勾选的轨迹（文件名）；空 = 无可用轨迹
    vary_metrics: bool = False          # 多账号同步跑：按账号收窄跑姿区间
    metric_slot: int = -1               # 多账号批次中的序号，用于把跑姿窗口排开
    metric_total: int = 0
    start_delay_s: float = 0.0          # 慢速任务延迟启动，用于多账号错峰
    defer: bool = False                 # 多账号快速模式：也转成后台任务，便于轮询进度
    # 多账号同跑时的车道偏移（沿法向，米）：由批量入口按序号对称分配，单跑为 0
    lane_m: float = 0.0
    # 真机回放：用内存里那份临时点集生成（不读轨迹池、不落盘）
    use_replay: bool = False
    # 预检计划锁定的轨迹/人脸快照；仅批量预检后执行时使用
    fixed_track_files: bool = False
    planned_face_paths: Optional[list[str]] = None
    # 多账号批量：真正启动前校验并按需刷新该账号登录态（401/过期）
    refresh_account_token: bool = False


class MultiRunRequest(BaseModel):
    """主页「开始跑步」一次拉起多个已启用账号。"""
    model_config = ConfigDict(extra="forbid")

    ids: list[str]
    target_distance: int
    # 定时补差 / 自定义起始窗口用：按账号覆盖本次目标距离和绝对开跑延迟（秒）。
    # 两者都按账号 id 存；给了 start_delays_s 就不再走 gap_* 的累计错峰。
    distance_overrides: Optional[dict[str, int]] = None
    start_delays_s: Optional[dict[str, float]] = None
    replay: bool = False               # 本次开跑使用内存里的真机回放（临时数据）
    ra_name: str = ""
    area_mode: str = "single"          # single=当前跑区；random=每个账号从自己的跑区里随机
    fast: bool = False
    pace_range_min_per_km: Optional[Tuple[float, float]] = None
    cadence_range_spm: Optional[Tuple[float, float]] = None
    stride_range_m: Optional[Tuple[float, float]] = None
    style: Optional[dict] = None
    track_files: list[str] = []           # 主页勾选的轨迹（仅 area_mode=single 生效）；空 = 无可用轨迹
    gap_min_seconds: float = 10.0
    gap_max_seconds: float = 30.0
    gap_seconds: Optional[float] = None   # 兼容旧调用：给了就按固定值，否则在区间内随机
    vary_metrics: bool = True
    multi_enabled: bool = True             # 兼容旧调用；当前不再作为总开关
    plan_id: str = ""                      # 可选：复用批量预检生成的同一份随机计划


class MultiPreflightRequest(BaseModel):
    """批量预检：只读本机账号、跑区、人脸和轨迹，不发跑步请求。"""
    model_config = ConfigDict(extra="forbid")

    ids: list[str]
    ra_name: str = ""
    area_mode: str = "single"
    multi_enabled: bool = True
    # 没配账号级距离的账号要拿它当"主页单次距离"；以前这里读的是一个不存在的字段，
    # 于是所有"没单独设距离"的账号预检都报 AttributeError。
    target_distance: int = 2000


class HaveYdInfoRequest(BaseModel):
    school_code: str
    uuid: str
    device_name: str
    token: str
    user: str = ""


class DailyRunRequest(BaseModel):
    """今日是否已跑：以服务器记录为准，本机标记只做断网兜底。"""

    school_code: str
    uuid: str = ""
    device_name: str = ""
    token: str = ""
    user: str = ""
    force: bool = False       # 界面点"刷新"时绕过 45 秒缓存


class TrackUploadRequest(BaseModel):
    school_code: str
    ra_name: str
    track: list
    track_label: str = ""
    # 兼容 sdk/CLI 的旧行为：默认覆盖基础轨迹；界面新增轨迹时显式传 False
    overwrite: bool = True
    overwrite_file: str = ""  # 指定要覆盖的已有轨迹文件名；空则兼容旧行为覆盖第一条


class PreflightRequest(BaseModel):
    """跑前自检：纯本机生成 + 核对，不发任何包。"""

    school_code: str
    ra_name: str = ""
    distance: int = 2000
    seed: Optional[int] = None


class RunRecordDetailRequest(BaseModel):
    school_code: str
    uuid: str
    device_name: str
    token: str
    user: str = ""
    record_id: str
    table_name: Optional[str] = None  # 这个不需要传，保持这样



async def api_login(req: LoginRequest):
    """登录 获取 token、学生信息以及跑区列表。"""
    start = datetime.now()
    logger.info("[/login] user=%s school_code=%s", req.user, req.school_code)

    school_info = get_school_info(req.school_code)
    if not school_info:
        await refresh_school_cache(force=True)
        school_info = get_school_info(req.school_code)
    if not school_info:
        raise AppError(f"学校编码 {req.school_code} 不存在")
    school_url = school_info["schoolUrl"]

    provided_uuid = (req.uuid or "").strip()
    normalized_uuid = normalize_device_id(req.uuid) if provided_uuid else ""
    if req.password:
        # 密码登录/切换：按账号分配独立设备 ID，避免多账号共用同一个 uuid。
        device_uuid = accounts.device_for_login(
            req.user, req.school_code, normalized_uuid or "", have_password=True
        )
    else:
        # token 接管没有密码，保持原有设备身份，避免重新分配后旧 token 失效。
        device_uuid = normalized_uuid or gen_device_id()
    device_name = (req.device_name or "").strip() or have_device_name()
    if provided_uuid:
        logger.info("[/login] 使用指定设备 ID %s…（共 %d 位）", device_uuid[:12], len(device_uuid))
    raw = await login(
        req.user, req.password, device_uuid, device_name,
        school_url=school_url, school_code=req.school_code,
        school_id=school_upstream_id(req.school_code),
    )
    token = _login_token_or_raise(raw)
    info = await get_student_info(
        school_url=school_url, uuid=device_uuid, device_name=device_name, token=token,
    )
    result = {
        **info,
        "user": req.user,
        "school_code": req.school_code,
        "uuid": device_uuid,
        "device_name": device_name,
        "token": token,
    }
    uuid_used, device_used = device_uuid, device_name
    try:
        run_areas = await get_home_run_info(
            school_url=school_url, uuid=uuid_used, device_name=device_used, token=token,
        ) or []
    except Exception as e:
        logger.warning("[/login] 获取跑区失败 user=%s err=%s", req.user, e)
        run_areas = []

    result["run_areas"] = run_areas

    if req.remember:
        # 给「自动重登」留凭据：DPAPI 加密后只对本机当前 Windows 用户可解
        saved = secure_store.save(req.user, req.school_code, req.password)
        result["credentials"] = saved
        if not saved.get("saved"):
            logger.warning("[/login] 凭据没保存成功：%s", saved.get("message"))

    logger.info("[/login] 完成 耗时=%.2fs user=%s", (datetime.now() - start).total_seconds(), req.user)
    return result


async def api_list_schools():
    """返回所有可用学校名称列表。每次调用都试着刷一遍（内部有节流），
    所以"点开学校下拉"本身就是刷新时机。"""
    await refresh_school_cache()
    return {"schools": get_all_school_names(), "cache": school_cache_status()}


async def api_credentials_status() -> dict:
    """本机保存的凭据状态（给界面显示、给计划判断能不能自动重登）。"""
    return secure_store.status()


async def api_credentials_clear() -> dict:
    return secure_store.clear()


async def resolve_school_url(school_code: str) -> str:
    """根据学校编码在内存缓存中解析学校接口地址。"""
    school_info = get_school_info(school_code)
    if not school_info:
        await refresh_school_cache(force=True)
        school_info = get_school_info(school_code)
    if not school_info:
        raise AppError(f"学校编码 {school_code} 不存在")
    return school_info["schoolUrl"]


def _is_auth_error(exc: BaseException) -> bool:
    text = f"{getattr(exc, 'detail', '') or ''} {str(exc or '')}"
    return "登录态已失效" in text or "token 可能已失效" in text or "401" in text


def _account_session_by_identity(school_code: str, user: str):
    """按学校+学号取账号库里的会话；没有账号记录时返回 None。"""
    try:
        key = accounts.account_id({"school_code": school_code, "user": user})
        return key, accounts.get_session(key)
    except Exception:
        return None


async def _token_usable(session: dict) -> bool:
    """用只读接口验证 token；网络/无跑步活动不等于登录态失效。"""
    try:
        school_url = await resolve_school_url(str(session.get("school_code") or ""))
        await get_home_run_info(
            school_url=school_url,
            uuid=str(session.get("uuid") or ""),
            device_name=str(session.get("device_name") or ""),
            token=str(session.get("token") or ""),
        )
        return True
    except ValueError as e:
        if _is_auth_error(e):
            return False
        # cralist 为空等业务错误：token 已被服务端接受，按可用处理
        return True
    except Exception as e:  # noqa: BLE001 - 网络异常不伪判成登录态失效
        logger.warning("[token] 校验异常，先按可用处理 user=%s err=%s",
                       session.get("user"), e)
        return True


async def _relogin_account_session(school_code: str, user: str, reason: str = "") -> dict:
    key = accounts.account_id({"school_code": school_code, "user": user})
    old = accounts.get_session(key)
    password = accounts.get_password(key)
    if not password:
        raise AppError("登录态已失效，且本机没有保存该账号密码，请重新登录")
    logger.info("[token] 尝试自动重新登录 user=%s reason=%s", user, reason or "-")
    fresh_data = await api_login(LoginRequest(
        user=user,
        password=password,
        school_code=school_code,
        uuid=str(old.get("uuid") or ""),
        device_name=str(old.get("device_name") or ""),
        remember=True,
    ))
    accounts.remember_session(fresh_data, password)
    fresh = accounts.get_session(key)
    logger.info("[token] 自动重新登录成功 user=%s reason=%s", user, reason or "-")
    return fresh


async def _ensure_run_token(kwargs: dict, reason: str = "") -> bool:
    """任务真正开跑前校验 token；失效时用本机保存的密码重登并回写。"""
    school_code = str(kwargs.get("school_code") or "")
    user = str(kwargs.get("user") or "")
    found = _account_session_by_identity(school_code, user)
    if not found:
        return False
    key, session = found
    if await _token_usable(session):
        return False
    fresh = await _relogin_account_session(school_code, user, reason=reason)
    kwargs["token"] = str(fresh.get("token") or "")
    kwargs["uuid"] = str(fresh.get("uuid") or kwargs.get("uuid") or "")
    kwargs["device_name"] = str(fresh.get("device_name") or kwargs.get("device_name") or "")
    logger.info("[token] 任务已切换到新登录态 user=%s", user)
    return True


def _prefer_stored_tokens(school_code: str, user: str, token: str, uuid: str, device_name: str):
    """账号库里的 token 若已被刷新，优先使用较新的那份，避免前端旧 session 反复 401。"""
    found = _account_session_by_identity(school_code, user)
    if not found:
        return token, uuid, device_name
    stored = found[1]
    stored_token = str(stored.get("token") or "")
    if stored_token and stored_token != str(token or ""):
        return (stored_token,
                str(stored.get("uuid") or uuid or ""),
                str(stored.get("device_name") or device_name or ""))
    return token, uuid, device_name


async def _refresh_tokens_if_invalid(school_code: str, user: str, token: str,
                                     uuid: str, device_name: str, reason: str = ""):
    """只读接口拿到空结果时校验 token；失效则自动重登并返回新 token。"""
    found = _account_session_by_identity(school_code, user)
    if not found:
        return token, uuid, device_name, False
    candidate = {
        "school_code": school_code, "user": user, "token": token,
        "uuid": uuid, "device_name": device_name,
    }
    if await _token_usable(candidate):
        return token, uuid, device_name, False
    fresh = await _relogin_account_session(school_code, user, reason=reason)
    return (str(fresh.get("token") or ""),
            str(fresh.get("uuid") or uuid or ""),
            str(fresh.get("device_name") or device_name or ""), True)


async def _do_yun_run(task_id: str, user: str, kwargs: dict, start_delay_s: float = 0.0, refresh_token: bool = False):
    """后台任务：执行一次跑步提交，全程 await。

    三处容易踩的坑都在这里兜住了：
    - 错峰 sleep 必须放在 try/finally 里，否则"延迟期间被取消"会让账号一直占着
      `_running_users`、任务行永远停在 pending（界面一直转圈、按钮再也点不动）；
    - `yun_run` 在"批列表为空"时会返回 None，以前被当成 done，还顺手写了"今日已跑"；
    - 任务行的 result 不再写整份 kwargs（里面有 token 和设备号）。
    """
    run_key = _run_key(kwargs.get("school_code", ""), user)
    temp_face_path = kwargs.get("face_image_path")
    status, result_str = "failed", "任务没有正常结束"
    try:
        if start_delay_s > 0:
            logger.info("[_do_yun_run] task_id=%s 延迟 %.0f 秒启动", task_id, start_delay_s)
            await asyncio.sleep(float(start_delay_s))
        # 延迟期间账号可能被停用；必须在真正提交前重新检查，不能沿用提交时的状态。
        if accounts.identity_enabled(kwargs.get("school_code", ""), user) is False:
            raise AppError("该账号已停用，本次跑步已取消")
        if refresh_token:
            await _ensure_run_token(kwargs, reason=f"task={task_id}")
        logger.info(
            "[/yun_run] %s后台任务启动 task_id=%s 目标=%dm 人脸=%s",
            "快速" if kwargs.get("fast") else "慢速",
            task_id, kwargs.get("target_distance"),
            "有" if kwargs.get("face_image_path") else "无",
        )
        await _mark_task(
            task_id, "running",
            f"目标 {int(kwargs.get('target_distance') or 0)} 米，正在上报",
        )

        def _progress(payload: dict) -> None:
            _mark_progress(task_id, payload)

        try:
            result = await yun_run(**kwargs, on_progress=_progress)
        except Exception as e:
            # 只允许在跑步真正开始前（getHomeRunInfo 阶段）做一次安全重登重试，
            # 避免提交了部分跑步数据后重跑造成重复/半条记录。
            if refresh_token and _is_auth_error(e):
                logger.warning("[token] 开跑前登录态失效，刷新后重试 task_id=%s", task_id)
                await _ensure_run_token(kwargs, reason=f"retry={task_id}")
                result = await yun_run(**kwargs, on_progress=_progress)
            else:
                raise
        if not isinstance(result, dict):
            # 空轨迹 / 批列表为空：上游什么都没提交，绝不能记成"完成"
            raise AppError("这次跑步没有产生任何上报包，成绩未提交（先确认该跑区勾选了轨迹）")
        # 没抛异常不代表成绩合格：finish 判不合格、或返回认不出来的，都记 failed
        if not result.get("qualified", True):
            status, result_str = "failed", f"本次成绩不合格：{result.get('reason')}"
        else:
            status, result_str = "done", str(result)
    except asyncio.CancelledError:
        status, result_str = "failed", "任务被取消（账号已停用或客户端退出）"
        logger.warning("[_do_yun_run] task_id=%s 被取消", task_id)
        raise
    except AppError as e:
        status, result_str = "failed", e.detail
    except Exception as e:
        status, result_str = "failed", str(e)
        logger.exception("[_do_yun_run] task_id=%s 异常", task_id)
    finally:
        _running_users.discard(run_key)
        if temp_face_path:
            import os
            if os.path.exists(temp_face_path):
                os.remove(temp_face_path)
                logger.info("[/yun_run] 慢速: 临时人脸照片已删除 task_id=%s", task_id)
        await _mark_task(task_id, status, result_str)
        if status == "done":
            _daily_run_done(kwargs.get("school_code", ""), user)
        logger.info("[/yun_run] task_id=%s status=%s result=%s", task_id, status, result_str)


def _spawn_yun_task(task_id: str, user: str, kwargs: dict, start_delay_s: float, refresh_token: bool = False):
    """创建并登记后台跑步任务，支持按账号停用取消。"""
    run_key = _run_key(kwargs.get("school_code", ""), user)

    async def runner():
        try:
            await _do_yun_run(task_id, user, kwargs, start_delay_s, refresh_token=refresh_token)
        finally:
            _RUN_TASKS.pop(task_id, None)
            _TASK_ACCOUNTS.pop(task_id, None)
            _running_users.discard(run_key)

    task = asyncio.create_task(runner())
    _RUN_TASKS[task_id] = task
    _TASK_ACCOUNTS[task_id] = run_key
    # 创建和登记之间可能已经有停用操作：登记后立即复查，避免漏取消。
    if accounts.identity_enabled(kwargs.get("school_code", ""), user) is False:
        task.cancel()

    def _done(t):
        if t.cancelled():
            row = _tasks.get(task_id)
            if row and row.get("status") in ("pending", "running"):
                row.update(status="failed", result="任务被取消（账号已停用）",
                           updated_at=datetime.now())
        _RUN_TASKS.pop(task_id, None)
        _TASK_ACCOUNTS.pop(task_id, None)
        _running_users.discard(run_key)

    task.add_done_callback(_done)
    return task


async def api_yun_run(req: YunRunRequest):
    start = datetime.now()
    logger.info(
        "[/yun_run] user=%s target=%s 模式=%s 人脸照片=%s",
        req.user, req.target_distance, "快速" if req.fast else "慢速",
        f"{len(req.face_base64)}字符base64" if req.face_base64 else "未携带",
    )

    if req.target_distance > 5000:
        raise AppError("target_distance 不能超过 5000")
    # 停用账号不参与任何活动：即使命令行/旧页面直接发起单跑也拦下来。
    if accounts.identity_enabled(req.school_code, req.user) is False:
        raise AppError("该账号已停用，启用后才能继续跑步")

    actual_distance = min(req.target_distance + random.randint(0, 150), 5000)
    school_url = await resolve_school_url(req.school_code)

    kwargs = dict(
        school_url=school_url,
        school_code=req.school_code,
        school_id=school_upstream_id(req.school_code),
        uuid=req.uuid,
        device_name=req.device_name,
        token=req.token,
        target_distance=actual_distance,
        user=req.user,
    )
    kwargs["preferred_ra_name"] = req.ra_name

    def _pair(value) -> tuple[float, float]:
        """上下限写反也照收（排一下序），但必须是大于 0 的有限数字。"""
        try:
            low, high = sorted((float(value[0]), float(value[1])))
        except (TypeError, ValueError, IndexError) as e:
            raise AppError(f"区间格式不对：{value}（需要两个数字）") from e
        if not (0 < low <= high) or high == float("inf"):
            raise AppError(f"区间必须是大于 0 的有限数字（收到 {value}）")
        return (low, high)

    if req.pace_range_min_per_km is not None:
        kwargs["pace_range_min_per_km"] = _pair(req.pace_range_min_per_km)
    if req.cadence_range_spm is not None:
        kwargs["cadence_range_spm"] = _pair(req.cadence_range_spm)
    if req.stride_range_m is not None:
        kwargs["stride_range"] = _pair(req.stride_range_m)

    # 拟真风格：本次请求没带就用「设置 → 跑步参数」里存的那份（界面/命令行/计划共用一套）；
    # 只带了一部分就按本机那份补齐，日志里看到的就是最终生效的值
    options = load_run_options(req.school_code)
    style = req.style if req.style is not None else options["style"]
    if style:
        try:
            kwargs["style"] = normalize_style({
                **options["style"],
                **{k: v for k, v in dict(style).items() if v is not None and v != ""},
            })
        except (TypeError, ValueError) as e:
            raise AppError(f"拟真参数不合法：{e}")
    else:
        kwargs["style"] = dict(options["style"])
    if "pace_range_min_per_km" not in kwargs:
        kwargs["pace_range_min_per_km"] = _pair(options["pace_range_min_per_km"])
    if "cadence_range_spm" not in kwargs:
        kwargs["cadence_range_spm"] = _pair(options["cadence_range_spm"])
    if "stride_range" not in kwargs:
        kwargs["stride_range"] = _pair(options["stride_range_m"])

    if req.vary_metrics:
        pace_rng, cadence_rng, stride_rng = _account_metric_ranges(
            kwargs["pace_range_min_per_km"],
            kwargs["cadence_range_spm"],
            kwargs["stride_range"],
            req.user, req.school_code,
            slot=req.metric_slot, total=req.metric_total,
        )
        kwargs["pace_range_min_per_km"] = pace_rng
        kwargs["cadence_range_spm"] = cadence_rng
        kwargs["stride_range"] = stride_rng
        logger.info(
            "[/yun_run] 多账号跑姿收窄 user=%s 配速=%s 步频=%s 步幅=%s",
            req.user, pace_rng, cadence_rng, stride_rng,
        )

    if req.lane_m:
        kwargs["lane_m"] = float(req.lane_m)
    if req.use_replay:
        pts = replay_points_for(req.school_code, req.user)
        if not pts:
            raise AppError("真机回放已失效（这是临时数据，重启客户端后就没了），请重新选一次记录")
        kwargs["replay_points"] = pts
    if req.fast is not None:
        kwargs["fast"] = req.fast
    # 轨迹：必须明确勾选；未勾选 = 没有可用轨迹，不再回退整个目录。
    if req.fixed_track_files:
        picked_tracks = [str(n).strip() for n in (req.track_files or []) if str(n).strip()]
    else:
        picked_tracks = track_tags.selected(req.school_code, req.ra_name)
        if not picked_tracks and req.track_files:
            picked_tracks = [str(n).strip() for n in req.track_files if str(n).strip()]
    if not picked_tracks:
        raise AppError("当前跑区没有勾选轨迹，请先在「选择轨迹」里勾选至少一条")
    kwargs["track_files"] = picked_tracks
    logger.info("[/yun_run] 使用轨迹 user=%s 勾选=%s", req.user, picked_tracks)
    run_key = _run_key(req.school_code, req.user)
    if run_key in _running_users:
        raise AppError("该账号当前正在跑步，请稍后再试")
    face_image_path = None
    # 账号库是绑定的唯一事实源；请求里的 face_profile 不能绕过绑定。
    try:
        stored_session = accounts.get_session(accounts.account_id({"user": req.user, "school_code": req.school_code}))
        bound_profile = str(stored_session.get("face_profile") or "").strip()
    except ValueError:
        bound_profile = str(req.face_profile or "").strip()
    if req.planned_face_paths is not None:
        kwargs["face_image_paths"] = [str(x) for x in req.planned_face_paths]
        logger.info("[/yun_run] 使用预检锁定人脸 user=%s 照片=%d",
                    req.user, len(req.planned_face_paths))
    elif req.face_base64:
        face_image_path = _resolve_face_file(req.user, None, req.face_base64, None, persist=False)
        kwargs["face_image_path"] = face_image_path
    elif bound_profile:
        pool = face_profiles.paths_for(bound_profile)
        if not pool:
            raise AppError(f"账号绑定的人脸方案「{bound_profile}」没有可用照片")
        kwargs["face_image_paths"] = pool
        logger.info("[/yun_run] 使用账号绑定人脸方案 user=%s profile=%s 照片=%d",
                    req.user, bound_profile, len(pool))
    else:
        pool = face_profiles.active_paths()
        if pool:
            kwargs["face_image_paths"] = pool

    if req.refresh_account_token and not req.defer:
        await _ensure_run_token(kwargs, reason="fast_run")
    if req.fast and not req.defer:
        # 快速单跑也必须重新检查；不能绕过后台任务的停用取消保护。
        if accounts.identity_enabled(req.school_code, req.user) is False:
            raise AppError("该账号已停用，启用后才能继续跑步")
        _running_users.add(run_key)
        try:
            result = await yun_run(**kwargs)
        except Exception as e:
            logger.exception("[/yun_run] 快速模式失败 耗时=%.2fs err=%s",
                             (datetime.now() - start).total_seconds(), e)
            raise
        finally:
            _running_users.discard(run_key)
            if face_image_path:
                import os
                if os.path.exists(face_image_path):
                    os.remove(face_image_path)
                    logger.info("[/yun_run] 快速: 临时人脸照片已删除")
        logger.info("[/yun_run] 快速完成 耗时=%.2fs", (datetime.now() - start).total_seconds())
        if not isinstance(result, dict):
            # 与后台任务同一个判据：空轨迹什么都没提交，不能当成功返回给 CLI/SDK
            raise AppError("这次跑步没有产生任何上报包，成绩未提交（先确认该跑区勾选了轨迹）")
        return {"result": result}
    else:
        _prune_tasks()
        task_id = str(uuid.uuid4())
        _tasks[task_id] = {
            "task_id": task_id, "user": req.user, "status": "pending",
            "school_code": str(req.school_code or ""),
            "account_id": accounts.account_id({"user": str(req.user or ""), "school_code": str(req.school_code or "")}),
            "result": None, "progress": {},          # 界面圆环读这个（纯本机数据，不额外发包）
            "created_at": datetime.now(), "updated_at": datetime.now(),
        }
        _running_users.add(run_key)
        _spawn_yun_task(task_id, req.user, kwargs, req.start_delay_s,
                        refresh_token=bool(req.refresh_account_token))
        logger.info("[/yun_run] 任务已创建 task_id=%s 延迟=%.0fs", task_id, req.start_delay_s)
        return {"task_id": task_id, "status": "pending"}


def _pick_multi_area(areas: list, wanted_area: str, area_mode: str, school_code: str = ""):
    """从某个账号自己的跑区里选本次跑区；random 绝不跨账号/跨学校。

    随机模式优先从「有轨迹文件」的跑区里抽，保证抽到就能生成；
    如果一个带轨迹的候选都没有，则回退到当前选中的跑区，再退回该账号的第一个跑区。
    """
    valid = [a for a in (areas or []) if isinstance(a, dict) and str(a.get("raName") or "").strip()]
    if not valid:
        return None
    mode = str(area_mode or "single").strip().lower()
    if mode == "random":
        with_tracks = [a for a in valid
                       if _multi_track_files(school_code, str(a.get("raName") or "").strip())]
        if with_tracks:
            return random.choice(with_tracks)
        # 回退顺序：当前选中跑区 -> 账号第一个跑区。
        # 目的：随机池为空时不要直接把账号判失败；真正没有轨迹时让该账号在提交阶段单独失败。
        if wanted_area:
            for area in valid:
                if str(area.get("raName") or "").strip() == wanted_area:
                    return area
        return valid[0]
    if wanted_area:
        for area in valid:
            if str(area.get("raName") or "").strip() == wanted_area:
                return area
        raise ValueError(f"该账号没有跑区「{wanted_area}」，请改用随机跑区或先切换该账号刷新跑区")
    return valid[0]


def _multi_track_files(school_code: str, ra_name: str = "") -> list[str]:
    """本机轨迹池：只返回该跑区明确勾选的文件；未勾选返回空。"""
    tracks_dir = Path(track_gen.DEFAULT_TRACKS_DIR) / str(school_code or "")
    return track_tags.paths_for(school_code, ra_name, tracks_dir)


def _multi_face_pool(session: dict) -> tuple[str, int]:
    profile = str(session.get("face_profile") or "").strip()
    if profile:
        return profile, len(face_profiles.paths_for(profile))
    active = face_profiles.status().get("active") or ""
    return active, len(face_profiles.paths_for(active)) if active else 0


async def api_multi_preflight(req: MultiPreflightRequest):
    """批量预检：逐账号检查 token、跑区、人脸和轨迹文件，不发任何跑步请求。"""
    ids: list[str] = []
    for raw in req.ids:
        account_id = str(raw).strip()
        if account_id and account_id not in ids:
            ids.append(account_id)
    if not ids:
        raise AppError("没有指定要预检的账号")
    if len(ids) > 20:
        raise AppError("一次最多预检 20 个账号")
    enabled_ids = {str(a.get("id")) for a in accounts.list_accounts() if a.get("enabled", True)}
    dropped = [x for x in ids if x not in enabled_ids]
    if dropped:
        logger.info("[multi_preflight] 跳过已停用/不存在的账号：%s", dropped)
        ids = [x for x in ids if x in enabled_ids]
    if not ids:
        raise AppError("没有已启用的账号可预检")
    area_mode = str(req.area_mode or "single").strip().lower()
    if area_mode not in ("single", "random"):
        raise AppError("area_mode 只能是 single 或 random")
    wanted_area = (req.ra_name or "").strip()
    _prune_multi_plans()
    items: list[dict] = []
    plan_items: dict[str, dict] = {}
    for account_id in ids:
        item = {
            "id": account_id, "user": "", "school_code": "", "ra_name": "",
            "ok": False, "error": "", "warnings": [],
            "face_profile": "", "face_count": 0, "track_count": 0,
            "distance_m": int(req.target_distance),
        }
        plan_tracks: list[str] = []
        plan_face_paths: list[str] = []
        account_face_profile = ""
        bound = ""
        try:
            session = accounts.get_session(account_id)
            item["user"] = str(session.get("user") or "")
            item["school_code"] = str(session.get("school_code") or "")
            if not str(session.get("token") or "").strip():
                raise AppError("登录态为空，请重新登录该账号")
            if not await _token_usable(session):
                session = await _relogin_account_session(
                    item["school_code"], item["user"], reason="multi_preflight")
                item["warnings"].append("登录态已失效，已自动重新登录")
            areas = [a for a in (session.get("run_areas") or [])
                     if isinstance(a, dict) and str(a.get("raName") or "").strip()]
            if not areas:
                raise AppError("该账号没有可用跑区，请先切换账号刷新跑区")
            profile, face_count = _multi_face_pool(session)
            item["face_profile"] = profile
            item["face_count"] = face_count
            account_face_profile = str(session.get("face_profile") or "")
            plan_face_paths = list(face_profiles.paths_for(profile)) if profile else []
            bound = str(session.get("bound_ra_name") or "").strip()
            custom_distance = int(session.get("distance_m") or 0)
            item["distance_m"] = custom_distance if 1 <= custom_distance <= 5000 else int(req.target_distance)
            if area_mode == "random" and not bound:
                # 每次预检都重新随机抽一个具体跑区，不再把全部候选混在一起返回。
                area = _pick_multi_area(areas, wanted_area, "random", item["school_code"])
                if not area:
                    raise AppError("该账号没有可用跑区，请先切换账号刷新跑区")
                name = str(area.get("raName") or "").strip()
                files = _multi_track_files(item["school_code"], name)
                item["ra_name"] = name
                item["track_count"] = len(files)
                plan_tracks = [str(x) for x in files]
                if not files:
                    raise AppError("没有任何跑区勾选了轨迹，请先在「选择轨迹」里勾选")
                if str(area.get("runFaceStatus") or "") == "Y" and face_count <= 0:
                    raise AppError("跑区需要刷脸，但账号没有可用的人脸照片")
            else:
                area = _pick_multi_area(areas, bound or wanted_area, "single")
                name = str(area.get("raName") or "").strip()
                files = _multi_track_files(item["school_code"], name)
                item["ra_name"] = name
                item["track_count"] = len(files)
                plan_tracks = [str(x) for x in files]
                if not files:
                    raise AppError(f"跑区没有轨迹文件：{name}")
                if str(area.get("runFaceStatus") or "") == "Y" and face_count <= 0:
                    raise AppError("跑区需要刷脸，但账号没有可用的人脸照片")
            item["ok"] = True
        except Exception as e:  # noqa: BLE001 - 单账号失败不影响其他账号
            item["ok"] = False
            item["error"] = getattr(e, "detail", None) or str(e)
        items.append(item)
        plan_items[account_id] = {
            "ok": bool(item["ok"]), "error": item.get("error", ""),
            "user": item["user"], "school_code": item["school_code"],
            "bound_ra_name": bound, "account_face_profile": account_face_profile,
            "face_profile": item["face_profile"], "face_paths": plan_face_paths,
            "ra_name": item["ra_name"], "track_files": plan_tracks,
            "target_distance": int(item.get("distance_m") or req.target_distance),
        }
    plan_id = uuid.uuid4().hex
    _MULTI_PLANS[plan_id] = {
        "ts": time.monotonic(), "ids": list(ids),
        "target_distance": int(req.target_distance),
        "area_mode": area_mode, "items": plan_items,
    }
    return {"items": items, "total": len(items), "ok": sum(1 for x in items if x["ok"]),
            "plan_id": plan_id}


async def api_multi_run(req: MultiRunRequest):
    """主页「开始跑步」：一次拉起多个已启用账号，账号之间按随机错峰区间错开。

    - 每个账号用自己的 token / 设备身份 / 跑区，不依赖当前界面单例；
    - 单跑区严格匹配，没有就报错；随机跑区只抽有轨迹的跑区；
    - 某个账号失败只记录该条错误，不影响其他账号；
    - 慢速/快速都先创建任务并返回 task_id，由界面轮询；快速任务只是单个任务执行快。
    """
    if not 1 <= int(req.target_distance) <= 5000:
        raise AppError("target_distance 需在 1~5000 米之间")
    ids: list[str] = []
    for raw in req.ids:
        account_id = str(raw).strip()
        if account_id and account_id not in ids:
            ids.append(account_id)
    if not ids:
        raise AppError("没有指定要一起跑的账号")
    if len(ids) > 20:
        raise AppError("一次最多同时跑 20 个账号")
    enabled_ids = {str(a.get("id")) for a in accounts.list_accounts() if a.get("enabled", True)}
    dropped = [x for x in ids if x not in enabled_ids]
    if dropped:
        logger.info("[multi_run] 跳过已停用/不存在的账号：%s", dropped)
        ids = [x for x in ids if x in enabled_ids]
    if not ids:
        raise AppError("没有已启用的账号可跑")

    distance_overrides: dict[str, int] = {}
    try:
        for account_id, value in (req.distance_overrides or {}).items():
            distance = int(value)
            if not 1 <= distance <= 5000:
                raise ValueError
            distance_overrides[str(account_id)] = distance
    except (TypeError, ValueError):
        raise AppError("distance_overrides 必须是 1~5000 米的账号距离表") from None
    start_delays: dict[str, float] = {}
    try:
        for account_id, value in (req.start_delays_s or {}).items():
            delay = float(value)
            if not 0 <= delay <= 86400:
                raise ValueError
            start_delays[str(account_id)] = delay
    except (TypeError, ValueError):
        raise AppError("start_delays_s 必须是 0~86400 秒的账号延迟表") from None

    if req.gap_seconds is not None:
        gap = max(0.0, min(3600.0, float(req.gap_seconds)))
        gap_min = gap_max = float(round(gap))
    else:
        gap_min, gap_max = sorted((
            max(0.0, min(3600.0, float(req.gap_min_seconds if req.gap_min_seconds is not None else 10))),
            max(0.0, min(3600.0, float(req.gap_max_seconds if req.gap_max_seconds is not None else 30))),
        ))
        gap = None
    area_mode = str(req.area_mode or "single").strip().lower()
    if area_mode not in ("single", "random"):
        raise AppError("area_mode 只能是 single 或 random")
    gap = float(gap) if gap is not None else float(random.randint(int(round(gap_min)), int(round(gap_max))))
    if start_delays:
        logger.info("[multi_run] 使用指定起始延迟（秒）：%s",
                    {k: round(v, 1) for k, v in start_delays.items()})
    else:
        logger.info("[multi_run] 错峰区间=%.0f~%.0fs（每账号独立随机，首个间隔 %.0fs）跑区策略=%s",
                    gap_min, gap_max, gap, "随机" if area_mode == "random" else "单跑区")
    wanted_area = (req.ra_name or "").strip()
    plan = None
    plan_token = str(req.plan_id or "").strip()
    if plan_token:
        _prune_multi_plans()
        plan = _MULTI_PLANS.get(plan_token)
        if not plan:
            raise AppError("预检计划已过期或不存在，请重新预检")
        if set(plan.get("ids") or []) != set(ids):
            raise AppError("预检计划与当前账号不一致，请重新预检")
        if int(plan.get("target_distance") or 0) != int(req.target_distance):
            raise AppError("预检计划与当前目标距离不一致，请重新预检")
        if str(plan.get("area_mode") or "") != area_mode:
            raise AppError("预检计划与当前跑区模式不一致，请重新预检")
        _MULTI_PLANS.pop(plan_token, None)
    items: list[dict] = []

    for idx, account_id in enumerate(ids):
        item = {
            "id": account_id, "user": "", "school_code": "", "ra_name": "",
            "ok": False, "task_id": None, "result": None, "error": "",
        }
        try:
            session = accounts.get_session(account_id)
            item["user"] = str(session.get("user") or "")
            item["school_code"] = str(session.get("school_code") or "")
            areas = session.get("run_areas") or []
            bound = str(session.get("bound_ra_name") or "").strip()
            plan_item = plan["items"].get(account_id) if plan else None
            plan_tracks = None
            plan_face_paths = None
            if plan:
                if not plan_item:
                    raise AppError("预检计划不包含该账号，请重新预检")
                if not plan_item.get("ok"):
                    raise AppError("预检未通过：" + str(plan_item.get("error") or "未知错误"))
                if (str(session.get("user") or "") != str(plan_item.get("user") or "")
                        or str(session.get("school_code") or "") != str(plan_item.get("school_code") or "")):
                    raise AppError("账号会话已变化，请重新预检")
                if bound != str(plan_item.get("bound_ra_name") or ""):
                    raise AppError("账号跑区绑定已变化，请重新预检")
                if str(session.get("face_profile") or "") != str(plan_item.get("account_face_profile") or ""):
                    raise AppError("账号人脸绑定已变化，请重新预检")
                ra_name = str(plan_item.get("ra_name") or "")
                area = next((a for a in areas if isinstance(a, dict)
                             and str(a.get("raName") or "").strip() == ra_name), None)
                if not area:
                    raise AppError("预检跑区已不存在，请重新预检")
                plan_tracks = [str(x) for x in (plan_item.get("track_files") or []) if str(x).strip()]
                plan_face_paths = [str(x) for x in (plan_item.get("face_paths") or [])]
                target_distance = int(plan_item.get("target_distance") or req.target_distance)
            else:
                if bound:
                    area = next((a for a in areas if isinstance(a, dict)
                                 and str(a.get("raName") or "").strip() == bound), None)
                    if not area:
                        raise AppError(f"账号绑定的跑区「{bound}」已不存在，请在多账号管理里重新选择")
                else:
                    area = _pick_multi_area(areas, wanted_area, area_mode, item["school_code"])
                if not area:
                    raise AppError("该账号没有可用跑区，请先切换账号刷新跑区")
                ra_name = str(area.get("raName") or (bound or wanted_area))
                custom_distance = int(session.get("distance_m") or 0)
                target_distance = custom_distance if 1 <= custom_distance <= 5000 else int(req.target_distance)
            if account_id in distance_overrides:
                target_distance = distance_overrides[account_id]
            item["ra_name"] = ra_name
            item["target_distance"] = target_distance
            school_options = load_run_options(item["school_code"])
            item["_gap_min"] = float(school_options.get("multi_gap_min_seconds") or 10)
            item["_gap_max"] = float(school_options.get("multi_gap_max_seconds") or 30)
            item["_req"] = YunRunRequest(
                user=item["user"],
                school_code=item["school_code"],
                uuid=str(session.get("uuid") or ""),
                device_name=str(session.get("device_name") or ""),
                token=str(session.get("token") or ""),
                target_distance=target_distance,
                ra_name=ra_name,
                fast=bool(req.fast),
                pace_range_min_per_km=tuple(school_options["pace_range_min_per_km"]),
                cadence_range_spm=tuple(school_options["cadence_range_spm"]),
                stride_range_m=tuple(school_options["stride_range_m"]),
                style=dict(school_options["style"]),
                face_profile=(str(plan_item.get("face_profile") or "") if plan else str(session.get("face_profile") or "")),
                # 预检计划锁定了轨迹/人脸；没有预检时才按当前勾选。
                track_files=(plan_tracks or None) if plan else (
                    ([str(n).strip() for n in req.track_files if str(n).strip()] or None)
                    if area_mode == "single" and not bound else None
                ),
                fixed_track_files=bool(plan),
                planned_face_paths=plan_face_paths if plan else None,
                vary_metrics=bool(req.vary_metrics),
                metric_slot=idx,
                metric_total=len(ids),
                # 车道偏移：按序号在 0 两侧**对称**排开，单跑是 0
                lane_m=_batch_lane_offset(idx, len(ids)),
                # 这个账号导过真机回放就用它（临时数据，内存里没有就当没开）
                use_replay=bool(req.replay) and bool(
                    replay_points_for(item["school_code"], item["user"])),
            )
        except Exception as e:  # noqa: BLE001 - 单账号失败不拖累整组
            item["error"] = getattr(e, "detail", None) or str(e)
            logger.warning("[multi_run] 账号 %s 准备失败：%s", account_id, item["error"])
        items.append(item)

    valid = [it for it in items if it.get("_req") is not None]
    if valid:
        # 快速/慢速都先创建后台任务并设置延迟，立即把 task_id 交给前端轮询；
        # 快速任务只是单个任务执行得快，不再阻塞整个批次。
        if start_delays:
            # 定时起始窗口：调度器给每个账号算好了绝对延迟，不再叠加 gap_*。
            for it in valid:
                it["_req"].defer = bool(req.fast)
                it["_req"].refresh_account_token = True
                it["_req"].start_delay_s = float(start_delays.get(str(it["id"]), 0.0))
        else:
            elapsed = 0.0
            for delay_idx, it in enumerate(valid):
                it["_req"].defer = bool(req.fast)
                it["_req"].refresh_account_token = True
                # 每个账号独立抽一个间隔，再累计到当前账号。
                if delay_idx == 0:
                    interval = 0.0
                else:
                    # gap_seconds 显式固定时保持兼容；区间模式下按该账号学校的参数独立抽样。
                    if req.gap_seconds is not None:
                        interval = float(gap)
                    else:
                        lo = max(0, min(3600, int(round(float(it.get("_gap_min") or gap_min)))))
                        hi = max(0, min(3600, int(round(float(it.get("_gap_max") or gap_max)))))
                        if lo > hi:
                            lo, hi = hi, lo
                        interval = float(random.randint(lo, hi))
                elapsed += interval
                it["_req"].start_delay_s = elapsed
        for it in valid:
            try:
                result = await api_yun_run(it["_req"])
                task_id = (result or {}).get("task_id") if isinstance(result, dict) else ""
                if not task_id:
                    raise AppError("后台没有返回任务号")
                it["ok"] = True
                it["task_id"] = task_id
                logger.info(
                    "[multi_run] %s 任务已创建 task=%s 跑区=%s 延迟=%.0fs 模式=%s",
                    it.get("user") or it["id"], task_id, it.get("ra_name"),
                    it["_req"].start_delay_s, "快速" if req.fast else "慢速",
                )
            except Exception as e:  # noqa: BLE001
                it["ok"] = False
                it["error"] = getattr(e, "detail", None) or str(e)
                logger.warning("[multi_run] %s 启动失败：%s", it.get("user") or it["id"], it["error"])

    for it in items:
        it.pop("_req", None)
        it.pop("_gap_min", None)
        it.pop("_gap_max", None)
    return {
        "ok": any(it["ok"] for it in items),
        "fast": bool(req.fast),
        "gap_seconds": gap,
        "gap_min_seconds": gap_min,
        "gap_max_seconds": gap_max,
        "items": items,
    }


async def api_get_task(task_id: str):
    row = _tasks.get(task_id)
    if not row:
        raise AppError("任务不存在")
    return row


async def api_task_list():
    """本机后台任务列表，用于恢复仍在运行的任务和每日状态。"""
    return {"tasks": sorted(_tasks.values(), key=lambda r: r.get("created_at") or datetime.min, reverse=True)[:100]}


async def api_have_yd_info(req: HaveYdInfoRequest):
    start = datetime.now()
    logger.info("[/have_yd_info] school_code=%s", req.school_code)
    school_url = await resolve_school_url(req.school_code)
    token, uuid_used, device_used = _prefer_stored_tokens(
        req.school_code, req.user, req.token, req.uuid, req.device_name)
    result = await have_yd_info(
        school_url=school_url,
        token=token,
        uuid=uuid_used,
        device_name=device_used,
    )
    if not result:
        token, uuid_used, device_used, refreshed = await _refresh_tokens_if_invalid(
            req.school_code, req.user, token, uuid_used, device_used, reason="have_yd_info")
        if refreshed:
            result = await have_yd_info(
                school_url=school_url,
                token=token,
                uuid=uuid_used,
                device_name=device_used,
            )
    logger.info("[/have_yd_info] 完成 耗时=%.2fs", (datetime.now() - start).total_seconds())
    return result


async def api_sport_info(req: HaveYdInfoRequest):
    start = datetime.now()
    logger.info("[/sport_info] school_code=%s", req.school_code)
    school_url = await resolve_school_url(req.school_code)
    token, uuid_used, device_used = _prefer_stored_tokens(
        req.school_code, req.user, req.token, req.uuid, req.device_name)
    result = await get_sport_detail(
        school_url=school_url,
        token=token,
        uuid=uuid_used,
        device_name=device_used,
    )
    if not isinstance(result, dict) or not result.get("stat"):
        token, uuid_used, device_used, refreshed = await _refresh_tokens_if_invalid(
            req.school_code, req.user, token, uuid_used, device_used, reason="sport_info")
        if refreshed:
            result = await get_sport_detail(
                school_url=school_url,
                token=token,
                uuid=uuid_used,
                device_name=device_used,
            )
    logger.info("[/sport_info] 完成 耗时=%.2fs", (datetime.now() - start).total_seconds())
    return result


async def api_run_record_detail(req: RunRecordDetailRequest):
    start = datetime.now()
    logger.info("[/run_record_detail] school_code=%s record_id=%s", req.school_code, req.record_id)
    school_url = await resolve_school_url(req.school_code)
    token, uuid_used, device_used = _prefer_stored_tokens(
        req.school_code, req.user, req.token, req.uuid, req.device_name)
    table_name = (req.table_name or "").strip()
    if not table_name:
        xn_list = await list_xn_year_xq_by_student_id(
            school_url=school_url, token=token, uuid=uuid_used, device_name=device_used,
        )
        if not xn_list:
            token, uuid_used, device_used, refreshed = await _refresh_tokens_if_invalid(
                req.school_code, req.user, token, uuid_used, device_used,
                reason="run_record_detail")
            if refreshed:
                xn_list = await list_xn_year_xq_by_student_id(
                    school_url=school_url, token=token, uuid=uuid_used, device_name=device_used,
                )
        if not xn_list:
            raise AppError("无可用学期")
        table_name = xn_list[0]["value"]
    parameter = _json.dumps({"id": req.record_id, "tableName": table_name}, separators=(",", ":"))
    url = _endpoint(school_url, "/run/crsReocordInfo")
    content = await creat_request_async(url, parameter, uuid_used, device_used, token)
    if not isinstance(content, dict) or content.get("code") != 200:
        msg = content.get("msg") if isinstance(content, dict) else None
        raise AppError(msg or "获取记录详情失败")
    # 顺手统计平台逐点 speed 字段的量级：界面上要区分"这个字段是速度还是配速"，
    # 也方便排查"手机曲线和我们画的不一致"这类问题（只读，不改平台数据）
    try:
        data = content.get("data") or {}
        values = [float(p.get("speed")) for p in (data.get("pointsList") or [])
                  if str(p.get("speed") or "").strip() not in ("", "None")]
        if values:
            values.sort()
            content["speedField"] = {
                "count": len(values),
                "min": round(values[0], 2),
                "median": round(values[len(values) // 2], 2),
                "max": round(values[-1], 2),
            }
            logger.info("[/run_record_detail] 逐点 speed 字段 min=%s median=%s max=%s（共 %d 点）",
                        content["speedField"]["min"], content["speedField"]["median"],
                        content["speedField"]["max"], len(values))
    except Exception:  # noqa: BLE001 - 统计失败不能挡住详情
        pass
    logger.info("[/run_record_detail] 完成 耗时=%.2fs", (datetime.now() - start).total_seconds())
    return content


# ── 用"我自己的真实记录"校准轨迹参数 ────────────────────────────────

class RecordListRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    school_code: str
    token: str
    uuid: str
    device_name: str
    user: str = ""
    table_name: str = ""


class RecordImportRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    school_code: str
    token: str
    uuid: str
    device_name: str
    record_id: str
    user: str = ""                  # 学号：回放缓存的键之一（按账号隔离）
    table_name: str = ""
    ra_name: str = ""
    save_track: bool = False    # 默认不落盘：真机回放是临时数据，用完即弃


def _extract_points_from_record(content: Any) -> list[dict]:
    """从记录详情里挖出点列表（不同学校字段名不一样，这里递归找）。"""
    found: list[dict] = []

    def walk(node: Any, depth: int = 0) -> None:
        if depth > 6 or found:
            return
        if isinstance(node, dict):
            for key in ("pointsList", "pointList", "runRecordDetails", "recordDetails", "points"):
                items = node.get(key)
                if isinstance(items, list) and items:
                    parsed = []
                    for item in items:
                        if isinstance(item, dict) and "point" in item:
                            try:
                                lon, lat = (float(v) for v in str(item["point"]).split(","))
                            except (TypeError, ValueError):
                                continue
                            parsed.append({
                                "point": f"{lon},{lat}",
                                "speed": item.get("speed", ""),
                                "runStatus": "1",
                                "runTime": item.get("runTime", ""),
                                "runStep": item.get("runStep", ""),
                                "runMileage": item.get("runMileage", ""),
                                "isFence": item.get("isFence", "Y"),
                            })
                        elif isinstance(item, (list, tuple)) and len(item) == 2:
                            parsed.append({"point": f"{float(item[0])},{float(item[1])}"})
                    if len(parsed) >= 8:
                        found.extend(parsed)
                        return
            for value in node.values():
                walk(value, depth + 1)
        elif isinstance(node, list):
            for value in node[:20]:
                walk(value, depth + 1)

    walk(content)
    return found


async def api_record_list(req: RecordListRequest) -> dict:
    """列出我自己的运动记录（只要 id / 时间 / 里程，够选就行）。"""
    school_url = await resolve_school_url(req.school_code)
    token, uuid_used, device_used = _prefer_stored_tokens(
        req.school_code, req.user, req.token, req.uuid, req.device_name)
    table_name = (req.table_name or "").strip()
    if not table_name:
        xn_list = await list_xn_year_xq_by_student_id(
            school_url=school_url, token=token, uuid=uuid_used, device_name=device_used,
        )
        if not xn_list:
            token, uuid_used, device_used, refreshed = await _refresh_tokens_if_invalid(
                req.school_code, req.user, token, uuid_used, device_used, reason="record_list")
            if refreshed:
                xn_list = await list_xn_year_xq_by_student_id(
                    school_url=school_url, token=token, uuid=uuid_used, device_name=device_used,
                )
        if not xn_list:
            raise AppError("无可用学期")
        table_name = xn_list[0]["value"]
    raw = await crs_reocord_info_list(
        school_url=school_url, token=token, uuid=uuid_used,
        device_name=device_used, table_name=table_name,
    )
    import exporter
    rows = exporter.extract_rows(raw)
    return {"table_name": table_name, "records": rows}


_BAD_NAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def _safe_track_name(text: str, fallback: str = "真机回放") -> str:
    """把任意字符串变成 Windows 能用的文件名（去非法字符、去首尾点空格、限长）。"""
    name = _BAD_NAME_CHARS.sub(" ", str(text or ""))
    name = re.sub(r"\s+", " ", name).strip(" .")
    if len(name) > 48:
        name = name[:48].strip(" .")
    return name or fallback


def _walk_items(node, depth: int = 0):
    """递归找出记录里的字典节点（用来挖日期字段）。"""
    if depth > 6:
        return
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _walk_items(value, depth + 1)
    elif isinstance(node, list):
        for value in node[:50]:
            yield from _walk_items(value, depth + 1)


class ReplayStateRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    school_code: str = ""
    user: str = ""


async def api_replay_state(req: ReplayStateRequest) -> dict:
    """界面问一句：这个账号现在有没有可用的真机回放（内存里那份）。

    回放是临时数据，客户端重启后后台就没有了，界面靠这个把本地标记清掉，
    免得按钮显示"改为手绘轨迹"却跑不起来。
    """
    item = _REPLAY_CACHE.get(_replay_key(req.school_code, req.user))
    if not item:
        return {"active": False, "label": ""}
    return {"active": True, "label": item.get("label") or "",
            "km": item.get("km") or 0, "points": len(item.get("points") or [])}


async def api_record_import(req: RecordImportRequest) -> dict:
    """把我自己的某次记录拉下来：存成跑区轨迹（pointsList 格式）+ 给出校准建议。"""
    # record_import 也接受界面输入，必须先校验再拼路径，禁止盘符、绝对路径和 ..
    # school_code 会直接当目录名，必须严格校验；冒号在 Windows 上是"文件流分隔符"，
    # 写出来是个 0 字节文件，重命名还会抛 [WinError 87] 参数错误，所以一并拒掉。
    code = str(req.school_code or "").strip()
    if (not code or code in (".", "..") or Path(code).is_absolute() or Path(code).drive
            or "/" in code or chr(92) in code or chr(0) in code or ":" in code):
        raise AppError("school_code 非法：不能包含路径分隔符、盘符或冒号")
    # ra_name 只当显示名用（清洗掉 Windows 不认的字符即可），
    # 数据本身只放内存，不再因为它去拼文件名。
    school_url = await resolve_school_url(req.school_code)
    token, uuid_used, device_used = _prefer_stored_tokens(
        req.school_code, req.user, req.token, req.uuid, req.device_name)
    table_name = (req.table_name or "").strip()
    if not table_name:
        xn_list = await list_xn_year_xq_by_student_id(
            school_url=school_url, token=token, uuid=uuid_used, device_name=device_used,
        )
        if not xn_list:
            token, uuid_used, device_used, refreshed = await _refresh_tokens_if_invalid(
                req.school_code, req.user, token, uuid_used, device_used,
                reason="record_import")
            if refreshed:
                xn_list = await list_xn_year_xq_by_student_id(
                    school_url=school_url, token=token, uuid=uuid_used, device_name=device_used,
                )
        if not xn_list:
            raise AppError("无可用学期")
        table_name = xn_list[0]["value"]
    detail = await api_run_record_detail(RunRecordDetailRequest(
        school_code=req.school_code, token=token, uuid=uuid_used,
        device_name=device_used, user=req.user, record_id=req.record_id, table_name=table_name,
    ))
    points = _extract_points_from_record(detail)
    if len(points) < 8:
        raise AppError("这条记录里没有可用的定位点（可能被平台精简掉了）")
    rec = {"points": [
        {"lon": float(p["point"].split(",")[0]), "lat": float(p["point"].split(",")[1]),
         "mileage": float(p.get("runMileage") or 0) or float(i) * 4.0,
         "time": float(p.get("runTime") or 0) or float(i + 1),
         "step": float(p.get("runStep") or 0), "speed": float(p.get("speed") or 0)}
        for i, p in enumerate(points)
    ]}
    report = track_gen.measure_recorded_style(rec)
    suggestion = track_gen.suggest_style_from_record(report, load_run_options(req.school_code).get("style"))
    # 默认只在内存里留一份（进程退出即丢），不写 data/tracks：
    # 真机回放是临时方案，不该出现在"选择轨迹"的池子里。
    label_txt = _safe_track_name(req.ra_name or "", "")
    rec_day = ""
    import exporter as _exporter
    for item in _walk_items(detail):
        rec_day = _exporter.record_date(item)
        if rec_day:
            break
    if not rec_day:
        rec_day = datetime.now().strftime("%Y-%m-%d")
    km_txt = float(report.get("total_m") or 0) / 1000.0
    label_txt = label_txt or f"真机回放 {rec_day} {km_txt:.1f}km"
    _REPLAY_CACHE[_replay_key(req.school_code, req.user)] = {
        "points": rec["points"], "label": label_txt, "day": rec_day,
        "km": round(km_txt, 2), "at": datetime.now().timestamp(),
    }
    _purge_legacy_replay_tracks(req.school_code)
    logger.info("[/record/import] 已缓存临时回放 %s（%d 点，%.2f km），不写入轨迹目录",
                label_txt, len(rec["points"]), km_txt)
    saved = ""
    saved_name = ""
    if req.save_track:
        # 只有显式要求落盘才写文件（命令行/调试用），界面默认走内存
        folder = Path(track_gen.DEFAULT_TRACKS_DIR) / req.school_code
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / f"{_safe_track_name(label_txt, '真机回放')}.json"
        payload = {"msg": "ok", "code": 200,
                   "data": {"recordMileage": round(km_txt, 2),
                            "duration": report.get("duration_s", 0),
                            "pointsList": points}}
        tmp = target.with_name(f"{target.name}.{os.getpid()}.tmp")
        try:
            tmp.write_text(_json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            tmp.replace(target)
        except OSError as exc:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise AppError(f"写轨迹文件失败：{target.name}（{exc}）") from exc
        saved = str(target)
        saved_name = target.stem
    return {"report": report, "suggestion": suggestion, "saved": saved,
            "saved_name": saved_name, "replay_label": label_txt,
            "replay_points": len(rec["points"]), "replay_km": round(km_txt, 2),
            "ephemeral": True}


# ── 跑步参数（配速/步频/步幅 + 拟真风格）：本机一份，界面/命令行/计划共用 ──

RUN_OPTIONS_PATH = Path(__file__).resolve().parent / "data" / "run_style.json"
SCHOOL_RUN_OPTIONS_DIR = Path(__file__).resolve().parent / "data" / "run_schools"

# 出厂默认：配速/步频/步幅对齐"正常跑完 2 km"的实测跑姿（约 7.4 min/km、137 spm、0.98 m），
# 拟真风格直接取 track_gen.DEFAULT_STYLE——以前这里另写了一套更温和的数字，
# 结果界面点一次"保存参数"就把浮动从 7% 悄悄降到 2.5%，和代码里的默认打起来了。
FACTORY_STYLE: dict = {key: float(value) for key, value in track_gen.DEFAULT_STYLE.items()}

DEFAULT_RUN_OPTIONS: dict = {
    "pace_range_min_per_km": [6.8, 8.2],     # 配速区间 min/km
    "cadence_range_spm": [132.0, 150.0],     # 步频区间 spm
    "stride_range_m": [0.92, 1.02],          # 步幅区间 米（与 track_gen 默认一致）
    "multi_gap_min_seconds": 10,             # 多账号同步跑错峰区间（0~3600 秒，可改）
    "multi_gap_max_seconds": 30,
    "style": dict(FACTORY_STYLE),
}

# 历史出厂值：命中才升级成新出厂值，用户自己调过的数字一律不动
LEGACY_FACTORY_RANGES: tuple = (
    ((5.5, 6.7), (145.0, 175.0), (0.9, 1.12)),
    ((5.25, 6.83), (164.0, 176.0), (0.9, 1.12)),
)

# 历史出厂"走线参数"：2026-11-21 那版把走线收得太紧（叠成一条线），
# 命中这一组才升级，用户自己改过的值不动。
LEGACY_PATH_STYLES: tuple = (
    {"path_shift_m": 0.8, "path_wobble_m": 0.6, "gps_noise_m": 1.2},
    {"path_shift_m": 0.5, "path_wobble_m": 0.25, "gps_noise_m": 0.3},
    {"path_shift_m": 3.0, "path_wobble_m": 2.5, "gps_noise_m": 0.3},
    {"path_shift_m": 4.5, "path_wobble_m": 3.0, "gps_noise_m": 1.1},
    {"path_shift_m": 4.5, "path_wobble_m": 2.6, "gps_noise_m": 1.1},
    {"path_shift_m": 4.5, "path_wobble_m": 1.8, "gps_noise_m": 1.3},
    {"path_shift_m": 1.3, "path_wobble_m": 0.7, "gps_noise_m": 0.9},
)

RUN_OPTION_BOUNDS: dict[str, tuple[float, float]] = {
    "pace_range_min_per_km": (3.0, 12.0),
    "cadence_range_spm": (100.0, 220.0),
    "stride_range_m": (0.5, 2.0),
}


def _clamp_pair(name: str, value, fallback: list[float]) -> list[float]:
    if value is None:
        return list(fallback)
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise AppError(f"{name} 需要两个数（下限、上限）")
    low, high = _num(value[0], fallback[0]), _num(value[1], fallback[1])
    lo_bound, hi_bound = RUN_OPTION_BOUNDS[name]
    low = max(lo_bound, min(hi_bound, low))
    high = max(lo_bound, min(hi_bound, high))
    if low > high:
        low, high = high, low
    return [round(low, 3), round(high, 3)]


def _num(value, default: float) -> float:
    try:
        out = float(str(value).strip())
    except (TypeError, ValueError):
        return float(default)
    return out if out == out and abs(out) != float("inf") else float(default)


def _normalize_run_options(raw) -> dict:
    """把界面传来的参数收敛成一份可落盘的配置：越界夹住、上下限写反自动换位。"""
    raw = raw if isinstance(raw, dict) else {}
    style_raw = raw.get("style") if isinstance(raw.get("style"), dict) else {}
    merged_style = {**DEFAULT_RUN_OPTIONS["style"], **{k: v for k, v in style_raw.items() if v not in (None, "")}}
    try:
        style = normalize_style(merged_style)
    except (TypeError, ValueError) as e:
        raise AppError(f"拟真参数不合法：{e}")
    try:
        multi_gap_min = int(float(str(raw.get("multi_gap_min_seconds", 10)).strip()))
    except (TypeError, ValueError):
        multi_gap_min = 10
    try:
        multi_gap_max = int(float(str(raw.get("multi_gap_max_seconds", 30)).strip()))
    except (TypeError, ValueError):
        multi_gap_max = 30
    multi_gap_min = max(0, min(3600, multi_gap_min))
    multi_gap_max = max(0, min(3600, multi_gap_max))
    if multi_gap_min > multi_gap_max:
        multi_gap_min, multi_gap_max = multi_gap_max, multi_gap_min
    return {
        "pace_range_min_per_km": _clamp_pair("pace_range_min_per_km", raw.get("pace_range_min_per_km"),
                                            DEFAULT_RUN_OPTIONS["pace_range_min_per_km"]),
        "cadence_range_spm": _clamp_pair("cadence_range_spm", raw.get("cadence_range_spm"),
                                         DEFAULT_RUN_OPTIONS["cadence_range_spm"]),
        "stride_range_m": _clamp_pair("stride_range_m", raw.get("stride_range_m"),
                                      DEFAULT_RUN_OPTIONS["stride_range_m"]),
        "multi_gap_min_seconds": multi_gap_min,
        "multi_gap_max_seconds": multi_gap_max,
        "style": style,
    }


def _range_tuple(value) -> Optional[Tuple[float, float]]:
    """把存盘的区间读成 (小, 大)；读不出来就返回 None。"""
    try:
        low, high = sorted((float(value[0]), float(value[1])))
    except (TypeError, ValueError, IndexError, KeyError):
        return None
    return (low, high)


def _close_pair(value: Optional[Tuple[float, float]], target) -> bool:
    return value is not None and abs(value[0] - target[0]) < 1e-6 and abs(value[1] - target[1]) < 1e-6


def _migrate_factory_defaults(raw) -> Tuple[dict, bool]:
    """老配置若还是旧出厂值，就顺手升级成新出厂值；用户自己调过的数字一律不动。"""
    if not isinstance(raw, dict):
        return raw, False
    pace = _range_tuple(raw.get("pace_range_min_per_km"))
    cadence = _range_tuple(raw.get("cadence_range_spm"))
    stride = _range_tuple(raw.get("stride_range_m"))
    for old_pace, old_cadence, old_stride in LEGACY_FACTORY_RANGES:
        if (_close_pair(pace, old_pace) and _close_pair(cadence, old_cadence)
                and _close_pair(stride, old_stride)):
            upgraded = dict(raw)
            upgraded["pace_range_min_per_km"] = list(DEFAULT_RUN_OPTIONS["pace_range_min_per_km"])
            upgraded["cadence_range_spm"] = list(DEFAULT_RUN_OPTIONS["cadence_range_spm"])
            upgraded["stride_range_m"] = list(DEFAULT_RUN_OPTIONS["stride_range_m"])
            return upgraded, True
    return raw, False


def _school_options_path(school_code: str) -> Path:
    safe = re.sub(r"[^0-9A-Za-z_-]+", "_", str(school_code or "").strip())[:64]
    return SCHOOL_RUN_OPTIONS_DIR / f"{safe or 'default'}.json"


def _write_run_options(options: dict, path: Path | None = None) -> None:
    target = path or RUN_OPTIONS_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp")
    tmp.write_text(_json.dumps(options, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(target)


def _migrate_style_defaults(raw) -> Tuple[dict, bool]:
    """把"上一版出厂走线参数"升级成现在这套；用户自己改过的数字一律不动。

    2026-11-21 那版出厂值是把走线收到 0.8/0.6 米、GPS 噪声 1.2 米——那一版跑出来的
    轨迹叠成一条线，看着机械。现在出厂是 3.0/2.5 + 0.3 米，但只要用户本机存着旧文件，
    代码里改多少次默认值都不生效（load_run_options 优先读文件），
    所以在这里做一次性对齐：三个值都还是旧出厂值时才整体替换。
    """
    if not isinstance(raw, dict):
        return raw, False
    style = raw.get("style")
    if not isinstance(style, dict):
        return raw, False
    factory = track_gen.DEFAULT_STYLE
    for legacy in LEGACY_PATH_STYLES:
        try:
            matches = all(abs(float(style.get(k, -1)) - v) < 1e-6 for k, v in legacy.items())
        except (TypeError, ValueError):
            return raw, False
        if matches:
            upgraded = dict(raw)
            new_style = dict(style)
            for k in legacy:
                new_style[k] = factory[k]
            upgraded["style"] = new_style
            return upgraded, True
    return raw, False


def load_run_options(school_code: str = "") -> dict:
    """读跑步参数；传入学校编码时优先读该校独立文件，否则回退全局旧文件。"""
    path = _school_options_path(school_code) if str(school_code or "").strip() else RUN_OPTIONS_PATH
    used_path = path
    if str(school_code or "").strip() and not path.is_file():
        used_path = RUN_OPTIONS_PATH
        path = RUN_OPTIONS_PATH
    raw = {}
    if path.is_file():
        try:
            raw = _json.loads(path.read_text(encoding="utf-8"))
        except Exception as e:  # noqa: BLE001 - 坏文件不该挡住跑步
            logger.warning("[run_options] %s 读取失败(%s)，用默认参数", path.name, e)
            raw = {}
    raw, migrated = _migrate_factory_defaults(raw)
    raw, style_migrated = _migrate_style_defaults(raw)
    migrated = migrated or style_migrated
    try:
        options = _normalize_run_options(raw)
    except AppError as e:
        logger.warning("[run_options] 参数不合法(%s)，用默认参数", e.detail)
        return _normalize_run_options({})
    if migrated and used_path == RUN_OPTIONS_PATH:
        logger.info(
            "[run_options] 旧出厂参数升级为新默认 配速=%s 步频=%s 步幅=%s",
            options["pace_range_min_per_km"], options["cadence_range_spm"],
            options["stride_range_m"],
        )
        try:
            _write_run_options(options, used_path)
        except OSError as e:
            logger.warning("[run_options] 升级后写盘失败(%s)，本次仍按新默认跑", e)
    return options


def save_run_options(raw, school_code: str = "") -> dict:
    """保存跑步参数；有学校编码时写入该校独立文件，学校之间互不影响。"""
    options = _normalize_run_options(raw)
    path = _school_options_path(school_code) if str(school_code or "").strip() else RUN_OPTIONS_PATH
    _write_run_options(options, path)
    logger.info(
        "[run_options] 已保存 school=%s 配速=%s 步频=%s 步幅=%s 多账号错峰=%s~%ss 风格=%s",
        school_code or "global",
        options["pace_range_min_per_km"], options["cadence_range_spm"],
        options["stride_range_m"], options["multi_gap_min_seconds"],
        options["multi_gap_max_seconds"], options["style"],
    )
    return options


def _resolve_face_file(user: str, school_id, face_base64, face_image_path, persist: bool) -> str:
    """将 Base64 照片写入临时文件，接口结束后删除。"""
    import base64
    import os
    import tempfile

    if face_base64:
        b64 = face_base64
        if b64.startswith("data:") and "," in b64:   # 兼容 data URI
            b64 = b64.split(",", 1)[1]
        data = base64.b64decode(b64)
        fd, path = tempfile.mkstemp(suffix=".jpg")
        os.close(fd)
        with open(path, "wb") as f:
            f.write(data)
        return path
    raise AppError("必须提供 face_base64 照片内容")


async def api_track_upload(req: TrackUploadRequest):
    from pathlib import Path

    # 防路径穿越
    for name, val in (("school_code", req.school_code), ("ra_name", req.ra_name)):
        if not val or val in (".", "..") or any(c in val for c in ("/", "\\")):
            raise AppError(f"{name} 非法,不能含路径分隔符")
    if not isinstance(req.track, list) or len(req.track) < 2:
        raise AppError("轨迹点数量不足(至少 2 个)")
    cleaned = []
    for idx, pt in enumerate(req.track):
        if not isinstance(pt, (list, tuple)) or len(pt) != 2:
            raise AppError(f"第 {idx} 个点格式错误,应为 [经度, 纬度]")
        try:
            lon, lat = float(pt[0]), float(pt[1])
        except (TypeError, ValueError):
            raise AppError(f"第 {idx} 个点坐标无法解析")
        if not (-180.0 <= lon <= 180.0 and -90.0 <= lat <= 90.0):
            raise AppError(f"第 {idx} 个点坐标越界")
        cleaned.append([lon, lat])

    ra_name = req.ra_name.strip()
    school_code = req.school_code.strip()
    if not ra_name or not school_code:
        raise AppError("school_code / ra_name 不能为空")
    # 写入文件也归一为共享场地名；界面传的年级/性别只用于上报，不再落到轨迹文件名。
    file_area_name = track_gen.shared_area_name(ra_name)
    tracks_dir = Path(__file__).resolve().parent / "data" / "tracks" / school_code
    tracks_dir.mkdir(parents=True, exist_ok=True)

    try:
        all_files = track_gen.list_all_json_files(str(tracks_dir)) if tracks_dir.is_dir() else []
    except (FileNotFoundError, ValueError):
        all_files = []

    # 只把"属于这块场地"的文件算进覆盖候选：<场地>.json 或 <场地>__*.json。
    # 以前这里用 choose_json_files_by_ra_name 的结果，而那个函数早就退化成
    # "返回目录里全部 .json"，于是 overwrite 默认 True 时会按名字排序覆盖第一条——
    # 用「南操场」的点盖掉「北操场.json」就是这么来的。
    area_key = file_area_name.casefold()

    def _belongs_to_area(path) -> bool:
        stem = Path(path).stem.casefold()
        return stem == area_key or stem.startswith(area_key + "__")

    area_files = [p for p in all_files if _belongs_to_area(p)]

    if req.overwrite and req.overwrite_file:
        # 界面明确指定了要覆盖哪一条：在整个目录里按文件名找
        target = None
        safe_name = str(req.overwrite_file).strip()
        if not safe_name or safe_name in (".", "..") or any(c in safe_name for c in ("/", "\\")):
            raise AppError("要覆盖的轨迹文件名不合法")
        for path in all_files:
            if Path(path).stem == safe_name:
                target = Path(path)
                break
        if target is None:
            raise AppError("要覆盖的当前轨迹不存在，请重新选择轨迹")
    elif req.overwrite and area_files:
        # 没指定文件名：只覆盖本场地已有的那条（通常是 <场地>.json）
        target = Path(area_files[0])
    else:
        base = tracks_dir / f"{file_area_name}.json"
        if not base.exists():
            target = base
        else:
            label = track_gen.shared_area_name((req.track_label or "").strip())
            if label and label.casefold() not in {ra_name.casefold(), file_area_name.casefold()}:
                for ch in ("/", "\\"):
                    if ch in label:
                        raise AppError("轨迹名称不能含路径分隔符")
                label = "".join(
                    c for c in label
                    if ord(c) >= 32 and c not in '<>:"|?*'
                ).strip()[:40].strip(". ")
                if not label:
                    label = ""
            else:
                label = ""
            if label:
                stem = f"{file_area_name}__{label}"
                target = tracks_dir / f"{stem}.json"
                n = 2
                while target.exists():
                    target = tracks_dir / f"{stem}-{n}.json"
                    n += 1
            else:
                n = 2
                while (tracks_dir / f"{file_area_name}__{n}.json").exists():
                    n += 1
                target = tracks_dir / f"{file_area_name}__{n}.json"

    # 先写临时文件再替换：写到一半被打断不会留下半截 JSON（之后读取会整条失败）
    tmp = target.with_suffix(f".json.{os.getpid()}.tmp")
    tmp.write_text(_json.dumps(cleaned, ensure_ascii=False), encoding="utf-8")
    tmp.replace(target)

    pool_files = []
    try:
        pool_files = [Path(p).stem for p in track_gen.list_all_json_files(str(tracks_dir))]
    except (FileNotFoundError, ValueError):
        pool_files = [target.stem]

    logger.info(
        "[/track/upload] school=%s ra=%s label=%s points=%d -> %s（目录共 %d 条）",
        school_code, ra_name, req.track_label or "-", len(cleaned), target,
        len(pool_files),
    )
    return {
        "school_code": school_code,
        "ra_name": ra_name,
        "path": str(target),
        "file": target.stem,
        "files": pool_files,
        "count": len(pool_files),
        "points": len(cleaned),
    }
