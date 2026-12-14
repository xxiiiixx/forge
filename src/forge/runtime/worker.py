"""运行租约回收器：定期检测失联 Worker 并中断其运行任务。"""

import asyncio
import math
from collections.abc import Callable
from datetime import UTC, datetime

from forge.models import RunState
from forge.persistence import SQLiteRuntimeStore
from forge.validation import normalize_utc_timestamp


class WorkerLeaseReaper:
    """周期性回收心跳过期的 Worker 任务。

    应用启动时可将 run() 作为后台 asyncio Task；停止事件触发后正常退出。
    每轮最多处理 batch_size 个任务，剩余过期任务会在下一轮继续处理。
    """

    def __init__(
        self,
        runtime_store: SQLiteRuntimeStore,
        *,
        interval_seconds: float = 5.0,
        batch_size: int = 100,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if not isinstance(runtime_store, SQLiteRuntimeStore):
            raise TypeError("runtime_store 必须是 SQLiteRuntimeStore 实例")
        if (
            isinstance(interval_seconds, bool)
            or not isinstance(interval_seconds, (int, float))
            or not math.isfinite(interval_seconds)
            or interval_seconds <= 0
        ):
            raise ValueError("interval_seconds 必须是有限的正数")
        if (
            isinstance(batch_size, bool)
            or not isinstance(batch_size, int)
            or not 1 <= batch_size <= 1000
        ):
            raise ValueError("batch_size 必须在 1 到 1000 之间")
        if clock is not None and not callable(clock):
            raise TypeError("clock 必须可调用")

        self._runtime_store = runtime_store
        self._interval_seconds = float(interval_seconds)
        self._batch_size = batch_size
        self._clock = clock or (lambda: datetime.now(UTC))

    def reap_once(self) -> tuple[RunState, ...]:
        """执行一轮失联任务扫描；状态和中断事件由仓储原子提交。"""
        timestamp = normalize_utc_timestamp(self._clock(), "clock")
        return self._runtime_store.reap_expired_runs(
            now=timestamp,
            limit=self._batch_size,
        )

    async def run(self, stop_event: asyncio.Event) -> None:
        """持续扫描，直到 stop_event 被设置；取消 Task 也会立即退出。"""
        if not isinstance(stop_event, asyncio.Event):
            raise TypeError("stop_event 必须是 asyncio.Event 实例")
        while not stop_event.is_set():
            self.reap_once()
            try:
                await asyncio.wait_for(
                    stop_event.wait(),
                    timeout=self._interval_seconds,
                )
            except TimeoutError:
                continue
