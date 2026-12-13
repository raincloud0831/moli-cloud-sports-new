# -*- coding: utf-8 -*-
"""茉莉运动 · 桌面版（PyQt6）

用法：
    python moli.py
"""
from __future__ import annotations

import json
import os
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

SETUP_JS = """
new QWebChannel(qt.webChannelTransport, function(channel){
  var api = channel.objects.api;
  window.__pending = {}; window.__cbid = 0;
  window.__resolve = function(id, v){ var f = window.__pending[id]; if (f) { delete window.__pending[id]; f(v); } };
  window.pywebview = { api: {} };
  %s.forEach(function(m){
    window.pywebview.api[m] = function(payload){
      return new Promise(function(resolve){
        var id = ++window.__cbid;
        window.__pending[id] = resolve;
        api.invoke(m, id, JSON.stringify(payload === undefined ? null : payload));
      });
    };
  });
  window.pywebview.openUrl = function(url){ api.open_url(String(url || '')); };
  window.pywebview.openPath = function(path){ api.open_path(String(path || '')); };
  window.pywebview.copyText = function(text){ api.copy_text(String(text || '')); };
  document.dispatchEvent(new Event('pywebviewready'));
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
    js_ready = pyqtSignal(str)
    open_url_requested = pyqtSignal(str)
    open_path_requested = pyqtSignal(str)
    copy_text_requested = pyqtSignal(str)

    def __init__(self, page: QWebEnginePage, bridge: Bridge, pool: QThreadPool | None = None):
        super().__init__()
        self._page = page
        self._bridge = bridge
        # 桥接调用专用线程池：不跟 Qt 内部任务抢 globalInstance()
        self._pool = pool
        self.js_ready.connect(self._run_js)  # 跨线程 → 自动排队到 GUI 线程
        self.open_url_requested.connect(self._open_url)
        self.open_path_requested.connect(self._open_path)
        self.copy_text_requested.connect(self._copy_text)

    @pyqtSlot(str, int, str)
    def invoke(self, name: str, call_id: int, payload_json: str):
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

    @pyqtSlot(str)
    def open_url(self, url: str):
        self.open_url_requested.emit(url)

    @pyqtSlot(str)
    def open_path(self, path: str):
        self.open_path_requested.emit(path)

    @pyqtSlot(str)
    def copy_text(self, text: str):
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
            if fn is None or name.startswith("_"):
                result: dict = {"__error": f"不支持的调用: {name}"}
            else:
                result = fn(payload)
            code = f"window.__resolve({call_id}, {json.dumps(result, ensure_ascii=True, default=str)})"
        except Exception as e:  # noqa: BLE001 - 统一兜底，避免 JS 侧悬挂
            code = f"window.__resolve({call_id}, {json.dumps({'__error': str(e)})})"
        self.js_ready.emit(code)

    def _run_js(self, code: str):
        self._page.runJavaScript(code)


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

    methods = json.dumps(exposed_methods(bridge))

    def on_loaded(ok: bool):
        if not ok:
            return
        page.runJavaScript(qwebchannel_source(), lambda _: page.runJavaScript(SETUP_JS % methods))

    page.loadFinished.connect(on_loaded)

    view.setWindowTitle("茉莉运动")
    view.setFixedSize(375, 760)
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
