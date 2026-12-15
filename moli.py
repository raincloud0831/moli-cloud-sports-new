# -*- coding: utf-8 -*-
"""茉莉运动 · 桌面版（PyQt6）

用法：
    python moli.py
"""
from __future__ import annotations

import json
import os
import hmac
import re
import secrets
import sys
import time
from pathlib import Path

from PyQt6.QtCore import (QFile, QIODevice, QUrl, QObject, QRunnable, QThreadPool, QTimer,
                          pyqtSignal, pyqtSlot)
from PyQt6.QtGui import QDesktopServices, QKeySequence, QShortcut
from PyQt6.QtWebChannel import QWebChannel
from PyQt6.QtWebEngineCore import QWebEnginePage, QWebEngineProfile, QWebEngineSettings
from PyQt6.QtWebEngineWidgets import QWebEngineView
from PyQt6.QtWidgets import QApplication
import services

from bridge import Bridge

ROOT = Path(__file__).resolve().parent
ENTRY = (ROOT / "static" / "index.html").as_uri() + "#app"


def ui_method_allowlist() -> set[str]:
    """从当前前端源码收集实际会调用的桥接方法，作为最小暴露面。"""
    try:
        html = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
    except OSError:
        return set()
    return {
        m.group(2)
        for m in re.finditer(
            r"""(?<![\w$])call\(\s*(['"])([A-Za-z_][A-Za-z0-9_]*)\1""",
            html,
        )
    }


SETUP_JS = """
const bridgeSecret = __MOLI_SECRET__;
const bridgeMethods = __MOLI_METHODS__;
const pending = new Map();
const NativePromise = Promise;
const jsonStringify = JSON.stringify;
const jsonParse = JSON.parse;
let bridgeSeq = 0;
let bridgeApi = null;
function bridgeCall(method, payload){
  return new NativePromise(function(resolve){
    const id = ++bridgeSeq;
    pending.set(id, resolve);
    bridgeApi.invoke(method, id, jsonStringify(payload === undefined ? null : payload), bridgeSecret);
  });
}
new QWebChannel(qt.webChannelTransport, function(channel){
  bridgeApi = channel.objects.api;
  bridgeApi.bridge_result.connect(function(id, text){
    const resolve = pending.get(id);
    if(!resolve)return;
    pending.delete(id);
    let value;
    try{ value = jsonParse(text); }catch(e){ value = {__error:'桥接返回解析失败'}; }
    resolve(value);
  });
  const native = {
    api: {},
    openUrl: function(url){ bridgeApi.open_url(String(url || ''), bridgeSecret); },
    openPath: function(path){ bridgeApi.open_path(String(path || ''), bridgeSecret); },
    copyText: function(text){ bridgeApi.copy_text(String(text || ''), bridgeSecret); },
  };
  bridgeMethods.forEach(function(m){
    native.api[m] = function(payload){ return bridgeCall(m, payload); };
  });
  try{
    if(window.qt&&window.qt.webChannelTransport){
      Object.freeze(window.qt.webChannelTransport);
      Object.defineProperty(window.qt,'webChannelTransport',{value:window.qt.webChannelTransport,writable:false,configurable:false,enumerable:false});
      Object.freeze(window.qt);
      Object.defineProperty(window,'qt',{value:window.qt,writable:false,configurable:false,enumerable:false});
    }
  }catch(e){}
  document.dispatchEvent(new CustomEvent('pywebviewready', {detail: native}));
});
"""


def exposed_methods(bridge: Bridge) -> list[str]:
    return [m for m in dir(bridge) if not m.startswith("_") and callable(getattr(bridge, m))]


def qwebchannel_source() -> str:
    for path in (":/qtwebchannel/qwebchannel.js", "qrc:/qtwebchannel/qwebchannel.js"):
        f = QFile(path)
        if f.open(QIODevice.OpenModeFlag.ReadOnly):
            try:
                return bytes(f.readAll().data()).decode("utf-8")
            finally:
                f.close()
    raise RuntimeError("未找到 qwebchannel.js")


class _Task(QRunnable):
    def __init__(self, api: "Api", name: str, call_id: int, payload):
        super().__init__()
        self.setAutoDelete(True)
        self.api, self.name, self.call_id, self.payload = api, name, call_id, payload

    def run(self):
        self.api.dispatch(self.name, self.call_id, self.payload)


class Api(QObject):
    bridge_result = pyqtSignal(int, str)
    open_url_requested = pyqtSignal(str)
    open_path_requested = pyqtSignal(str)
    copy_text_requested = pyqtSignal(str)

    def __init__(self, page: QWebEnginePage, bridge: Bridge, pool: QThreadPool | None = None):
        super().__init__()
        self._page = page
        self._bridge = bridge
        self.secret = secrets.token_hex(32)
        self.allowed_methods = ui_method_allowlist()
        # 桥接调用专用线程池：不跟 Qt 内部任务抢 globalInstance()
        self._pool = pool
        self.open_url_requested.connect(self._open_url)
        self.open_path_requested.connect(self._open_path)
        self.copy_text_requested.connect(self._copy_text)

    @pyqtSlot(str, int, str, str)
    def invoke(self, name: str, call_id: int, payload_json: str, auth: str):
        if not hmac.compare_digest(str(auth or ""), self.secret):
            return
        try:
            payload = json.loads(payload_json) if payload_json else None
        except Exception:
            payload = None
        pool = self._pool or QThreadPool.globalInstance()
        if pool.activeThreadCount() >= pool.maxThreadCount():
            # 池子满了就把排队情况记下来，卡顿时能对上号
            services.logger.warning("[bridge] 线程池已满（%d），调用 %s 排队中",
                                    pool.activeThreadCount(), name)
        pool.start(_Task(self, name, call_id, payload))

    @pyqtSlot(str, str)
    def open_url(self, url: str, auth: str):
        if not hmac.compare_digest(str(auth or ""), self.secret):
            return
        self.open_url_requested.emit(url)

    @pyqtSlot(str, str)
    def open_path(self, path: str, auth: str = ""):
        if not hmac.compare_digest(str(auth or ""), self.secret):
            return
        self.open_path_requested.emit(path)

    @pyqtSlot(str, str)
    def copy_text(self, text: str, auth: str = ""):
        if not hmac.compare_digest(str(auth or ""), self.secret):
            return
        self.copy_text_requested.emit(text)

    def _open_url(self, url: str):
        if url.startswith(("http://", "https://")):
            QDesktopServices.openUrl(QUrl(url))

    def _open_path(self, path: str):
        """在资源管理器里定位到某个本机目录（给"打开日志目录/导出目录"用）。"""
        target = Path(path).expanduser()
        if target.is_file():
            target = target.parent
        if target.is_dir():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))

    def _copy_text(self, text: str):
        QApplication.clipboard().setText(text)

    def dispatch(self, name: str, call_id: int, payload):
        try:
            fn = getattr(self._bridge, name, None)
            if fn is None or name.startswith("_") or name not in self.allowed_methods:
                result: dict = {"__error": f"不支持的调用: {name}"}
            else:
                result = fn(payload)
            payload_text = json.dumps(result, ensure_ascii=True, default=str)
        except Exception as e:  # noqa: BLE001 - 统一兜底，避免 JS 侧悬挂
            payload_text = json.dumps({"__error": str(e)}, ensure_ascii=True)
        self.bridge_result.emit(int(call_id), payload_text)


def main() -> None:

    app = QApplication(sys.argv)
    app.setApplicationName("茉莉运动")

    # 每个 JS 调用占一个线程池线程。默认上限只有 CPU 核数（4~8），
    # 几个慢网络请求就能把池子占满，之后连"打开日志"这种本地调用也要排队，
    # 界面上表现成"点按钮没反应、过几秒才出来"。
    # 这里不再用 globalInstance()：那个池子 Qt 自己也在用（图标、图片解码等），
    # 被我们的慢请求占满之后连 Qt 内部任务都得排队，卡顿会放大。
    # 单独开一个池，只跑桥接调用。
    bridge_pool = QThreadPool()
    bridge_pool.setMaxThreadCount(max(12, (os.cpu_count() or 4) * 2))

    data_dir = ROOT / "data"
    data_dir.mkdir(exist_ok=True)
    profile = QWebEngineProfile("moli", app)
    profile.setPersistentStoragePath(str(data_dir / "storage"))
    profile.setCachePath(str(data_dir / "cache"))

    # 卡顿看门狗：这个定时器本来每 400ms 跳一次，如果某次隔了 1.5 秒才跳，
    # 说明 GUI 线程被堵了那么久。留一条日志，下次再"卡死"能知道堵了几秒、
    # 发生在哪个时刻（不用再靠猜）。
    _beat = {"last": time.monotonic()}

    def _beat_tick() -> None:
        now = time.monotonic()
        lag = now - _beat["last"]
        _beat["last"] = now
        if lag > 1.5:
            services.logger.warning("[ui] 界面线程卡顿 %.1f 秒（主循环被阻塞）", lag)
            if lag > 8.0:
                services.logger.warning(
                    "[ui] 卡顿超过 8 秒：线程池忙 %d 个，建议把 logs/app.log 发给开发者",
                    bridge_pool.activeThreadCount())

    heartbeat = QTimer()
    heartbeat.timeout.connect(_beat_tick)
    heartbeat.start(400)

    bridge = Bridge()
    view = QWebEngineView()
    page = QWebEnginePage(profile, view)
    view.setPage(page)

    settings = page.settings()
    settings.setAttribute(QWebEngineSettings.WebAttribute.LocalContentCanAccessRemoteUrls, True)
    settings.setAttribute(QWebEngineSettings.WebAttribute.LocalContentCanAccessFileUrls, True)
    settings.setAttribute(QWebEngineSettings.WebAttribute.JavascriptEnabled, True)

    channel = QWebChannel()
    api = Api(page, bridge, bridge_pool)  # registerObject 不保活 Python 对象，必须持有引用
    channel.registerObject("api", api)
    page.setWebChannel(channel)

    methods = json.dumps([
        m for m in exposed_methods(bridge)
        if m in api.allowed_methods
    ])

    def on_loaded(ok: bool):
        if not ok:
            return
        setup = (SETUP_JS
                 .replace("__MOLI_SECRET__", json.dumps(api.secret))
                 .replace("__MOLI_METHODS__", methods))
        page.runJavaScript(
            "(function(){\n" + qwebchannel_source() + "\n"
            "const __moliJson = window.JSON;\n"
            "const JSON = {stringify: __moliJson.stringify.bind(__moliJson), parse: __moliJson.parse.bind(__moliJson)};\n"
            "const Promise = window.Promise;\n"
            + setup + "\n})();")

    page.loadFinished.connect(on_loaded)

    view.setWindowTitle("茉莉运动 · 3.0")
    view.setMinimumSize(960, 640)
    view.resize(1280, 820)
    view.load(QUrl(ENTRY))
    # 开发热调试：F5 / Ctrl+R 重读 HTML、CSS、JS，无需重启客户端。
    refresh = QShortcut(QKeySequence("F5"), view)
    refresh.activated.connect(view.reload)
    refresh_ctrl = QShortcut(QKeySequence("Ctrl+R"), view)
    refresh_ctrl.activated.connect(view.reload)
    view.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
