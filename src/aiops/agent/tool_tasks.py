"""让图退出前等完已经启动的工具任务。"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from typing import Any


class ToolTasks:
    def __init__(self) -> None:
        self.stopped = False
        self._active: set[asyncio.Task] = set()

    async def run[T](self, work: Callable[[], Coroutine[Any, Any, T]]) -> T:
        if self.stopped:
            raise asyncio.CancelledError
        task = asyncio.create_task(work())
        self._active.add(task)
        try:
            return await asyncio.shield(task)
        finally:
            # 图可能先取消等待者。仍运行的任务交给图入口回收。
            if task.done():
                self._active.discard(task)

    async def close(self) -> None:
        self.stopped = True
        tasks = tuple(self._active)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._active.clear()
