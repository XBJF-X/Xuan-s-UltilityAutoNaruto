# -*- coding: utf-8 -*-
"""任务池（v0.20：有序队列，替代 heapq 最小堆）。

任务只有执行/就绪/等待三态；调度决策由 `TaskPlanner.pick_next()` 用
`min(ready_tasks)` 完成，堆排序并不承担真正的决策职责，却让每次状态更新都要
`heap.remove → heapify → heappush`，并发下还容易出问题。

本实现：
- `_items`：task_name → 任务对象，O(1) 查找；
- `_ordered`：按任务自身 `__lt__` 保持有序（优先级小/创建早在前），用于确定性遍历；
- `update_task_status()` 只改状态，不再重排；
- 同名任务重复 enqueue 时替换旧对象，避免队列里出现两份同名任务。
"""
from __future__ import annotations

import bisect
import threading
from typing import Dict, Generic, List, Optional, TypeVar

from backend.core.task_state import TaskStatus, task_status

T = TypeVar("T")


class TaskQueue(Generic[T]):
    """单调度器实例内的任务池（线程安全、按任务优先级有序）。"""

    def __init__(self) -> None:
        self._items: Dict[str, T] = {}
        self._ordered: List[T] = []
        self._lock = threading.RLock()

    # ---------------------------------------------------------------- 写
    def enqueue(self, item: T) -> None:
        """加入任务；同名任务替换旧对象（不会出现两份同名任务）。"""
        name = str(getattr(item, "task_name", ""))
        with self._lock:
            old = self._items.get(name)
            if old is not None:
                try:
                    self._ordered.remove(old)
                except ValueError:
                    pass
            bisect.insort_right(self._ordered, item)
            self._items[name] = item

    def clear(self) -> None:
        with self._lock:
            self._items.clear()
            self._ordered.clear()

    def update_task_status(self, task_name: str, new_status) -> bool:
        """只更新任务状态；排序由优先级/创建时间决定，与状态无关。"""
        status = TaskStatus.from_value(new_status)
        with self._lock:
            task = self._items.get(str(task_name))
            if task is None:
                return False
            if hasattr(task, "status"):
                task.status = status
            else:
                # 旧测试桩/第三方任务对象：保留整数协议（生产任务均为 BaseTask）
                task.current_status = int(status)
            return True

    # ---------------------------------------------------------------- 读
    def get_task(self, task_name: str) -> Optional[T]:
        with self._lock:
            return self._items.get(str(task_name))

    def get_tasks_by_status(self, status) -> List[T]:
        wanted = TaskStatus.from_value(status)
        with self._lock:
            result = []
            for task in self._ordered:
                current = getattr(task, "status", None)
                if isinstance(current, TaskStatus):
                    if current is wanted:
                        result.append(task)
                elif task_status(task) is wanted:
                    result.append(task)
            return result

    def ordered_tasks(self) -> tuple:
        """只读有序快照（用于快照/调试）。"""
        with self._lock:
            return tuple(self._ordered)

    def is_empty(self) -> bool:
        with self._lock:
            return not self._items

    def __len__(self) -> int:
        with self._lock:
            return len(self._items)

    def __iter__(self):
        return iter(self.ordered_tasks())

    def __contains__(self, task_name: str) -> bool:
        with self._lock:
            return str(task_name) in self._items


__all__ = ["TaskQueue"]
