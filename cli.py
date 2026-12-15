# -*- coding: utf-8 -*-
"""命令行入口

用法：
    python cli.py schools [--find 关键词]
    python cli.py login --user <学号> [--school-code 106]
    python cli.py login --user <学号> --token <t> --uuid <64hex> --device-name "vivo(..)"   # 接管已有会话
    python cli.py run --distance 1200 [--ra-name 名称] [--fast] [--face auto|照片.jpg]
    python cli.py records
    python cli.py export [--format csv|json] [--out 目录]

登录态（token/uuid/device_name 等）保存在 data/cli_session.json，token 在 Windows 上用 DPAPI 加密
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import getpass
import json
import logging
import re
import sys
from pathlib import Path

import api
import exporter
import secure_store
import services
from services import AppError

ROOT = Path(__file__).resolve().parent
SESSION_FILE = secure_store.CLI_SESSION_PATH


def load_session() -> dict:
    return secure_store.load_cli_session(SESSION_FILE)


def save_session(data: dict) -> None:
    try:
        secure_store.save_cli_session(data, SESSION_FILE)
    except OSError as e:
        raise AppError(f"保存 CLI 会话失败：{e}") from e


def require_session() -> dict:
    s = load_session()
    if not s.get("token"):
        raise AppError("本机无登录态，请先执行: python cli.py login --user <学号>")
    return s



def parse_range(text: str) -> tuple[float, float]:
    """解析 "5.5,6.7" / "5.5~6.7" / "5.5"（单个值就上下限一样）。"""
    parts = [p for p in re.split(r"[,，~]", str(text or "")) if p.strip()]
    try:
        nums = [float(p) for p in parts]
    except ValueError:
        raise AppError(f"区间格式不对：{text!r}，应形如 5.5,6.7")
    if not nums:
        raise AppError("区间不能为空")
    if len(nums) == 1:
        nums = [nums[0], nums[0]]
    if len(nums) != 2:
        raise AppError(f"区间只能有两个数：{text!r}")
    return min(nums), max(nums)


async def cmd_schools(args) -> None:
    data = await api.schools()
    schools = data["schools"]
    if args.find:
        key = args.find
        schools = [s for s in schools if key in s["schoolName"] or key == s["schoolCode"]]
    for s in schools:
        print(f"{s['schoolCode']:>6}  {s['schoolName']}")
    print(f"共 {len(schools)} 所")


async def cmd_login(args) -> None:
    # 接管已有会话（如真机调试日志里拿到的 token/uuid/deviceName），不走登录接口
    if args.token:
        if not args.uuid or not args.device_name:
            raise AppError("--token 模式必须同时提供 --uuid 与 --device-name")
        data = await api.login(api.LoginRequest(
            user=args.user, school_code=args.school_code,
            token=args.token, uuid=args.uuid, device_name=args.device_name,
        ))
        _save_from_login(data)
        print(f"已接管会话: {data['device_name']} {data['uuid'][:16]}…")
    else:
        old = load_session()
        data = await api.login(api.LoginRequest(
            user=args.user,
            password=args.password,
            school_code=args.school_code,
            uuid=args.uuid or old.get("uuid"),      # 指定或沿用原设备，避免频繁换设备
            device_name=args.device_name or old.get("device_name"),
        ))
        _save_from_login(data)
        print(f"登录成功: {data.get('realName') or args.user} @ {data.get('school', '')}")
        print(f"设备: {data['device_name']}  学校编码: {data['school_code']}")
    print("跑区:", "、".join(n for n in _area_names(data)) or "（未获取到）")


def _area_names(data: dict) -> list[str]:
    return [a.get("raName", "") if isinstance(a, dict) else str(a) for a in data.get("run_areas") or []]


def _save_from_login(data: dict) -> None:
    session = {k: data[k] for k in ("user", "school_code", "uuid", "device_name", "token")}
    session["run_areas"] = _area_names(data)
    save_session(session)


async def cmd_run(args) -> None:
    s = require_session()
    ra_name = args.ra_name or (s.get("run_areas") or [""])[0]

    face_base64 = None
    if args.face and args.face != "auto":
        path = Path(args.face)
        if not path.is_file():
            raise AppError(f"照片不存在: {path}")
        face_base64 = base64.b64encode(path.read_bytes()).decode()

    style = {}
    for key, flag in (("lap_drift_pct", args.lap_drift), ("speed_jitter_pct", args.jitter),
                      ("fatigue_dip_pct", args.dip), ("finish_kick_pct", args.kick),
                      ("path_shift_m", args.path_shift), ("path_wobble_m", args.path_wobble)):
        if flag is not None:
            style[key] = flag

    req = services.YunRunRequest(
        user=s["user"],
        school_code=s["school_code"],
        uuid=s["uuid"],
        device_name=s["device_name"],
        token=s["token"],
        target_distance=args.distance,
        ra_name=ra_name,
        fast=args.fast,
        face_base64=face_base64,
        pace_range_min_per_km=parse_range(args.pace) if args.pace else None,
        cadence_range_spm=parse_range(args.cadence) if args.cadence else None,
        stride_range_m=parse_range(args.stride) if args.stride else None,
        style=style or None,
    )
    options = services.load_run_options()
    if style:
        services.save_run_options({**options, "style": {**options["style"], **style}})
    result = await services.api_yun_run(req)

    if args.fast:
        print("完成:", result.get("result"))
        return

    task_id = result["task_id"]
    last = ""
    while True:
        task = await services.api_get_task(task_id)
        status = task["status"]
        if status != last:
            print(f"任务 {task_id[:8]}… 状态: {status}", flush=True)
            last = status
        if status == "done":
            print("完成:", task.get("result"))
            return
        if status == "failed":
            raise AppError(f"跑步失败: {task.get('result')}")
        await asyncio.sleep(5)


async def cmd_records(args) -> None:
    s = require_session()
    data = await services.api_have_yd_info(services.HaveYdInfoRequest(
        school_code=s["school_code"], uuid=s["uuid"],
        device_name=s["device_name"], token=s["token"],
    ))
    print(json.dumps(data, ensure_ascii=False, indent=2))


async def cmd_opts(args) -> None:
    print(json.dumps(services.load_run_options(), ensure_ascii=False, indent=2))


async def cmd_export(args) -> None:
    s = require_session()
    data = await services.api_have_yd_info(services.HaveYdInfoRequest(
        school_code=s["school_code"], uuid=s["uuid"],
        device_name=s["device_name"], token=s["token"],
    ))
    out = Path(args.out).expanduser() if args.out else None
    result = exporter.export(
        data, kind=args.format, out_dir=out,
        school_code=s["school_code"], user=s.get("user", ""),
    )
    summary = result["summary"]
    print(f"已导出 {result['rows']} 条 → {result['path']}")
    print(f"合计 {summary['total_km']} km / {summary['runs']} 次，"
          f"达标 {summary['qualified']} 次，覆盖 {summary['months']} 个月")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="cli.py", description="云运动 · 命令行")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("schools", help="列出可用学校")
    p.add_argument("--find", default="", help="按学校名称或编码过滤")
    p.set_defaults(func=cmd_schools)

    p = sub.add_parser("login", help="登录并保存本机登录态；带 --token 则接管已有会话")
    p.add_argument("--user", required=True, help="学号")
    p.add_argument("--password", help="密码（不传则交互式输入）")
    p.add_argument("--credentials-stdin", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--school-code", default="106")
    p.add_argument("--uuid", default="", help="指定设备号（64 位十六进制），留空则自动生成或沿用上次")
    p.add_argument("--device-name", default="", help='指定设备名，如 "vivo(V2366GA)"')
    p.add_argument("--token", default="", help="已有 token（接管模式，需同时给 --uuid/--device-name）")
    p.set_defaults(func=cmd_login)

    p = sub.add_parser("run", help="提交一次跑步")
    p.add_argument("--distance", type=int, required=True, help="目标距离（米，≤5000）")
    p.add_argument("--ra-name", default="", help="跑区名称，默认取登录时首个跑区")
    p.add_argument("--fast", action="store_true", help="快速模式：同步完成，不真实等待")
    p.add_argument("--face", default="", help="刷脸任务：auto 按方案轮换取一张（一轮不重复），或指定 jpg 路径（全程用这张）")
    p.add_argument("--pace", default="", help="配速区间 min/km，如 5.5,6.7；不给就用设置里存的")
    p.add_argument("--cadence", default="", help="步频区间 spm，如 145,175；不给就用设置里存的")
    p.add_argument("--stride", default="", help="步幅区间 米，如 0.95,1.12")
    p.add_argument("--lap-drift", type=float, default=None, help="每圈掉速 %%（默认 0.8），写进设置")
    p.add_argument("--jitter", type=float, default=None, help="速度随机浮动 %%（默认 2.5）")
    p.add_argument("--dip", type=float, default=None, help="中段疲劳掉速 %%（默认 5）")
    p.add_argument("--kick", type=float, default=None, help="末段冲刺 %%（默认 4）")
    p.add_argument("--path-shift", type=float, default=None, help="每圈路径偏移 米（默认 1.5）")
    p.add_argument("--path-wobble", type=float, default=None, help="圈内摆动 米（默认 1.2）")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("opts", help="查看本机跑步参数（设置页里也能改）")
    p.set_defaults(func=cmd_opts)

    p = sub.add_parser("records", help="查看本学期运动记录")
    p.set_defaults(func=cmd_records)

    p = sub.add_parser("export", help="把本学期记录导出成本机文件（CSV / JSON）")
    p.add_argument("--format", choices=["csv", "json"], default="csv", help="默认 csv（Excel 可直接打开）")
    p.add_argument("--out", default="", help="输出目录，默认 data/exports")
    p.set_defaults(func=cmd_export)
    return parser


async def _main(args) -> None:
    await api.startup()
    try:
        await args.func(args)
    finally:
        await api.shutdown()


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        if stream.encoding and stream.encoding.lower().replace("-", "") != "utf8":
            stream.reconfigure(encoding="utf-8")
    args = build_parser().parse_args()
    if getattr(args, "credentials_stdin", False):
        try:
            raw = sys.stdin.readline()
            credentials = json.loads(raw) if raw.strip() else {}
        except Exception as e:  # noqa: BLE001
            print(f"错误: 读取凭据失败：{e}", file=sys.stderr)
            sys.exit(2)
        if isinstance(credentials, dict):
            if not args.password and credentials.get("password"):
                args.password = str(credentials["password"])
            if not getattr(args, "token", "") and credentials.get("token"):
                args.token = str(credentials["token"])
    if args.command == "login" and not args.password and not getattr(args, "token", ""):
        args.password = getpass.getpass("密码: ")

    # 控制台只留警告以上，完整日志仍在 logs/app.log
    for handler in logging.getLogger().handlers:
        if not isinstance(handler, logging.FileHandler):
            handler.setLevel(logging.WARNING)

    try:
        asyncio.run(_main(args))
    except AppError as e:
        print(f"错误: {e.detail}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print("已取消", file=sys.stderr)
        sys.exit(130)


if __name__ == "__main__":
    main()
