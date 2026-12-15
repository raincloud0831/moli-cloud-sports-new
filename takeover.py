# -*- coding: utf-8 -*-
"""takeover.py —— 从自己的安卓真机接管登录态（供界面调用）

只做三件事：定位 adb → 读设备身份（deviceId / deviceName）→ 从云运动 App 打印到
Android 调试日志(logcat) 的明文里取出登录 token。

"有时候连上手机却读不到 token" 这件事，根因有三类，这里逐条处理：

1) **App 已经是登录态**：不重新登录就不会再打印 token。旧版是先 `logcat -c` 清缓冲，
   再干等 3 分钟，把可能还有用的那条也清掉了。现在清空前先扫一遍现有缓冲，
   扫到就先用（并提示是不是旧会话）。
2) **过滤条件钉死**：旧版用 `--pid <第一次读到的 pid> -s snow:D`，App 被杀重启、
   多进程、或日志 tag 不叫 snow 时，输出直接是空的。现在每轮重读 pid，
   抓取按 `pid+tag → pid → 全缓冲` 三级降级。
3) **时间戳判断太脆**：旧版把 `MM-DD HH:MM:SS` 硬拼成今年去比"是否超过 10 分钟"，
   手机时钟比电脑快一点就会被判成"去年"，于是明明是新 token 也被当成旧会话丢掉。
   现在按最近年份对齐、扣掉手机时钟偏移，只把时间当"优先挑新的"的参考，
   判断不了不拦；真只剩旧 token 就带着提示返回，而不是直接失败。

token 本身按 UUID 形状匹配（大小写都收），不再依赖某个具体日志 tag 或 `"token":"…"`
一种写法——header 打印、键值对、JSON 三种形态都能取。
"""
from __future__ import annotations

import hashlib
import os
import queue
import re
import secrets
import shutil
import subprocess
import threading
import time
import urllib.request
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
_CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
PKG = "com.yunzhi.tiyu"
DEVICE_ID_PATH = f"/sdcard/Android/data/{PKG}/files/.sys_device_id"
PLAT_URL = "https://dl.google.com/android/repository/platform-tools-latest-windows.zip"

# logcat -v threadtime: "MM-DD HH:MM:SS.mmm  PID  TID LEVEL TAG: msg"
TT_RE = re.compile(r"^(\d\d-\d\d \d\d:\d\d:\d\d\.\d+)\s+(\d+)\s+(\d+)\s+[VDIWEAF]\s+(\S+)\s*:\s?(.*)$")
HEX64_RE = re.compile(r"\b[0-9a-f]{64}\b")
DEVICE_ID_IN_LOG_RE = re.compile(r"deviceId[\"']?\s*[:=]\s*[\"']?([0-9a-f]{64})", re.IGNORECASE)

# token 是 UUID 形状；三种常见打印形态都收
_UUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
TOKEN_RES = (
    re.compile(r'"token"\s*:\s*"(' + _UUID + r')"'),                       # JSON
    re.compile(r'\btoken["\']?\s*[:=]\s*["\']?(' + _UUID + r')', re.I),    # header / 键值对
    re.compile(r'token=(' + _UUID + r')', re.I),                           # 表单/查询串
)
BARE_UUID_RE = re.compile(r"(?<![0-9a-fA-F-])(" + _UUID + r")(?![0-9a-fA-F-])")
UUID_FULL_RE = re.compile(r"^" + _UUID + r"$")

# App 自己的外部文件目录：能读到 deviceId 就说明这里可读，会话也可能落在这儿
FILES_DIR = f"/sdcard/Android/data/{PKG}/files"
PRIVATE_DIR = f"/data/data/{PKG}"
NAME_HINT = re.compile(r"token|login|sess|user|account|sys|cfg|pref|credential", re.I)
MAX_CAT_BYTES = 64 * 1024

STEP_LABELS = [("adb", "查找 adb"), ("device", "连接手机"), ("identity", "读取设备身份"), ("token", "提取 token")]
TOKEN_WAIT_S = 180          # 等新 token 的窗口
POLL_S = 3.0                # 轮询间隔
TAIL_PRE = 20000            # 清空前扫现有缓冲看多少行
TAIL_POLL = 4000            # 轮询时看多少行
FRESH_WINDOW_S = 600        # 10 分钟内算"这次会话"
TAIL_FRESH_LINES = 20       # 出现在日志最末尾这 20 行里，也按新的算
MAX_TRUSTED_SKEW_S = 6 * 3600   # 手机与电脑时间差超过这个就不拿时间戳说事

LOG_TAG_FILTER = "snow:D"   # 历史上用的 tag 过滤，只作为最快的那一档


def _run(args: list[str], timeout: int = 20) -> tuple[str, str, int]:
    try:
        kwargs = {"creationflags": _CREATE_NO_WINDOW} if _CREATE_NO_WINDOW else {}
        r = subprocess.run(args, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout, **kwargs)
    except (subprocess.TimeoutExpired, OSError) as e:
        return "", str(e), -1
    return (r.stdout or "").strip(), (r.stderr or "").strip(), r.returncode


def locate_adb() -> str | None:
    for cand in (shutil.which("adb"), str(ROOT / "platform-tools" / "adb.exe")):
        if cand and Path(cand).is_file():
            return cand
    return None


def _gen_device_id() -> str:
    """兜底用：与 services.gen_device_id 同一算法（sha256(16 位十六进制)）。"""
    while True:
        android_id = secrets.token_hex(8)
        if android_id != "9774d56d682e549c":
            return hashlib.sha256(android_id.encode("utf-8")).hexdigest()


class Job:
    """一次接管流程的进度快照，界面轮询读取。"""

    def __init__(self, clear_log: bool = True):
        self.clear_log = clear_log
        self.status = "running"
        self.steps = [{"key": k, "label": v, "state": "pending", "detail": ""} for k, v in STEP_LABELS]
        self.log: list[str] = []
        self.result: dict[str, Any] | None = None
        self.partial: dict[str, Any] = {}      # 设备身份：token 那步失败时也能拿出来手动补
        self.error = ""
        self.device: dict[str, str] = {}
        self.cancel = threading.Event()
        self._lock = threading.Lock()
        self._noted: set[str] = set()

    def _set(self, key: str, state: str, detail: str = "") -> None:
        with self._lock:
            for s in self.steps:
                if s["key"] == key:
                    s["state"], s["detail"] = state, detail
                    break
            if detail:
                self.log.append(f"{datetime.now():%H:%M:%S} {detail}")

    def note(self, text: str) -> None:
        with self._lock:
            self.log.append(f"{datetime.now():%H:%M:%S} {text}")

    def note_once(self, key: str, text: str) -> None:
        """同一提示只记一次：轮询里反复刷屏没有意义。"""
        with self._lock:
            if key in self._noted:
                return
            self._noted.add(key)
            self.log.append(f"{datetime.now():%H:%M:%S} {text}")

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "status": self.status, "steps": [dict(s) for s in self.steps],
                "log": self.log[-40:], "result": self.result, "error": self.error,
                "partial": dict(self.partial or {}),
            }

    def finish(self, status: str, error: str = "") -> None:
        with self._lock:
            self.status, self.error = status, error


_JOB: Job | None = None
_JOB_LOCK = threading.Lock()

# 判定 token 还能不能用的回调：由 bridge 注入，走上游只读接口（取学生信息）。
# 返回 True=还能用、False=已失效、None=没校验成功（断网等）。
_VERIFY: Any = None


def set_verifier(fn) -> None:
    """bridge 在启动接管前注入校验函数：fn(token, uuid, device_name) -> bool | None。"""
    global _VERIFY
    _VERIFY = fn


def _verify_token(job: Job, token: str) -> bool | None:
    """只读校验：拿到学生信息才算这条 token 还活着。没注入校验函数时返回 None。"""
    if not _VERIFY:
        return None
    identity = job.partial or {}
    try:
        return _VERIFY(token, identity.get("uuid", ""), identity.get("device_name", ""))
    except Exception as e:  # noqa: BLE001 - 校验只是加分项，不能把流程搞崩
        job.note_once(f"verify:{type(e).__name__}", f"token 校验没成功（{e}），先按可用继续")
        return None


def start(clear_log: bool = True) -> dict:
    global _JOB
    with _JOB_LOCK:
        if _JOB and _JOB.status == "running":
            return _JOB.snapshot()
        _JOB = Job(clear_log)
        threading.Thread(target=_worker, args=(_JOB,), daemon=True, name="moli-takeover").start()
        return _JOB.snapshot()


def poll() -> dict:
    with _JOB_LOCK:
        if not _JOB:
            return {"status": "idle", "steps": [], "log": [], "result": None, "error": ""}
        return _JOB.snapshot()


def cancel() -> dict:
    with _JOB_LOCK:
        if _JOB and _JOB.status == "running":
            _JOB.cancel.set()
        return _JOB.snapshot() if _JOB else poll()


def install_adb() -> dict:
    """下载 Google 官方 platform-tools 并解压到本目录，供 locate_adb 兜底发现。"""
    if locate_adb():
        return {"ok": True, "path": locate_adb(), "message": "adb 已存在"}
    dest = ROOT / "platform-tools"
    zip_path = Path(os.environ.get("TEMP", ".")) / "platform-tools.zip"
    try:
        urllib.request.urlretrieve(PLAT_URL, zip_path)
        with zipfile.ZipFile(zip_path) as z:
            z.extractall(ROOT)
        return {"ok": True, "path": str(dest / "adb.exe"), "message": "adb 安装完成"}
    except Exception as e:
        return {"ok": False, "path": "", "message": f"adb 安装失败：{e}"}
    finally:
        zip_path.unlink(missing_ok=True)


def _worker(job: Job) -> None:
    try:
        adb = _step_adb(job)
        _step_device(job, adb)
        identity = _step_identity(job, adb)
        job.partial = dict(identity)        # token 那步失败也要留下设备身份，界面可以手动补 token
        token = _step_token(job, adb, identity["pid"])
        if job.cancel.is_set():
            return job.finish("cancelled")
        job.result = {**identity, "token": token}
        job.finish("done")
    except Abort as e:
        job.finish("failed", str(e))
    except Exception as e:
        job.finish("failed", f"未预期错误：{e}")


class Abort(Exception):
    pass


def _die(job: Job, key: str, detail: str):
    job._set(key, "failed", detail)
    raise Abort(detail)


def _step_adb(job: Job) -> str:
    adb = locate_adb()
    if not adb:
        _die(job, "adb", "未找到 adb。请安装 Android platform-tools，或点「自动下载」")
    out, err, code = _run([adb, "version"])
    if code:
        _die(job, "adb", f"adb 无法执行：{(err or out)[:80] or '未知错误'}")
    job._set("adb", "ok", (out.splitlines() or ["adb"])[0].strip()[:48])
    return adb


def _step_device(job: Job, adb: str) -> None:
    out, err, code = _run([adb, "get-state"])
    if code or out.strip() != "device":
        text = (out + err).lower()
        if "offline" in text or "unauthorized" in text:
            detail = "设备处于 offline/unauthorized：请在手机弹窗上勾选「一律允许」"
        elif "no device" in text or "not found" in text:
            detail = "未检测到设备：请用数据线连接手机，并确认已开启 USB 调试"
        elif "more than one" in text or "multiple" in text:
            detail = "同时连接了多台设备：请只保留一台（或在开发者选项里断开其余 adb 会话）"
        elif code == -1:
            detail = "adb 响应超时：请重新插拔数据线"
        else:
            detail = f"设备不可用：{(out + err).strip()[:80] or '未连接'}"
        _die(job, "device", detail)
    mfr = _shell(adb, "getprop ro.product.manufacturer")
    model = _shell(adb, "getprop ro.product.model")
    release = _shell(adb, "getprop ro.build.version.release")
    if not mfr or not model:
        _die(job, "device", "读不到设备属性：手机可能未授权调试，或系统限制 adb shell getprop")
    job._set("device", "ok", f"{mfr}({model}) · Android {release}")
    job.device = {"device_name": f"{mfr}({model})", "sys_edition": f"Android_{release}"}


def _app_pids(adb: str) -> list[str]:
    """云运动的进程号：优先 pidof，读不到再退回 ps（部分 ROM 砍了 pidof）。"""
    out = _shell(adb, f"pidof {PKG}")
    pids = re.findall(r"\b\d{2,7}\b", out)
    if pids:
        return pids
    out = _shell(adb, "ps -A") or _shell(adb, "ps")
    for line in out.splitlines():
        if PKG in line:
            num = next((p for p in line.split() if p.isdigit()), "")
            if num:
                pids.append(num)
    return pids


def _live_pid(job: Job, adb: str, pid: str, quiet: bool = False) -> str:
    """每轮重读 pid：App 被杀重启、后开、切换进程都能跟上。"""
    pids = _app_pids(adb)
    if not pids:
        job.note_once("pid:none", "读不到云运动进程号，日志改为按全缓冲抓取（也能取到 token，只是慢一点）")
        return pid
    new = pids[0]
    if pid and new != pid and not quiet:
        job.note(f"云运动进程变了（{pid} → {new}），日志过滤跟着更新")
    return new


def _step_identity(job: Job, adb: str) -> dict:
    pids = _app_pids(adb)
    pid = pids[0] if pids else ""

    def read_file(shell_prefix: list[str]) -> tuple[str, str]:
        out, err, code = _run([adb, "shell"] + shell_prefix + ["cat", DEVICE_ID_PATH])
        found = HEX64_RE.search(out) or HEX64_RE.search(err)
        return (found.group(0) if found else ""), _read_error(out, err, code)

    uuid, reason = read_file([])
    source = "phone"
    if not uuid:
        # Android 11+ 常见：adb shell 读不到应用私有外部目录，有 root 的机器再试一次
        rooted, reason2 = read_file(["su", "-c"])
        if rooted:
            uuid, source = rooted, "phone(root)"
        else:
            reason = reason if reason != "未知错误" else reason2
    if not uuid:
        hit = _scan_device_id_in_log(job, adb, pid)
        if hit:
            uuid, source = hit, "logcat"
    if not uuid:
        uuid, source = _gen_device_id(), "generated"
        job.note(f"读不到真机的 deviceId（{reason}），本次改用本机生成的新设备 ID："
                 f"平台会把它当一台新设备，登录与跑步不受影响")

    identity = {**job.device, "uuid": uuid, "pid": pid, "uuid_source": source}
    label = {"phone": "真机", "phone(root)": "真机(root)", "logcat": "真机(日志)", "generated": "本机生成"}[source]
    job._set("identity", "ok", f"deviceId={uuid[:12]}… {identity['device_name']}（{label}）")
    if not pid:
        job.note("云运动进程不在运行：打开 App 后再点开始，能更快抓到 token")
    return identity


def _scan_device_id_in_log(job: Job, adb: str, pid: str) -> str:
    """设备号也能从 App 自己打印的请求头里捞出来（deviceId: <64hex>）。"""
    for line in _dump(job, adb, pid, tail=TAIL_POLL):
        m = DEVICE_ID_IN_LOG_RE.search(line)
        if m:
            job.note("deviceId 从调试日志的请求头里读到了")
            return m.group(1)
    return ""


def _step_token(job: Job, adb: str, pid: str) -> str:
    pid = _live_pid(job, adb, pid, quiet=True)
    probe = _logcat_probe(job, adb)

    # ① 先扫现有缓冲：App 已经是登录态时不会重新打印 token，旧的那条照样是有效会话，
    #    与其清空缓冲干等 3 分钟，不如先用它——真过期了，上游校验会当场否掉。
    pre = _scan(_dump(job, adb, pid, tail=TAIL_PRE))
    rejected: list[str] = []

    if pre and (pre["fresh"] or pre["tail"]):
        token = _try_candidate(job, pre["token"], _age_text(pre["age"]),
                               "" if pre["fresh"] else "可能是旧会话")
        if token:
            return token
        rejected.append(pre["token"])

    # ② 日志里没有（或那条已失效）就翻 App 自己的文件：外部目录 + 私有目录（root/run-as）
    job.note("日志里暂时没有可用 token，正在翻 App 的文件目录…")
    filed = _scan_files_for_token(job, adb) or _scan_private_storage(job, adb)
    if filed:
        return _accept(job, filed["token"], filed["when"], filed["tags"])

    # ②b 按包名再扫一遍（外部目录 / run-as / root），兼容包名不是默认那个的学校定制版
    for pkg in [PKG] + [p for p in list_app_packages(adb) if p != PKG][:2]:
        for hit in scan_package_tokens(job, adb, pkg):
            return _accept(job, hit["token"], hit["source"],
                           ["已校验可用"] if hit["verified"] else ["未校验，可能已过期"])

    if job.clear_log:
        _run([adb, "logcat", "-c"])
        job.note("已清空设备日志缓冲" + ("（清空前已扫过一遍现有日志）" if pre else ""))
    if pre and not rejected:
        job.note(f"现有日志里的 token 是{_age_text(pre['age'])}的，可能已过期，先等新的")
    job.note(f"请在手机上打开云运动并重新登录一次（已登录状态不会重新打印 token）；最长等 {TOKEN_WAIT_S} 秒")

    deadline = time.time() + TOKEN_WAIT_S
    stale: dict[str, Any] | None = pre
    polls = 0

    # ③ 先上流式：缓冲小/刷屏快时，轮询很容易正好错过那一行
    got = _stream_token(
        job, adb, pid, deadline,
        periodic=lambda: _scan_files_for_token(job, adb) or _scan_private_storage(job, adb),
    )
    if got and got.get("kind") == "ready":
        return _accept(job, got["token"], got["when"], got["tags"])
    if got:
        token = _try_candidate(job, got["token"], _age_text(got["age"]),
                               "" if got["fresh"] else "可能是旧会话")
        if token:
            return token
        rejected.append(got["token"])

    # ④ 剩下的时间用轮询兜底（流式起不来/中断时，这里就是主路径）
    while time.time() < deadline:
        if job.cancel.wait(POLL_S):
            return ""
        polls += 1
        pid = _live_pid(job, adb, pid)
        hit = _scan(_dump(job, adb, pid, tail=TAIL_POLL))
        if hit and hit["token"] in rejected:
            pass                     # 同一条已经判过失效，别再打一次校验接口
        elif hit and (hit["fresh"] or hit["tail"]):
            token = _try_candidate(job, hit["token"], _age_text(hit["age"]),
                                   "" if hit["fresh"] else "可能是旧会话")
            if token:
                return token
            rejected.append(hit["token"])
        elif hit:
            stale = hit          # 记下最新的"可能是旧会话"的候选，超时后兜底用
        if polls % 10 == 0:      # 每 30 秒再翻一次文件/私有目录
            filed = _scan_files_for_token(job, adb) or _scan_private_storage(job, adb)
            if filed:
                return _accept(job, filed["token"], filed["when"], filed["tags"])

    # ⑤ 兜底：只交出"没被上游否掉"的旧候选，绝不把已知失效的 token 塞给用户
    if stale and stale["token"] not in rejected:
        token = _try_candidate(job, stale["token"], _age_text(stale["age"]), "旧会话")
        if token:
            return token

    diag = [f"日志可读={'是' if probe['readable'] else '否'}"
            + (f"（{probe['error']}）" if probe["error"] else ""),
            f"主缓冲={probe['main_kb']}KB" if probe["main_kb"] else "主缓冲=未知",
            "App 文件目录已翻", "私有目录需 root/run-as"]
    # 抓到过、但被上游否掉的 token 也留一份：用户可以直接在「手动填 token」里用，
    # 而不是看到一句"没读到"就没了线索（devinfo.py 之所以"能抓到"，就是它不校验）
    candidate = (stale or {}).get("token") or (rejected[0] if rejected else "")
    extra_hint = ""
    if candidate:
        job.partial["token_candidate"] = candidate
        extra_hint = (f"④其实抓到过一条 token（{candidate[:6]}…{candidate[-4:]}），"
                      f"但上游校验说它已失效；已放进「手动填 token」，要的话直接用。")
    _die(job, "token",
         "没读到能用的 token。诊断：" + "；".join(diag) + "。"
         "常见原因：①云运动本来就是登录状态，打开不会重新打印；"
         "②这版 App 在发布包里关掉了日志；③系统省电策略挡了日志/后台。"
         + extra_hint +
         "可以在下面的「手动填 token」里自己粘一个（抓包/别的工具拿到的都行，会先校验一遍），"
         "设备身份已经读到了")
    return ""


def _try_candidate(job: Job, token: str, age_text: str, extra: str) -> str | None:
    """候选 token 先过一遍只读校验再收下：被上游否掉就返回 None，让调用方继续找。"""
    job.note_once("verify:start", f"拿到一条候选 token（{age_text}），正在用只读接口确认它还有效…")
    verdict = _verify_token(job, token)
    if verdict is False:
        job.note(f"日志里的 token（{token[:6]}…，{age_text}）已被上游判为失效，继续等新的")
        return None
    tags = [extra] if extra else []
    if verdict is True:
        tags.append("已校验可用")
    return _accept(job, token, f"{age_text}的日志", tags)


def _accept(job: Job, token: str, when: str, tags: list[str]) -> str:
    """收下 token 并写进进度条：来源、时间、有没有校验过，都摆在界面上。"""
    detail = f"{token[:6]}…{token[-4:]}（共 {len(token)} 字符"
    if when:
        detail += f"，{when}"
    if tags:
        detail += "，" + "、".join(tags)
    job._set("token", "ok", detail + "）")
    return token


def _shell(adb: str, cmd: str) -> str:
    out, _, _ = _run([adb, "shell"] + cmd.split())
    return out.strip()


def _sh(adb: str, command: str, timeout: int = 15) -> str:
    """整条命令作为一个参数交给 adb shell：路径里有空格也不会被拆开。"""
    out, _, _ = _run([adb, "shell", command], timeout=timeout)
    return out.strip()


def _token_from_text(text: str) -> str:
    for pat in TOKEN_RES:
        m = pat.search(text)
        if m:
            return m.group(1)
    m = BARE_UUID_RE.search(text)      # 文件里可能就光秃秃一个 token
    return m.group(1) if m else ""


def _file_candidates(adb: str) -> list[dict[str, Any]]:
    """列出 App 外部文件目录：名字像 token/session 的排前面，同组按修改时间新的在前。"""
    listing = _sh(adb, f"ls -la {FILES_DIR}")
    if not listing:
        return []
    out: list[dict[str, Any]] = []
    for raw in listing.splitlines():
        parts = raw.split()
        if len(parts) < 4 or raw.strip().startswith("total"):
            continue
        name = parts[-1]
        if name in (".", "..") or name == ".sys_device_id" or name.endswith(":"):
            continue          # .sys_device_id 是设备号，不是 token
        size = int(parts[4]) if len(parts) > 4 and parts[4].isdigit() else 0
        mtime = None
        if len(parts) >= 6 and re.match(r"^\d{4}-\d{2}-\d{2}$", parts[-3]):
            try:
                mtime = datetime.strptime(f"{parts[-3]} {parts[-2]}", "%Y-%m-%d %H:%M")
            except ValueError:
                mtime = None
        out.append({"name": name, "size": size, "mtime": mtime,
                    "hint": bool(NAME_HINT.search(name))})
    out.sort(key=lambda c: (not c["hint"], -(c["mtime"].timestamp() if c["mtime"] else 0)))
    return out


def _file_age(cand: dict[str, Any]) -> float | None:
    if not cand.get("mtime"):
        return None
    return (datetime.now() - cand["mtime"]).total_seconds()


def _scan_files_for_token(job: Job, adb: str) -> dict[str, Any] | None:
    """兜底：日志里没有 token 时，翻 App 自己的文件目录。

    这里最容易踩的坑就是"读到一条过时的"——所以文件里的 token **不直接信**：
    先过一遍上游只读校验（取学生信息），过不了就丢掉继续找下一个文件。
    没注入校验函数时无法判断，只把最新那个带上"未校验"的提示交出去。
    """
    cands = _file_candidates(adb)
    if not cands:
        return None
    job.note_once("files:list", "App 文件目录里有：" + "、".join(c["name"] for c in cands[:10])
                  + ("…" if len(cands) > 10 else ""))
    verifies = 0
    deadline = time.time() + 12.0        # 翻文件最多花 12 秒，别让界面卡在"提取 token"
    for cand in cands[:8]:
        if time.time() > deadline:
            job.note_once("files:slow", "翻文件花的时间有点久，先停下，改等日志现打")
            break
        if cand["size"] > MAX_CAT_BYTES:
            continue
        text = _sh(adb, f"cat '{FILES_DIR}/{cand['name']}'", timeout=8)
        if not text:
            continue
        token = _token_from_text(text)
        if not token:
            continue
        verdict = _verify_token(job, token)
        age = _file_age(cand)
        when = f"{cand['name']}（{_age_text(age)}改过）"
        if verdict is False:
            job.note(f"{when}里的 token 已被上游判为失效，继续找下一个文件")
            verifies += 1
            if verifies >= 5:
                break
            continue
        tags = ["已校验可用"] if verdict else ["未校验，可能已过期"]
        job.note(f"token 来自 App 文件 {when}，" + tags[0])
        return {"token": token, "when": when, "tags": tags}
    return None


PKG_HINTS = ("yunzhi", "tiyu", "sport", "run")          # 认包名用的关键字


def list_app_packages(adb: str, keyword: str = "") -> list[str]:
    """按关键字在手机已装应用里找候选包名（默认找"云运动"这类名字）。

    只读 `pm list packages`，不动 App 数据；找不到就返回空列表，由调用方决定下一步。
    """
    out = _sh(adb, "pm list packages -3")          # 只看第三方，系统应用里不会有它
    packages = [line.split(":", 1)[1].strip() for line in (out or "").splitlines()
                if line.startswith("package:") and ":" in line]
    if not packages:
        out = _sh(adb, "pm list packages")
        packages = [line.split(":", 1)[1].strip() for line in (out or "").splitlines()
                    if line.startswith("package:") and ":" in line]
    if not packages:
        return []
    hints = [keyword.strip().lower()] if keyword.strip() else list(PKG_HINTS)
    hits = [name for name in packages if any(h in name.lower() for h in hints)]
    # 稳定排序：已知包名优先，其次短的（短包名更像主包）
    hits.sort(key=lambda name: (name != PKG, len(name), name))
    return hits


def _collect_from_listing(job: Job, adb: str, how: str, pkg: str,
                          listing_cmd: str, cat_cmds: dict[str, str]) -> list[dict[str, Any]]:
    """给一个目录列表命令 + 对应的 cat 命令模板，逐个文件找 token 候选。"""
    out = _sh(adb, listing_cmd)
    if not out or "denied" in out.lower() or "not found" in out.lower():
        return []
    names: list[str] = []
    for line in out.splitlines():
        name = line.strip()
        if not name or name in (".", "..") or name.endswith(":"):
            continue
        if " " in name or "No such file" in name:
            continue
        names.append(name)
    if not names:
        return []
    job.note_once(f"pkg:{how}:{pkg}", f"{how} 能读 {pkg} 的 {len(names)} 个文件")
    names.sort(key=lambda name: (not NAME_HINT.search(name), name))
    found: list[dict[str, Any]] = []
    for name in names[:12]:
        text = _sh(adb, cat_cmds[how].format(name=name))
        if not text or len(text) > MAX_CAT_BYTES:
            continue
        token = _token_from_text(text)
        if token:
            found.append({"token": token, "source": f"{how}:{pkg}/{name}"})
    return found


def scan_package_tokens(job: Job, adb: str, pkg: str,
                        verify: bool = True) -> list[dict[str, Any]]:
    """按包名把 App 存的 token 找出来：外部目录 → run-as → root。

    说明：这里读的是"App 自己写在本地的东西"（没 root 也能读外部目录）。
    App 发出去的 HTTPS 请求体/头本身抓不到，那需要 root 抓包或装证书做中间人。
    """
    pkg = (pkg or PKG).strip()
    if not pkg:
        return []
    sources: list[dict[str, Any]] = []

    # ① 外部目录：不需要 root，Android 上 adb shell 一般都能列
    sources += _collect_from_listing(
        job, adb, "extern", pkg,
        f"ls -1 /sdcard/Android/data/{pkg}/files",
        {"extern": f"cat '/sdcard/Android/data/{pkg}/files/{{name}}'"},
    )
    # ② run-as（仅 debuggable 包）
    sources += _collect_from_listing(
        job, adb, "run-as", pkg,
        f"run-as {pkg} ls /data/data/{pkg}/shared_prefs",
        {"run-as": f"run-as {pkg} cat /data/data/{pkg}/shared_prefs/{{name}}"},
    )
    # ③ root
    sources += _collect_from_listing(
        job, adb, "root", pkg,
        f"su -c 'ls /data/data/{pkg}/shared_prefs'",
        {"root": f"su -c 'cat /data/data/{pkg}/shared_prefs/{{name}}'"},
    )

    seen: set[str] = set()
    result: list[dict[str, Any]] = []
    for item in sources:
        if item["token"] in seen:
            continue
        seen.add(item["token"])
        verdict = _verify_token(job, item["token"]) if verify else None
        item["verified"] = verdict
        if verdict is False:
            job.note(f"{item['source']} 里的 token 已被上游判为失效")
            continue
        result.append(item)
        job.note(f"按包名找到 token：{item['source']}" + ("（已校验可用）" if verdict else "（未校验）"))
    if not result:
        job.note_once(f"pkg:miss:{pkg}", f"按包名 {pkg} 没读到能用的 token"
                                         f"（外部目录/run-as/root 都试过了）")
    return result


def _priv_cmd(how: str, command: str) -> str:
    """把一条命令包成"以 App 身份执行"：root 走 su -c，否则走 run-as（仅 debuggable 包）。"""
    if how == "root":
        return f"su -c '{command}'"
    return f"run-as {PKG} {command}"


def _scan_private_storage(job: Job, adb: str) -> dict[str, Any] | None:
    """App 私有目录（shared_prefs / files）：需要 root，或 App 是 debuggable 包。

    日志被关掉的版本，token 基本都还躺在这里——不然它自己每次都得重新登录。
    读到的候选照样先过上游校验，过不了就丢掉。
    """
    targets = [f"{PRIVATE_DIR}/shared_prefs", f"{PRIVATE_DIR}/files"]
    budget_end = time.time() + 10.0      # 私有目录（root/run-as）也限时，避免长时间卡住
    for how in ("root", "run-as"):
        if time.time() > budget_end:
            break
        names: list[str] = []
        for target in targets:
            out = _sh(adb, _priv_cmd(how, f"ls {target}"))
            if not out or "denied" in out.lower() or "not found" in out.lower():
                continue
            for line in out.splitlines():
                name = line.strip()
                if not name or name in (".", "..") or name.endswith(":"):
                    continue
                if " " in name:          # ls 报错信息之类
                    continue
                names.append(f"{target}/{name}")
        if not names:
            continue
        job.note_once(f"priv:{how}", f"用 {how} 读到了 App 私有目录（{len(names)} 个文件）")
        # 名字像 token/pref 的先看
        names.sort(key=lambda p: (not NAME_HINT.search(p.rsplit("/", 1)[-1]), p))
        for path in names[:6]:
            text = _sh(adb, _priv_cmd(how, f"cat '{path}'"), timeout=8)
            if not text or len(text) > MAX_CAT_BYTES:
                continue
            token = _token_from_text(text)
            if not token:
                continue
            verdict = _verify_token(job, token)
            when = f"{how} 的 {path.rsplit('/data/data/', 1)[-1]}"
            if verdict is False:
                job.note(f"{when} 里的 token 已被上游判为失效")
                continue
            tags = ["已校验可用"] if verdict else ["未校验，可能已过期"]
            job.note(f"token 来自 App 私有目录 {when}，" + tags[0])
            return {"token": token, "when": when, "tags": tags}
    job.note_once("priv:none", "读不到 App 私有目录（没 root、也不是 debuggable 包），这条兜底路走不通")
    return None


def _logcat_probe(job: Job, adb: str) -> dict[str, Any]:
    """抓之前先探一下日志能不能读、主缓冲多大——失败时用它解释原因。"""
    info: dict[str, Any] = {"readable": False, "main_kb": 0, "error": ""}
    out, err, code = _run([adb, "logcat", "-d", "-t", "1"], timeout=10)
    info["readable"] = code == 0
    if not info["readable"]:
        info["error"] = (err or out or "无输出")[:120]
        job.note_once("probe:log", f"这台机器的日志读不到（{info['error']}），主要靠 App 文件/私有目录")
        return info
    g_out, _, _ = _run([adb, "logcat", "-g"], timeout=10)
    m = re.search(r"main:\s*ring buffer is\s*([\d.]+)\s*(KiB|MiB|B)", g_out or "")
    if m:
        value = float(m.group(1))
        unit = m.group(2)
        info["main_kb"] = int(value) if unit == "KiB" else (int(value * 1024) if unit == "MiB" else max(1, int(value // 1024)))
        if info["main_kb"] < 512:
            job.note_once("probe:small", f"日志主缓冲只有 {info['main_kb']} KB，token 可能刚打印就被刷掉"
                                         f"（所以这里用流式抓，不靠回头翻缓冲）")
        else:
            job.note_once("probe:size", f"日志主缓冲 {info['main_kb']} KB")
    return info


def _stream_token(job: Job, adb: str, pid: str, deadline: float,
                  spawn=subprocess.Popen, periodic=None,
                  periodic_every: float = 30.0) -> dict[str, Any] | None:
    """常驻 logcat 逐行扫：缓冲小、刷屏快、token 一闪而过时，比每 3 秒轮询可靠。

    periodic 每 30 秒调一次（用来重扫文件/私有目录），返回候选就立刻结束。
    返回 {"kind": "log"|"ready", ...}；起不来或中途断了返回 None，交给轮询兜底。
    """
    # 先按 devinfo 的抓法：只跟 snow 这个 tag（真机上验证过能拿到），不带 -b all
    # （有些 ROM 的 logcat 不认 -b all，一起手就退出，等于流式白开）。
    # 8 秒没等到一行，再退一步跟全缓冲——有些版本把 tag 改掉了。
    stages: list[tuple[list[str], str]] = []
    tag_args = [adb, "logcat", "-v", "threadtime", "-s", LOG_TAG_FILTER]
    all_args = [adb, "logcat", "-v", "threadtime", "-b", "all"]
    if pid:
        tag_args += ["--pid", pid]
        all_args += ["--pid", pid]
    stages.append((tag_args, "tag"))
    stages.append((all_args, "全缓冲"))

    for stage_args, stage_name in stages:
        out = _stream_stage(job, stage_args, stage_name, deadline, spawn,
                            periodic, periodic_every)
        if out is not None:
            return out
        if job.cancel.is_set() or time.time() >= deadline:
            return None
    return None


def _stream_stage(job: Job, args: list[str], stage_name: str, deadline: float,
                  spawn, periodic, periodic_every: float) -> dict[str, Any] | None:
    """跑一档流式抓取：拿到就返回结果，这一档没起效返回 None（交给下一档/轮询）。"""
    try:
        kwargs = {"creationflags": _CREATE_NO_WINDOW} if _CREATE_NO_WINDOW else {}
        proc = spawn(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                     text=True, encoding="utf-8", errors="replace", bufsize=1, **kwargs)
    except (OSError, ValueError) as e:
        job.note_once(f"stream:spawn:{stage_name}", f"流式抓日志起不来（{e}），改用轮询")
        return None

    lines: "queue.Queue[str | None]" = queue.Queue()

    def reader() -> None:
        try:
            for line in proc.stdout:
                lines.put(line)
        except Exception:  # noqa: BLE001 - 管道被关掉是正常结束
            pass
        finally:
            lines.put(None)

    threading.Thread(target=reader, daemon=True, name="moli-logcat").start()
    last_periodic = time.time()
    start = time.time()
    switched = False
    try:
        while True:
            remain = deadline - time.time()
            if remain <= 0 or job.cancel.is_set():
                return None
            if periodic and time.time() - last_periodic >= periodic_every:
                last_periodic = time.time()
                got = periodic()
                if got:
                    return {"kind": "ready", **got}
            try:
                line = lines.get(timeout=min(1.0, max(0.05, remain)))
            except queue.Empty:
                # 这一档 8 秒一行都没来，说明过滤条件不对，换下一档（只提醒一次）
                if not switched and time.time() - start >= 8.0:
                    switched = True
                    if stage_name == "tag":
                        job.note_once("stream:notag",
                                      "只跟 snow 这个 tag 没等到输出，改成跟全缓冲再试")
                    return None
                continue
            if line is None:
                job.note_once(f"stream:end:{stage_name}",
                              "流式日志中断（adb 退出），改用轮询")
                return None
            hit = _scan([line.rstrip("\n")])
            if hit:
                job.note_once("stream:hit", "token 是从流式日志里当场抓到的")
                return {"kind": "log", **hit}
    finally:
        try:
            proc.terminate()
        except Exception:  # noqa: BLE001
            pass


def manual_token(token: str) -> dict:
    """用户自己贴一个 token：配着已经读到的设备身份，把这次接管补完。

    日志里根本没有 token（App 关了日志、或这版不打印）时，这是唯一的出口：
    token 可以从任何地方来（抓包、旧会话、别的工具），设备身份用刚读到的那份。
    贴进来的 token 也会先过一遍只读校验——省得拿一条过期的去登录、再回来排查。
    """
    text = (token or "").strip().strip('"\'')
    with _JOB_LOCK:
        job = _JOB
        if not job:
            return {"status": "idle", "steps": [], "log": [], "result": None,
                    "error": "还没有开始过一次检测", "partial": {}}
        snap = job.snapshot()
        base = dict(job.partial or {})
        running = job.status == "running"
    if running:
        # 检测线程还在跑：这时候收下 token，两边都会写 status，最后谁后写谁赢，
        # 用户会看到"明明成功了又变成失败"。让他先取消或等它结束。
        snap["manual_error"] = "检测还在跑：先点「取消」（或等它结束）再手动填 token"
        return snap
    if not UUID_FULL_RE.match(text):
        snap["manual_error"] = "token 应形如 3f2a9c41-8b7d-4e56-9a10-6c3d8e5f7b21（8-4-4-4-12 的十六进制）"
        return snap
    if not base.get("uuid"):
        snap["manual_error"] = "还没读到设备身份：请先点「开始检测」，走到第 3 步再手动填 token"
        return snap

    verdict = _verify_token(job, text)          # 锁外做，别把界面轮询卡住
    if verdict is False:
        snap = job.snapshot()
        snap["manual_error"] = "这个 token 上游不认（多半已经过期），换一个再试"
        return snap

    with _JOB_LOCK:
        job.note("使用手动填写的 token" + ("（已校验可用）" if verdict
                                          else "（没联网校验，登录失败就换一个）"))
        job.result = {**base, "token": text}
        job.finish("done")
        return job.snapshot()


def _dump_variants(adb: str, pid: str, tail: int) -> list[tuple[list[str], str]]:
    """抓日志的几档过滤，按"最像 devinfo 的抓法"排在最前。

    devinfo.py 用的是 `logcat -d -v threadtime -s snow:D`（tag 过滤、不带 --pid、不限行数），
    它在真机上一直能抓到 token。主程序以前第一档就是 `--pid + -s`，pid 一旦取错
    （多进程 App、pidof 返回多个号、App 刚重启）整段日志就被滤空，于是"devinfo 能抓到、
    主程序抓不到"。现在把 tag 过滤、不带 pid 的抓法放在第一位。
    """
    base = [adb, "logcat", "-d", "-v", "threadtime", "-t", str(tail)]
    pid_args = ["--pid", pid] if pid else []
    variants: list[tuple[list[str], str]] = []
    # ① tag 过滤、不带 pid：与 devinfo 同款，最不容易被 pid 问题带偏
    variants.append((base + ["-s", LOG_TAG_FILTER], "tag（-t 截断）"))
    if pid:
        # ② 再加 pid 收窄（pid 对的时候最快）
        variants.append((base + pid_args + ["-s", LOG_TAG_FILTER], "pid+tag"))
        variants.append((base + pid_args, "pid"))
    # ③ tag 过滤、不限行数：历史 token 也不会被 -t 截掉
    variants.append(([adb, "logcat", "-d", "-v", "threadtime", "-s", LOG_TAG_FILTER],
                     "tag（不限行数）"))
    # ④ 全缓冲兜底
    variants.append((base, "全缓冲（-t 截断）"))
    variants.append(([adb, "logcat", "-d", "-v", "threadtime"], "全缓冲（不限行数）"))
    return variants


def _dump(job: Job, adb: str, pid: str, tail: int = TAIL_POLL) -> list[str]:
    """抓一次日志；这一档没输出就自动降级，别因为过滤条件太窄而空手而归。"""
    for args, label in _dump_variants(adb, pid, tail):
        out, err, code = _run(args, timeout=25)
        if code == 0 and out.strip():
            job.note_once(f"dump:{label}", f"日志抓取方式：{label}")
            return out.splitlines()
        if code != 0:
            job.note_once(f"dump-fail:{label}", f"logcat（{label}）不可用：{(err or out)[:60] or '无输出'}")
    return []


# ── 日志里找 token ────────────────────────────────────────────────────────


def _parse_ts(line: str) -> datetime | None:
    """threadtime 时间戳没有年份，先按今年拼，之后按"离现在最近"对齐。"""
    m = TT_RE.match(line.strip()) if line else None
    if not m:
        return None
    head = m.group(1).split(".")[0]
    try:
        return datetime.strptime(f"{datetime.now().year}-{head}", "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def _align_year(ts: datetime, now: datetime) -> datetime:
    """跨年时年份要往前/后挪一格，而不是一律减一年。"""
    best = ts
    for delta in (-1, 0, 1):
        try:
            cand = ts.replace(year=ts.year + delta)
        except ValueError:      # 2-29 → 平年
            continue
        if abs((now - cand).total_seconds()) < abs((now - best).total_seconds()):
            best = cand
    return best


def _scan(lines: list[str]) -> dict[str, Any] | None:
    """返回日志里最新一条 token 的信息；没有则 None。

    fresh 只按时间戳算（保守）；tail 表示它就在日志最末尾——两种都能直接用，
    区别只是 tail 的情况要提示"可能是旧会话"。手机时钟不准不该让整件事失败，
    所以时间差太离谱时 age 直接给 None，交给 tail 判断。
    """
    hits: list[tuple[int, str]] = []
    stamps: list[datetime] = []
    for idx, line in enumerate(lines):
        ts = _parse_ts(line)
        if ts:
            stamps.append(ts)
        for pat in TOKEN_RES:
            m = pat.search(line)
            if m:
                hits.append((idx, m.group(1)))
                break
    if not hits:
        return None

    now = datetime.now()
    # 手机时钟比电脑快多少：用整段日志里最新的一行当基准扣掉，避免"新 token 被判成旧的"
    skew = 0.0
    if stamps:
        newest = _align_year(max(stamps), now)
        ahead = (newest - now).total_seconds()
        if 0 < ahead <= MAX_TRUSTED_SKEW_S:
            skew = ahead

    idx, token = hits[-1]
    ts = _parse_ts(lines[idx])
    age: float | None = None
    if ts:
        age = (now - _align_year(ts, now)).total_seconds() + skew
        if abs(age) > MAX_TRUSTED_SKEW_S:
            age = None          # 时钟差太离谱，别拿它下结论
    tail_hit = idx >= max(0, len(lines) - TAIL_FRESH_LINES)
    fresh = age is None or age <= FRESH_WINDOW_S
    return {"token": token, "age": age, "fresh": fresh, "tail": tail_hit,
            "skew": skew, "line": lines[idx].strip()[:200]}


def _age_text(age: float | None) -> str:
    if age is None:
        return "时间未知"
    if age < 0:
        return "时钟偏差内"
    if age < 90:
        return f"{max(1, int(age))} 秒前"
    if age < 3600:
        return f"{int(age // 60)} 分钟前"
    if age < 86400:
        return f"{int(age // 3600)} 小时前"
    return f"{int(age // 86400)} 天前"


def _read_error(out: str, err: str, code: int) -> str:
    text = (out + err).lower()
    if "offline" in text or "unauthorized" in text or "no device" in text or code == -1:
        return "设备连接异常（offline/unauthorized/超时）"
    if "permission denied" in text:
        return "读取被拒：该文件属应用私有外部目录，部分系统版本需 root"
    if "no such file" in text or "not found" in text or "does not exist" in text:
        return "文件不存在：云运动可能未安装或未启动过"
    return (out + err).strip()[:80] or "未知错误"
