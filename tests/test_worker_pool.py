"""固定守护线程池（app._WorkerPool）回归。

背景（实测结论）：
1. ``run_in_thread`` 过去每个任务新建一个 ``threading.Thread``，而 ``client.shared_session()``
   用的是 ``threading.local()`` —— 线程每次都是新的，Session 也就每次都新建，
   "复用长连接"完全落空；
2. ``AppController._threads`` 只 append 不清理，长时间挂机 Thread 对象无限累积；
3. 不能用 ``ThreadPoolExecutor``：它在 atexit 里 join，线程卡在 90s socket 读时关窗会
   显示"未响应"。

这里守住：线程被复用、Session 每线程只建一次、线程数有上限、退出不阻塞不抛异常。
"""

from __future__ import annotations

import threading
import time

from sc_translator.app import _WORKER_POOL_SIZE, _WorkerPool


def _wait_until(pred, timeout: float = 5.0) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.01)
    return pred()


# ---------------------------------------------------------------- 线程复用
def test_worker_thread_is_reused_across_tasks():
    """连续提交 3 个任务：同一池线程复用（旧实现 = 3 个线程 3 个 ident）。"""
    pool = _WorkerPool(size=1, name_prefix="sct-test")
    idents: list[int] = []
    names: list[str] = []
    done = threading.Event()

    def work():
        idents.append(threading.get_ident())
        names.append(threading.current_thread().name)
        if len(idents) == 3:
            done.set()

    try:
        for _ in range(3):
            assert pool.submit(work) is True
        assert done.wait(5), "3 个任务没在池线程上跑完"
        assert len(set(idents)) == 1, f"任务没被复用同一线程：{idents}"
        assert names[0].startswith("sct-test-"), names
        assert all(n == names[0] for n in names), names
    finally:
        pool.shutdown()


def test_session_created_once_per_worker_thread(monkeypatch):
    """4 个任务最多只产生 2 个 requests.Session（每线程一个）——线程池让长连接真复用。"""
    from sc_translator.translate import client as client_mod

    created: list[int] = []
    original = client_mod.requests.Session

    class _CountingSession(original):  # type: ignore[misc,valid-type]
        def __init__(self, *a, **kw):
            created.append(threading.get_ident())
            super().__init__(*a, **kw)

    monkeypatch.setattr(client_mod.requests, "Session", _CountingSession)

    pool = _WorkerPool(size=2, name_prefix="sct-sess")
    done = threading.Event()
    ran: list[int] = []

    def work():
        # 构造客户端就会取共享 Session（不发任何请求）
        client_mod.OpenAiCompatClient(client_mod.ClientOptions(api_base="https://unit.invalid"))
        ran.append(1)
        if len(ran) == 4:
            done.set()

    try:
        for _ in range(4):
            pool.submit(work)
        assert done.wait(5), "会话复用用例没跑完"
        assert 1 <= len(created) <= 2, f"Session 数量异常：{created}"
        assert len(created) < 4, "每个任务都新建了 Session（说明线程没被复用）"
        assert len(set(created)) == len(created), "同一线程不该建出两个 Session"
    finally:
        pool.shutdown()


# ---------------------------------------------------------------- 上限
def test_pool_thread_count_is_capped():
    """提交 12 个阻塞任务，线程数也不超过池上限（旧实现会开 12 个线程）。"""
    pool = _WorkerPool(size=3, name_prefix="sct-cap")
    gate = threading.Event()

    def work():
        gate.wait(10)

    try:
        for _ in range(12):
            assert pool.submit(work) is True
        assert _wait_until(lambda: len(pool.threads) == 3), pool.threads
        assert len(pool.threads) <= 3, len(pool.threads)
    finally:
        gate.set()
        pool.shutdown()


# ---------------------------------------------------------------- 关闭
def test_shutdown_stops_pool_without_raising():
    """shutdown 后不接活（返回 False 而不是抛错），worker 自行退出，可重复调用。"""
    pool = _WorkerPool(size=2, name_prefix="sct-stop")
    ran = threading.Event()

    assert pool.submit(ran.set) is True
    assert ran.wait(5), "任务没跑起来"

    pool.shutdown()
    assert pool.closed is True
    assert pool.submit(lambda: None) is False, "已关闭的池不该再接受任务"
    pool.shutdown()                     # 幂等：重复调用不得抛异常

    assert _wait_until(lambda: pool.threads == []), "worker 没有退出"


def test_shutdown_does_not_block_on_stuck_task():
    """线程卡在长任务上时，shutdown 也必须立刻返回（关窗不能"未响应"）。"""
    pool = _WorkerPool(size=1, name_prefix="sct-stuck")
    started = threading.Event()
    release = threading.Event()

    def stuck():
        started.set()
        release.wait(10)

    try:
        pool.submit(stuck)
        assert started.wait(5)
        t0 = time.time()
        pool.shutdown()                 # 不等线程结束
        assert time.time() - t0 < 1.0, "shutdown 阻塞了主线程"
    finally:
        release.set()
        pool.shutdown()


# ---------------------------------------------------------------- AppController 接线
def test_controller_threads_lazy_and_shutdown(qapp, tmp_home):
    """没提交任务时 ctrl._threads == []（懒创建）；退出后线程清空。"""
    from sc_translator.app import AppController
    from sc_translator.settings import Settings

    ctrl = AppController(qapp, settings=Settings().load())
    assert ctrl._threads == [], "没提交过任务就创建了工作线程"

    ran = threading.Event()
    ctrl.run_in_thread(lambda: ran.set(), lambda ok, val: None)
    assert ran.wait(5), "run_in_thread 没执行"
    assert 1 <= len(ctrl._threads) <= _WORKER_POOL_SIZE, ctrl._threads

    ctrl.shutdown()
    assert _wait_until(lambda: ctrl._threads == []), "退出后工作线程仍在"
