"""应用装配与生命周期。

装配主窗口、翻译客户端与**译文悬浮框**（常驻置顶，按需截图翻译的结果推给它）；
屏幕 OCR 只在按需截图翻译时懒加载（snapshot）。早期的实时巡逻采样管线
（pipeline / patrol）已删除——以保证打包体积最小、启动最快。
"""

from __future__ import annotations

import logging
import queue
import threading
import time
from typing import Callable, Optional

from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QApplication

from . import APP_DISPLAY_NAME, DEFAULT_MODEL, __version__
from .logger_setup import setup_logging
from .settings import Settings
from .translate.cache import TranslationCache
from .translate.client import ClientOptions, OpenAiCompatClient
from .ui.theme import build_stylesheet

log = logging.getLogger(__name__)


class _Hub(QObject):
    """后台线程 -> 主线程的回调中枢。"""
    result = Signal(object)   # (cb, ok, value_or_exc)


#: 后台工作线程数。桌面场景并发峰值就是「截图翻译 + 回话 + 预热」，4 个够用；
#: 再多只是多几条空闲线程，不会更快（真正的等待都在网络/OCR 上）。
_WORKER_POOL_SIZE = 4
#: 队列积压告警阈值：超过只记一条 warning，**不拒绝**任务（桌面应用不做背压，
#: 拒绝会引入"点了没反应"的新失败模式）。
_QUEUE_WARN_DEPTH = 32


class _WorkerPool:
    """固定数量的 **daemon** 工作线程池，首次 ``submit`` 时才懒创建线程。

    为什么不用 ``concurrent.futures.ThreadPoolExecutor``：它在 atexit 里 join 工作线程，
    而我们的请求可能正卡在 90s 的 socket 读上——关窗时 Windows 会报"Python 未响应"。
    这里的线程全是 daemon，退出时不 join，主线程永不被阻塞。

    为什么要固定线程复用（而不是每个任务新建一个 Thread）：

    - ``translate/client.py`` 的 ``requests.Session`` 存在 ``threading.local()`` 里。
      线程被复用 → 每个 worker 的 Session 长期存活 → TCP/TLS 长连接才真正复用；
      旧实现每任务新建线程，等于每次都新建 Session，长连接收益为零。
    - 线程对象数量有上限，长时间挂机不再让 Thread 对象无限累积。

    队列用无限长的 ``queue.Queue``（不设 maxsize），避免 submit 在调用线程里阻塞。
    """

    def __init__(self, size: int = _WORKER_POOL_SIZE, name_prefix: str = "sct-worker") -> None:
        self._size = max(1, int(size))
        self._name_prefix = name_prefix
        self._queue: "queue.Queue[Optional[Callable[[], object]]]" = queue.Queue()
        self._threads: list[threading.Thread] = []
        self._lock = threading.Lock()
        self._closed = False

    # ---------------------------------------------------------- 状态
    @property
    def threads(self) -> list[threading.Thread]:
        """**当前存活**的工作线程（懒创建：没提交过任务时为空列表）。"""
        with self._lock:
            return [t for t in self._threads if t.is_alive()]

    @property
    def closed(self) -> bool:
        return self._closed

    # ---------------------------------------------------------- 提交/执行
    def submit(self, task: Callable[[], object]) -> bool:
        """投递一个无参可调用；已关闭返回 False（不抛异常，调用方无需 try）。"""
        with self._lock:
            if self._closed:
                log.warning("后台线程池已关闭，任务被丢弃")
                return False
            if not self._threads:
                self._spawn_locked()
        depth = self._queue.qsize()
        if depth > _QUEUE_WARN_DEPTH:
            log.warning("后台任务积压 %d 个（仍在执行，只是排队变长）", depth)
        self._queue.put(task)
        return True

    def _spawn_locked(self) -> None:
        """建满 worker（调用方须持锁）。线程名 sct-worker-1…N，便于日志排查。"""
        for i in range(self._size):
            t = threading.Thread(
                target=self._run, name=f"{self._name_prefix}-{i + 1}", daemon=True
            )
            self._threads.append(t)
            t.start()

    def _run(self) -> None:
        while True:
            task = self._queue.get()
            if task is None:            # 退出哨兵
                return
            try:
                task()
            except Exception:  # noqa: BLE001
                # 任务本身（run_in_thread 的 runner）已把异常转成回调结果，
                # 这里只是兜底：绝不能让一个坏任务杀死 worker。
                log.exception("后台任务异常（已忽略，线程继续复用）")

    # ---------------------------------------------------------- 关闭
    def shutdown(self) -> None:
        """停止接活并让 worker 退出；**不 join**，主线程不阻塞。可重复调用。"""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            # 清掉还没开始跑的任务（退出后它们的结果也不会再被采用）
            dropped = 0
            while True:
                try:
                    self._queue.get_nowait()
                except queue.Empty:
                    break
                dropped += 1
            n = len(self._threads)
            for _ in range(n):
                self._queue.put(None)
        if dropped:
            log.debug("退出时丢弃 %d 个排队中的后台任务", dropped)


class AppController:
    def __init__(self, app: QApplication, settings: Optional[Settings] = None) -> None:
        self.qapp = app
        self.settings = settings or Settings().load()
        # 界面语言要在建窗口之前生效
        from . import i18n

        i18n.set_language(self.settings.ui_language)
        app.setApplicationDisplayName(i18n.t("app.name"))
        setup_logging(logging.DEBUG if self.settings.log_level == "DEBUG" else logging.INFO)
        log.info("%s v%s 启动", APP_DISPLAY_NAME, __version__)
        # CPU 亲和（可选，默认关）：最早阶段绑定，之后懒加载的 OCR 等负载都受它约束
        if self.settings.pin_single_core:
            self.apply_cpu_pin()

        self._hub = _Hub()
        self._hub.result.connect(self._dispatch_result)
        self._cache: Optional[TranslationCache] = None
        # 后台任务走固定守护线程池（懒创建：没提交过任务时一个线程都没有）。
        # 线程复用让 client 的 thread-local Session 长连接真正生效，线程数也有上限。
        self._workers = _WorkerPool()
        # 切界面语言会重建主窗口；旧主窗口 deleteLater 后，在途后台回调若落到已销毁的
        # Qt 对象上会被吞掉。用轻量 epoch + shutting_down 标记：重建/退出时 epoch 自增，
        # 旧 epoch 的回调在主线程直接丢弃（不碰 UI 对象）。
        self._epoch = 0
        self.shutting_down = False

        # 译文悬浮框（常驻置顶）：这里只置空，实际对象在 init_ui() 里创建
        self.overlay = None
        self.mainwin = None
        # 按需截图翻译服务（热键触发；重型依赖在里面懒加载）
        self._snap = None
        self.hotkeys = None
        self.hotkey_ok = {"capture": False, "select": False}

        # 术语表（专名预替换）
        self.apply_glossary()
        # 游戏聊天码表（中文 -> 游戏内 @码）
        self.apply_gamecode()
        # 静态UI词典（默认关闭，保留接口）
        self.apply_dict()

    def _dispatch_result(self, payload: object) -> None:
        # 兼容旧的 3 元组与带 epoch 的 4 元组
        if len(payload) == 4:  # type: ignore[arg-type]
            cb, ok, value, epoch = payload  # type: ignore[misc]
            if self.shutting_down or epoch != self._epoch:
                log.debug("丢弃过期后台回调（epoch %s，当前 %s）", epoch, self._epoch)
                return
        else:
            cb, ok, value = payload  # type: ignore[misc]
        try:
            cb(ok, value)
        except Exception:  # noqa: BLE001
            log.exception("回调执行异常")

    # ------------------------------------------------------- CPU 亲和
    def apply_cpu_pin(self) -> str:
        """按设置把本进程绑定到小核（`pin_single_core`）。返回描述；空=未开启或失败。"""
        if not self.settings.pin_single_core:
            return ""
        from . import cpu_pin

        desc = cpu_pin.apply_from_settings(True)
        if desc:
            log.info("CPU 亲和已生效：%s", desc)
        else:
            log.warning("CPU 亲和未能生效（不影响运行）")
        return desc

    def release_cpu_pin(self) -> bool:
        """解除绑定，恢复全部逻辑核（界面关掉开关时调用）。"""
        from . import cpu_pin

        return cpu_pin.clear_pin()

    def apply_ocr_mode(self) -> tuple[bool, str]:
        """按设置重建 OCR 引擎（CPU ⇄ GPU）。返回 ``(是否按所选模式生效, 界面说明)``。

        GPU 模式需要本机装有 ``onnxruntime-directml``；没有就把设置退回 CPU 并返回
        False + 可读原因——**不静默假装已经用上 GPU**。
        引擎按 provider 建会话，切换必须丢弃旧引擎（GPU 会话的显存也在此归还）。
        """
        from . import i18n
        from .ocr import gpu_provider_available

        want_gpu = bool(self.settings.ocr_use_gpu)
        if want_gpu and not gpu_provider_available():
            self.settings.ocr_use_gpu = False
            try:
                self.settings.save()
            except Exception:  # noqa: BLE001
                pass
            return False, i18n.t("status.ocr_gpu_missing")
        if self._snap is not None:
            try:
                self._snap.close()
            except Exception as exc:  # noqa: BLE001
                log.warning("重建 OCR 前清理旧服务失败（忽略）: %s", exc)
            self._snap = None
        return True, i18n.t("status.ocr_gpu_on" if want_gpu else "status.ocr_gpu_off")

    def init_ui(self) -> None:
        from .ui.main_window import MainWindow

        self.mainwin = MainWindow(self)
        self.mainwin.setStyleSheet(build_stylesheet(self.settings.theme))
        self.ensure_overlay()
        # 窗口是热键消息的宿主，重建后必须重新注册
        self.install_hotkeys()

    def ensure_overlay(self):
        """创建（或复用）译文悬浮框。

        切界面语言会重建主窗口，但浮窗**不重建**——只刷新文案，避免译文历史丢失。
        """
        from .ui.overlay import OverlayWindow

        if self.overlay is None:
            self.overlay = OverlayWindow(self)
        else:
            self.overlay.apply_theme()
            self.overlay.retranslate()
        self.overlay.set_reply_enabled(bool(self.settings.reply_enabled))
        return self.overlay

    def set_ui_language(self, code: str) -> None:
        """切换界面语言：落盘 + 立即重建窗口（保留尺寸位置）。"""
        from . import i18n

        code = i18n.set_language(code)
        self.settings.ui_language = code
        self.settings.save()
        # 旧窗口即将 deleteLater：先自增 epoch，令在途后台回调落成到主线程后被丢弃，
        # 不再摸已销毁的 Qt 对象。新窗口/新线程使用新 epoch。
        self._epoch += 1
        old = self.mainwin
        geo = old.geometry() if old is not None else None
        self.init_ui()
        if geo is not None and self.mainwin is not None:
            self.mainwin.setGeometry(geo)
        if old is not None:
            old.hide()
            old.deleteLater()
        if self.mainwin is not None:
            self.mainwin.show()
        self.qapp.setApplicationDisplayName(i18n.t("app.name"))
        log.info("界面语言已切换为 %s", code)

    # ------------------------------------------------------- API
    @property
    def cache(self) -> TranslationCache:
        if self._cache is None:
            self._cache = TranslationCache()
        return self._cache

    def save_api_key(self, key: str) -> None:
        self.settings.save_api_key(key)

    def make_client(self, use_cache: bool = True) -> OpenAiCompatClient:
        opts = ClientOptions(
            api_base=self.settings.api_base,
            api_key=self.settings.load_api_key(),
            model=self.settings.model or DEFAULT_MODEL,
            spicy=bool(self.settings.spicy_mode),
        )
        return OpenAiCompatClient(opts, cache=self.cache if use_cache else None)

    def run_in_thread(self, fn: Callable[[], object], cb: Callable[[bool, object], None]) -> None:
        """后台线程执行 fn，完成后在主线程调 cb(ok, value_or_exc)。

        注意：执行发生在**固定线程池**的 worker 上（线程会被复用），不是每任务新线程。
        因此不要假设 fn 跑在一个"干净"的新线程里；线程内的 thread-local 状态（例如
        ``client.shared_session()`` 的 requests.Session）会跨任务长期存活——这正是
        长连接复用想要的效果。
        """

        epoch = self._epoch

        def runner():
            try:
                ok, value = True, fn()
            except Exception as exc:  # noqa: BLE001
                ok, value = False, exc
            # 跨线程 emit -> 排队回主线程；携带 epoch，重建/退出后旧回调会被丢弃
            self._hub.result.emit((cb, ok, value, epoch))

        self._workers.submit(runner)

    @property
    def _threads(self) -> list[threading.Thread]:
        """当前存活的后台工作线程（池内固定上限，懒创建；没提交过任务时为空）。"""
        return self._workers.threads

    def post_to_main(self, fn: Callable[[], None]) -> None:
        """从后台线程把一个无参调用排队回主线程（复用 ``_Hub`` 的队列信号）。

        用途：分阶段结果——OCR 一完成就先把原文显示出来，译文回来再原地替换，
        这样"按了热键半天没反应"就变成了"立刻有反馈"。
        """
        self._hub.result.emit((lambda _ok, _val: fn(), True, None, self._epoch))

    def translate_reply_async(self, text: str, target: str, done: Callable[[bool, object], None]) -> None:
        """浮窗回话：后台翻译一条中文，完成后在主线程回调 ``done(ok, result)``。

        失败时把异常转成字符串再回调——悬浮框会对 result 直接做截断显示。
        """
        if not (text or "").strip():
            return
        if not self.settings.load_api_key():
            from .i18n import t as _t

            done(False, _t("ov.reply.no_key"))
            return

        def work() -> str:
            client = self.make_client(use_cache=False)
            return client.translate_reply(text, target, spicy=bool(self.settings.spicy_mode))

        def cb(ok: bool, value: object) -> None:
            done(ok, value if ok else str(value))

        self.run_in_thread(work, cb)

    # ------------------------------------------------------- 词典/术语表
    def apply_dict(self) -> None:
        """加载/重载 SC 静态UI词典（默认关闭；纯文字翻译不启用）。"""
        try:
            from . import gamedict

            if self.settings.dict_enabled and self.settings.dict_path:
                data = gamedict.load(self.settings.dict_path)
                if data:
                    log.info("静态UI词典已启用：%d 词条", len(data))
            else:
                gamedict.clear()
        except Exception as exc:  # noqa: BLE001
            log.warning("词典加载失败（忽略）: %s", exc)

    def apply_glossary(self) -> None:
        """加载/重载 SC 术语表（专名预替换）。

        未显式配置路径时，自动使用程序目录 data\\sc_glossary.ini（若存在），
        这样打包后的便携版开箱即带官方术语表。
        """
        try:
            from . import glossary
            from .paths import default_glossary_file

            if not self.settings.glossary_enabled:
                glossary.clear()
                return
            path = self.settings.glossary_path
            if not path:
                auto = default_glossary_file()
                if auto.is_file():
                    path = str(auto)
                    log.info("术语表未配置路径，自动使用 %s", auto)
            if path:
                glossary.load(path)
            else:
                glossary.clear()
            glossary.ensure_defaults()
            if glossary.configured():
                log.info("SC 术语表就绪：%d 词条", len(glossary._terms))
        except Exception as exc:  # noqa: BLE001
            log.warning("术语表加载失败（忽略）: %s", exc)

    # ------------------------------------------------------- 游戏聊天码
    def apply_gamecode(self) -> None:
        """加载/重载游戏聊天码表（中文 -> 游戏内 @码）。

        码表来自本机已装汉化的 global.ini（设置里可手动指定，留空自动检测）；
        没有装汉化时该功能不可用，但不影响翻译主功能。
        """
        try:
            from . import gamecode

            path = gamecode.resolve_path(self.settings.gamecode_ini_path)
            if path is None:
                gamecode.clear()
                log.info("未找到带社区输入法码表的 global.ini，游戏聊天码功能未启用")
                return
            n = gamecode.load_global_ini(path)
            if not self.settings.gamecode_ini_path:
                # 首次自动检测到的路径写回设置，之后启动不再扫盘
                self.settings.gamecode_ini_path = str(path)
                try:
                    self.settings.save()
                except Exception:  # noqa: BLE001
                    pass
            if n:
                log.info("游戏聊天码就绪：%d 字（版本 %s）", n, gamecode.version())
        except Exception as exc:  # noqa: BLE001
            log.warning("游戏聊天码表加载失败（忽略）: %s", exc)

    # ------------------------------------------------------- 按需截图翻译
    @property
    def snapshot(self):
        """一次性截图翻译服务（首次访问才导入 OCR 栈）。"""
        if self._snap is None:
            from .snapshot import SnapshotService

            self._snap = SnapshotService(self)
        return self._snap

    def install_hotkeys(self) -> int:
        """注册全局热键（截图 / 重框），返回**成功注册的个数**。

        - 全部失败时 ``self.hotkeys`` 保持 None，界面据此给出黄字提示；
        - 逐键记录结果到 ``self.hotkey_ok``（{"capture": bool, "select": bool}），
          这样"只成功一个"也能如实显示，而不是笼统说"已更新"。
        """
        old_ok = dict(self.hotkey_ok)
        self.hotkey_ok = {"capture": False, "select": False}
        if not self.settings.snap_enabled:
            return 0
        if self.mainwin is None:
            return 0
        from .hotkeys import HotkeyService
        from .snapshot import parse_hotkey

        # 先取新 hwnd 并确认可用，再注销旧服务：原实现"先 remove 再取 winId"，
        # 若窗口正在销毁导致 winId() 抛 RuntimeError，旧热键已注销、新热键没注册，
        # 且没有任何重试。这里失败时**保留旧注册**直接返回。
        try:
            new_hwnd = int(self.mainwin.winId())
        except RuntimeError as exc:
            # 窗口正在销毁（关窗时焦点变化会走到这里），保留旧注册，静默跳过；
            # 恢复旧的 hotkey_ok，让界面状态与"旧热键仍在生效"保持一致。
            log.debug("窗口不可用，跳过热键重装（保留旧注册）: %s", exc)
            self.hotkey_ok = old_ok
            return sum(1 for v in old_ok.values() if v)
        self.remove_hotkeys()
        try:
            svc = HotkeyService(new_hwnd)
            svc.install()
        except RuntimeError as exc:
            log.debug("热键服务安装失败（窗口不可用）: %s", exc)
            self.hotkey_ok = old_ok
            return sum(1 for v in old_ok.values() if v)
        spec = parse_hotkey(self.settings.snap_hotkey)
        if spec:
            self.hotkey_ok["capture"] = svc.add(0x5101, spec[0], spec[1], self.mainwin.on_snap_hotkey)
        spec2 = parse_hotkey(self.settings.snap_hotkey_select)
        if spec2:
            self.hotkey_ok["select"] = svc.add(0x5102, spec2[0], spec2[1], self.mainwin.on_snap_select_hotkey)

        count = sum(1 for v in self.hotkey_ok.values() if v)
        if count:
            self.hotkeys = svc
            log.info(
                "全局热键注册：截图 %s（%s）/ 重框 %s（%s）",
                self.settings.snap_hotkey, "成功" if self.hotkey_ok["capture"] else "失败",
                self.settings.snap_hotkey_select, "成功" if self.hotkey_ok["select"] else "失败",
            )
        else:
            self.hotkeys = None
            try:
                svc.remove()
            except Exception:  # noqa: BLE001
                pass
            log.warning(
                "全局热键注册失败：截图 %s / 重框 %s —— 常见原因是本程序已有另一个实例在运行"
                "（先退出它），或热键被其它软件占用（改用别的键）",
                self.settings.snap_hotkey, self.settings.snap_hotkey_select,
            )
        return count

    def suspend_hotkeys(self) -> None:
        """临时注销热键（用户正在录入新热键时，避免按键本身触发动作）。"""
        self.remove_hotkeys()

    def resume_hotkeys(self) -> int:
        return self.install_hotkeys()

    def remove_hotkeys(self) -> None:
        if self.hotkeys is not None:
            try:
                self.hotkeys.remove()
            except Exception as exc:  # noqa: BLE001
                log.warning("注销热键异常: %s", exc)
            self.hotkeys = None

    def prewarm_ocr(self, delay_ms: int = 3000) -> None:
        """启动后延迟预热本地 OCR 模型（第一次按热键不再等模型冷启动）。

        实测：不预热时第一次截图翻译要背十几秒的模型加载（2026-09-27 日志 OCR 14625ms，
        之后每次 300~500ms）。
        只在**用得上**时预热：热键停用、或走"模型直接读图"（不碰本地 OCR）时不预热；
        设置里关掉 ``ocr_prewarm`` 也不预热（省约 90MB 常驻内存，代价是首次截图多等模型加载）；
        加载放在后台线程里（QTimer 到点后 `run_in_thread`），不挡界面。
        代价：预热后常驻内存约 +90MB（OCR 栈本身就随包分发，只是提前到启动后几秒加载）。
        """
        if not self.settings.snap_enabled or bool(getattr(self.settings, "ocr_vision", False)):
            return
        if not bool(getattr(self.settings, "ocr_prewarm", True)):
            log.info("OCR 预热已被设置关闭（省约 90MB 常驻内存；首次截图会稍慢）")
            return
        from PySide6.QtCore import QTimer

        QTimer.singleShot(max(0, int(delay_ms)), self._prewarm_ocr_now)

    def _prewarm_ocr_now(self) -> None:
        def work() -> int:
            t0 = time.time()
            self.snapshot.ocr.warmup()
            return int((time.time() - t0) * 1000)

        def done(ok: bool, value: object) -> None:
            if ok:
                log.info("OCR 预热完成：模型加载 %sms", value)
            else:
                log.warning("OCR 预热失败（不影响按需使用，首次识别会重试）: %s", value)

        self.run_in_thread(work, done)

    # ------------------------------------------------------- 主题
    def apply_theme(self, theme: str) -> None:
        self.qapp.setStyleSheet(build_stylesheet(theme))

    # ------------------------------------------------------- 关闭
    def shutdown(self) -> None:
        # 标记退出并自增 epoch：所有在途后台回调到主线程后一律丢弃
        self.shutting_down = True
        self._epoch += 1
        # 只清理已经建过的对象：退出路径不为了"关一下"再新建缓存/读盘
        if self._cache is not None:
            try:
                # 带超时：万一有线程卡在持锁位置，也不能让主线程冻住
                # （否则关窗时 Windows 会显示"Python 未响应"）
                self._cache.flush(timeout=2.0)
            except Exception as exc:  # noqa: BLE001
                log.warning("退出清理异常: %s", exc)
        self.remove_hotkeys()
        # 停掉后台线程池：不接新活、清掉排队任务、投哨兵让 worker 自行退出。
        # 刻意不 join —— 卡在网络读上的 daemon 线程会随进程一起结束，主线程绝不阻塞。
        try:
            self._workers.shutdown()
        except Exception as exc:  # noqa: BLE001
            log.warning("后台线程池停止异常: %s", exc)
        if self._snap is not None:
            try:
                self._snap.close()
            except Exception as exc:  # noqa: BLE001
                log.warning("截图服务清理异常: %s", exc)
        if self.overlay is not None:
            try:
                self.overlay.hide_overlay()
                self.overlay.close()
            except Exception as exc:  # noqa: BLE001
                log.warning("浮窗清理异常: %s", exc)
        log.info("应用退出")
