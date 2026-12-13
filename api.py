"""
api.py  ——  会话与轨迹校验层

持有当前登录用户的轨迹校验数据，提供轨迹几何校验与保存。
"""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

import services
from services import AppError

_log = services.logger   # 跟业务层共用同一个 app.log
import track_gen
import track_tags

ROOT = Path(__file__).resolve().parent

# 当前登录用户的轨迹校验数据
CURRENT: dict[str, Any] | None = None


async def startup() -> None:
    """应用启动：加载学校缓存并初始化业务层。"""
    await services.startup()


async def shutdown() -> None:
    """应用退出：释放业务层资源。"""
    await services.shutdown()


class LoginRequest(BaseModel):
    user: str = Field(default="", max_length=64)
    password: str = Field(default="", max_length=128)
    school_code: str = Field(min_length=1, max_length=64)
    uuid: str | None = Field(default=None, max_length=128)
    device_name: str | None = Field(default=None, max_length=256)
    token: str | None = Field(default=None, max_length=512)
    remember: bool = False          # 本机加密保存密码，供计划任务自动重登


class TrackPoint(BaseModel):
    model_config = ConfigDict(extra="forbid")
    lng: float
    lat: float


class ValidateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    run_area_index: int = Field(ge=0)
    points: list[TrackPoint] = Field(min_length=2)
    route_type: Literal["loop", "out_and_back"] = "loop"


class UploadRequest(ValidateRequest):
    name: str = Field(min_length=1, max_length=80)
    overwrite: bool = False
    overwrite_file: str = ""  # 界面明确要覆盖的已有轨迹文件名（不带 .json）
    school_code: str = Field(default="", max_length=64)  # 界面当前会话的学校；空则用后端单例


def current_session() -> dict[str, Any]:
    if not CURRENT:
        raise AppError("尚未登录，请先登录")
    return CURRENT


def distance_m(a: TrackPoint, b: TrackPoint) -> float:
    lat = math.radians((a.lat + b.lat) / 2)
    dlat = math.radians(b.lat - a.lat)
    dlng = math.radians(b.lng - a.lng)
    x = dlng * math.cos(lat)
    y = dlat
    return 6_378_137 * math.sqrt(x * x + y * y)


def track_distance(points: list[TrackPoint]) -> float:
    return sum(distance_m(a, b) for a, b in zip(points, points[1:]))


def normalize_points(points: list[TrackPoint], route_type: str = "loop") -> list[TrackPoint]:
    clean: list[TrackPoint] = []
    for point in points:
        if not (-180 <= point.lng <= 180 and -90 <= point.lat <= 90):
            raise AppError("存在无效经纬度")
        if not clean or distance_m(clean[-1], point) >= 0.5:
            clean.append(point)
    if route_type == "loop":
        if len(clean) >= 2 and distance_m(clean[0], clean[-1]) > 5:
            raise AppError("轨迹未闭合：首尾距离必须不超过 5 米")
        if len(clean) >= 2 and distance_m(clean[0], clean[-1]) > 0.01:
            clean.append(clean[0])
    return clean


def selected_area(session: dict[str, Any], index: int) -> dict[str, Any]:
    areas = session["run_areas"]
    if index >= len(areas):
        raise AppError("跑区不存在")
    return areas[index]


def validate_track(session: dict[str, Any], index: int, points: list[TrackPoint], route_type: str = "loop") -> dict[str, Any]:
    clean = normalize_points(points, route_type)
    if route_type == "loop":
        if len(clean) < 4:
            raise AppError("至少需要 3 个不同轨迹点，并闭合成一圈")
    else:
        if len(clean) < 2:
            raise AppError("折返路线至少需要 2 个轨迹点")
    area = selected_area(session, index)
    meters = track_distance(clean)
    # 画轨迹只校验形状/闭合；跑区里程是单次跑步目标，不限制画出来的路线长度。
    return {"points": [point.model_dump() for point in clean], "distance_m": round(meters, 2), "area": area}



async def status() -> dict[str, Any]:
    """返回本机引擎状态：北京时间。"""
    from datetime import datetime, timezone, timedelta
    now = datetime.now(timezone(timedelta(hours=8)))
    return {"server_time": now.strftime("%Y-%m-%d %H:%M:%S")}


async def schools() -> dict[str, Any]:
    return await services.api_list_schools()


async def login(request: LoginRequest) -> dict[str, Any]:
    global CURRENT
    school_code = request.school_code.strip()
    if request.token:
        data = await _login_with_token(school_code, request)
    else:
        if not request.user or not request.password:
            raise AppError("请填写学号和密码")
        data = await services.api_login(services.LoginRequest(
            user=request.user,
            password=request.password,
            school_code=school_code,
            uuid=request.uuid,
            device_name=request.device_name,
            remember=bool(getattr(request, "remember", False)),
        ))
    areas = data.get("run_areas") or []
    CURRENT = {"school_code": school_code, "run_areas": areas}
    return {**data, "run_areas": areas}


async def _login_with_token(school_code: str, request: LoginRequest) -> dict[str, Any]:
    """接管已有会话：不走登录接口，用真机的 token/设备身份直接取数据。"""
    token = request.token.strip()
    device_uuid = (request.uuid or "").strip()
    device_name = (request.device_name or "").strip()
    if not device_uuid or not device_name:
        raise AppError("接管登录必须同时提供设备号与设备名")
    url = await services.resolve_school_url(school_code)
    info = await services.get_student_info(
        school_url=url, uuid=device_uuid, device_name=device_name, token=token,
    )
    if not info.get("realName") and not info.get("studentId"):
        raise AppError("token 无效或已过期：上游未返回学生信息")
    try:
        areas = await services.get_home_run_info(
            school_url=url, uuid=device_uuid, device_name=device_name, token=token,
        ) or []
    except Exception as e:
        raise AppError(f"token 可用，但跑区获取失败：{e}")
    return {
        **info,
        "user": request.user.strip() or info.get("studentId") or "",
        "school_code": school_code,
        "uuid": device_uuid,
        "device_name": device_name,
        "token": token,
        "run_areas": areas,
    }


async def validate(request: ValidateRequest) -> dict[str, Any]:
    session = current_session()
    return validate_track(session, request.run_area_index, request.points, request.route_type)


async def upload(request: UploadRequest) -> dict[str, Any]:
    """保存轨迹。

    `CURRENT` 是进程级单槽（只有 school_code + run_areas）。多账号来回切换时它可能还
    指着上一个账号，于是"A 账号画的轨迹写进 B 账号的学校目录"。所以这里优先用请求里
    带的 school_code（界面当前会话），只有没带才回退 CURRENT。
    """
    session = current_session()
    checked = validate_track(session, request.run_area_index, request.points, request.route_type)
    area = session["run_areas"][request.run_area_index]
    ra_name = str(area.get("raName") or request.name).strip()
    school_code = _check_path_part("school_code", request.school_code or session["school_code"])
    if school_code != str(session.get("school_code") or ""):
        services.logger.warning(
            "[upload] 会话学校=%s 与请求学校=%s 不一致，按请求学校落盘",
            session.get("school_code"), school_code)
    data = await services.api_track_upload(services.TrackUploadRequest(
        school_code=school_code,
        ra_name=ra_name,
        track=[[point["lng"], point["lat"]] for point in checked["points"]],
        track_label=request.name,
        overwrite=request.overwrite,
        overwrite_file=request.overwrite_file,
    ))
    return {"name": request.name, "distance_m": checked["distance_m"], "message": data}


def _check_path_part(name: str, val: str) -> str:
    val = (val or "").strip()
    if not val or val in (".", "..") or any(c in val for c in ("/", "\\")):
        raise AppError(f"{name} 非法")
    return val


def _tracks_dir(school_code: str) -> Path:
    return ROOT / "data" / "tracks" / _check_path_part("school_code", school_code)


async def resume(school_code: str, run_areas: list[dict]) -> dict[str, Any]:
    """用界面本机缓存的会话恢复后端校验所需的跑区，不请求上游。"""
    global CURRENT
    code = _check_path_part("school_code", school_code)
    if not isinstance(run_areas, list):
        raise AppError("run_areas 格式错误")
    CURRENT = {"school_code": code, "run_areas": [a for a in run_areas[:100] if isinstance(a, dict)]}
    return {"school_code": code, "run_areas": len(CURRENT["run_areas"])}


async def track_status(school_code: str, ra_names: list[str]) -> dict[str, Any]:
    """一次查多个跑区在本机能不能跑（有没有**勾选**轨迹），返回不能跑的跑区名。

    注意判据是"勾选"而不是"目录里有文件"：跑步时只会在勾选的轨迹里随机，
    一条都没勾的跑区即使目录里有十条 json 也跑不了。以前这里只看目录有没有文件，
    于是"有文件但没勾选"的跑区被报成可用，真点了开始跑步才失败。
    """
    tracks_dir = _tracks_dir(school_code)
    missing: list[str] = []
    details: list[dict[str, Any]] = []
    checked = 0
    for raw in ra_names[:100]:
        name = _check_path_part("ra_name", str(raw))
        checked += 1
        pool: list[str] = []
        if tracks_dir.is_dir():
            try:
                pool = [Path(p).stem for p in track_gen.list_all_json_files(str(tracks_dir))]
            except (FileNotFoundError, ValueError):
                pool = []
        chosen = track_tags.paths_for(school_code, name, tracks_dir)
        if not chosen:
            missing.append(name)
            details.append({
                "ra_name": name,
                "files": len(pool),
                "selected": len(track_tags.selected(school_code, name)),
                "reason": "未勾选轨迹" if pool else "没有任何轨迹文件",
            })
    return {"checked": checked, "missing": missing, "details": details}


async def track_query(school_code: str, ra_name: str = "", file: str = "") -> dict[str, Any]:
    """列出学校轨迹目录里的全部 .json（不按跑区名筛选），并返回指定文件的点。

    ``selected`` 是界面勾选过、跑步时实际会用到的那几条。
    """
    school_code = _check_path_part("school_code", school_code)
    if ra_name:
        _check_path_part("ra_name", ra_name)   # 仅为兼容旧调用，不参与筛选
    file = (file or "").strip()
    if file:
        file = _check_path_part("file", file)
        if file.casefold().endswith(".json"):
            file = file[:-5]
    tracks_dir = ROOT / "data" / "tracks" / school_code
    paths: list[str] = []
    if tracks_dir.is_dir():
        try:
            paths = track_gen.list_all_json_files(str(tracks_dir))
        except (FileNotFoundError, ValueError):
            # 目录存在但是空的：这是正常状态，要给界面友好提示，而不是抛"目录为空"
            paths = []
    if not paths:
        return {"found": False, "files": [], "count": 0, "selected": [],
                "message": "轨迹目录暂无 .json 文件，请去绘制页画一条并保存"}
    selected = track_tags.selected(school_code, ra_name)
    # 勾选里可能残留"已经被删掉/改名"的轨迹名：以前原样返回，界面就显示
    # 「已勾 4 条」而目录里只剩 1 条。这里按目录实际文件剔一遍，变了就写回。
    existing = {Path(p).stem.casefold() for p in paths}
    kept = [n for n in selected if str(n).casefold() in existing]
    if len(kept) != len(selected):
        dropped = [n for n in selected if str(n).casefold() not in existing]
        try:
            track_tags.set_selected(school_code, ra_name, kept, tracks_dir)
        except (OSError, ValueError):
            pass
        _log.info("[/track/query] %s/%s 勾选里有 %d 条已不存在，已剔除：%s",
                  school_code, ra_name, len(dropped), "、".join(map(str, dropped)))
        selected = kept
    if file:
        matches = [p for p in paths if Path(p).stem.casefold() == file.casefold()]
        if not matches:
            raise AppError(f"轨迹文件 {file}.json 不存在")
        path = matches[0]
    else:
        # 全局池允许手动跨场地勾选；但默认不要总是取排序第一条（北操场），
        # 优先用当前跑区已勾选的第一条，其次找同名场地文件，最后才留空。
        picked = [p for p in paths if Path(p).stem in selected]
        path = picked[0] if picked else None
        if path is None:
            area_key = track_gen.shared_area_name(ra_name).strip().casefold()
            if area_key:
                for candidate in paths:
                    stem = Path(candidate).stem.casefold()
                    if stem == area_key or stem.startswith(area_key + "__"):
                        path = candidate
                        break
    points = []
    if path is not None:
        try:
            points = json.loads(Path(path).read_text(encoding="utf-8"))
        except Exception:
            points = []
    files = [Path(p).stem for p in paths]
    return {
        "found": True,
        "path": str(path) if path is not None else "",
        "file": Path(path).stem if path is not None else "",
        "files": files,
        "count": len(files),
        "selected": selected,
        "points": points,
        "message": f"轨迹目录共 {len(files)} 条轨迹，按文件名区分",
    }


async def track_select(school_code: str, ra_name: str, files: Any = None) -> dict[str, Any]:
    """保存**某个跑区**的轨迹勾选：这个跑区以后只在勾的这几条里随机。

    勾选按跑区分开记，北操场勾的不会带到南操场；空数组=该跑区退回整个目录。
    """
    school_code = _check_path_part("school_code", school_code)
    ra_name = _check_path_part("ra_name", ra_name)
    if files is None:
        files = []
    if not isinstance(files, (list, tuple)):
        raise AppError("files 必须是数组")
    tracks_dir = ROOT / "data" / "tracks" / school_code
    chosen = track_tags.set_selected(school_code, ra_name, [str(f) for f in files], tracks_dir)
    return {"school_code": school_code, "ra_name": ra_name, "selected": chosen,
            "pool": track_tags.pool(tracks_dir)}


