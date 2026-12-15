import hashlib
import json
import math
import os
import random
import time
from bisect import bisect_left
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Sequence, Tuple, TypedDict

from geographiclib.geodesic import Geodesic

GPSPoint = Tuple[float, float]
RouteMode = Literal["auto", "loop", "out_and_back"]


class TrackPoint(TypedDict):
    longitude: float
    latitude: float
    run_mileage_m: float
    run_time: int
    run_step: int
    pace: float
    ts: str


class CardPoint(TypedDict):
    isFence: str
    isMock: bool
    point: str
    runMileage: float
    runStatus: str
    runStep: int
    runTime: int
    speed: str
    ts: str


class RunSplitPayload(TypedDict):
    StepNumber: int
    a: int
    b: Optional[Any]
    c: Optional[Any]
    cardPointList: List[CardPoint]
    crsRunRecordId: str
    mileage: float
    orientationNum: int
    runSteps: float
    schoolId: str
    simulateNum: int
    speeds: float
    strides: float
    times: int
    userName: str



# 本部分参数不理解的话慎改
DEFAULT_CHUNK_SIZE: int = 61
DEFAULT_POINT_INTERVAL_S: int = 2
DEFAULT_TRACKS_DIR: str = str(Path(__file__).resolve().parent / "data" / "tracks")
DEFAULT_ROUTE_MODE: RouteMode = "auto"
VALID_ROUTE_MODES = {"auto", "loop", "out_and_back"}
# 出厂默认跑姿：对齐本校学生"正常跑完 2 km"的实测值（配速 7.4 左右、步频 137 左右、
# 步幅 0.98 米）。以前是 5.25~6.83 / 164~176，比真人快一大截，容易被历史成绩或体测基线比出来。
DEFAULT_PACE_RANGE_MIN_PER_KM: Tuple[float, float] = (6.8, 8.2)
DEFAULT_CADENCE_RANGE_SPM: Tuple[float, float] = (132.0, 150.0)
DEFAULT_STRIDE_RANGE: Tuple[float, float] = (0.92, 1.02)
MAX_TRACK_CLOSURE_GAP_M: float = 5.0
MIN_CLOSURE_SEGMENT_M: float = 0.5
WGS84_GEODESIC = Geodesic.WGS84
GPS_SOLVER_TOLERANCE_M: float = 1e-8
GPS_SOLVER_FAST_ITERATIONS: int = 12
GPS_SOLVER_FALLBACK_ITERATIONS: int = 32
PLAN_MIN_SPEED_FACTOR: float = 0.45   # 规划时允许比区间下限还慢多少倍（忽快忽慢要留空间）
PLAN_MAX_SPEED_FACTOR: float = 1.55   # 允许比区间上限快多少倍（留给"跑一段走一段"的加速余量）

# 每圈掉速的累计形状：第几圈已经消耗掉"每圈掉速幅度"的多少倍。
# 真人不是每圈平均掉一点：第 1 圈还轻松，第 2、3 圈最沉，第 4 圈之后身体适应了，
# 速度反而不怎么再掉。旧版是 1 - n*drift 的直线，圈速差永远一样大，看着就假。
LAP_DEPLETION_SHAPE: Tuple[float, ...] = (0.0, 0.55, 1.00, 1.15, 1.22, 1.26)
LAP_DEPLETION_SATURATION: float = 1.30          # 超过表长之后最多掉这么多倍
LAP_SPEED_BIAS_MAX: float = 0.8                 # 每圈独立的随机偏差（×每圈掉速幅度）
FATIGUE_FULL_AT: float = 0.92                   # 全程掉速在 92% 里程处完全体现，之后交给末段冲刺
METERS_PER_DEG_LAT: float = 111_320.0   # 把"米"换算成经纬度用的近似值


class RunStyle(TypedDict, total=False):
    """拟真风格：让一次跑步更像真人跑出来的样子。

    全部可选，缺省用 DEFAULT_STYLE；界面「设置 → 跑步参数」里改的就是这几个数。
    """

    lap_drift_pct: float       # 每圈掉速（%），累计形状见 LAP_DEPLETION_SHAPE（第 2、3 圈最沉）
    speed_jitter_pct: float    # 每点速度随机浮动（%），随机游走 + 逐点噪声
    fatigue_dip_pct: float     # 全程掉速（%）：从起跑到 92% 里程累计慢这么多（正分割）
    finish_kick_pct: float     # 末段冲刺（%），最后 15% 里程内线性加上
    path_shift_m: float        # 每圈整体偏移量（米），GPS 同一圈不可能完全重合
    path_wobble_m: float       # 圈内左右摆动幅度（米），走线不会贴着同一条线
    point_noise_pct: float     # 逐点"上报速度"抖动（%）：真机 GPS 每 2 秒的速度都在抖
    glitch_pct: float          # 逐点尖峰概率（%）：偶发的多路径/漂移，App 上就是那几根竖线


DEFAULT_STYLE: Dict[str, float] = {
    # 照真机那条拟合：起跑快（约 1.35 倍均值），一路往下，末段约 0.65 倍；中间两三次短暂提速，
    # 0.9~1.1 km 掉一段（走），整体是"越来越慢"，不会出现"中间比开头还快"。
    "lap_drift_pct": 0.5,
    "speed_jitter_pct": 5.0,
    "cadence_swing_pct": 8.0,     # 步频自身的慢变起伏（不跟着速度走的那部分）
    "fatigue_dip_pct": 55.0,
    "finish_kick_pct": 0.0,
    # 圈的走线差异：正常人在同一条道里跑，两圈之间差不到一两米。
    # 之前给到 3 米偏移 + 2.5 米摆动，叠起来像五个人各跑各的，一眼假。
    # 2026-12 定档：整场横向 2.2 米 + 摆动 1.6 米（沿法向），相当于"在这 1~3 条道里来回换"，
    # 和真人一致；定位噪声 0.9 米，只负责让线不那么光滑。
    "path_shift_m": 2.2,
    "path_wobble_m": 1.6,
    "gps_noise_m": 0.90,
    # 这两个是"上报曲线的手感"：真人那条 2 km 曲线中位 10.1、均值 8.0、偶尔飙到 22 km/h，
    # 靠的就是逐点抖动 + 尖峰；不设这两项，我们画出来就是一条太干净的曲线
    "point_noise_pct": 7.0,
    "walk_chance_pct": 90.0,      # 2 km 里"走一段"的概率（真机那条就有一段走）
    "glitch_pct": 1.2,
    "narrow_limit_enabled": 0.0,   # 窄口自动限宽开关：0=关闭（保持原轨迹效果），1=开启
    "narrow_min_gap_m": 2.4,        # 触发限宽的局部净宽阈值，仅开启时生效
    "narrow_margin_m": 0.45,        # 两侧预留安全边距，避免贴到原轨迹另一侧
}

MAX_LATERAL_DEVIATION_M: float = 12.0   # 没有围栏时的兜底：离原轨迹最远这么多米
# 单个采样段（2 秒）能出现的最大瞬时速度：真机偶尔也有几根 20~30 km/h 的毛刺，
# 但超过这个值就属于"一看就不对"。逐点尖峰和体检都按它收口。
MAX_SEGMENT_SPEED_MS: float = 9.0
EDGE_ZERO_FRACTION: float = 0.03          # 每圈首尾只留 3% 的过渡带（约 12 米）收回到锚点
LAP_ANCHOR_STEP_M: float = 0.6            # 每圈过线位置的随机漂移（米），圈与圈不再踩同一点

# 每项允许的范围：超出就夹到边界，而不是直接报错，免得界面一个手滑就提交失败
STYLE_BOUNDS: Dict[str, Tuple[float, float]] = {
    "lap_drift_pct": (0.0, 5.0),
    "speed_jitter_pct": (0.0, 16.0),
    "cadence_swing_pct": (0.0, 15.0),
    "fatigue_dip_pct": (0.0, 120.0),
    "finish_kick_pct": (0.0, 20.0),
    "path_shift_m": (0.0, 10.0),
    "path_wobble_m": (0.0, 10.0),
    "gps_noise_m": (0.0, 6.0),
    "point_noise_pct": (0.0, 20.0),
    "walk_chance_pct": (0.0, 100.0),
    "glitch_pct": (0.0, 6.0),
    "narrow_limit_enabled": (0.0, 1.0),
    "narrow_min_gap_m": (0.5, 12.0),
    "narrow_margin_m": (0.0, 3.0),
}


def normalize_style(style: Optional[Dict[str, Any]] = None) -> Dict[str, float]:
    """把界面/接口传来的风格参数收敛成一份可用的字典：缺的用默认，越界夹回去。"""
    out = dict(DEFAULT_STYLE)
    if not style:
        return out
    if not isinstance(style, dict):
        raise TypeError("style 必须是字典")
    for key, (low, high) in STYLE_BOUNDS.items():
        raw = style.get(key)
        if raw is None or raw == "":
            continue
        try:
            value = float(raw)
        except (TypeError, ValueError):
            raise ValueError(f"style.{key} 必须是数字")
        if not math.isfinite(value):
            raise ValueError(f"style.{key} 必须是有限数字")
        out[key] = clamp(value, low, high)
    return out


def validate_range_tuple(
    name: str,
    value: Tuple[float, float],
) -> None:
    if not isinstance(value, tuple) or len(value) != 2:
        raise TypeError(f"{name} 必须为长度为 2 的 tuple")
    low, high = value
    if (
        isinstance(low, bool)
        or isinstance(high, bool)
        or not isinstance(low, (int, float))
        or not isinstance(high, (int, float))
    ):
        raise TypeError(f"{name} 的两个值必须为数字")
    if not math.isfinite(low) or not math.isfinite(high):
        raise ValueError(f"{name} 的值必须为有限数字")
    if low <= 0 or high <= 0:
        raise ValueError(f"{name} 的值必须大于 0")
    if low > high:
        raise ValueError(f"{name} 必须满足下限 <= 上限")


def validate_generate_run_data_params(
    target_distance: int,
    record_id: str,
    user: str,
    ra_name: str,
    school_id: str,
    chunk_size: int,
    point_interval_s: int,
    json_dir: str,
    cadence_range_spm: Tuple[float, float],
    pace_range_min_per_km: Tuple[float, float],
    random_seed: Optional[int],
    start_epoch_s: Optional[int],
    route_mode: RouteMode,
) -> None:
    if isinstance(target_distance, bool) or not isinstance(target_distance, int):
        raise TypeError("target_distance 必须为 int")
    if target_distance <= 0:
        raise ValueError("target_distance 必须大于 0")

    if not isinstance(record_id, str) or not record_id.strip():
        raise ValueError("record_id 不能为空字符串")

    if not isinstance(user, str) or not user.strip():
        raise ValueError("user 不能为空字符串")

    if not isinstance(ra_name, str) or not ra_name.strip():
        raise ValueError("ra_name 不能为空字符串")

    if not isinstance(school_id, str) or not school_id.strip():
        raise ValueError("school_id 不能为空字符串")

    if isinstance(chunk_size, bool) or not isinstance(chunk_size, int) or chunk_size <= 0:
        raise ValueError("chunk_size 必须为正整数")

    if isinstance(point_interval_s, bool) or not isinstance(point_interval_s, int):
        raise TypeError("point_interval_s 必须为 int")
    if point_interval_s != DEFAULT_POINT_INTERVAL_S:
        raise ValueError(
            f"软件固定每 {DEFAULT_POINT_INTERVAL_S} 秒取点，"
            f"point_interval_s 必须为 {DEFAULT_POINT_INTERVAL_S}"
        )

    if not isinstance(json_dir, str) or not json_dir.strip():
        raise ValueError("json_dir 不能为空字符串")

    validate_range_tuple("cadence_range_spm", cadence_range_spm)
    validate_range_tuple("pace_range_min_per_km", pace_range_min_per_km)

    if random_seed is not None and (
        isinstance(random_seed, bool) or not isinstance(random_seed, int)
    ):
        raise TypeError("random_seed 必须为 int 或 None")

    if start_epoch_s is not None and (
        isinstance(start_epoch_s, bool) or not isinstance(start_epoch_s, int)
    ):
        raise TypeError("start_epoch_s 必须为 int 或 None")

    if not isinstance(route_mode, str) or route_mode not in VALID_ROUTE_MODES:
        raise ValueError(
            f"route_mode 必须是以下值之一: {sorted(VALID_ROUTE_MODES)}"
        )




def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def compute_pace_min_per_km(distance_m: float, duration_s: float) -> float:
    if distance_m <= 0 or duration_s <= 0:
        return 0.0
    return (duration_s / 60.0) / (distance_m / 1000.0)


def _variant_int(key: str) -> int:
    """把账号标识（学校:学号）稳定地映射成一个整数。

    不用 Python 内置 hash()：它带随机盐，同一个人重启进程会变。
    用 blake2s 保证同账号每次拿到稳定的车道；起点改由每次运行单独随机。
    """
    if not key:
        return 0
    return int.from_bytes(
        hashlib.blake2s(key.encode("utf-8"), digest_size=8).digest(),
        "big",
    )


def rotate_closed_route(points: Sequence[GPSPoint], offset: int) -> List[GPSPoint]:
    """把一个闭合轨迹旋转到指定起点（最后一点仍与起点重合）。

    用来让每次跑步从跑道上的不同位置出发：起点不同，整条上报轨迹的
    经纬度序列就不同，不会几个人都从同一个点开始。
    """
    pts = list(points)
    if len(pts) < 3:
        return pts
    closed = pts[0] == pts[-1]
    core = pts[:-1] if closed else pts
    if len(core) < 2:
        return pts
    offset %= len(core)
    rotated = core[offset:] + core[:offset]
    if closed:
        rotated.append(rotated[0])
    return rotated


def pick_tracks_by_names(paths: List[str], wanted: Any, ra_name: str) -> List[str]:
    """按界面勾选的一组轨迹名挑出对应文件（不带 .json 也能匹配）。

    一个跑区（南操场/北操场）可以存多条轨迹，界面里勾哪几条，本次就在这几条里
    随机抽；名字对不上时报错并列出该跑区实际可选的轨迹，而不是悄悄换成别的跑区。
    """
    if isinstance(wanted, str):
        names = [wanted]
    else:
        names = [str(n or "") for n in (wanted or [])]
    names = [n.strip() for n in names if n.strip()]
    if not names:
        return list(paths)
    by_stem = {Path(p).stem.casefold(): p for p in paths}
    picked: List[str] = []
    missing: List[str] = []
    for name in names:
        key = Path(name).stem.casefold()
        path = by_stem.get(key)
        if path is None:
            missing.append(name)
        elif path not in picked:
            picked.append(path)
    if missing:
        avail = "、".join(Path(p).stem for p in paths) or "无"
        raise ValueError(f"跑区「{ra_name}」没有这些轨迹：{'、'.join(missing)}，可选：{avail}")
    return picked


def shared_area_name(ra_name: str) -> str:
    """只按场地共享轨迹：去掉年级/性别前缀，保留南操场/北操场等场地名。"""
    name = str(ra_name or "").strip()
    for prefix in (
        "大一女生跑", "大一男生跑", "大二女生跑", "大二男生跑",
        "大三女生跑", "大三男生跑", "大四女生跑", "大四男生跑",
    ):
        if name.startswith(prefix):
            name = name[len(prefix):]
            break
    return name.lstrip("-—_ ：: ").strip() or str(ra_name or "").strip()


def _track_file_matches_area(file_name: str, ra_name: str) -> bool:
    """按共享场地名匹配轨迹文件；同一场地的多条轨迹全部保留。"""
    raw_stem = Path(file_name).stem.strip()
    stem = shared_area_name(raw_stem).strip().casefold()
    area = shared_area_name(ra_name).strip().casefold()
    if not stem or not area:
        return False
    return stem == area or stem.startswith(area + "__")


def list_all_json_files(json_dir: str) -> List[str]:
    """轨迹目录下全部 .json 文件（不按跑区名筛选，名字就是唯一标识）。"""
    if not os.path.isdir(json_dir):
        raise FileNotFoundError(f"轨迹目录不存在: {json_dir}，请为该学校配置轨迹文件")
    files = sorted(
        (
            f for f in os.listdir(json_dir)
            if f.casefold().endswith(".json")
            and os.path.isfile(os.path.join(json_dir, f))
        ),
        key=str.casefold,
    )
    if not files:
        raise FileNotFoundError(f"轨迹目录为空: {json_dir}")
    return [os.path.join(json_dir, f) for f in files]


def choose_json_files_by_ra_name(ra_name: str, json_dir: str, strict: bool = False) -> List[str]:
    """整个轨迹目录都算候选：目录里每个 .json 都是一条轨迹，不按跑区名筛选。

    用哪几条由界面勾选（``track_tags``）决定，没勾选就是无可用轨迹。
    ra_name / strict 只为兼容旧调用点保留。
    """
    return list_all_json_files(json_dir)


def load_track_points_from_json(json_path: str) -> List[GPSPoint]:
    if not os.path.exists(json_path):
        raise FileNotFoundError(f"轨迹文件不存在: {json_path}")
    with open(json_path, "r", encoding="utf-8") as f:
        raw = json.load(f)
    if not isinstance(raw, list):
        raise ValueError(f"轨迹文件顶层必须为 list: {json_path}")
    if len(raw) < 2:
        raise ValueError(f"轨迹点数量不足: {json_path}")
    points: List[GPSPoint] = []
    for idx, item in enumerate(raw):
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            raise ValueError(f"第 {idx} 个轨迹点格式错误: {item}")
        lon = float(item[0])
        lat = float(item[1])
        if not math.isfinite(lon) or not math.isfinite(lat):
            raise ValueError(f"第 {idx} 个点包含非有限坐标: {item}")
        if not (-180.0 <= lon <= 180.0):
            raise ValueError(f"第 {idx} 个点经度超范围: {lon}")
        if not (-90.0 <= lat <= 90.0):
            raise ValueError(f"第 {idx} 个点纬度超范围: {lat}")
        point = (lon, lat)
        if points and point == points[-1]:
            continue
        points.append(point)

    if len(points) < 2:
        raise ValueError(f"轨迹有效点数量不足: {json_path}")

    return points


def geodesic_distance_m(point1: GPSPoint, point2: GPSPoint) -> float:
    result = WGS84_GEODESIC.Inverse(
        point1[1],
        point1[0],
        point2[1],
        point2[0],
        Geodesic.DISTANCE,
    )
    distance = float(result["s12"])
    if not math.isfinite(distance) or distance < 0:
        raise ValueError(f"无法计算有效测地距离: {point1} -> {point2}")
    return distance


def ensure_closed_loop(
    points: Sequence[GPSPoint],
    max_closure_gap_m: float = MAX_TRACK_CLOSURE_GAP_M,
) -> List[GPSPoint]:
    if len(points) < 3:
        raise ValueError("闭环轨迹至少需要 3 个有效点")

    closed_points = list(points)
    closure_gap_m = geodesic_distance_m(closed_points[-1], closed_points[0])
    if closure_gap_m > max_closure_gap_m:
        raise ValueError(
            f"轨迹未闭合，首尾相距 {closure_gap_m:.2f} 米，"
            f"超过允许值 {max_closure_gap_m:.2f} 米"
        )

    if closure_gap_m > 0:
        closed_points.append(closed_points[0])
    else:
        closed_points[-1] = closed_points[0]

    while (
        len(closed_points) >= 4
        and geodesic_distance_m(closed_points[-2], closed_points[0])
        < MIN_CLOSURE_SEGMENT_M
    ):
        del closed_points[-2]

    return closed_points


def prepare_open_route(points: Sequence[GPSPoint]) -> List[GPSPoint]:
    # 开发路段
    forward_points: List[GPSPoint] = []
    for point in points:
        if not forward_points or point != forward_points[-1]:
            forward_points.append(point)
    if (
        len(forward_points) >= 3
        and forward_points[-1] == forward_points[0]
    ):
        forward_points.pop()
    if len(forward_points) < 2:
        raise ValueError("开放路线至少需要 2 个不同坐标点")
    forward_length_m = sum(
        geodesic_distance_m(forward_points[i - 1], forward_points[i])
        for i in range(1, len(forward_points))
    )
    if forward_length_m <= 0:
        raise ValueError("开放路线长度必须大于 0")

    return forward_points


def prepare_route_points(
    points: Sequence[GPSPoint],
    route_mode: RouteMode = DEFAULT_ROUTE_MODE,
) -> Tuple[List[GPSPoint], RouteMode]:
    if not isinstance(route_mode, str) or route_mode not in VALID_ROUTE_MODES:
        raise ValueError(
            f"route_mode 必须是以下值之一: {sorted(VALID_ROUTE_MODES)}"
        )
    if len(points) < 2:
        raise ValueError("路线至少需要 2 个有效点")

    closure_gap_m = geodesic_distance_m(points[-1], points[0])
    resolved_mode: RouteMode
    if route_mode == "auto":
        resolved_mode = (
            "loop"
            if len(points) >= 3
            and closure_gap_m <= MAX_TRACK_CLOSURE_GAP_M
            else "out_and_back"
        )
    else:
        resolved_mode = route_mode

    if resolved_mode == "loop":
        return ensure_closed_loop(points), resolved_mode

    return prepare_open_route(points), resolved_mode


def build_cumulative_distances(points: Sequence[GPSPoint]) -> List[float]:
    if len(points) < 2:
        raise ValueError("points 数量不足")

    cumulative: List[float] = [0.0]
    total = 0.0
    for i in range(1, len(points)):
        d = geodesic_distance_m(points[i - 1], points[i])
        total += d
        cumulative.append(total)

    if total <= 0:
        raise ValueError("轨迹总长度必须大于 0")

    return cumulative


def interpolate_point_along_polyline(
    points: Sequence[GPSPoint],
    cumulative_distances: Sequence[float],
    target_distance_m: float,
) -> GPSPoint:
    if not points or not cumulative_distances:
        raise ValueError("points 或 cumulative_distances 不能为空")
    if len(points) != len(cumulative_distances):
        raise ValueError("points 与 cumulative_distances 长度不一致")

    total_length = cumulative_distances[-1]
    if total_length <= 0:
        return points[0]

    target = clamp(target_distance_m, 0.0, total_length)

    right_index = bisect_left(cumulative_distances, target)
    if right_index <= 0:
        return points[0]
    if right_index >= len(points):
        return points[-1]

    left_index = right_index - 1
    left_d = cumulative_distances[left_index]
    right_d = cumulative_distances[right_index]
    p1 = points[left_index]
    p2 = points[right_index]
    seg_len = max(right_d - left_d, 1e-9)
    ratio = (target - left_d) / seg_len

    lon = p1[0] + (p2[0] - p1[0]) * ratio
    lat = p1[1] + (p2[1] - p1[1]) * ratio
    return (lon, lat)


def advance_on_continuous_route_by_gps_distance(
    points: Sequence[GPSPoint],
    cumulative_distances: Sequence[float],
    current_route_distance_m: float,
    target_gps_distance_m: float,
) -> Tuple[float, GPSPoint, float]:
    if (
        not math.isfinite(target_gps_distance_m)
        or target_gps_distance_m <= 0
    ):
        raise ValueError("target_gps_distance_m 必须为有限正数")
    if not math.isfinite(current_route_distance_m):
        raise ValueError("current_route_distance_m 必须为有限数值")
    if len(points) != len(cumulative_distances) or len(points) < 2:
        raise ValueError("连续路线点与累计距离数量不一致或不足")

    total_length_m = cumulative_distances[-1]
    if total_length_m <= 0:
        raise ValueError("连续路线总长度必须大于 0")
    if not 0.0 <= current_route_distance_m < total_length_m:
        raise ValueError("current_route_distance_m 超出连续路线范围")

    start_point = interpolate_point_along_polyline(
        points,
        cumulative_distances,
        current_route_distance_m,
    )
    available_advance_m = total_length_m - current_route_distance_m
            # 弧长恒≥直线距离，arc<target 区间无解；平滑轨迹通常再探 1~2 步
    probe_step_m = max(target_gps_distance_m * 0.02, 0.05)
    low_advance_m = 0.0
    low_distance_m = 0.0
    high_advance_m = min(target_gps_distance_m, available_advance_m)
    high_point: GPSPoint
    high_distance_m: float

    while True:
        high_point = interpolate_point_along_polyline(
            points,
            cumulative_distances,
            current_route_distance_m + high_advance_m,
        )
        high_distance_m = geodesic_distance_m(start_point, high_point)
        if high_distance_m >= target_gps_distance_m:
            break
        if math.isclose(
            high_advance_m,
            available_advance_m,
            rel_tol=0.0,
            abs_tol=1e-12,
        ):
            raise ValueError(
                "连续路线剩余长度不足，无法生成目标 GPS 采样距离"
            )
        low_advance_m = high_advance_m
        low_distance_m = high_distance_m
        high_advance_m = min(
            high_advance_m + probe_step_m,
            available_advance_m,
        )

    if abs(high_distance_m - target_gps_distance_m) <= GPS_SOLVER_TOLERANCE_M:
        return (
            current_route_distance_m + high_advance_m,
            high_point,
            high_distance_m,
        )

    for _ in range(GPS_SOLVER_FAST_ITERATIONS):
        distance_span_m = high_distance_m - low_distance_m
        if distance_span_m <= 0:
            fraction = 0.5
        else:
            fraction = (
                (target_gps_distance_m - low_distance_m)
                / distance_span_m
            )
        fraction = clamp(fraction, 0.1, 0.9)
        middle_advance_m = low_advance_m + (
            high_advance_m - low_advance_m
        ) * fraction
        middle_point = interpolate_point_along_polyline(
            points,
            cumulative_distances,
            current_route_distance_m + middle_advance_m,
        )
        middle_distance_m = geodesic_distance_m(start_point, middle_point)
        if (
            abs(middle_distance_m - target_gps_distance_m)
            <= GPS_SOLVER_TOLERANCE_M
        ):
            return (
                current_route_distance_m + middle_advance_m,
                middle_point,
                middle_distance_m,
            )
        if middle_distance_m < target_gps_distance_m:
            low_advance_m = middle_advance_m
            low_distance_m = middle_distance_m
        else:
            high_advance_m = middle_advance_m
            high_point = middle_point
            high_distance_m = middle_distance_m

    for _ in range(GPS_SOLVER_FALLBACK_ITERATIONS):
        middle_advance_m = (low_advance_m + high_advance_m) / 2.0
        middle_point = interpolate_point_along_polyline(
            points,
            cumulative_distances,
            current_route_distance_m + middle_advance_m,
        )
        middle_distance_m = geodesic_distance_m(start_point, middle_point)
        if (
            abs(middle_distance_m - target_gps_distance_m)
            <= GPS_SOLVER_TOLERANCE_M
        ):
            return (
                current_route_distance_m + middle_advance_m,
                middle_point,
                middle_distance_m,
            )
        if middle_distance_m < target_gps_distance_m:
            low_advance_m = middle_advance_m
            low_distance_m = middle_distance_m
        else:
            high_advance_m = middle_advance_m
            high_point = middle_point
            high_distance_m = middle_distance_m

    if (
        abs(high_distance_m - target_gps_distance_m)
        > GPS_SOLVER_TOLERANCE_M
    ):
        raise RuntimeError(
            "连续路线 GPS 采样距离求解未达到精度要求: "
            f"{high_distance_m:.9f}/{target_gps_distance_m:.9f} 米"
        )
    return (
        current_route_distance_m + high_advance_m,
        high_point,
        high_distance_m,
    )


def advance_on_out_and_back_route(
    points: Sequence[GPSPoint],
    cumulative_distances: Sequence[float],
    current_phase_m: float,
    travel_distance_m: float,
) -> Tuple[float, GPSPoint, float]:
    if not math.isfinite(travel_distance_m) or travel_distance_m <= 0:
        raise ValueError("travel_distance_m 必须为有限正数")
    if not math.isfinite(current_phase_m):
        raise ValueError("current_phase_m 必须为有限数值")

    route_length_m = cumulative_distances[-1]
    if route_length_m <= 0:
        raise ValueError("开放路线长度必须大于 0")

    cycle_length_m = route_length_m * 2.0
    current_phase_m %= cycle_length_m
    current_route_position_m = (
        current_phase_m
        if current_phase_m <= route_length_m
        else cycle_length_m - current_phase_m
    )
    current_point = interpolate_point_along_polyline(
        points,
        cumulative_distances,
        current_route_position_m,
    )

    next_phase_m = (current_phase_m + travel_distance_m) % cycle_length_m
    next_route_position_m = (
        next_phase_m
        if next_phase_m <= route_length_m
        else cycle_length_m - next_phase_m
    )
    next_point = interpolate_point_along_polyline(
        points,
        cumulative_distances,
        next_route_position_m,
    )
    gps_displacement_m = geodesic_distance_m(current_point, next_point)
    if gps_displacement_m > travel_distance_m + 1e-4:
        raise RuntimeError(
            "开放路线 GPS 位移不能大于实际运动距离: "
            f"{gps_displacement_m:.9f}/{travel_distance_m:.9f} 米"
        )

    return next_phase_m, next_point, gps_displacement_m


def parse_fence(fence: Any) -> List[GPSPoint]:
    """平台下发的围栏串（"lng,lat|lng,lat|..."）→ 多边形；认不出来就给空列表。

    拿不到围栏时只按"离原轨迹不超过 MAX_LATERAL_DEVIATION_M"兜底，
    拿到围栏就按围栏裁剪，保证跑出来的点都落在跑区里面。
    """
    if isinstance(fence, (list, tuple)):
        items = list(fence)
    else:
        items = [p for p in str(fence or "").split("|") if str(p).strip()]
    points: List[GPSPoint] = []
    for item in items:
        if isinstance(item, (list, tuple)) and len(item) == 2:
            raw_lon, raw_lat = item
        else:
            parts = str(item).split(",")
            if len(parts) != 2:
                continue
            raw_lon, raw_lat = parts
        try:
            lon, lat = float(raw_lon), float(raw_lat)
        except (TypeError, ValueError):
            continue
        if math.isfinite(lon) and math.isfinite(lat) and -180 <= lon <= 180 and -90 <= lat <= 90:
            points.append((lon, lat))
    return points if len(points) >= 3 else []


def point_in_polygon(point: GPSPoint, polygon: Sequence[GPSPoint]) -> bool:
    """射线法判断点是否在多边形内（校园尺度下用经纬度直接算足够准）。"""
    x, y = point
    inside = False
    count = len(polygon)
    for idx in range(count):
        x1, y1 = polygon[idx]
        x2, y2 = polygon[(idx + 1) % count]
        if (y1 > y) != (y2 > y):
            cross_x = (x2 - x1) * (y - y1) / (y2 - y1) + x1
            if x < cross_x:
                inside = not inside
    return inside


def _local_xy(point: GPSPoint, lat0: float) -> Tuple[float, float]:
    """经纬度 → 以 lat0 为基准的局部平面（米），只用来量几十米内的距离。"""
    cos_lat = max(0.2, math.cos(math.radians(lat0)))
    return (point[0] * METERS_PER_DEG_LAT * cos_lat, point[1] * METERS_PER_DEG_LAT)


def _point_to_segment_m(p: Tuple[float, float], a: Tuple[float, float],
                        b: Tuple[float, float]) -> float:
    ax, ay = a
    bx, by = b
    px, py = p
    dx, dy = bx - ax, by - ay
    if dx == 0 and dy == 0:
        return math.hypot(px - ax, py - ay)
    t = ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy)
    t = max(0.0, min(1.0, t))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def max_deviation_m(points: Sequence[GPSPoint], base: Sequence[GPSPoint], lat0: float) -> float:
    """这圈走线离原轨迹最远多少米。"""
    if len(base) < 2:
        return 0.0
    base_xy = [_local_xy(p, lat0) for p in base]
    worst = 0.0
    for point in points:
        px, py = _local_xy(point, lat0)
        best = min(
            _point_to_segment_m((px, py), base_xy[i], base_xy[i + 1])
            for i in range(len(base_xy) - 1)
        )
        if best > worst:
            worst = best
            if worst > MAX_LATERAL_DEVIATION_M * 4:   # 明显已经离谱，不用再算了
                break
    return worst


def shrink_to_fit(base: Sequence[GPSPoint], varied: Sequence[GPSPoint],
                  fence: Sequence[GPSPoint], lat0: float,
                  max_dev: float = MAX_LATERAL_DEVIATION_M) -> List[GPSPoint]:
    """把扰动按比例往回收：既不超过 max_dev 米，也不越出围栏。

    只缩放"偏离量"、不动原轨迹，所以圈还是那个操场圈，只是走线收敛一点；
    首尾仍严格重合（闭环不受影响）。
    """
    if len(varied) < 3 or len(base) != len(varied):
        return list(varied)

    anchor = varied[0]     # 首尾是相邻圈共用的锚点，绝不能缩放，否则接不上下一圈
    # 只有闭合轨迹才把末点钉回首点。折返/开放路线钉了会得到一条"横穿全场"的直线。
    closed = len(base) > 1 and base[0] == base[-1]

    def scaled(s: float) -> List[GPSPoint]:
        pts = [(b[0] + (v[0] - b[0]) * s, b[1] + (v[1] - b[1]) * s)
               for b, v in zip(base, varied)]
        if pts:
            pts[0] = anchor
            if closed:
                pts[-1] = anchor
        return pts

    def acceptable(pts: Sequence[GPSPoint]) -> bool:
        if max_dev > 0 and max_deviation_m(pts, base, lat0) > max_dev + 1e-6:
            return False
        if fence and any(not point_in_polygon(p, fence) for p in pts[:-1]):
            return False
        return True

    if acceptable(varied):
        return list(varied)
    low, high = 0.0, 1.0
    for _ in range(12):
        mid = (low + high) / 2.0
        if acceptable(scaled(mid)):
            low = mid
        else:
            high = mid
    return scaled(low)


def route_normals(points: Sequence[GPSPoint], closed: bool = True) -> List[GPSPoint]:
    """每个点的"左法向"单位向量，已换算成经纬度增量。

    用法：`(lon + n_lon*d, lat + n_lat*d)` 就等于沿法向挪 d 米。

    走线扰动**必须**沿法向做。之前是"朝固定的东/北方向平移经纬度"，那会把整条闭合
    跑道整体挪走：一边直道相对跑道偏内、对面直道相对跑道偏外，看上去就是
    "左段全挤在 1、2 道，右段全挤在 5、6 道"（本次修的就是这个问题）。
    沿法向以后，`+1.2 米` 永远表示"比你画的那条线往左 1.2 米"，整圈都在同一条道里。
    """
    n = len(points)
    if n < 2:
        return [(0.0, 0.0)] * n
    mean_lat = sum(lat for _, lat in points) / n
    cos_lat = max(0.2, math.cos(math.radians(mean_lat)))
    mx = METERS_PER_DEG_LAT * cos_lat
    my = METERS_PER_DEG_LAT
    xy = [(lon * mx, lat * my) for lon, lat in points]
    out: List[GPSPoint] = []
    for i in range(n):
        if closed:
            ax, ay = xy[(i - 1) % n]
            bx, by = xy[(i + 1) % n]
        else:
            ax, ay = xy[max(0, i - 1)]
            bx, by = xy[min(n - 1, i + 1)]
        tx, ty = bx - ax, by - ay
        length = math.hypot(tx, ty)
        if length <= 1e-9:
            out.append((0.0, 0.0))
            continue
        tx, ty = tx / length, ty / length
        out.append((-ty / mx, tx / my))          # 左法向 (-ty, tx) 换算成度
    return out


def make_route_field(style: Optional[Dict[str, Any]], rng: random.Random,
                     lap_length_m: float, lat0: float, scale: float = 1.0,
                     lane_m: float = 0.0) -> Dict[str, Any]:
    """整场共用的"走线场"，输出的是**沿法向的横向位移（米）**，不是经纬度平移。

    真人跑圈的样子：一圈里不会钉死在一条道上，会往里/往外偏一两条道再回来，
    平均下来还是绕着你在中间那条线跑；不是整场一路偏向一边就不再回来。

    所以这里是**几个不同波长的正弦叠加**（约 1 圈 / 2~3 圈 / 4~5 圈 + 一点点细碎摆动），
    再整体减掉"本次跑步区间内的平均值"，保证整场横向偏移均值≈0：

        单圈看 → 换道（±1~2 条道）；
        整场看 → 不会系统性偏在你画的那条线的某一侧。

    以前这里还有一个"圈梯子"（tanh 单调往上挪），那是**单向**的：第 3 圈之后整场就
    固定在偏一侧 1.5 米，图上看着就是"整条轨迹单边偏移"。这个成分已经删掉了。

    关键：位移是沿法向的，不是把经纬度朝某个方向平移——
    平移会让闭合跑道整体挪走，一边贴内道、对面贴外道，那才是最早那版"假"的来源。
    """
    style = normalize_style(style)
    # path_shift_m = 整场横向摆动的峰幅；path_wobble_m = 同一条线里的细碎摆动
    amp_total = float(style["path_shift_m"]) * scale
    fine_total = float(style["path_wobble_m"]) * scale * 0.25
    waves = []
    for ratio, share in ((rng.uniform(0.8, 1.2), 0.40),
                         (rng.uniform(2.0, 3.0), 0.35),
                         (rng.uniform(4.0, 5.5), 0.25)):
        waves.append({
            "lam": max(0.35 * lap_length_m, lap_length_m * ratio),
            "amp_m": amp_total * share * rng.uniform(0.75, 1.0),
            "ph": rng.uniform(0.0, math.pi * 2.0),
        })
    for ratio, share in ((0.13, 0.6), (0.07, 0.4)):
        waves.append({
            "lam": max(8.0, lap_length_m * ratio),
            "amp_m": fine_total * share * rng.uniform(0.7, 1.0),
            "ph": rng.uniform(0.0, math.pi * 2.0),
        })
    return {"waves": waves, "lat0": lat0, "scale": scale, "corner": None, "width": None,
            "lap_length": max(1.0, float(lap_length_m)),
            # 多账号同跑时的"车道"偏移（米，沿法向）；单账号为 0
            "lane_m": float(lane_m),
            # 由 fit_field_scale 按"本次要跑的里程"算出来填进来：整场均值对中
            "center_m": 0.0}


def wave_offset_m(field: Dict[str, Any], s_m: float) -> float:
    """只有正弦成分的横向位移（对中之前），fit_field_scale 用它算整场均值。"""
    d = 0.0
    for wave in field["waves"]:
        d += wave["amp_m"] * math.sin(2.0 * math.pi * s_m / wave["lam"] + wave["ph"])
    return d


def offset_lateral_m(field: Dict[str, Any], s_m: float) -> float:
    """累计里程 s 处的横向偏移（米；正数 = 走左法向）。

    = 多尺度正弦漂移 − 整场均值 + 账号车道。没有任何单调成分，
    所以整场平均横向偏移≈0，不会出现"整条轨迹单边偏移"。
    """
    d = wave_offset_m(field, s_m) - field.get("center_m", 0.0)
    d += field.get("lane_m", 0.0)
    # 窄口收幅：两侧没地方摆动时，把横向偏移压到允许范围内
    limit = sample_width_limit(field.get("width"), s_m)
    if limit < 900.0:
        d = max(-limit, min(limit, d))
    return d


def build_width_field(base: Sequence[GPSPoint], cumulative: Sequence[float],
                      style: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """给窄口构造“允许偏移宽度”：只有窄口自动限宽开启时才被调用。

    宽处不限制；窄处把横向偏移压到局部净宽的一半，避免多圈挤到同一点。
    首尾闭合位置不算窄口，避免把正常闭合误报成冲突。
    """
    cfg = normalize_style(style)
    min_gap = float(cfg.get("narrow_min_gap_m", 2.4))
    margin = float(cfg.get("narrow_margin_m", 0.45))
    pts = list(base[:-1]) if len(base) > 1 and base[0] == base[-1] else list(base)
    n = len(pts)
    if n < 8:
        return {"cum": list(cumulative), "limit": []}
    lat0 = sum(lat for _, lat in pts) / n
    cos_lat = max(0.2, math.cos(math.radians(lat0)))
    xy = [(lon * METERS_PER_DEG_LAT * cos_lat, lat * METERS_PER_DEG_LAT) for lon, lat in pts]

    def pt_seg(px, py, a, b):
        ax, ay = a; bx, by = b
        dx, dy = bx - ax, by - ay
        if dx == 0 and dy == 0:
            return math.hypot(px - ax, py - ay)
        u = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy)))
        return math.hypot(px - (ax + u * dx), py - (ay + u * dy))

    # 用累计里程排除相邻段，不能只按点序号排除：轨迹平滑重采样后，相邻点可能隔着 10 个序号。
    # 否则一条正常闭合跑道会被误认成“自己贴着自己”，整场限宽到接近 0。
    arc = list(cumulative)
    total = arc[-1] if arc else 0.0
    neighbor_radius_m = max(8.0, min_gap * 2.0)
    raw: List[float] = []
    for i in range(n):
        px, py = xy[i]
        best = 999.0
        for j in range(n):
            if abs(i - j) <= 1 or (i == 0 and j == n - 1) or (j == 0 and i == n - 1):
                continue
            mid_s = arc[j]
            near = abs(arc[i] - mid_s)
            if near > total / 2:
                near = total - near
            if near <= neighbor_radius_m:
                continue
            a, b = xy[j], xy[(j + 1) % n]
            d = pt_seg(px, py, a, b)
            if d < best:
                best = d
        raw.append(best)

    # 宽于阈值不限制；窄口最大偏移 = 两侧净宽的一半 - 安全边距；0 表示完全收回原轨迹。
    limits = []
    for gap in raw:
        if gap >= min_gap:
            limits.append(999.0)
        else:
            limits.append(max(0.0, gap * 0.5 - margin))
    return {"cum": list(cumulative), "limit": limits}


def fit_field_scale(base: Sequence[GPSPoint], cumulative: Sequence[float],
                    fence: Sequence[GPSPoint], laps: int,
                    style: Optional[Dict[str, Any]], rng: random.Random,
                    lane_m: float = 0.0, run_span_m: float = 0.0) -> Dict[str, Any]:
    """整场缩放走线场：横向偏移既不超过 12 米，也不越出围栏（所有圈同一比例，接点不受影响）。

    另外在这里做"整场对中"：按本次真的会跑的里程采样，把正弦漂移的平均值减掉，
    这样整场横向偏移均值≈0——不会出现"整条轨迹偏在你画的那条线某一侧"。
    """
    lap_length = cumulative[-1]
    lat0 = sum(lat for _, lat in base[:-1]) / max(1, len(base) - 1)
    points = list(base[:-1])
    normals = route_normals(points, closed=True)
    step = max(1, len(points) // 24)
    # 对中用"这次真的会跑多远"：传进来就用它，没传才退回按圈数估。
    # 以前这里用的是 laps（含 +3 圈缓冲），跟真实里程差着一大截，均值也就不为 0。
    run_span = float(run_span_m) if run_span_m > 0 else max(lap_length, lap_length * max(1, laps))

    def build(scale: float) -> Dict[str, Any]:
        field = make_route_field(style, random.Random(rng.getrandbits(32)),
                                 lap_length, lat0, scale, lane_m=lane_m)
        samples = 240
        field["center_m"] = sum(
            wave_offset_m(field, run_span * i / (samples - 1))
            for i in range(samples)
        ) / samples
        if normalize_style(style).get("narrow_limit_enabled", 0.0) >= 0.5:
            field["width"] = build_width_field(base, cumulative, style)
        return field

    for scale in (1.0, 0.9, 0.8, 0.7, 0.6, 0.5, 0.4, 0.3, 0.2, 0.1, 0.05):
        field = build(scale)
        ok = True
        for lap in range(max(1, laps)):
            for i in range(0, len(points), step):
                offset_m = offset_lateral_m(field, lap * lap_length + cumulative[i])
                if MAX_LATERAL_DEVIATION_M > 0 and abs(offset_m) > MAX_LATERAL_DEVIATION_M:
                    ok = False
                    break
                if fence:
                    n_lon, n_lat = normals[i]
                    lon, lat = points[i]
                    if not point_in_polygon(
                            (lon + n_lon * offset_m, lat + n_lat * offset_m), fence):
                        ok = False
                        break
            if not ok:
                break
        if ok:
            return field
    return build(0.05)


def _edge_envelope(t: float, edge: float = EDGE_ZERO_FRACTION) -> float:
    """只在每圈首尾极短一段里把扰动收回到锚点，中段保持满幅。

    原来用 sin^4(πt)，前 20% 的圈（约 85 米）扰动都不到 12%，看起来就是
    "每圈开头结尾都挤成一条线"。改成只留 3% 的过渡带（约 12 米），
    圈间差异一直保持到快过线为止。
    """
    if t <= 0.0 or t >= 1.0:
        return 0.0
    if t < edge:
        return 0.5 - 0.5 * math.cos(math.pi * t / edge)
    if t > 1.0 - edge:
        return 0.5 - 0.5 * math.cos(math.pi * (1.0 - t) / edge)
    return 1.0


SMOOTH_SPACING_M: float = 2.5        # 轨迹加密后的点间距（米）

def measure_recorded_style(rec: Dict[str, Any]) -> Dict[str, Any]:
    """量一条真机记录的"走线特征"，用来校准合成参数。

    输出：点数、相邻点间距（中位/p95/最大）、圈间横向间距（p50/p95）、
    平均配速、平均步频——这些就是"真人跑起来长什么样"的可比数字。
    """
    pts = list(rec.get("points") or [])
    if len(pts) < 8:
        return {"ok": False, "reason": "点数不足"}
    steps = [geodesic_distance_m((a["lon"], a["lat"]), (b["lon"], b["lat"]))
             for a, b in zip(pts, pts[1:])]
    steps.sort()
    total_m = float(pts[-1]["mileage"] - pts[0]["mileage"])
    total_s = float(pts[-1]["time"] - pts[0]["time"])
    pace = (total_s / 60.0) / (total_m / 1000.0) if total_m > 0 else 0.0
    steps_steps = [float(p["step"]) for p in pts if p.get("step")]
    cadence = 0.0
    if steps_steps and total_s > 0:
        cadence = (steps_steps[-1] - steps_steps[0]) / (total_s / 60.0)

    # 圈间横向间距：按"最接近起点的前 3% 处"切圈，再比较同圈内相对位置
    lat0 = sum(p["lat"] for p in pts) / len(pts)
    kx = math.cos(math.radians(lat0))
    xy = [(p["lon"] * METERS_PER_DEG_LAT * kx, p["lat"] * METERS_PER_DEG_LAT) for p in pts]
    start = xy[0]
    rings: List[List[Tuple[float, float]]] = []
    cur: List[Tuple[float, float]] = []
    near = False
    for point in xy:
        d = math.hypot(point[0] - start[0], point[1] - start[1])
        if cur and d < 20.0 and not near:
            rings.append(cur)
            cur = [point]
            near = True
            continue
        if d > 40.0:
            near = False
        cur.append(point)
    if cur:
        rings.append(cur)

    def pt_seg(px: float, py: float, a, b) -> float:
        ax, ay = a
        bx, by = b
        dx, dy = bx - ax, by - ay
        if dx == 0 and dy == 0:
            return math.hypot(px - ax, py - ay)
        s = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy)))
        return math.hypot(px - (ax + s * dx), py - (ay + s * dy))

    gaps: List[float] = []
    usable = [r for r in rings if len(r) > 8][:6]
    for i in range(len(usable)):
        for j in range(i + 1, len(usable)):
            for point in usable[i][::3]:
                best = min(pt_seg(point[0], point[1], usable[j][m], usable[j][m + 1])
                           for m in range(len(usable[j]) - 1))
                gaps.append(best)
    gaps.sort()

    def pct(values: List[float], q: float) -> float:
        if not values:
            return 0.0
        idx = max(0, min(len(values) - 1, int(len(values) * q) - 1))
        return values[idx]

    # 逐点速度的手感（km/h）：真机曲线是"右偏 + 偶发尖峰"，靠这两项才能复刻
    speeds: List[float] = []
    for a, b in zip(pts, pts[1:]):
        dm = float(b["mileage"]) - float(a["mileage"])
        dt = float(b["time"]) - float(a["time"])
        if dm > 0 and dt > 0:
            speeds.append(3.6 * dm / dt)
    texture = {"spm_median": 0.0, "spm_mean": 0.0, "spm_max": 0.0, "spm_p05": 0.0,
               "jitter_pct": 0.0, "spike_pct": 0.0, "slow_share_pct": 0.0}
    if speeds:
        ordered = sorted(speeds)
        med = ordered[len(ordered) // 2]
        texture["spm_median"] = round(med, 1)
        texture["spm_mean"] = round(sum(speeds) / len(speeds), 1)
        texture["spm_max"] = round(ordered[-1], 1)
        texture["spm_p05"] = round(ordered[max(0, int(len(ordered) * 0.05) - 1)], 1)
        deltas = [abs(b - a) / a for a, b in zip(speeds, speeds[1:]) if a > 0]
        texture["jitter_pct"] = round(100.0 * (sum(deltas) / len(deltas)), 1) if deltas else 0.0
        texture["spike_pct"] = round(100.0 * sum(1 for v in speeds if med > 0 and v > med * 1.8)
                                     / len(speeds), 1)
        texture["slow_share_pct"] = round(100.0 * sum(1 for v in speeds if v < 6.0)
                                          / len(speeds), 1)

    return {
        "ok": True,
        "points": len(pts),
        "total_m": round(total_m, 1),
        "duration_s": round(total_s, 1),
        "pace_min_per_km": round(pace, 2),
        "cadence_spm": round(cadence, 1),
        "step_median_m": round(pct(steps, 0.5), 2),
        "step_p95_m": round(pct(steps, 0.95), 2),
        "step_max_m": round(steps[-1], 2) if steps else 0.0,
        "laps": len(usable),
        "gap_p50_m": round(pct(gaps, 0.5), 2),
        "gap_p95_m": round(pct(gaps, 0.95), 2),
        "gap_max_m": round(gaps[-1], 2) if gaps else 0.0,
        "texture": texture,
    }


def suggest_style_from_record(report: Dict[str, Any],
                              current: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """把"真人记录的圈间间距"翻译成走线场参数（只给建议，不直接改）。

    经验关系：圈间 p95 ≈ (path_shift + path_wobble) × 1.0，噪声 ≈ 相邻点中位间距的 20%。
    """
    style = normalize_style(current)
    gap_p95 = float(report.get("gap_p95_m") or 0.0)
    step_median = float(report.get("step_median_m") or 0.0)
    if gap_p95 <= 0:
        return {"ok": False, "reason": "圈间间距不足，可能只跑了一两圈"}
    budget = max(2.0, min(12.0, gap_p95))
    shift = round(min(8.0, budget * 0.55), 1)
    wobble = round(min(8.0, max(0.5, budget - shift)), 1)
    noise = round(max(0.4, min(3.0, step_median * 0.2)), 1)
    suggested = dict(style)
    suggested.update({"path_shift_m": shift, "path_wobble_m": wobble, "gps_noise_m": noise})
    # 顺手把"速度曲线的手感"也按这条真机记录调一下：
    # 逐点抖动看相邻点速度变化的均值，尖峰概率看超过中位 1.8 倍的点占比
    texture = report.get("texture") or {}
    if texture:
        jitter = float(texture.get("jitter_pct") or 0.0)
        spike = float(texture.get("spike_pct") or 0.0)
        if jitter > 0:
            suggested["point_noise_pct"] = round(max(0.0, min(20.0, jitter * 0.9)), 1)
        if spike > 0:
            suggested["glitch_pct"] = round(max(0.0, min(6.0, spike)), 1)
    return {"ok": True, "suggested": suggested, "basis": {
        "gap_p95_m": gap_p95, "step_median_m": step_median, "texture": texture,
    }}


def analyze_route_defects(points: Sequence[GPSPoint], min_gap_m: float = 3.0,
                          max_report: int = 5) -> List[Dict[str, Any]]:
    """预判生成后真正可能“收束”的位置，而不是单纯把距离近的线段都报错。

    判定条件：
    1. 两段轨迹不能是相邻段或首尾邻接段；
    2. 间距要小于“默认横向偏移 + 圈内摆动 + GPS 噪声”的预算；
    3. 同一片连续冲突合并成一个点；
    4. 红点取两段最近点的中点，而不是随便取某一段的起点。
    """
    if len(points) < 8:
        return []
    closed = points[0] == points[-1]
    pts = list(points[:-1]) if closed else list(points)
    deduped: List[GPSPoint] = []
    for point in pts:
        if deduped and point == deduped[-1]:
            continue
        deduped.append(point)
    if closed and len(deduped) > 1 and deduped[0] == deduped[-1]:
        deduped.pop()
    pts = deduped
    if len(pts) < 8:
        return []
    lat0 = sum(lat for _, lat in pts) / len(pts)
    cos_lat = max(0.2, math.cos(math.radians(lat0)))
    xy = [(lon * METERS_PER_DEG_LAT * cos_lat, lat * METERS_PER_DEG_LAT) for lon, lat in pts]
    n = len(xy)
    def dist_local(a, b):
        return math.hypot(a[0] - b[0], a[1] - b[1])

    arc = [0.0]
    for i in range(n):
        arc.append(arc[-1] + dist_local(xy[i], xy[(i + 1) % n]))
    total_arc = arc[-1]

    def nearest_on_segment(p, a, b):
        ax, ay = a
        bx, by = b
        dx, dy = bx - ax, by - ay
        if dx == 0 and dy == 0:
            return a
        u = max(0.0, min(1.0, ((p[0] - ax) * dx + (p[1] - ay) * dy) / (dx * dx + dy * dy)))
        return (ax + u * dx, ay + u * dy)

    def dist(a, b):
        return math.hypot(a[0] - b[0], a[1] - b[1])

    # 预算按默认生成风格估算：圈梯子偏移 + 圈内摆动 + GPS 噪声。
    # 只在两段“近到会被偏移压住”时才提示，不把正常闭合/相邻段算成冲突。
    cfg = DEFAULT_STYLE
    shift = float(cfg.get("path_shift_m", 4.5))
    wobble = float(cfg.get("path_wobble_m", 1.8))
    noise = float(cfg.get("gps_noise_m", 1.3))
    # 只将明显回折/反向的窄段视为收束风险；同向的前后段不应标红。
    budget = max(1.0, shift + wobble + noise)

    candidates = []
    for i in range(n):
        for j in range(i + 1, n):
            if j == i + 1 or (closed and i == 0 and j == n - 1):
                continue
            # 用沿路线的累计里程排除相邻段，而不是固定跳过 3 个点。
            # 原始轨迹点距差异很大：固定序号会漏掉近端窄口，也会误报远端正常段。
            if closed:
                # 环上点距 = 沿两个方向的最短里程；0 与 total 是同一点。
                delta=abs(arc[j]-arc[i])
                if min(delta,total_arc-delta)<12.0:
                    continue
            else:
                if abs(arc[j]-arc[i])<12.0:
                    continue
            # 闭合首尾的邻接需结合沿路线距离判断，不能只按序号一律忽略，
            # 否则真正靠近起点/终点的自交也会被漏报。
            # 同向的相邻/前后段属于正常连续轨迹，不是两条挤在一起的路线。
            # 方向大致反向，或存在近 90° 交叉，才需要进一步判断间距。
            va=(xy[(i + 1) % n][0]-xy[i][0],xy[(i + 1) % n][1]-xy[i][1])
            vb=(xy[(j + 1) % n][0]-xy[j][0],xy[(j + 1) % n][1]-xy[j][1])
            dot=va[0]*vb[0]+va[1]*vb[1]
            na=math.hypot(*va);nb=math.hypot(*vb)
            if na>1e-9 and nb>1e-9 and dot/(na*nb)>0.2:
                continue
            a, b = xy[i], xy[(i + 1) % n]
            c, d = xy[j], xy[(j + 1) % n]
            pairs = [
                (a, nearest_on_segment(a, c, d)),
                (b, nearest_on_segment(b, c, d)),
                (c, nearest_on_segment(c, a, b)),
                (d, nearest_on_segment(d, a, b)),
            ]
            pa, pb = min(pairs, key=lambda pair: dist(pair[0], pair[1]))
            gap = dist(pa, pb)
            if gap < budget:
                mid = ((pa[0] + pb[0]) * 0.5, (pa[1] + pb[1]) * 0.5)
                lon = mid[0] / (METERS_PER_DEG_LAT * cos_lat)
                lat = mid[1] / METERS_PER_DEG_LAT
                candidates.append({"seg_a": i, "seg_b": j, "gap_m": round(gap, 2),
                                   "lon": round(lon, 7), "lat": round(lat, 7),
                                   "score": gap})

    # 合并同一片冲突：避免相邻线段重复报一串红点。
    candidates.sort(key=lambda item: item["score"])
    merged: List[Dict[str, Any]] = []
    for item in candidates:
        hit = None
        for old in merged:
            if math.hypot((item["lon"] - old["lon"]) * METERS_PER_DEG_LAT * cos_lat,
                          (item["lat"] - old["lat"]) * METERS_PER_DEG_LAT) < 18.0:
                hit = old
                break
        if hit is not None:
            # 保留最小间距，位置取两次冲突的中点，避免同一条窄口重复铺满红点。
            if item["score"] < hit["score"]:
                hit["score"] = item["score"]
                hit["gap_m"] = item["gap_m"]
                hit["lon"] = item["lon"]
                hit["lat"] = item["lat"]
            continue
        merged.append(item)
    return merged[:max_report]


def sample_width_limit(width: Optional[Dict[str, Any]], s_m: float) -> float:
    """按里程插值出"这里允许的最大横向偏移"。"""
    if not width or not width.get("limit"):
        return 999.0
    cum = width["cum"]
    total = cum[-1] if cum else 0.0
    if not cum or total <= 0:
        return 999.0
    s = s_m % total
    lo, hi = 0, len(cum) - 1
    while lo + 1 < hi:
        mid = (lo + hi) // 2
        if cum[mid] <= s:
            lo = mid
        else:
            hi = mid
    span = cum[hi] - cum[lo]
    ratio = 0.0 if span <= 1e-9 else (s - cum[lo]) / span
    a = width["limit"][lo % len(width["limit"])]
    b = width["limit"][hi % len(width["limit"])]
    return a + (b - a) * ratio


def sample_corner_offset(corner: Optional[Dict[str, Any]], s_m: float) -> GPSPoint:
    """按累计里程线性插值弯道偏移（圈间循环）。"""
    if not corner or not corner.get("cum"):
        return (0.0, 0.0)
    cum = corner["cum"]
    total = cum[-1]
    if total <= 0:
        return (0.0, 0.0)
    s = s_m % total
    lo, hi = 0, len(cum) - 1
    while lo + 1 < hi:
        mid = (lo + hi) // 2
        if cum[mid] <= s:
            lo = mid
        else:
            hi = mid
    span = cum[hi] - cum[lo]
    t_ratio = 0.0 if span <= 1e-9 else (s - cum[lo]) / span
    i, j = lo % len(corner["d_lon"]), hi % len(corner["d_lon"])
    return (corner["d_lon"][i] + (corner["d_lon"][j] - corner["d_lon"][i]) * t_ratio,
            corner["d_lat"][i] + (corner["d_lat"][j] - corner["d_lat"][i]) * t_ratio)


def fit_smooth_loop(points: Sequence[GPSPoint], harmonics: int = 10,
                    samples: int = 720) -> List[GPSPoint]:
    """把你画的跑道**拟合成一条光滑闭合曲线**（按弧长重采样 + 傅里叶截断）。

    思路：任何闭合曲线都能写成「椭圆基频 + 若干个谐波」的和。
    只保留前 ``harmonics`` 个谐波，等于把这条跑道的"弧度"保留下来、
    把所有折角和高频抖动丢掉——不管原轨迹是 20 个点还是 200 个点，
    出来的都是一条曲率连续的跑道（不是多边形）。
    之后再叠 GPS 抖动和少量跳点，才像"沿着弯跑"而不是"沿着折线走"。
    """
    pts = list(points)
    if len(pts) < 4:
        return pts
    closed = pts[0] == pts[-1]
    ring = pts[:-1] if closed else pts
    n = len(ring)
    if n < 4:
        return pts

    # ① 按弧长等距重采样（避免原来点距不均导致谐波失真）
    seg = [max(1e-6, geodesic_distance_m(ring[i], ring[(i + 1) % n])) for i in range(n)]
    total = sum(seg)
    targets = [total * k / samples for k in range(samples)]
    res: List[GPSPoint] = []
    acc, idx = 0.0, 0
    for t in targets:
        while idx < n - 1 and acc + seg[idx] < t:
            acc += seg[idx]
            idx += 1
        a, b = ring[idx], ring[(idx + 1) % n]
        frac = 0.0 if seg[idx] <= 0 else min(1.0, max(0.0, (t - acc) / seg[idx]))
        res.append((a[0] + (b[0] - a[0]) * frac, a[1] + (b[1] - a[1]) * frac))

    # ② 傅里叶截断：只留前 harmonics 个谐波（系数只算一遍，O(K·N)）
    k_use = max(1, min(harmonics, samples // 4))
    lon0 = sum(p[0] for p in res) / samples
    lat0_ = sum(p[1] for p in res) / samples
    co_l = [0.0] * (k_use + 1)
    si_l = [0.0] * (k_use + 1)
    co_a = [0.0] * (k_use + 1)
    si_a = [0.0] * (k_use + 1)
    for k in range(1, k_use + 1):
        cl = sl = ca = sa = 0.0
        for j, (lon, lat) in enumerate(res):
            ang = 2.0 * math.pi * k * j / samples
            c, s = math.cos(ang), math.sin(ang)
            cl += lon * c
            sl += lon * s
            ca += lat * c
            sa += lat * s
        co_l[k], si_l[k] = 2.0 * cl / samples, 2.0 * sl / samples
        co_a[k], si_a[k] = 2.0 * ca / samples, 2.0 * sa / samples

    out: List[GPSPoint] = []
    for i in range(samples):
        ang = 2.0 * math.pi * i / samples
        lon, lat = lon0, lat0_
        for k in range(1, k_use + 1):
            c, s = math.cos(k * ang), math.sin(k * ang)
            lon += co_l[k] * c + si_l[k] * s
            lat += co_a[k] * c + si_a[k] * s
        out.append((lon, lat))
    if closed:
        out.append(out[0])
    return out


def apply_lap_variation(
    base_points: Sequence[GPSPoint],
    lap_no: int,
    rng: Optional[random.Random] = None,
    shared_shift: Optional[GPSPoint] = None,
    base_cumulative_distances: Optional[Sequence[float]] = None,
    style: Optional[Dict[str, Any]] = None,
    fence: Optional[Sequence[GPSPoint]] = None,
    start_offset: Optional[GPSPoint] = None,
    end_offset: Optional[GPSPoint] = None,
    field: Optional[Dict[str, Any]] = None,
    route_offset_m: float = 0.0,
) -> List[GPSPoint]:
    """生成第 lap_no 圈的实际走线。

    这一圈的偏移 = 「起点偏移 → 终点偏移」的线性慢漂移 + 圈内偏置 + 横向摆动 + 抖动。
    start_offset / end_offset 不传时退回原来"整场共用一个偏移"的行为（首尾闭合）；
    传了就允许这一圈从上一圈的终点接着跑、结束时停在另一个位置——真机不会每圈
    都踩在同一个点上，连续轨迹也不该在圈界处收成一条线。
    """
    if len(base_points) < 3:
        raise ValueError("base_points 数量不足")
    if base_points[0] != base_points[-1]:
        raise ValueError("base_points 必须是闭合轨迹")
    if isinstance(lap_no, bool) or not isinstance(lap_no, int) or lap_no < 0:
        raise ValueError("lap_no 必须为非负整数")

    random_source = rng or random.Random()
    style = normalize_style(style)

    unique_points = base_points[:-1]

    if field is not None:
        # 场模式：偏移只看"跑了多远"，圈界不再是特殊位置。
        # 关键：偏移是**沿法向**的横向位移（米），不是"朝一个固定方向平移经纬度"。
        # 后者会把整条闭合跑道整体挪走——左直道相对跑道偏内、右直道相对跑道偏外，
        # 表现出来就是"左段全挤在 1、2 道，右段全挤在 5、6 道"。
        if base_cumulative_distances is None:
            base_cumulative = build_cumulative_distances(base_points)
        else:
            if len(base_cumulative_distances) != len(base_points):
                raise ValueError("base_cumulative_distances 数量与轨迹点不一致")
            base_cumulative = list(base_cumulative_distances)
        total_length = base_cumulative[-1]
        normals = route_normals(unique_points, closed=True)
        pts: List[GPSPoint] = []
        for i, (lon, lat) in enumerate(unique_points):
            offset_m = offset_lateral_m(field, route_offset_m + base_cumulative[i])
            n_lon, n_lat = normals[i]
            varied_lon, varied_lat = lon + n_lon * offset_m, lat + n_lat * offset_m
            if not (-180.0 <= varied_lon <= 180.0) or not (-90.0 <= varied_lat <= 90.0):
                raise ValueError(f"扰动后坐标超范围: {varied_lon},{varied_lat}")
            pts.append((varied_lon, varied_lat))
        # 末点用 s = route_offset + 整圈长：下一圈首点算的是同一个 s、同一个法向，
        # 接点严格相同。
        offset_m = offset_lateral_m(field, route_offset_m + total_length)
        n_lon, n_lat = normals[0]
        pts.append((base_points[-1][0] + n_lon * offset_m,
                    base_points[-1][1] + n_lat * offset_m))
        # 场模式也要过围栏：越界点朝原轨迹拉回来（起点/终点同源，拉回结果一致，接点不断）
        return clamp_points_into_fence(base_points, pts, fence or [])
    mean_lat = sum(lat for _, lat in unique_points) / max(1, len(unique_points))
    cos_lat = max(0.2, math.cos(math.radians(mean_lat)))
    shift_lat_deg = style["path_shift_m"] / METERS_PER_DEG_LAT
    shift_lon_deg = style["path_shift_m"] / (METERS_PER_DEG_LAT * cos_lat)
    wobble_lat_deg = style["path_wobble_m"] / METERS_PER_DEG_LAT
    wobble_lon_deg = style["path_wobble_m"] / (METERS_PER_DEG_LAT * cos_lat)

    if start_offset is not None:
        start = (float(start_offset[0]), float(start_offset[1]))
    elif shared_shift is not None:
        start = (float(shared_shift[0]), float(shared_shift[1]))
    else:
        # 每圈的横向偏移按"梯子"排：真人跑圈是慢慢往外/往里漂，不是每圈随机跳到对面去。
        # 以前这里是对 ±shift 均匀抽样，5 圈会互相穿插、看着像乱线；tanh 梯子单调、
        # 会饱和，圈与圈顺序不乱，也不至于每圈叠在一起。
        ladder = math.tanh(0.45 * lap_no - 0.9) * 0.85 + 0.15 * math.sin(2.1 * lap_no)
        jitter_lon = random_source.uniform(-0.1, 0.1) * shift_lon_deg
        jitter_lat = random_source.uniform(-0.1, 0.1) * shift_lat_deg
        start = (ladder * shift_lon_deg + jitter_lon,
                 ladder * shift_lat_deg + jitter_lat)
    end = start if end_offset is None else (float(end_offset[0]), float(end_offset[1]))
    for point in (start, end):
        if not math.isfinite(point[0]) or not math.isfinite(point[1]):
            raise ValueError("起止偏移必须包含有限数值")

    # 起止点本身也得在围栏里：偏移太大就按比例收回（锚点是最不能出界的地方）
    if fence:
        def anchor_inside(k: float) -> bool:
            first = (base_points[0][0] + start[0] * k, base_points[0][1] + start[1] * k)
            last = (base_points[-1][0] + end[0] * k, base_points[-1][1] + end[1] * k)
            return point_in_polygon(first, fence) and point_in_polygon(last, fence)

        if not anchor_inside(1.0):
            low_k, high_k = 0.0, 1.0
            for _ in range(12):
                mid_k = (low_k + high_k) / 2.0
                if anchor_inside(mid_k):
                    low_k = mid_k
                else:
                    high_k = mid_k
            start = (start[0] * low_k, start[1] * low_k)
            end = (end[0] * low_k, end[1] * low_k)

    lap_phase = lap_no * math.pi * (3.0 - math.sqrt(5.0))
    phase1 = random_source.uniform(0.0, math.pi * 2.0) + lap_phase
    phase2 = random_source.uniform(0.0, math.pi * 2.0) - lap_phase * 0.63
    phase3 = random_source.uniform(0.0, math.pi * 2.0) + lap_phase * 1.37
    freq1 = random_source.choice((1, 2))
    freq2 = random_source.choice((2, 3))
    freq3 = random_source.choice((4, 5, 6))
    amplitude_scale = random_source.uniform(0.85, 1.15)

    # 这一圈的"走线习惯"：偏内道/偏外道（中段最明显，首尾被包络压回）
    bias_lon = random_source.uniform(-0.45, 0.45) * shift_lon_deg
    bias_lat = random_source.uniform(-0.45, 0.45) * shift_lat_deg

    if base_cumulative_distances is None:
        base_cumulative = build_cumulative_distances(base_points)
    else:
        if len(base_cumulative_distances) != len(base_points):
            raise ValueError("base_cumulative_distances 数量与轨迹点不一致")
        base_cumulative = list(base_cumulative_distances)
        if (
            not math.isclose(base_cumulative[0], 0.0, abs_tol=1e-12)
            or base_cumulative[-1] <= 0
            or any(not math.isfinite(v) for v in base_cumulative)
            or any(right <= left for left, right in zip(base_cumulative, base_cumulative[1:]))
        ):
            raise ValueError("base_cumulative_distances 必须严格递增且有效")
    base_total_length = base_cumulative[-1]

    def build(scale: float) -> List[GPSPoint]:
        """scale 只作用在"圈内扰动"上；起止偏移保持不变，才能和上/下一圈接上。"""
        pts: List[GPSPoint] = []
        for i, (lon, lat) in enumerate(unique_points):
            t = base_cumulative[i] / base_total_length
            envelope = _edge_envelope(t)
            ramp_lon = start[0] + (end[0] - start[0]) * t
            ramp_lat = start[1] + (end[1] - start[1]) * t

            wave_lon = (
                math.sin(t * math.pi * 2.0 * freq1 + phase1) * wobble_lon_deg
                + math.sin(t * math.pi * 2.0 * freq2 + phase2) * (wobble_lon_deg * 0.35)
            ) * envelope * amplitude_scale
            wave_lat = (
                math.cos(t * math.pi * 2.0 * freq1 + phase2) * wobble_lat_deg
                + math.cos(t * math.pi * 2.0 * freq2 + phase1) * (wobble_lat_deg * 0.35)
            ) * envelope * amplitude_scale
            jitter_lon = math.sin(t * math.pi * 2.0 * freq3 + phase3) * wobble_lon_deg * 0.25 * envelope
            jitter_lat = math.cos(t * math.pi * 2.0 * freq3 + phase3) * wobble_lat_deg * 0.25 * envelope
            # 偏置也要被包络压回 0，否则首点的偏移就不等于 start，圈与圈接不上
            mid_lon = (bias_lon * envelope + wave_lon + jitter_lon) * scale
            mid_lat = (bias_lat * envelope + wave_lat + jitter_lat) * scale

            varied_lon = lon + ramp_lon + mid_lon
            varied_lat = lat + ramp_lat + mid_lat
            if not (-180.0 <= varied_lon <= 180.0):
                raise ValueError(f"扰动后经度超范围: {varied_lon}")
            if not (-90.0 <= varied_lat <= 90.0):
                raise ValueError(f"扰动后纬度超范围: {varied_lat}")
            pts.append((varied_lon, varied_lat))
        pts.append((base_points[-1][0] + end[0], base_points[-1][1] + end[1]))
        return pts

    varied = build(1.0)

    # 圈内扰动再大也不能越出跑区：只收这一部分，起止点不动（动了就接不上）
    if fence or MAX_LATERAL_DEVIATION_M > 0:
        def acceptable(pts: Sequence[GPSPoint]) -> bool:
            if MAX_LATERAL_DEVIATION_M > 0 and max_deviation_m(pts, base_points, mean_lat) > MAX_LATERAL_DEVIATION_M + 1e-6:
                return False
            if fence and any(not point_in_polygon(p, fence) for p in pts):
                return False
            return True

        if not acceptable(varied):
            # 逐档往回退（不用二分：缩放和"是否越界"不是严格单调的）
            for scale in (0.9, 0.8, 0.7, 0.6, 0.5, 0.4, 0.3, 0.2, 0.1, 0.05, 0.0):
                candidate = build(scale)
                if acceptable(candidate):
                    varied = candidate
                    break
            else:
                varied = build(0.0)     # 连"纯漂移"都越界：围栏本身画得有问题，交回最小扰动版

        # 最后一道保险：真有点落在围栏外，就把它朝原轨迹方向拉回来（起终点已在围栏内，不会被拉）
        if fence:
            safe: List[GPSPoint] = []
            for base_pt, pt in zip(base_points, varied):
                if point_in_polygon(pt, fence):
                    safe.append(pt)
                    continue
                low_k, high_k = 0.0, 1.0
                for _ in range(20):
                    mid_k = (low_k + high_k) / 2.0
                    cand = (base_pt[0] + (pt[0] - base_pt[0]) * mid_k,
                            base_pt[1] + (pt[1] - base_pt[1]) * mid_k)
                    if point_in_polygon(cand, fence):
                        low_k = mid_k
                    else:
                        high_k = mid_k
                safe.append((base_pt[0] + (pt[0] - base_pt[0]) * low_k,
                             base_pt[1] + (pt[1] - base_pt[1]) * low_k))
            varied = safe
    return varied


def append_closed_lap_to_continuous_route(
    continuous_points: List[GPSPoint],
    continuous_cumulative: List[float],
    lap_points: Sequence[GPSPoint],
) -> None:
    """把一圈接进连续轨迹。首点必须等于上一圈尾点——但不再要求首尾闭合：

    真机每一圈过线的位置都不一样，圈与圈之间本来就有几米的横向差。
    """
    if len(lap_points) < 3:
        raise ValueError("lap_points 数量不足")

    if not continuous_points:
        continuous_points.append(lap_points[0])
        continuous_cumulative.append(0.0)
    elif continuous_points[-1] != lap_points[0]:
        raise RuntimeError("相邻圈的接点不一致")

    for point in lap_points[1:]:
        segment_length_m = geodesic_distance_m(continuous_points[-1], point)
        if segment_length_m <= 0:
            raise RuntimeError("连续多圈轨迹出现零长度段")
        continuous_points.append(point)
        continuous_cumulative.append(
            continuous_cumulative[-1] + segment_length_m
        )


def apply_open_route_variation(
    base_points: Sequence[GPSPoint],
    rng: Optional[random.Random] = None,
    style: Optional[Dict[str, Any]] = None,
    fence: Optional[Sequence[GPSPoint]] = None,
) -> List[GPSPoint]:
    """折返/开放路线：同样沿法向偏移，只是没有闭环约束，包络改成两端回零。

    两处与环形不同：
    - 端点严格落在你画的起/终点上（sin² 包络），中间才慢慢偏出去；
    - 打开「窄口自动限宽」时会真的生效：折返路线去程和回程压在同一条线上，
      横向偏移不限制就会互相穿插，这里按局部净宽把偏移压回去。
    """
    if len(base_points) < 2:
        raise ValueError("开放路线至少需要 2 个点")

    random_source = rng or random.Random()
    style = normalize_style(style)
    mean_lat = sum(lat for _, lat in base_points) / len(base_points)
    shift_m = float(style["path_shift_m"])
    wobble_m = float(style["path_wobble_m"])
    side = 1.0 if random_source.random() < 0.5 else -1.0
    phase1 = random_source.uniform(0.0, math.pi * 2.0)
    phase2 = random_source.uniform(0.0, math.pi * 2.0)

    cumulative = build_cumulative_distances(base_points)
    total_length = cumulative[-1]
    normals = route_normals(base_points, closed=False)
    width = None
    if float(style.get("narrow_limit_enabled", 0.0)) >= 0.5:
        width = build_width_field(base_points, cumulative, style)
    varied: List[GPSPoint] = []

    for i, (lon, lat) in enumerate(base_points):
        t = cumulative[i] / total_length
        endpoint_envelope = math.sin(math.pi * t) ** 2
        offset_m = (
            shift_m * 0.6
            + wobble_m * (math.sin(t * math.pi * 2.0 + phase1) * 0.8
                          + math.sin(t * math.pi * 4.0 + phase2) * 0.2)
        ) * side * endpoint_envelope
        limit = sample_width_limit(width, cumulative[i])
        if limit < 900.0:
            offset_m = max(-limit, min(limit, offset_m))
        n_lon, n_lat = normals[i]
        varied_lon = lon + n_lon * offset_m
        varied_lat = lat + n_lat * offset_m
        if not (-180.0 <= varied_lon <= 180.0):
            raise ValueError(f"扰动后经度超范围: {varied_lon}")
        if not (-90.0 <= varied_lat <= 90.0):
            raise ValueError(f"扰动后纬度超范围: {varied_lat}")
        varied.append((varied_lon, varied_lat))

    return shrink_to_fit(base_points, varied, fence or [], mean_lat)


def pace_range_to_speed_range(
    pace_range_min_per_km: Tuple[float, float],
) -> Tuple[float, float]:

    pace_low, pace_high = sorted(pace_range_min_per_km)   # 写反了也照收
    min_speed_ms = 1000.0 / (pace_high * 60.0)
    max_speed_ms = 1000.0 / (pace_low * 60.0)
    if (
        not math.isfinite(min_speed_ms)
        or not math.isfinite(max_speed_ms)
        or min_speed_ms <= 0
        or max_speed_ms <= 0
    ):
        raise ValueError("配速区间换算出的速度必须为有限正数")
    return min_speed_ms, max_speed_ms


def lap_depletion(lap_index: int) -> float:
    """第 lap_index 圈（0 起）累计消耗掉多少倍的"每圈掉速幅度"。"""
    idx = max(0, int(lap_index))
    if idx < len(LAP_DEPLETION_SHAPE):
        return LAP_DEPLETION_SHAPE[idx]
    extra = 0.04 * (idx - len(LAP_DEPLETION_SHAPE) + 1)
    return min(LAP_DEPLETION_SATURATION, LAP_DEPLETION_SHAPE[-1] + extra)


def fatigue_trend(progress: float, dip: float) -> float:
    """全程"越跑越慢"的线性趋势：起点 1+dip/2，终点 1-dip/2，均值正好 1.0。

    真机那条 2 km 就是这么走的：起跑 13~14 km/h，一路往下，最后 7 km/h 左右收。
    中段那几次"短暂提速"由 spikes 负责，不需要在趋势里做正弦——那样会让中间比开头还快，
    看起来像"跑到一半又活了"。
    """
    if dip <= 0:
        return 1.0
    p = clamp(float(progress), 0.0, 1.0)
    return 1.0 + dip * (0.5 - p)


SLOW_SPIKE_WINDOWS: Tuple[Tuple[float, float], ...] = (
    (0.18, 0.80), (0.28, 0.84), (0.36, 0.88), (0.44, 0.90), (0.50, 0.92),
)
SPLIT_TARGET_RATIO: float = 1.08      # 后段比前段慢 8% 左右最自然（含"走一段"时会更慢）
SPLIT_ACCEPT_RANGE: Tuple[float, float] = (1.02, 1.35)
PLAN_SPLIT_ATTEMPTS: int = 4          # 规划最多重抽几次去找正分割（每次只花几十毫秒）


def draw_speed_spikes(random_source: random.Random, style: Dict[str, Any],
                      slow_window: Tuple[float, float] = SLOW_SPIKE_WINDOWS[0],
                      allow_walk: bool = True,
                      walk_room: float = 1.0,
                      ) -> list:
    """抽"这一段忽然慢、那一段快一下"的时间表。

    慢段偏后、快段偏前：真人前半程还有劲，掉到走路速度的段落基本出现在后半程。
    ``slow_window`` 把慢段的起点整体后移，用来调正分割的幅度。
    """
    spikes: list[dict[str, float]] = []
    spike_gain = min(1.2, max(0.0, style["speed_jitter_pct"] / 7.0))
    # 慢段：真人跑 2 km 顶多"缓一缓"一两次，掉到七成速度、持续几十米，
    # 而不是掉到走路速度（那样每点速度会从 15 min/km 跳到 7 min/km，像间歇跑）
    for _ in range(random_source.randint(0, 2)):
        start = random_source.uniform(*slow_window)
        length = random_source.uniform(0.03, 0.07)
        spikes.append({"start": start, "end": min(0.96, start + length),
                       "factor": random_source.uniform(0.68, 0.84)})
    # 短暂的提速：真机那条在中段"缓过来"提了两三下（曲线上的小鼓包），但不会超过起跑，
    # 所以放在中后段、幅度 1.1~1.25，长度 3~6%（约 60~120 米）。
    for _ in range(random_source.randint(1, 2)):
        start = random_source.uniform(0.55, 0.82)
        length = random_source.uniform(0.03, 0.06)
        spikes.append({"start": start, "end": min(0.96, start + length),
                       "factor": random_source.uniform(1.10, 1.25)})
    # 前半程还有一次小的
    for _ in range(random_source.randint(0, 1)):
        start = random_source.uniform(0.06, 0.30)
        length = random_source.uniform(0.02, 0.04)
        spikes.append({"start": start, "end": min(0.96, start + length),
                       "factor": random_source.uniform(1.05, 1.12)})
    # 走一段：真人 2 km 里常有一次"喘口气"（真机曲线最低到 4~6 km/h，而且是一段不是一格）。
    # 有了它，整条曲线的"中位"才会明显高于"均值"（真机 10.1 vs 8.0）。
    # 2026-12：长度 0.10~0.16 → 0.05~0.10、幅度也抬了一档——2.4 km 里走 300 多米、
    # 速度砍到 0.62 倍，会把"第一公里/最后一公里"拉开 45% 以上，看着像中途崩了。
    walk_chance = float(style.get("walk_chance_pct", 90.0)) / 100.0
    if allow_walk and walk_chance > 0 and random_source.random() < walk_chance:
        # walk_room：基准配速越快，"走一段"就得越浅越短——否则跑的部分顶到速度上限，
        # 也拉不回平均配速（会落到区间外）。
        room = max(0.0, min(1.0, float(walk_room)))
        start = random_source.uniform(0.40, 0.62)      # 真机那段走在 0.9~1.1 km（约一半处）
        length = random_source.uniform(0.05, 0.10)
        lo = 0.72 - 0.05 * room
        spikes.append({"start": start, "end": min(0.96, start + length),
                       "factor": random_source.uniform(lo, lo + 0.08),
                       "walk": True})
    for spike in spikes:                      # 按浮动强度缩放：0 就是不忽快忽慢
        if spike.get("walk"):
            continue                          # "走一段"是人的行为，不该被"速度浮动"调到没有
        spike["factor"] = 1.0 + (spike["factor"] - 1.0) * spike_gain
    spikes = [s for s in spikes if abs(s["factor"] - 1.0) > 0.01]
    spikes.sort(key=lambda item: item["start"])
    return spikes


def predict_split_paces(base_speed_ms: float, spikes: list, style: Dict[str, Any],
                        lap_bias: Sequence[float], target_distance: float,
                        lap_length_m: float = 400.0, steps: int = 200
                        ) -> Tuple[float, float]:
    """不看几何、只按速度模型粗算前后半程配速，用来判断"这次是不是正分割"。

    半径验、零成本：能提前知道"慢段全压在第一公里"这种倒霉抽样，
    避免生成完 2 km 轨迹才发现分段配速反着走。
    """
    if target_distance <= 0 or base_speed_ms <= 0:
        return (0.0, 0.0)
    dip = float(style["fatigue_dip_pct"]) / 100.0
    drift = float(style["lap_drift_pct"]) / 100.0
    kick = float(style["finish_kick_pct"]) / 100.0
    seg_m = target_distance / float(steps)
    half = target_distance / 2.0
    bins = [[0.0, 0.0], [0.0, 0.0]]           # [秒, 米]
    for i in range(steps):
        progress = (i + 0.5) / steps
        dist = progress * target_distance
        lap = int(dist // max(1.0, lap_length_m))
        bias = float(lap_bias[min(len(lap_bias) - 1, lap)]) if lap_bias else 0.0
        speed = base_speed_ms * fatigue_trend(progress, dip)
        speed *= max(0.55, 1.0 - drift * (lap_depletion(lap) + bias))
        if progress > 0.85:
            speed *= 1.0 + kick * (progress - 0.85) / 0.15
        speed *= speed_spike_factor(progress, spikes)
        slot = bins[0] if dist < half else bins[1]
        slot[0] += seg_m / max(0.2, speed)
        slot[1] += seg_m
    paces = []
    for seconds, meters in bins:
        paces.append((seconds / 60.0) / (meters / 1000.0) if meters > 0 else 0.0)
    return (paces[0], paces[1])


def plan_split_ratio(segment_distances: Sequence[float], intervals: Sequence[int],
                     target_distance: float) -> float:
    """由"每段米数 / 每段秒数"算前后半程配速比：>1 表示后半程更慢（正分割）。

    这个比值用的是真正要上报的距离和时间，比只看速度模型主干更准，
    所以放在规划完成之后当验收指标用。
    """
    if target_distance <= 0 or not segment_distances:
        return 1.0
    half = target_distance / 2.0
    bins = [[0.0, 0.0], [0.0, 0.0]]           # [秒, 米]
    travelled = 0.0
    for dist, seconds in zip(segment_distances, intervals):
        mid = travelled + dist / 2.0
        slot = bins[0] if mid < half else bins[1]
        slot[0] += float(seconds)
        slot[1] += float(dist)
        travelled += float(dist)
    paces = [(s / 60.0) / (m / 1000.0) if m > 0 else 0.0 for s, m in bins]
    if paces[0] <= 0 or paces[1] <= 0:
        return 1.0
    return paces[1] / paces[0]


def init_runner_profile(
    stride_range: Tuple[float, float],
    pace_range_min_per_km: Tuple[float, float],
    rng: Optional[random.Random] = None,
    style: Optional[Dict[str, Any]] = None,
    target_distance: float = 0.0,
    lap_length_m: float = 400.0,
) -> Dict[str, float]:
    """抽一个"这次跑步的人"：起跑速度、步幅、随机游走初值。

    掉速分给两处体现：速度整体掉（lap_drift），步幅也跟着掉一点（stride_drift），
    这样步频只会小幅下降，和真人越跑越沉的表现一致。
    """
    random_source = rng or random.Random()
    style = normalize_style(style)
    pace_low, pace_high = sorted(pace_range_min_per_km)   # 写反了也照收
    # 起跑配速在整段区间里均匀抽（原版是 uniform(下限, 中点)，只抽快半区、永远偏快）
    base_pace = random_source.uniform(pace_low, pace_high)
    base_speed_ms = 1000.0 / (base_pace * 60.0)
    stride_lo, stride_hi = sorted(stride_range)
    stride = random_source.uniform(stride_lo, stride_hi)
    phase = random_source.uniform(0.0, math.pi * 2.0)

    # 每圈独立的小偏差：同样按里程跑的两个人，圈速差也不会一模一样；
    # 这一项只按 drift 缩放，drift=0 时它就是 0，不会凭空造出圈间差。
    lap_bias = [0.0] + [
        random_source.uniform(-LAP_SPEED_BIAS_MAX, LAP_SPEED_BIAS_MAX) for _ in range(11)
    ]

    # 慢段位置决定分段配速的正负分割：抽几次，挑一个"后半程确实更慢"的。
    # 但如果用户把掉速/疲劳都调成 0（想要"匀速跑"），就别硬塞正分割——
    # 那种情况下的兜底慢段会把一次匀速跑改成"中途突然掉三成"。
    wants_split = (style["fatigue_dip_pct"] > 0.5) or (style["lap_drift_pct"] > 0.5)
    # 跑得本来就快的人（配速 < 6.2）不会在 2 km 里走一段，那种任务里硬塞走段还会把
    # 平均配速拖出设定区间（5.5 的目标走不出来）。
    # 走段什么时候都能有：跑的部分会被自动调快（PLAN_MAX_SPEED_FACTOR 留了余量），
    # 平均配速仍然落在区间里——真机那条也是"跑 10 走 4、均值 8"。
    # 但基准配速越接近区间慢端，能用来"补偿"的加速余量就越少，所以走段要跟着变浅。
    allow_walk = True
    walk_room = max(0.0, min(1.0, (pace_high - base_pace) / max(0.4, pace_high - pace_low) * 1.15))
    spikes = draw_speed_spikes(random_source, style, allow_walk=allow_walk, walk_room=walk_room)
    if target_distance > 0 and wants_split:
        # 判断"正分割"时把"走一段"排除掉：那段是走出来的深度慢，不该拿它去凑分段差，
        # 否则每次抽到走段都会因为"后段太慢"被判不合格、被重抽掉——结果就是曲线又变平了。
        best, best_gap = spikes, None
        for attempt in range(len(SLOW_SPIKE_WINDOWS)):
            if attempt:
                spikes = draw_speed_spikes(random_source, style, SLOW_SPIKE_WINDOWS[attempt],
                                           allow_walk=allow_walk, walk_room=walk_room)
            trend = [s for s in spikes if not s.get("walk")]
            pace1, pace2 = predict_split_paces(base_speed_ms, trend, style, lap_bias,
                                               target_distance, lap_length_m)
            if pace1 <= 0:
                break
            ratio = pace2 / pace1
            gap = abs(ratio - SPLIT_TARGET_RATIO)
            if best_gap is None or gap < best_gap:
                best, best_gap = spikes, gap
            if SPLIT_ACCEPT_RANGE[0] <= ratio <= SPLIT_ACCEPT_RANGE[1]:
                best = spikes
                break
        spikes = best
        # 都不理想时兜底：在后半程补一段明显的慢段，保证"越跑越慢"不会翻转
        trend = [s for s in spikes if not s.get("walk")]
        pace1, pace2 = predict_split_paces(base_speed_ms, trend, style, lap_bias,
                                           target_distance, lap_length_m)
        if pace1 > 0 and pace2 / pace1 < SPLIT_ACCEPT_RANGE[0]:
            spikes = list(spikes) + [{"start": 0.58, "end": 0.80, "factor": 0.7}]
            spikes.sort(key=lambda item: item["start"])

    return {
        "base_speed_ms": base_speed_ms,
        "base_pace": base_pace,
        "stride": stride,
        "phase": phase,
        "walk": 0.0,
        "spikes": spikes,
        "lap_bias": lap_bias,
        # 步频起伏用独立随机流（由这次的起跑速度/步幅派生，不占用主随机流）：
        # 否则每多点抽一次随机数，会把后面的掉速/尖峰序列整体挪位，
        # 同一个种子跑出来的曲线每次都变，正分割这类体检也会时好时坏
        "_cadence_rng": random.Random(f"{base_pace:.6f}|{stride:.6f}|cadence"),
        # 步幅每圈掉多少（比例）：取速度掉速的六成，剩下的由步频承担
        "stride_drift": style["lap_drift_pct"] / 100.0 * 0.6,
    }


def speed_spike_factor(progress: float, spikes: Optional[list]) -> float:
    """按里程查"这一段是不是在忽快忽慢里"；边缘做余弦过渡，避免台阶。"""
    if not spikes:
        return 1.0
    factor = 1.0
    for spike in spikes:
        start = float(spike.get("start", 0.0))
        end = float(spike.get("end", 0.0))
        if end <= start or progress < start or progress > end:
            continue
        edge = max(1e-6, min(0.03, (end - start) * 0.30))   # 过渡带按绝对里程（≤60 米）：中间要留平台段
        if progress < start + edge:
            weight = 0.5 - 0.5 * math.cos(math.pi * (progress - start) / edge)
        elif progress > end - edge:
            weight = 0.5 - 0.5 * math.cos(math.pi * (end - progress) / edge)
        else:
            weight = 1.0
        factor *= 1.0 + (float(spike.get("factor", 1.0)) - 1.0) * weight
    return factor


def simulate_speed_ms(
    profile: Dict[str, float],
    progress: float,
    point_no: int,
    lap_progress: float,
    speed_range_ms: Tuple[float, float],
    rng: Optional[random.Random] = None,
    lap_index: int = 0,
    style: Optional[Dict[str, Any]] = None,
) -> float:
    """当前这个采样点的速度（m/s）。

    叠加四层真实感：全程正分割掉速（前快后慢）、每圈非线性掉速 + 圈间独立偏差、
    慢变随机游走 + 逐点噪声、末段冲刺。
    最后一律夹回配速区间换算出的速度范围里——配速区间是平台判成绩的硬指标，不能越界。
    """
    random_source = rng or random.Random()
    style = normalize_style(style)
    base_speed = profile["base_speed_ms"]
    phase = profile["phase"]

    dip = style["fatigue_dip_pct"] / 100.0
    drift = style["lap_drift_pct"] / 100.0
    jitter = style["speed_jitter_pct"] / 100.0
    kick = style["finish_kick_pct"] / 100.0

    min_speed_ms, max_speed_ms = speed_range_ms

    # 正分割：越跑越慢（不是"中段最慢、头尾回基准"的对称下沉）
    trend = fatigue_trend(progress, dip)
    bias_list = profile.get("lap_bias") or ()
    if bias_list:
        bias = float(bias_list[min(len(bias_list) - 1, max(0, int(lap_index)))])
    else:
        bias = 0.0
    # 圈速：前两圈掉得多、后面趋平，再叠一圈一档的随机偏差，圈与圈不再等距
    lap_factor = max(0.55, 1.0 - drift * (lap_depletion(lap_index) + bias))
    if progress > 0.85:
        kick_factor = 1.0 + kick * (progress - 0.85) / 0.15
    else:
        kick_factor = 1.0

    # 慢变分量：这一段忽然快一点、那一段慢一点，比逐点白噪声更像人。
    # 夹紧到 1.2×jitter：放太松的话正分割会被随机游走整段抵消，分段配速变成"忽快忽慢"
    walk = profile.get("walk", 0.0) * 0.92 + random_source.uniform(-1.0, 1.0) * jitter * 0.55
    walk = clamp(walk, -jitter * 1.5, jitter * 1.5)
    profile["walk"] = walk

    wave1 = math.sin(point_no / 9.0 + phase) * jitter * 0.5
    wave2 = math.sin(point_no / 23.0 + phase * 0.55) * jitter * 0.3
    lap_wave = math.sin(lap_progress * math.pi * 2.0) * jitter * 0.25
    # 逐点小噪：真机每 2 秒一采样，背带晃一下、路面一块砖都能让这一秒快慢 2%~4%，
    # 这是"短时间尺度"的那部分方差（约占总方差的 10%~20%）。
    # 太干净（全 0）会显得像算出来的曲线，太吵又会让每点速度乱跳。
    noise = random_source.uniform(-1.0, 1.0) * jitter * 0.25

    spike = speed_spike_factor(progress, profile.get("spikes"))
    speed_ms = base_speed * trend * lap_factor * kick_factor * spike * (
        1.0 + wave1 + wave2 + lap_wave + walk + noise
    )
    # 忽快忽慢允许短暂越出配速区间（真人也会），但整体会被下面的均值归一拉回来
    return clamp(speed_ms, min_speed_ms * 0.55, max_speed_ms * 1.45)


def simulate_cadence_spm(
    profile: Dict[str, float],
    speed_ms: float,
    lap_index: int,
    cadence_range_spm: Tuple[float, float],
    rng: Optional[random.Random] = None,
    swing_pct: float = 8.0,
) -> float:
    """由速度与步幅反推步频，再叠上"自身的慢变起伏"，最后放宽夹回设定区间。

    真人掉速时步频只降几个点、步幅降得更多；但步频本身也不是一条直线——
    有呼吸般的 10~20 秒尺度起伏（这里用 AR(1) 造），幅度由 cadence_swing_pct 控制。
    """
    random_source = rng or random.Random()
    cadence_rng = profile.get("_cadence_rng") or random_source
    lo, hi = sorted(cadence_range_spm)          # 写反了也照收
    base_speed = float(profile.get("base_speed_ms") or speed_ms or 0.0)
    base_cadence = base_speed / max(0.2, profile["stride"]) * 60.0
    base_cadence = clamp(base_cadence, lo + 1.0, hi - 1.0)
    ratio = speed_ms / base_speed if base_speed > 0 else 1.0
    cadence = base_cadence * (1.0 + 0.35 * (ratio - 1.0))
    # 越跑越沉，步频也会慢慢掉一两个点（全程最多 2%）
    cadence *= 1.0 - 0.02 * lap_depletion(lap_index)
    # 步频自己的慢变起伏：AR(1)，相邻点相关、看起来像"越跑越开/越跑越紧"，而不是白噪声
    swing = max(0.0, float(swing_pct)) / 100.0
    ar = float(profile.get("cadence_ar") or 0.0)
    ar = ar * 0.82 + cadence_rng.gauss(0.0, 0.40)
    ar = clamp(ar, -2.6, 2.6)
    profile["cadence_ar"] = ar
    cadence *= 1.0 + swing * ar
    cadence *= 1.0 + cadence_rng.uniform(-0.016, 0.016)    # 逐点小抖动
    # 允许超出设定区间一点点：区间约束的是"整场平均"，逐点被硬夹住反而看不出起伏
    pad = max(2.0, hi * swing * 0.6)
    return clamp(cadence, lo - pad, hi + pad)


def build_fixed_interval_distance_plan(
    target_distance: float,
    point_interval_s: int,
    profile: Dict[str, float],
    speed_range_ms: Tuple[float, float],
    movement_cycle_length: float,
    rng: random.Random,
    style: Optional[Dict[str, Any]] = None,
) -> Tuple[List[int], List[float]]:
    min_speed_ms, max_speed_ms = speed_range_ms
    if (
        not math.isfinite(min_speed_ms)
        or not math.isfinite(max_speed_ms)
        or min_speed_ms <= 0
        or max_speed_ms <= 0
    ):
        raise ValueError("固定采样区间的运动距离必须为有限正数")
    if not math.isfinite(movement_cycle_length) or movement_cycle_length <= 0:
        raise ValueError("movement_cycle_length 必须为有限正数")
    max_iterations = math.ceil(
        target_distance / max(0.3, min_speed_ms * PLAN_MIN_SPEED_FACTOR)
    ) + 20

    intervals: List[int] = []
    raw_distances: List[float] = []
    cumulative_distance = 0.0
    movement_progress_distance = 0.0
    total_movement_distance = 0.0          # 累计跑了多远：用来数"第几圈"

    for point_no in range(max_iterations):
        if point_no == 0:
            interval_s = 6
        else:
            # 真机是按 2 秒一档打点的：几乎清一色 2 秒，偶尔掉一帧到 3 秒。
            # 之前还有 4~6 秒的间隔——那会让相邻点跳十几米，画出来就是一段长折线加个尖角，
            # 平台的真实记录里根本没有这种点（456 个点 / 900 秒，正好 2 秒一个）。
            if rng.random() < 0.02:
                interval_s = 3
            else:
                interval_s = 2
        intervals.append(interval_s)

        progress = cumulative_distance / target_distance
        lap_progress = movement_progress_distance / movement_cycle_length
        lap_index = int(total_movement_distance // movement_cycle_length)
        speed_ms = simulate_speed_ms(
            profile=profile,
            progress=progress,
            point_no=point_no,
            lap_progress=lap_progress,
            speed_range_ms=speed_range_ms,
            rng=rng,
            lap_index=lap_index,
            style=style,
        )
        segment_distance_m = speed_ms * interval_s
        segment_distance_m *= rng.uniform(0.996, 1.004)
        # 只挡"完全离谱"的值；真正的快慢起伏要留着，平均配速最后由 normalize_run_times 对账
        segment_distance_m = clamp(
            segment_distance_m,
            min_speed_ms * PLAN_MIN_SPEED_FACTOR * interval_s,
            max_speed_ms * PLAN_MAX_SPEED_FACTOR * interval_s,
        )
        if not math.isfinite(segment_distance_m) or segment_distance_m <= 0:
            raise RuntimeError("距离规划产生了非有限或非正运动段")
        raw_distances.append(segment_distance_m)

        cumulative_distance += segment_distance_m
        total_movement_distance += segment_distance_m
        movement_progress_distance = (
            movement_progress_distance + segment_distance_m
        ) % movement_cycle_length
        if cumulative_distance >= target_distance - 1e-9:
            break
    else:
        raise RuntimeError(
            f"距离规划未达到目标: {cumulative_distance:.6f}/"
            f"{target_distance} 米"
        )

    excess_distance_m = cumulative_distance - target_distance
    floor_speed_ms = min_speed_ms * PLAN_MIN_SPEED_FACTOR
    adjustable_capacity = sum(
        max(0.0, distance - floor_speed_ms * intervals[i])
        for i, distance in enumerate(raw_distances)
    )

    if excess_distance_m <= adjustable_capacity + 1e-9:
        if adjustable_capacity > 0:
            adjusted_distances = [
                distance
                - excess_distance_m
                * max(0.0, distance - floor_speed_ms * intervals[i])
                / adjustable_capacity
                for i, distance in enumerate(raw_distances)
            ]
        else:
            adjusted_distances = list(raw_distances)
    else:
        scale = target_distance / cumulative_distance
        adjusted_distances = [
            distance * scale for distance in raw_distances
        ]

    residual = target_distance - sum(adjusted_distances)
    adjusted_distances[-1] += residual
    if any(
        not math.isfinite(distance) or distance <= 0
        for distance in adjusted_distances
    ):
        raise RuntimeError("距离规划产生了非有限或非正运动段")

    return intervals, adjusted_distances



# 终于可以轨迹生成了
RECORD_MIN_POINTS: int = 20            # 少于这么多点就不当"真实记录"看
RECORD_DRIFT_M: float = 0.35           # 每次回放整条轨迹随机平移（米），避免坐标每次完全一样


def load_recorded_run(json_path: str) -> Optional[Dict[str, Any]]:
    """识别"真机录制的轨迹"（yunForNewVersion 那种 pointsList），不是就返回 None。

    结构：{"data": {"pointsList": [{"point": "lon,lat", "speed": .., "runTime": ..,
                                  "runStep": .., "runMileage": .., "isFence": ..}]}}
    """
    if not os.path.exists(json_path):
        return None
    try:
        with open(json_path, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError):
        return None
    if isinstance(raw, dict):
        body = raw.get("data") if isinstance(raw.get("data"), dict) else raw
        items = body.get("pointsList") if isinstance(body, dict) else None
    elif isinstance(raw, list):
        items = raw
    else:
        items = None
    if not isinstance(items, list) or len(items) < RECORD_MIN_POINTS:
        return None

    points: List[Dict[str, Any]] = []
    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            return None
        try:
            lon, lat = (float(v) for v in str(item.get("point", "")).split(","))
        except (TypeError, ValueError):
            return None
        if not (-180.0 <= lon <= 180.0) or not (-90.0 <= lat <= 90.0):
            return None
        try:
            mileage = float(item.get("runMileage"))
            run_time = float(item.get("runTime"))
        except (TypeError, ValueError):
            return None
        if not math.isfinite(mileage) or not math.isfinite(run_time):
            return None
        try:
            step = float(item.get("runStep", 0) or 0)
        except (TypeError, ValueError):
            step = 0.0
        try:
            speed = float(item.get("speed", 0) or 0)
        except (TypeError, ValueError):
            speed = 0.0
        points.append({"lon": lon, "lat": lat, "mileage": mileage, "time": run_time,
                       "step": step, "speed": speed, "index": idx})

    # 里程/时间必须单调（真机 GPS 偶尔抖动，这里做一次清洗）
    cleaned: List[Dict[str, Any]] = []
    for item in points:
        if cleaned and item["mileage"] <= cleaned[-1]["mileage"]:
            continue
        cleaned.append(item)
    if len(cleaned) < RECORD_MIN_POINTS:
        return None
    return {"points": cleaned, "source": json_path}


def recorded_run_to_route(rec: Dict[str, Any],
                          min_lap_m: float = 100.0) -> Tuple[List[GPSPoint], RouteMode]:
    """把一条真机记录切成"一圈跑道"，交给正常的合成管线去重新生成轨迹。

    真机记录通常是"同一圈跑 N 遍"：这里找**第一次回到起点**（限差内）的位置切一刀，
    得到一圈闭合走线；一路没回来就当成单向路线（折返用）。

    为什么不再"原样回放"：原样回放等于把上一次的坐标、配速、噪声一起复制一遍，
    两个账号同跑时一眼就是同一份数据。现在只借它的**形状**——起点、车道、
    波动、配速曲线都由 `generate_track_points` 重新抽，所以同一份记录每次跑出来的
    都是一条新的轨迹。
    """
    raw = rec.get("points") or []
    if len(raw) < 8:
        raise ValueError("录制轨迹点数不足（至少 8 个）")
    pts: List[GPSPoint] = []
    for item in raw:
        point = (float(item["lon"]), float(item["lat"]))
        if not (-180.0 <= point[0] <= 180.0) or not (-90.0 <= point[1] <= 90.0):
            raise ValueError("录制轨迹里有非法经纬度")
        if not pts or geodesic_distance_m(pts[-1], point) >= 0.5:
            pts.append(point)
    if len(pts) < 8:
        raise ValueError("录制轨迹有效点不足（至少 8 个）")

    cumulative = build_cumulative_distances(pts)
    total = cumulative[-1]
    if total <= 0:
        raise ValueError("录制轨迹里程无效")

    # "回到起点"的限差：GPS 噪声通常 1~3 米，取总里程的 0.4%（最少 6 米）
    tolerance = max(6.0, total * 0.004)
    min_length = max(min_lap_m, total * 0.15)
    for i in range(2, len(pts)):
        if cumulative[i] < min_length:
            continue
        if geodesic_distance_m(pts[i], pts[0]) <= tolerance:
            route = pts[: i + 1]
            try:
                return ensure_closed_loop(route, max_closure_gap_m=max(8.0, tolerance * 2)), "loop"
            except ValueError:
                break
    # 一路没回到起点：单向路线，折返着跑
    return prepare_open_route(pts), "out_and_back"


def recorded_run_to_track_points(rec: Dict[str, Any], target_distance: int,
                                 drift_m: float = RECORD_DRIFT_M,
                                 rng: Optional[random.Random] = None,
                                 start_epoch_s: Optional[int] = None,
                                 pace_range_min_per_km: Optional[Tuple[float, float]] = None,
                                 ) -> List[TrackPoint]:
    """把真机录制的一条轨迹**原样**变成上报用的点序列（截断/补足到目标里程，保留真实走线）。

    注意：`generate_track_points` 默认已经不走这条路了——录制轨迹现在会先被
    `recorded_run_to_route` 切成"一圈跑道"，再由合成管线重新抽噪声与配速。
    这个函数留作"完全照抄某一次记录"的严格回放接口（调试/比对用）。
    """
    rng = rng or random.Random()
    pts = rec["points"]
    total = pts[-1]["mileage"]
    if total <= 0:
        raise ValueError("录制轨迹里程无效")

    # 整条轨迹随机平移一点点：同一个文件重复用也不会每次坐标一模一样
    angle = rng.uniform(0.0, math.pi * 2.0)
    lat0 = sum(p["lat"] for p in pts) / len(pts)
    d_lat = drift_m * math.sin(angle) / METERS_PER_DEG_LAT
    d_lon = drift_m * math.cos(angle) / (METERS_PER_DEG_LAT * max(0.2, math.cos(math.radians(lat0))))

    def scale_entry(item: Dict[str, Any], mile: float) -> Dict[str, Any]:
        out = dict(item)
        out["mileage"] = mile
        out["lon"] = item["lon"] + d_lon
        out["lat"] = item["lat"] + d_lat
        return out

    picked: List[Dict[str, Any]] = []
    scale = 1.0
    if total < target_distance:                 # 录制得比目标短：整条按比例"拉长"里程，不重复轨迹
        scale = target_distance / total
    for item in pts:
        mile = item["mileage"] * scale
        if mile > target_distance:
            break
        picked.append(scale_entry(item, mile))

    # 末尾补一个正好落在目标里程上的点（沿用最后一段的方向与配速）
    if not picked or picked[-1]["mileage"] < target_distance:
        last = picked[-1] if picked else scale_entry(pts[0], 0.0)
        prev = picked[-2] if len(picked) > 1 else last
        step_m = max(1.0, last["mileage"] - prev["mileage"])
        remain = target_distance - last["mileage"]
        ratio = remain / step_m
        new_lon = last["lon"] + (last["lon"] - prev["lon"]) * ratio
        new_lat = last["lat"] + (last["lat"] - prev["lat"]) * ratio
        new_time = last["time"] + max(1.0, (last["time"] - prev["time"]) * ratio)
        new_step = last["step"] + max(1.0, (last["step"] - prev["step"]) * ratio)
        picked.append({"lon": new_lon, "lat": new_lat, "mileage": float(target_distance),
                       "time": new_time, "step": new_step,
                       "speed": last.get("speed", 0.0), "index": len(picked)})

    # 配速重算：录制平均配速不在你设的区间里，就整体缩放时间（形状不变）
    time_scale = 1.0
    if pace_range_min_per_km:
        low, high = sorted(float(v) for v in pace_range_min_per_km)
        span = float(picked[-1]["mileage"] - picked[0]["mileage"]) / 1000.0
        used_s = float(picked[-1]["time"] - picked[0]["time"])
        if span > 0 and used_s > 0:
            used_pace = (used_s / 60.0) / span
            if not (low <= used_pace <= high):
                target_pace = rng.uniform(low, high)
                time_scale = target_pace / used_pace

    # times/steps 必须严格递增，pace 用录制里的真实速度
    out: List[TrackPoint] = []
    prev_time = 0.0
    prev_step = 0.0
    epoch = int(start_epoch_s or 0)
    for i, item in enumerate(picked):
        run_time = int(round(item["time"] * time_scale))
        if i == 0:
            run_time = max(1, run_time)
        elif run_time <= prev_time:
            run_time = int(prev_time) + 1
        run_step = int(round(item["step"])) if item["step"] else int(round(item["mileage"] / 1.0))
        if i > 0 and run_step <= prev_step:
            run_step = int(prev_step) + 1
        speed = float(item.get("speed") or 0.0)
        if speed <= 0:
            dm = float(item["mileage"]) - (float(picked[i - 1]["mileage"]) if i else 0.0)
            dt = float(run_time) - prev_time if i else float(run_time)
            speed = dm / dt if dt > 0 else 2.5
        out.append({
            "longitude": item["lon"],
            "latitude": item["lat"],
            "run_mileage_m": float(item["mileage"]),
            "run_time": run_time,
            "run_step": run_step,
            "pace": speed,
            "ts": str(epoch + run_time) if epoch else str(run_time),
        })
        prev_time, prev_step = float(run_time), float(run_step)
    return out


def clamp_points_into_fence(base_points: Sequence[GPSPoint],
                            points: Sequence[GPSPoint],
                            fence: Sequence[GPSPoint]) -> List[GPSPoint]:
    """把越界的点朝原轨迹方向拉回来，直到进围栏（原轨迹自己就在外面时无能为力）。"""
    if not fence:
        return list(points)
    out: List[GPSPoint] = []
    for base_pt, pt in zip(base_points, points):
        if point_in_polygon(pt, fence):
            out.append(pt)
            continue
        low, high = 0.0, 1.0
        for _ in range(20):
            mid = (low + high) / 2.0
            cand = (base_pt[0] + (pt[0] - base_pt[0]) * mid,
                    base_pt[1] + (pt[1] - base_pt[1]) * mid)
            if point_in_polygon(cand, fence):
                low = mid
            else:
                high = mid
        out.append((base_pt[0] + (pt[0] - base_pt[0]) * low,
                    base_pt[1] + (pt[1] - base_pt[1]) * low))
    return out


def clamp_step(points: List[TrackPoint], max_step_m: float = 15.0,
               speed_cap_ms: float = 4.2) -> List[TrackPoint]:
    """相邻上报点之间不允许出现不合理的跳（真机最大约 14.5 米）。"""
    for prev, cur in zip(points, points[1:]):
        step = geodesic_distance_m((prev["longitude"], prev["latitude"]),
                                   (cur["longitude"], cur["latitude"]))
        dt = max(1.0, float(cur["run_time"]) - float(prev["run_time"]))
        limit = min(max_step_m, max(2.0, speed_cap_ms * dt)) * 0.999
        if step > limit > 0:
            k = limit / step
            cur["latitude"] = prev["latitude"] + (cur["latitude"] - prev["latitude"]) * k
            cur["longitude"] = prev["longitude"] + (cur["longitude"] - prev["longitude"]) * k
    return points


def fix_fast_segments(points: List[TrackPoint], max_speed_ms: float = 4.2) -> List[TrackPoint]:
    """有的采样段"里程涨了 6 米、时间只过了 1 秒"，折成 22 km/h，一眼假。

    这里按里程反推需要多少秒，把这一刻之后的时间整体往后推（几何不动）。
    之后 normalize_run_times 再统一缩放到基准配速。
    """
    shift = 0
    for i in range(1, len(points)):
        prev, cur = points[i - 1], points[i]
        dm = float(cur["run_mileage_m"]) - float(prev["run_mileage_m"])
        dt = int(cur["run_time"]) - int(prev["run_time"])
        if dm <= 0 or dt <= 0:
            continue
        need = int(math.ceil(dm / max(0.5, max_speed_ms)))
        if dt < need:
            extra = need - dt
            for later in points[i:]:
                later["run_time"] = int(later["run_time"]) + extra
            shift += extra
    return points


def rebalance_segment_times(points: List[TrackPoint], max_speed_ms: float = 4.2,
                            max_iterations: int = 40) -> List[TrackPoint]:
    """修掉"1 秒跑 9 米"这类取整 artifact，但**总时长一分不变**。

    ``normalize_run_times`` 按基准配速缩时间时，个别 2~4 秒的采样段会被压成 1 秒，
    折算出来像瞬移。用 ``fix_fast_segments`` 直接补时间会把整场往后推——实测 2 km
    能多出 50 秒，平均配速从 8.1 飘到 8.55，正分割的圈速顺序也被抹平。

    这里改成：给超速的段补时间，同时从所有段等比例扣回来，总时长保持原值。
    做法是对"统一提速系数 c"做二分——每段至少 ``里程/上限`` 秒，其余按 ``原时长/c``
    分配，总和恰好等于原总时长。
    """
    if len(points) < 3 or max_speed_ms <= 0:
        return points
    dist = [float(b["run_mileage_m"]) - float(a["run_mileage_m"])
            for a, b in zip(points, points[1:])]
    dt = [max(1, int(round(float(b["run_time"]) - float(a["run_time"]))))
          for a, b in zip(points, points[1:])]
    total = sum(dt)
    if total <= 0:
        return points
    # 没有超速段就原样返回：重新分配秒数会改变各段时长分布，
    # 进而让分段步频、分段配速跟着变（没必要动的就别动）
    if max(d / float(step) for d, step in zip(dist, dt)) <= max_speed_ms:
        return points

    floor = [max(2, int(math.ceil(d / max_speed_ms))) for d in dist]   # 真机 2 秒一档，不压到 1 秒
    if sum(floor) > total:
        # 每段都贴着速度上限也塞不进总时长：把上限放宽到"刚好可行"
        limit = sum(dist) / float(total)
        floor = [max(2, int(math.ceil(d / max(limit, 0.5)))) for d in dist]

    lo, hi = 0.05, 50.0

    def total_at(speed_scale: float) -> float:
        return sum(max(f, d / speed_scale) for d, f in zip(dist, floor))

    for _ in range(max_iterations):
        mid = (lo + hi) / 2.0
        if total_at(mid) > total:
            lo = mid
        else:
            hi = mid
    scale = (lo + hi) / 2.0

    raw = [max(f, d / scale) for d, f in zip(dist, floor)]

    # 整数分配用"累计取整"：每段取到当前累计值四舍五入的差，
    # 这样任意前缀的累计误差都在 0.5 秒以内，不会把余数系统性地分给前半程。
    # （早先按小数部分排序补零头，同分时稳定排序偏向靠前的段，等于给前半程偷偷加时间，
    #   实测能把 1.05 的正分割抹成 1.00。）
    ints: List[int] = []
    acc = 0.0
    prev_int = 0
    for value in raw:
        acc += value
        current = int(round(acc))
        step = current - prev_int
        if step < 1:
            step = 1
        ints.append(step)
        prev_int += step

    overflow = sum(ints) - int(total)
    if overflow > 0:
        # 保底抬高了总和：从余量最大的几段里各扣回 1 秒
        order = sorted(range(len(ints)), key=lambda i: ints[i] - floor[i], reverse=True)
        for idx in order:
            if overflow <= 0:
                break
            if ints[idx] > max(1, floor[idx]):
                ints[idx] -= 1
                overflow -= 1

    # 用累计和收口，别再强行把末点拉回 total：一旦 min-1 保底让总和超出，
    # 强行拉回就会让末点时间比前一个点还早（批次的"累计值必须递增"会当场炸）
    times: List[int] = []
    running = 0
    for step in ints:
        running += max(1, int(step))
        times.append(running)

    base_time = float(points[0]["run_time"])
    for point, when in zip(points[1:], times):
        point["run_time"] = int(base_time + when)
    return points


def add_reported_speed_texture(points: List[TrackPoint], rng: random.Random,
                               noise_pct: float = 7.0, glitch_pct: float = 1.2,
                               max_speed_ms: float = 0.0
                               ) -> List[TrackPoint]:
    """给"上报的里程增量"加真机 GPS 的味道：每段抖 ±noise%，偶尔一根尖峰或掉一格。

    平台的速度曲线是拿每个点的里程增量除以时间画出来的，所以只改速度模型出不来真人那种毛刺。
    这里改的是**里程增量的形状**：总里程一分不少、单调不减，但逐点速度会出现右偏的抖动
    和几根竖线（真机实测 4.4~22.2 km/h，中位 10.1、均值 8.0——中位比均值高，就是右偏）。
    """
    if len(points) < 3 or (noise_pct <= 0 and glitch_pct <= 0):
        return points
    dist = [float(b["run_mileage_m"]) - float(a["run_mileage_m"])
            for a, b in zip(points, points[1:])]
    spans = [max(1.0, float(b["run_time"]) - float(a["run_time"]))
             for a, b in zip(points, points[1:])]
    total = sum(dist)
    if total <= 0:
        return points
    sigma = max(0.0, float(noise_pct)) / 100.0
    spike_p = max(0.0, float(glitch_pct)) / 100.0
    walk = 0.0
    shaped: List[float] = []
    for index, value in enumerate(dist):
        if value <= 0:
            shaped.append(0.0)
            continue
        walk = walk * 0.55 + rng.uniform(-1.0, 1.0) * sigma
        factor = max(0.25, 1.0 + walk)
        roll = rng.random()
        if roll < spike_p:                     # 尖峰：App 上就是那一根竖线
            # 上限从 2.6 收到 2.2：2.6 时 2 秒一段会把瞬时速度顶到 31 km/h，
            # 平台口径的"最快单段 ≤9 m/s"只剩一点点余量。
            factor *= rng.uniform(1.45, 2.2)
        elif roll < spike_p * 1.6:             # 偶尔掉一格（多路径丢点）
            factor *= rng.uniform(0.35, 0.62)
        if max_speed_ms > 0:
            # 尖峰不许把单段速度顶穿上限：这一段最多走 max_speed_ms × 本段秒数。
            # 少掉的里程会由下面的整体缩放补到别的段上，总里程不变。
            cap_m = max_speed_ms * spans[index]
            if value * factor > cap_m:
                factor = max(1.0, cap_m / value)
        shaped.append(value * factor)
    scaled = sum(shaped)
    if scaled <= 0:
        return points
    scale = total / scaled
    start = float(points[0]["run_mileage_m"])
    running = start
    for point, value in zip(points[1:], shaped):
        running += max(0.02, value * scale)
        point["run_mileage_m"] = running
    points[-1]["run_mileage_m"] = start + total     # 末点对齐，别让累计误差吃掉目标里程
    return points


def rebuild_run_steps(points: List[TrackPoint]) -> List[TrackPoint]:
    """按"最终时长 × 每个点的步频"重算步数。

    步数原先是在排时间表时按"规划间隔"累加的，之后 time 归一、起止补点都会改时长，
    两边一旦不一致，分段（每 61 点一包）步频就会一包 180、一包 123——平台按包算步频的话
    这就是明显异常。这里统一用最终时间重算，分段步频就跟着真实步频走。
    """
    if len(points) < 2:
        return points
    steps = float(points[0]["run_step"])
    for prev, cur in zip(points, points[1:]):
        span = max(0, int(cur["run_time"]) - int(prev["run_time"]))
        cadence = float(cur.get("cadence_spm") or prev.get("cadence_spm") or 0.0)
        steps += cadence / 60.0 * span
        cur["run_step"] = int(round(steps))
    return points


def quantize_run_steps(points: List[TrackPoint],
                       bucket: int = 5,
                       lag_pct: float = 2.0,
                       rng: Optional[random.Random] = None) -> List[TrackPoint]:
    """按"真机档位"改写步数，让平台算出来的步频像真机那样是阶梯而不是连续曲线。

    真机 App 存的是整数步数、两秒打一个点，所以平台看到的步频只能落在 30 spm 的格子上
    （150 / 120 / 180 …）。这里照做：

    - 每 ``bucket`` 个点取一次目标步频，吸附到最近的 30 的倍数；
    - 每个点的步数 = round(档位 × 该点时长 / 60) —— 2 秒点就是恒定 5 步（150 spm），
      平台看过去是一条平台；
    - 偶尔来一次"漏计/双计"（这一拍的步数攒到下一拍），真机数据里大量存在这种点。
    """
    if len(points) < bucket + 2:
        return points
    spans = [max(1, int(points[i + 1]["run_time"]) - int(points[i]["run_time"]))
             for i in range(len(points) - 1)]
    deltas = [int(points[i + 1]["run_step"]) - int(points[i]["run_step"]) for i in range(len(points) - 1)]
    out = list(deltas)
    for start in range(0, len(out), bucket):
        chunk_spans = spans[start:start + bucket]
        total_span = sum(chunk_spans)
        if total_span <= 0:
            continue
        cadence = sum(out[start:start + bucket]) / (total_span / 60.0)
        grid = max(60.0, 30.0 * round(cadence / 30.0))     # 吸附到真机档位
        for k, span in enumerate(chunk_spans):
            out[start + k] = max(0, int(round(grid * span / 60.0)))
    # 漏计/双计：把这一拍的步数挪到下一拍（总步数不变，但平台会看到 0 和一次双计）
    if lag_pct > 0 and rng is not None:
        for i in range(len(out) - 1):
            if out[i] > 0 and rng.random() * 100.0 < lag_pct:
                out[i + 1] += out[i]
                out[i] = 0
    steps = int(points[0]["run_step"])
    for i, delta in enumerate(out):
        steps += max(0, delta)
        points[i + 1]["run_step"] = steps
    return points


def normalize_cadence(points: List[TrackPoint],
                      cadence_range: Optional[Tuple[float, float]]) -> List[TrackPoint]:
    """最后把整场平均步频收进设定区间（起止站着的时间也会稀释步频，所以要放在最后）。"""
    if not cadence_range or len(points) < 2:
        return points
    lo, hi = sorted(cadence_range)
    total_steps = float(points[-1]["run_step"] - points[0]["run_step"])
    total_min = float(points[-1]["run_time"] - points[0]["run_time"]) / 60.0
    if total_steps <= 0 or total_min <= 0:
        return points
    cadence = total_steps / total_min
    target = min(max(cadence, lo + 1.0), hi - 1.0)
    k = target / cadence
    if abs(k - 1.0) <= 0.005:
        return points
    prev_step = 0.0
    for point in points:
        point["run_step"] = max(int(prev_step), int(round(float(point["run_step"]) * k)))
        prev_step = float(point["run_step"])
    return points


def add_gps_noise(points: List[TrackPoint], rng: random.Random,
                  sigma_m: float = 1.2, ar: float = 0.65,
                  glitch_p: float = 0.002,
                  fence: Optional[Sequence[GPSPoint]] = None) -> List[TrackPoint]:
    """给"上报的定位点"逐点加 GPS 噪声：真机的轨迹从来不是一条矢量线。

    - 噪声是**相关**的（AR(1)）：相邻几个点一起偏，看起来像 GPS 漂移而不是白噪声；
    - 偶尔来一个 1.2~2.4 米的跳点（树荫/楼边多路径），走两步又回来；
    - 只改坐标，不改里程/时间，所以不影响成绩口径；有围栏时朝原位拉回来。

    `ar` 决定漂移的"记忆长度"：0.85 时理论标准差是 σ 的 1.9 倍（σ=1.3 → 2.5 米），
    整圈看起来像在两条道之间来回摆；降到 0.65 后标准差约 σ×1.3，只在自己那条道里抖。
    """
    if sigma_m <= 0 or not points:
        return points
    lat0 = sum(p["latitude"] for p in points) / len(points)
    cos_lat = max(0.2, math.cos(math.radians(lat0)))
    k_lat = 1.0 / METERS_PER_DEG_LAT
    k_lon = 1.0 / (METERS_PER_DEG_LAT * cos_lat)
    n_lat = n_lon = 0.0
    for point in points:
        n_lat = ar * n_lat + rng.gauss(0.0, sigma_m)
        n_lon = ar * n_lon + rng.gauss(0.0, sigma_m)
        d_lat = n_lat * k_lat
        d_lon = n_lon * k_lon
        if rng.random() < glitch_p:
            angle = rng.uniform(0.0, math.pi * 2.0)
            jump = rng.uniform(1.2, 2.4)
            d_lat += jump * math.sin(angle) * k_lat
            d_lon += jump * math.cos(angle) * k_lon
        base_lat, base_lon = point["latitude"], point["longitude"]
        point["latitude"] = base_lat + d_lat
        point["longitude"] = base_lon + d_lon
        if fence and not point_in_polygon((point["longitude"], point["latitude"]), fence):
            low, high = 0.0, 1.0
            for _ in range(14):
                mid = (low + high) / 2.0
                cand = (base_lon + d_lon * mid, base_lat + d_lat * mid)
                if point_in_polygon(cand, fence):
                    low = mid
                else:
                    high = mid
            point["longitude"] = base_lon + d_lon * low
            point["latitude"] = base_lat + d_lat * low
    return points


def add_start_stop_jitter(points: List[TrackPoint], rng: random.Random,
                          ahead: int = 2, after: int = 2,
                          fence: Optional[Sequence[GPSPoint]] = None) -> List[TrackPoint]:
    """真人按下开始后不会立刻迈步、跑完也会站着喘两下：起止各补一两个"原地抖"的点。

    里程不变（起止重量 = 0），整场时间整体后移 `1 + ahead×间隔`，末尾再补 after 个点。

    为什么必须整体后移：第一条真实轨迹段本身就是"6 秒倒计时"，按 3 m/s 走了 18 米。
    如果只把站位点塞进这 6 秒里、时间不动，那么"站着 → 第一个点"这一段就变成
    "2 秒走 18 米"（9.1 m/s），平台口径的"最快单段 ≤9 m/s"直接被顶穿。
    后移之后这一段是 8 秒走 18 米（2.3 m/s），既像样又留了余量。
    """
    if len(points) < 4 or (ahead <= 0 and after <= 0):
        return points
    interval = max(1, int(points[1]["run_time"] - points[0]["run_time"]))
    shift = 1 + ahead * interval

    def jittered(base: TrackPoint, when: int) -> TrackPoint:
        lat = base["latitude"] + rng.uniform(-0.9, 0.9) / METERS_PER_DEG_LAT
        lon = base["longitude"] + rng.uniform(-0.9, 0.9) / (METERS_PER_DEG_LAT * 0.85)
        if fence and not point_in_polygon((lon, lat), fence):
            # 原地抖动也不能抖出跑区：朝原位拉回来
            low, high = 0.0, 1.0
            for _ in range(16):
                mid = (low + high) / 2.0
                cand_lon = base["longitude"] + (lon - base["longitude"]) * mid
                cand_lat = base["latitude"] + (lat - base["latitude"]) * mid
                if point_in_polygon((cand_lon, cand_lat), fence):
                    low = mid
                else:
                    high = mid
            lon = base["longitude"] + (lon - base["longitude"]) * low
            lat = base["latitude"] + (lat - base["latitude"]) * low
        out = dict(base)
        out.update({"longitude": lon, "latitude": lat, "run_time": when, "pace": 0.0})
        return out  # type: ignore[return-value]

    first, last = points[0], points[-1]
    lead: List[TrackPoint] = []
    for k in range(max(0, ahead)):
        point = jittered(first, 1 + k * interval)
        point["run_mileage_m"] = 0.0          # 起跑线原地站着，里程不动
        point["run_step"] = 0
        lead.append(point)
    shifted = [{**p, "run_time": int(p["run_time"]) + shift} for p in points]
    tail = [jittered(last, int(last["run_time"]) + shift + (k + 1) * interval)
            for k in range(max(0, after))]
    return lead + shifted + tail  # type: ignore[operator]


def assert_points_inside_fence(points: Sequence[Any], fence: Sequence[GPSPoint]) -> None:
    """校验：每个上报点都必须在跑区围栏里，出去就报错（而不是悄悄发出去）。"""
    if not fence:
        return
    outside = [p for p in points
               if not point_in_polygon((p["longitude"], p["latitude"]), fence)]
    if outside:
        worst = outside[0]
        raise ValueError(
            f"有 {len(outside)} 个点跑出了跑区围栏，例如 "
            f"({worst['longitude']:.7f},{worst['latitude']:.7f})"
        )


def generate_track_points(
    target_distance: int,
    ra_name: str,
    json_dir: str,
    point_interval_s: int,
    stride_range: Tuple[float, float],
    pace_range_min_per_km: Tuple[float, float],
    random_seed: Optional[int] = None,
    start_epoch_s: Optional[int] = None,
    route_mode: RouteMode = DEFAULT_ROUTE_MODE,
    style: Optional[Dict[str, Any]] = None,
    cadence_range_spm: Tuple[float, float] = DEFAULT_CADENCE_RANGE_SPM,
    fence: Any = None,
    variant_key: str = "",
    track_files: Optional[List[str]] = None,   # 界面勾选的轨迹（空 = 无可用轨迹）
    lane_m: float = 0.0,        # 多账号同跑时的车道偏移（沿法向，米）；单跑保持 0
    replay_points: Optional[List[dict]] = None,   # 真机回放：临时点集，不走文件、不入轨迹池
) -> List[TrackPoint]:
    if point_interval_s != DEFAULT_POINT_INTERVAL_S:
        raise ValueError(
            f"软件固定每 {DEFAULT_POINT_INTERVAL_S} 秒取点，"
            f"point_interval_s 必须为 {DEFAULT_POINT_INTERVAL_S}"
        )
    if target_distance <= 0:
        raise ValueError("target_distance 必须大于 0")
    if not isinstance(route_mode, str) or route_mode not in VALID_ROUTE_MODES:
        raise ValueError(
            f"route_mode 必须是以下值之一: {sorted(VALID_ROUTE_MODES)}"
        )

    style = normalize_style(style)
    validate_range_tuple("cadence_range_spm", cadence_range_spm)
    fence_points = parse_fence(fence)          # 没有围栏就是空列表，按米数兜底

    random_source = random.Random(random_seed)
    if replay_points:
        # 真机回放是"临时方案"：点集只活在内存里，不落盘、不参与轨迹池的抽取。
        src_points, route_mode = recorded_run_to_route({"points": list(replay_points)})
        json_paths = []
    else:
        json_paths = list_all_json_files(json_dir)
    # 界面上勾了一组轨迹就只在这组里抽（南北操场各存多条时就靠这个）；
    # 一条没勾=没有可用轨迹。
    if track_files:
        json_paths = pick_tracks_by_names(json_paths, track_files, ra_name)
    json_path = "" if replay_points else random_source.choice(json_paths)

    # ① 这个文件要是"真机录制的轨迹"（pointsList）：只借它的**走线形状**，
    #    切成一圈之后照样走下面的合成管线（重新抽起点、车道、波动、配速、噪声）。
    #    以前这里直接 return 一份原样回放，等于把上一次的坐标整份复制，
    #    既看不出"新跑了一次"，两个账号同跑时还会撞成同一条线。
    if not replay_points:
        recorded = load_recorded_run(json_path)
        if recorded is not None:
            src_points, route_mode = recorded_run_to_route(recorded)
        else:
            src_points = load_track_points_from_json(json_path)

    base_route, resolved_route_mode = prepare_route_points(
        src_points,
        route_mode=route_mode,
    )
    # 起点每跑一次都重新抽：同一个账号多次提交也不会总从同一个点出发。
    # 账号标识只负责车道（避免同批账号完全重合），不再固定起点，也不改变方向。
    if resolved_route_mode == "loop":
        # 方向严格按用户绘制时的点序；起点仍然每次随机，但不反转整条环线。
        base_route = rotate_closed_route(
            base_route,
            random_source.randrange(max(1, len(base_route) - 1)),
        )
    # 手绘折线 → 平滑曲线：不然模拟轨迹会跟着折角走，像多边形。
    # 把你画的跑道拟合成一条光滑闭合曲线（只留前 10 个谐波）：不管原轨迹多少点，
    # 出来的都是曲率连续的弯道，再往上叠 GPS 抖动，才是"沿着弧线跑"。
    base_route = fit_smooth_loop(base_route, harmonics=10, samples=720)

    speed_range_ms = pace_range_to_speed_range(pace_range_min_per_km)
    open_start_phase = 0.0

    if resolved_route_mode == "loop":
        base_route_cumulative = build_cumulative_distances(base_route)
        variation_seed = (
            None
            if random_seed is None
            else random_seed ^ 0x5DEECE66D
        )
        variation_rng = random.Random(variation_seed)
        # 车道由调用方显式给（多账号批量时按序号对称排开），单跑就是 0。
        # 以前是拿账号哈希算一条**固定**车道——那本身就是"整场单向偏 1 米"，
        # 单账号跑出来永远是同一个方向，正是"单边偏移"的来源之一。
        lane_offset = float(lane_m)
        lap_length = base_route_cumulative[-1]
        # 整场共用一张"走线场"：偏移随累计里程连续变化，每圈跑到同一点时天然不同
        route_field = fit_field_scale(
            base_route, base_route_cumulative, fence_points or [],
            int(target_distance / max(1.0, lap_length)) + 3, style, variation_rng,
            lane_m=lane_offset, run_span_m=float(target_distance),
        )
        route_offset_m = 0.0
        route_points: List[GPSPoint] = []
        route_cumulative: List[float] = []
        first_lap_points = apply_lap_variation(
            base_route,
            lap_no=0,
            rng=variation_rng,
            base_cumulative_distances=base_route_cumulative,
            style=style,
            fence=fence_points,
            field=route_field,
            route_offset_m=route_offset_m,
        )
        append_closed_lap_to_continuous_route(
            route_points,
            route_cumulative,
            first_lap_points,
        )
        movement_cycle_length = route_cumulative[-1]
        next_lap_no = 1
        route_offset_m += lap_length
    else:
        route_points = apply_open_route_variation(
            base_route,
            rng=random_source,
            style=style,
            fence=fence_points,
        )
        route_cumulative = build_cumulative_distances(route_points)
        movement_cycle_length = route_cumulative[-1] * 2.0
        if len(route_cumulative) > 1:
            # 每一次都从当前选中的轨迹里随机抽一个起点；
            # 但只沿用户绘制的方向前进，不再按账号选择反向。
            idx = random_source.randrange(len(route_cumulative) - 1)
            open_start_phase = route_cumulative[idx]

        # 6s是因为有三秒倒计时加gps还要三秒 最近才想明白 之前没注意
    # 抽人 + 排时间表，最多试 PLAN_SPLIT_ATTEMPTS 次，挑一个"后半程确实更慢"的。
    # 生成一次只要 0.1 秒，重抽比事后补救稳：既保证正分割，又不用改一遍几何。
    # 用户要的是匀速跑（掉速/疲劳都 0）时只排一次，不折腾。
    _style_now = normalize_style(style)
    wants_split = (_style_now["fatigue_dip_pct"] > 0.5) or (_style_now["lap_drift_pct"] > 0.5)
    best_plan = None
    for attempt in range(PLAN_SPLIT_ATTEMPTS if wants_split else 1):
        attempt_profile = init_runner_profile(
            stride_range=stride_range,
            pace_range_min_per_km=pace_range_min_per_km,
            rng=random_source,
            style=style,
            target_distance=float(target_distance),
        )
        attempt_intervals, attempt_distances = build_fixed_interval_distance_plan(
            target_distance=target_distance,
            point_interval_s=point_interval_s,
            profile=attempt_profile,
            speed_range_ms=speed_range_ms,
            movement_cycle_length=movement_cycle_length,
            rng=random_source,
            style=style,
        )
        # 两遍规划：第一遍按模型自然跑出来会偏慢（掉速段多、冲刺少），
        # 与其事后压缩时间（那会把 2 秒的间隔压成 1 秒、让每点速度变成锯齿），
        # 不如直接把人调快/调慢一点，让自然平均配速就贴着基准配速。
        natural_pace = (sum(attempt_intervals) / 60.0) / (sum(attempt_distances) / 1000.0)
        base_pace = float(attempt_profile.get("base_pace") or 0.0)
        if base_pace > 0 and abs(natural_pace - base_pace) / base_pace > 0.01:
            attempt_profile["base_speed_ms"] *= natural_pace / (base_pace * 0.985)   # 偏慢就调快，偏快就调慢
            attempt_profile["base_pace"] = base_pace
            attempt_intervals, attempt_distances = build_fixed_interval_distance_plan(
                target_distance=target_distance,
                point_interval_s=point_interval_s,
                profile=attempt_profile,
                speed_range_ms=speed_range_ms,
                movement_cycle_length=movement_cycle_length,
                rng=random_source,
                style=style,
            )
        ratio = plan_split_ratio(attempt_distances, attempt_intervals, target_distance)
        gap = abs(ratio - SPLIT_TARGET_RATIO)
        if best_plan is None or gap < best_plan[0]:
            best_plan = (gap, attempt_profile, attempt_intervals, attempt_distances)
        if SPLIT_ACCEPT_RANGE[0] <= ratio <= SPLIT_ACCEPT_RANGE[1]:
            break
    _, profile, intervals, segment_distances = best_plan

    elapsed_time = 0
    run_step = 0
    step_accumulator = 0.0
    cumulative_distance = 0.0
    movement_progress_distance = open_start_phase
    track_points: List[TrackPoint] = []

    for segment_index, segment_distance_target_m in enumerate(segment_distances):
        interval_s = intervals[segment_index]
        lap_index = int(movement_progress_distance // movement_cycle_length)
        if resolved_route_mode == "loop":
            route_buffer_m = max(
                movement_cycle_length,
                segment_distance_target_m * 8.0,
            )
            while (
                route_cumulative[-1] - movement_progress_distance
                < route_buffer_m
            ):
                next_lap_points = apply_lap_variation(
                    base_route,
                    lap_no=next_lap_no,
                    rng=variation_rng,
                    base_cumulative_distances=base_route_cumulative,
                    style=style,
                    fence=fence_points,
                    field=route_field,
                    route_offset_m=route_offset_m,
                )
                append_closed_lap_to_continuous_route(
                    route_points,
                    route_cumulative,
                    next_lap_points,
                )
                route_offset_m += lap_length
                next_lap_no += 1

            (
                movement_progress_distance,
                point,
                actual_gps_distance_m,
            ) = advance_on_continuous_route_by_gps_distance(
                points=route_points,
                cumulative_distances=route_cumulative,
                current_route_distance_m=movement_progress_distance,
                target_gps_distance_m=segment_distance_target_m,
            )
            if not math.isclose(
                actual_gps_distance_m,
                segment_distance_target_m,
                rel_tol=0.0,
                abs_tol=1e-6,
            ):
                raise RuntimeError(
                    "GPS 采样距离求解误差过大: "
                    f"{actual_gps_distance_m:.9f}/"
                    f"{segment_distance_target_m:.9f} 米"
                )
        else:
            (
                movement_progress_distance,
                point,
                _,
            ) = advance_on_out_and_back_route(
                points=route_points,
                cumulative_distances=route_cumulative,
                current_phase_m=movement_progress_distance,
                travel_distance_m=segment_distance_target_m,
            )

        segment_distance_m = segment_distance_target_m

        # 步数 = 步频(步/分) / 60 * 时长；步频由速度/步幅反推后夹回设定区间
        cadence_spm = simulate_cadence_spm(
            profile=profile,
            speed_ms=segment_distance_m / interval_s,
            lap_index=lap_index,
            cadence_range_spm=cadence_range_spm,
            rng=random_source,
            swing_pct=float((style or {}).get("cadence_swing_pct", 8.0)),
        )
        step_accumulator += cadence_spm / 60.0 * interval_s
        run_step = max(run_step, int(round(step_accumulator)))

        cumulative_distance += segment_distance_m
        if segment_index == len(segment_distances) - 1:
            cumulative_distance = float(target_distance)
        elapsed_time += interval_s
        pace = compute_pace_min_per_km(segment_distance_m, interval_s)

        track_points.append({
            "longitude": float(point[0]),
            "latitude": float(point[1]),
            "run_mileage_m": cumulative_distance,
            "run_time": int(elapsed_time),
            "run_step": int(run_step),
            "cadence_spm": float(cadence_spm),   # 内部用：最后按真实时长重算步数
            "pace": float(pace),
            "ts": "",
        })

    if not track_points:
        raise RuntimeError("未生成任何轨迹点")
    if not math.isclose(
        cumulative_distance,
        target_distance,
        rel_tol=0.0,
        abs_tol=1e-6,
    ):
        raise RuntimeError(
            f"轨迹生成未达到目标距离: {cumulative_distance:.6f}/"
            f"{target_distance} 米"
        )

    start_time = (
        start_epoch_s
        if start_epoch_s is not None
        else int(time.time()) - elapsed_time
    )
    # 先把"1 秒跑 6 米"这种不可能的段修掉
    track_points = fix_fast_segments(track_points, max_speed_ms=speed_range_ms[1] * 1.45)

    # 平均配速已经由"两遍规划"在计划阶段对齐（见上面的 natural_pace 校正）。
    # 这里**不再事后压缩时间**：真机是 2 秒一档打点，把 2 秒压成 1 秒会让每点速度
    # 算成锯齿（同样一段路 1 秒和 2 秒差一倍），那是机器痕迹。所以只保留速度上限收口。
    pace_low, pace_high = sorted(pace_range_min_per_km)

    # 归一之后再修一次：上面的整体缩放可能又把个别段压回"1 秒 6 米"。
    # 用 rebalance 而不是 fix：补时间的同时从别处扣回来，总时长和平均配速都不变。
    # 注意顺序：必须在 clamp_step 之后——clamp_step 会把超过 15 米的步子对半插点，
    # 插出来的那半段时间取整后最容易变成"1 秒 8 米"，早修就没它什么事了。
    track_points = rebalance_segment_times(
        track_points, max_speed_ms=speed_range_ms[1] * 1.45)

    # 逐点 GPS 噪声：让轨迹像真机，而不是一条干净矢量线。
    # 先留一份"没加噪声"的坐标，后面的平滑只作用在噪声上（见 smooth_reported_path）。
    clean_xy = [(float(p["longitude"]), float(p["latitude"])) for p in track_points]
    style_for_noise = normalize_style(style)
    track_points = add_gps_noise(track_points, random_source,
                                 sigma_m=float(style_for_noise.get("gps_noise_m", 1.2)),
                                 fence=fence_points)

    track_points = clamp_step(track_points)

    # 只平滑"噪声"，不动走线：直接对坐标做移动平均会把闭合圈整体往里收，
    # 半径 36 米的弯道就能收 0.1 米，整场叠出来就是"单边偏移"。
    track_points = smooth_reported_path(track_points, window=2, reference=clean_xy)

    # clamp_step 插点之后再做一次：这次才是真正贴着速度上限收口
    track_points = rebalance_segment_times(
        track_points, max_speed_ms=speed_range_ms[1] * 1.45)

    # 上报速度的"手感"：逐点抖动 + 偶发尖峰。真机曲线中位 10.1、均值 8.0、尖峰到 22 km/h，
    # 不叠这一层我们画出来就是一条太干净的线（实测中位=均值=8.2、最大 9.6）。
    track_points = add_reported_speed_texture(
        track_points, random_source,
        noise_pct=float(style_for_noise.get("point_noise_pct", 7.0)),
        glitch_pct=float(style_for_noise.get("glitch_pct", 1.2)),
        max_speed_ms=MAX_SEGMENT_SPEED_MS,
    )

    # 起止各补一两个"原地抖"的点（真人开跑前/跑完后都会站一会儿）
    track_points = add_start_stop_jitter(track_points, random_source, fence=fence_points)

    # 步频对账要放在起止点之后：站着的时间也会稀释步频
    track_points = normalize_cadence(track_points, cadence_range_spm)

    # 起止站着的那几秒会把整场平均配速拖慢 0.5% 左右，这个量级就留在里面——
    # 真机也是从"按下开始"到"迈第一步"之间走表，不是把时间抹平。
    # 步数按最终时长重算：不然分段步频会跟着（已经改过的）间隔分布一起漂
    track_points = rebuild_run_steps(track_points)
    track_points = normalize_cadence(track_points, cadence_range_spm)
    # 最后把步数改成"每 N 个点一组取整"：真机 App 就是这么存的，
    # 平台按相邻点算出来的步频是一条阶梯（150 / 120 / 180 这种整数档），不是平滑曲线。
    track_points = quantize_run_steps(track_points, rng=random_source)

    # 开头那几个"站着"的点必须贴在跑道起点上：有时候会从上一场的终点接过来
    # （或者基准轨迹换过），就会出现一根几十米的直线——图上特别假。这里直接对齐。
    if len(track_points) >= 3:
        first, ref = track_points[0], track_points[2]
        if geodesic_distance_m((first["longitude"], first["latitude"]),
                               (ref["longitude"], ref["latitude"])) > 5.0:
            for p in track_points[:2]:
                p["longitude"] = ref["longitude"]
                p["latitude"] = ref["latitude"]

    # 去锯齿已经在加噪声之后、起止点之前做过了（只对噪声做平均）。
    # 这里不再对坐标做整体移动平均：那一步会让整圈均匀内缩，正是"单向偏移"的来源。

    for track_point in track_points:
        track_point["ts"] = str(start_time + track_point["run_time"])

    # 出门前最后一道校验：任何点跑出跑区都直接报错，不悄悄发出去
    assert_points_inside_fence(track_points, fence_points)

    return track_points

def smooth_reported_path(points: List[TrackPoint], window: int = 2,
                         reference: Optional[Sequence[tuple]] = None) -> List[TrackPoint]:
    """对"上报坐标"做一次轻微平滑（移动平均），首末点保持不动。

    只改经纬度，不改 runMileage / runTime / runStep：
    - 平台算速度看的是里程与时间，所以速度曲线、配速、步频一点不受影响；
    - 但画出来的折线不再是"每 5 米一个拐点"，单点的跳变也会被削掉一半左右
      （真机那种零星跳点还留着，不会被抹平）。

    `reference` 是**加噪声之前**的干净坐标。给了它，就只平滑"噪声"那一部分
    （每个点算 `点 − 参考点` 的窗口平均，再加回参考点），走线本身一点不动。

    这一点很关键：直接对坐标做移动平均，会把闭合圈**整体往里收**——
    圆上取几个点的平均，结果必然落在弧的内侧。半径 36.5 米的弯道上这一步就能收
    0.1 米，整场叠起来就是"整条轨迹偏向内道一侧"，也就是用户看到的单边偏移。
    """
    n = len(points)
    if window <= 0 or n < 3:
        return points
    src = [(float(p["longitude"]), float(p["latitude"])) for p in points]
    ref = None
    if reference is not None and len(reference) == n:
        ref = [(float(a), float(b)) for a, b in reference]
    for i in range(1, n - 1):
        lo = max(0, i - window)
        hi = min(n - 1, i + window)
        count = hi - lo + 1
        lon = sum(src[j][0] for j in range(lo, hi + 1)) / count
        lat = sum(src[j][1] for j in range(lo, hi + 1)) / count
        if ref is not None:
            # 只保留"相对参考线的偏移"的平滑结果，纵向与曲率完全不动
            d_lon = sum(src[j][0] - ref[j][0] for j in range(lo, hi + 1)) / count
            d_lat = sum(src[j][1] - ref[j][1] for j in range(lo, hi + 1)) / count
            lon, lat = ref[i][0] + d_lon, ref[i][1] + d_lat
        points[i]["longitude"] = lon
        points[i]["latitude"] = lat
    return points


def split_track_points(
    track_points: Sequence[TrackPoint],
    chunk_size: int = DEFAULT_CHUNK_SIZE,
) -> List[List[TrackPoint]]:
    if chunk_size <= 0:
        raise ValueError("chunk_size 必须大于 0")
    if not track_points:
        return []

    chunks: List[List[TrackPoint]] = []
    for i in range(0, len(track_points), chunk_size):
        chunk = list(track_points[i:i + chunk_size])
        if chunk:
            chunks.append(chunk)
    return chunks


def build_split_payload(
    user_name: str,
    school_id: str,
    crs_run_record_id: str,
    points: Sequence[TrackPoint],
    previous_last_point: Optional[TrackPoint] = None,
) -> RunSplitPayload:
    if not points:
        raise ValueError("points 不能为空")

    card_point_list: List[CardPoint] = []
    prev_mileage = float(previous_last_point["run_mileage_m"]) if previous_last_point else None
    prev_time = int(previous_last_point["run_time"]) if previous_last_point else None
    for p in points:
        # 逐点 speed（km/h）：拿**实际上报的**里程增量除以时间算，
        # 和曲线、和 App 上看到的完全对得上（不再用模型内部的配速去凑）。
        mileage = float(p["run_mileage_m"])
        when = int(p["run_time"])
        if prev_mileage is None or prev_time is None:
            speed_str = "0.0"
        else:
            dm = mileage - prev_mileage
            dt = when - prev_time
            speed_str = f"{max(0.0, min(45.0, 3.6 * dm / dt)):.2f}" if dt > 0 and dm > 0 else "0.0"
        prev_mileage, prev_time = mileage, when
        card_point_list.append({
            # 这些字段是平台协议常量，不做随机化；随机化可能直接破坏提交。
            "isFence": "Y",
            "isMock": False,
            "point": f"{p['longitude']},{p['latitude']}",
            "runMileage": p["run_mileage_m"],
            "runStatus": "1",
            "runStep": p["run_step"],
            "runTime": p["run_time"],
            "speed": speed_str,
            "ts": p["ts"],
        })

    prev_run_step = previous_last_point["run_step"] if previous_last_point else 0
    prev_run_time = previous_last_point["run_time"] if previous_last_point else 0
    prev_run_mileage = previous_last_point["run_mileage_m"] if previous_last_point else 0.0

    last_point = points[-1]

    step_number = int(last_point["run_step"] - prev_run_step)
    times = int(last_point["run_time"] - prev_run_time)
    mileage = float(last_point["run_mileage_m"] - prev_run_mileage)
    if step_number < 0 or times <= 0 or mileage <= 0:
        raise ValueError(
            "批次累计值必须递增: "
            f"steps={step_number}, times={times}, mileage={mileage}"
        )
    speeds = compute_pace_min_per_km(mileage, times)
    strides = mileage / step_number if step_number > 0 else 0.0
    run_steps = step_number / (times / 60.0) if times > 0 else 0.0

    return {
        "StepNumber": step_number,
        "a": 0,
        "b": None,
        "c": None,
        "cardPointList": card_point_list,
        "crsRunRecordId": crs_run_record_id,
        "mileage": mileage,
        # 平台协议字段保持原协议值，不擅自随机化。
        "orientationNum": 0,
        "runSteps": run_steps,
        "schoolId": school_id,
        "simulateNum": 0,
        "speeds": speeds,
        "strides": strides,
        "times": times,
        "userName": user_name,
    }


def build_payload_from_card_points(
    batch: RunSplitPayload,
    points: Sequence[CardPoint],
    previous_last_point: Optional[CardPoint] = None,
) -> Optional[RunSplitPayload]:
    """从已建好的批里切出一段，重算包级增量字段，用于把一批拆成多包上报。

    入参是 CardPoint(驼峰、绝对值)而非 TrackPoint，所以不能复用 build_split_payload。
    段退化(空/时长或里程不增)时返回 None，调用方应当把这段留到下一包一起发，
    而不是发一个非法包。
    """
    if not points:
        return None

    prev_step = int(previous_last_point["runStep"]) if previous_last_point else 0
    prev_time = int(previous_last_point["runTime"]) if previous_last_point else 0
    prev_mileage = float(previous_last_point["runMileage"]) if previous_last_point else 0.0

    last_point = points[-1]
    step_number = int(last_point["runStep"]) - prev_step
    times = int(last_point["runTime"]) - prev_time
    mileage = float(last_point["runMileage"]) - prev_mileage
    if step_number < 0 or times <= 0 or mileage <= 0:
        return None

    speeds = compute_pace_min_per_km(mileage, times)
    strides = mileage / step_number if step_number > 0 else 0.0
    run_steps = step_number / (times / 60.0)

    return {
        **batch,
        "StepNumber": step_number,
        "cardPointList": list(points),
        "mileage": mileage,
        "runSteps": run_steps,
        "speeds": speeds,
        "strides": strides,
        "times": times,
    }


def _check_item(key: str, label: str, ok: bool, detail: str = "") -> Dict[str, Any]:
    return {"key": key, "label": label, "ok": bool(ok), "detail": detail}


def preflight_report(
    points: Sequence[Any],
    target_distance: float,
    pace_range_min_per_km: Tuple[float, float],
    cadence_range_spm: Tuple[float, float],
    stride_range: Tuple[float, float],
    fence: Optional[Sequence[GPSPoint]] = None,
    max_speed_ms: float = 4.2,
) -> Dict[str, Any]:
    """提交前体检：按"平台会怎么看"逐项核对一遍生成的轨迹。

    平台判成绩看的是整场：总库程/总时长 → 平均配速，累计步数/时长 → 步频，
    库程/步数 → 步幅，再看分段和是否有瞬移。这里把这些口径全算一遍，
    任何一项不对就别提交——比跑完被平台判异常划算得多。

    既接受内部轨迹点（`run_mileage_m` 等），也接受上报结构（`runMileage` 等）。
    """
    def _mile(point: Any) -> float:
        return float(point.get("run_mileage_m", point.get("runMileage", 0.0)) or 0.0)

    def _time(point: Any) -> int:
        return int(point.get("run_time", point.get("runTime", 0)) or 0)

    def _step(point: Any) -> int:
        return int(point.get("run_step", point.get("runStep", 0)) or 0)

    def _lon(point: Any) -> float:
        if "longitude" in point:
            return float(point["longitude"])
        raw = str(point.get("point") or "").strip()
        return float(raw.split(",")[0]) if "," in raw else 0.0

    def _lat(point: Any) -> float:
        if "latitude" in point:
            return float(point["latitude"])
        raw = str(point.get("point") or "").strip()
        return float(raw.split(",")[1]) if "," in raw else 0.0

    pace_low, pace_high = sorted(float(v) for v in pace_range_min_per_km)
    cadence_low, cadence_high = sorted(float(v) for v in cadence_range_spm)
    stride_low, stride_high = sorted(float(v) for v in stride_range)

    pts = list(points or [])
    checks: List[Dict[str, Any]] = []
    metrics: Dict[str, Any] = {}

    checks.append(_check_item("points", "点数够用（≥20）", len(pts) >= 20, f"{len(pts)} 点"))
    if len(pts) < 2:
        return {"ok": False, "checks": checks, "metrics": metrics}

    mileage = _mile(pts[-1]) - _mile(pts[0])
    duration = _time(pts[-1]) - _time(pts[0])
    steps = _step(pts[-1]) - _step(pts[0])
    pace = (duration / 60.0) / (mileage / 1000.0) if mileage > 0 and duration > 0 else 0.0
    cadence = steps / (duration / 60.0) if duration > 0 else 0.0
    stride = mileage / steps if steps > 0 else 0.0
    metrics.update({
        "points": len(pts), "distance_m": round(mileage, 1), "duration_s": duration,
        "avg_pace_min_per_km": round(pace, 2), "avg_cadence_spm": round(cadence, 1),
        "avg_stride_m": round(stride, 3),
    })

    monotonic_time = all(_time(b) > _time(a) for a, b in zip(pts, pts[1:]))
    monotonic_mile = all(_mile(b) >= _mile(a) for a, b in zip(pts, pts[1:]))
    monotonic_step = all(_step(b) >= _step(a) for a, b in zip(pts, pts[1:]))
    checks.append(_check_item("time", "时间严格递增", monotonic_time))
    checks.append(_check_item("mileage", "里程单调不减", monotonic_mile))
    checks.append(_check_item("steps", "步数单调不减", monotonic_step))
    checks.append(_check_item(
        "distance", "里程到点",
        abs(mileage - float(target_distance)) <= 1.0,
        f"{mileage:.1f} / {float(target_distance):.0f} 米"))

    pace_ok = pace_low - 0.06 <= pace <= pace_high + 0.06
    checks.append(_check_item(
        "pace", "平均配速落在设定区间", pace_ok,
        f"{pace:.2f} vs {pace_low:.2f}~{pace_high:.2f}"))

    # 容差 ±6：步数是按 30 步/分的档位量化存的（真机就是这么存的），
    # 量化本身就能把平均值挪动 3~5 spm，±2 永远过不去。
    cadence_ok = cadence_low - 6.0 <= cadence <= cadence_high + 6.0
    checks.append(_check_item(
        "cadence", "平均步频落在设定区间", cadence_ok,
        f"{cadence:.1f} vs {cadence_low:.0f}~{cadence_high:.0f}"))

    stride_ok = stride_low * 0.85 <= stride <= stride_high * 1.15
    checks.append(_check_item(
        "stride", "平均步幅自洽", stride_ok,
        f"{stride:.2f} vs {stride_low:.2f}~{stride_high:.2f} 米"))

    # 单段瞬时速度：真机 GPS 抖一下很正常，整段"1 秒 30 米"就是伪造特征
    speeds = []
    for a, b in zip(pts, pts[1:]):
        span = _time(b) - _time(a)
        dist = _mile(b) - _mile(a)
        if span > 0 and dist > 0:
            speeds.append(dist / span)
    v_max = max(speeds) if speeds else 0.0
    fast_share = sum(1 for v in speeds if v > max_speed_ms) / len(speeds) if speeds else 0.0
    metrics["max_segment_speed_ms"] = round(v_max, 2)
    metrics["fast_segment_share_pct"] = round(100.0 * fast_share, 2)
    # 真机也有尖峰（实测最高 22 km/h），所以看"极少数"而不是"一根都不许"：
    # 超过阈值的段必须 ≤3%，且绝对上限不超过 9 m/s（32 km/h）
    checks.append(_check_item(
        "speed", "尖峰只是极少数",
        fast_share <= 0.03 and v_max <= MAX_SEGMENT_SPEED_MS,
        f"最快 {v_max:.2f} m/s（{v_max * 3.6:.0f} km/h）· 超阈段占 {fast_share * 100:.1f}%"))

    gaps = [_time(b) - _time(a) for a, b in zip(pts, pts[1:])]
    checks.append(_check_item(
        "interval", "采样间隔合理（1~9 秒）",
        all(1 <= g <= 9 for g in gaps),
        f"{sorted(set(gaps))[:8]}"))

    # GPS 跳点：相邻两点的直线距离不该和里程增量差太多。
    # 真机在楼边、树荫下多路径误差能有十几米，所以 25 米以上才算"瞬移"。
    worst_jump = 0.0
    over = 0
    for a, b in zip(pts, pts[1:]):
        geo = geodesic_distance_m((_lon(a), _lat(a)), (_lon(b), _lat(b)))
        jump = abs(geo - (_mile(b) - _mile(a)))
        worst_jump = max(worst_jump, jump)
        if jump > 15.0:
            over += 1
    metrics["max_gps_jump_m"] = round(worst_jump, 1)
    checks.append(_check_item(
        "gps_jump", "没有 GPS 瞬移点", worst_jump <= 25.0,
        f"最大偏差 {worst_jump:.1f} 米（>15 米的段 {over} 个）"))

    # 分公里：前慢后快 = 负分割（异常），前后差太大也容易被判配速异常
    buckets: Dict[int, List[float]] = {}
    for a, b in zip(pts, pts[1:]):
        span = _time(b) - _time(a)
        dist = _mile(b) - _mile(a)
        if span <= 0 or dist <= 0:
            continue
        key = int(((_mile(a) + _mile(b)) / 2.0) // 1000)
        slot = buckets.setdefault(key, [0.0, 0.0])
        slot[0] += span
        slot[1] += dist
    km_paces = []
    for key in sorted(buckets):
        seconds, dist = buckets[key][0], buckets[key][1]
        if dist >= 900:
            km_paces.append(seconds / 60.0 / (dist / 1000.0))
    if len(km_paces) >= 2:
        metrics["km_paces"] = [round(v, 2) for v in km_paces]
        spread = (km_paces[-1] - km_paces[0]) / km_paces[0]
        checks.append(_check_item(
            "split", "分段配速是正分割（后段不更快）", spread >= -0.02,
            "·".join(f"{v:.2f}" for v in km_paces)))
        checks.append(_check_item(
            "split_range", "全程掉速不过分（≤50%，真机也是越跑越慢）", spread <= 0.50,
            f"后段比前段 {spread * 100:+.1f}%"))

    start_still = _mile(pts[0]) == 0.0 and _step(pts[0]) == 0
    checks.append(_check_item("start_stop", "起止有原地站立点（像真人）", start_still))

    if fence:
        outside = sum(
            1 for p in pts if not point_in_polygon((_lon(p), _lat(p)), fence)
        )
        checks.append(_check_item(
            "fence", "所有点都在跑区内", outside == 0, f"越界 {outside} 点"))

    return {
        "ok": all(item["ok"] for item in checks),
        "checks": checks,
        "metrics": metrics,
    }


def generate_run_data(
    target_distance: int,
    record_id: str,
    user: str,
    ra_name: str,
    school_id: str,
    cadence_range_spm: Tuple[float, float] = DEFAULT_CADENCE_RANGE_SPM,
    pace_range_min_per_km: Tuple[float, float] = DEFAULT_PACE_RANGE_MIN_PER_KM,
    stride_range: Tuple[float, float] = DEFAULT_STRIDE_RANGE,
    json_dir: str = "",
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    point_interval_s: int = DEFAULT_POINT_INTERVAL_S,
    random_seed: Optional[int] = None,
    start_epoch_s: Optional[int] = None,
    route_mode: RouteMode = DEFAULT_ROUTE_MODE,
    style: Optional[Dict[str, Any]] = None,
    fence: Any = None,
    variant_key: str = "",
    track_files: Optional[List[str]] = None,   # 界面勾选的轨迹；空 = 无可用轨迹
    lane_m: float = 0.0,        # 多账号同跑时的车道偏移（沿法向，米）
    replay_points: Optional[List[dict]] = None,   # 真机回放：临时点集
) -> List[RunSplitPayload]:
    if not json_dir:
        if not isinstance(school_id, str) or not school_id.strip():
            raise ValueError("school_id 不能为空字符串")
        tracks_root = Path(DEFAULT_TRACKS_DIR).resolve()
        school_tracks_dir = (tracks_root / school_id).resolve()
        try:
            school_tracks_dir.relative_to(tracks_root)
        except ValueError as exc:
            raise ValueError("school_id 不能越出 tracks 目录") from exc
        json_dir = str(school_tracks_dir)

    validate_generate_run_data_params(
        target_distance=target_distance,
        record_id=record_id,
        user=user,
        ra_name=ra_name,
        school_id=school_id,
        chunk_size=chunk_size,
        point_interval_s=point_interval_s,
        json_dir=json_dir,
        cadence_range_spm=cadence_range_spm,
        pace_range_min_per_km=pace_range_min_per_km,
        random_seed=random_seed,
        start_epoch_s=start_epoch_s,
        route_mode=route_mode,
    )

    track_points = generate_track_points(
        target_distance=target_distance,
        ra_name=ra_name,
        json_dir=json_dir,
        point_interval_s=point_interval_s,
        stride_range=stride_range,
        pace_range_min_per_km=pace_range_min_per_km,
        random_seed=random_seed,
        start_epoch_s=start_epoch_s,
        route_mode=route_mode,
        style=style,
        cadence_range_spm=cadence_range_spm,
        fence=fence,
        variant_key=variant_key,
        track_files=track_files,
        lane_m=lane_m,
        replay_points=replay_points,
    )

    chunks = split_track_points(track_points, chunk_size=chunk_size)
    # 末尾可能只剩起止抖动的静止点（里程增量为 0），并进上一块免得被判无效
    if len(chunks) >= 2:
        tail = chunks[-1]
        prev_last = chunks[-2][-1]
        tail_mileage = tail[-1]["run_mileage_m"] - prev_last["run_mileage_m"]
        tail_time = tail[-1]["run_time"] - prev_last["run_time"]
        tail_steps = tail[-1]["run_step"] - prev_last["run_step"]
        # 尾块只剩起止抖动点（里程或步数几乎不涨）时并进上一块，免得算出一个荒唐的步频
        cadence_floor = 0.9 * min(float(v) for v in sorted(cadence_range_spm))
        if tail_mileage <= 0 or (tail_time > 0
                                 and tail_steps / max(1e-6, tail_time / 60.0) < cadence_floor):
            chunks[-2] = chunks[-2] + tail
            chunks.pop()

    payloads: List[RunSplitPayload] = []
    previous_last_point: Optional[TrackPoint] = None

    for chunk in chunks:
        payload = build_split_payload(
            user_name=user,
            school_id=school_id,
            crs_run_record_id=record_id,
            points=chunk,
            previous_last_point=previous_last_point,
        )
        payloads.append(payload)
        previous_last_point = chunk[-1]

    total_mileage = round(sum(item["mileage"] for item in payloads), 6)
    if not math.isclose(
        total_mileage,
        target_distance,
        rel_tol=0.0,
        abs_tol=1e-6,   
    ):
        raise RuntimeError(
            f"批次里程合计错误: {total_mileage}/{target_distance} 米"
        )

    return payloads

if __name__ == "__main__":
    # 本地自检：学号/记录ID 换成自己的真实值再跑 其实你不用管
    from datetime import datetime, timedelta, timezone

    user = "your_student_id"
    record_id = "your_record_id"
    school_id = "106"
    record_start_time = "2026-01-01 08:00:00"
    start_epoch = int(
        datetime.strptime(record_start_time, "%Y-%m-%d %H:%M:%S")
        .replace(tzinfo=timezone(timedelta(hours=8)))
        .timestamp()
    ) + 6

    data = generate_run_data(
        target_distance=1600,
        record_id=record_id,
        user=user,
        ra_name="蔚然运动场",
        school_id=school_id,
        pace_range_min_per_km=(5.5, 6.7),
        stride_range=(1.0, 1.12),
        start_epoch_s=start_epoch,
        route_mode="auto",
    )

    points = data[0]["cardPointList"]
    deltas = {int(p["ts"]) - p["runTime"] for p in points}
    rts = [p["runTime"] for p in points]
    gaps = [rts[i] - rts[i - 1] for i in range(1, len(rts))]
    print(
        f"batch={len(data)} 首batch点数={len(points)} 首点runTime={rts[0]} "
        f"间隔={ {g: gaps.count(g) for g in sorted(set(gaps))} } "
        f"ts-runTime={deltas} (应为 {{{start_epoch}}})"
    )
