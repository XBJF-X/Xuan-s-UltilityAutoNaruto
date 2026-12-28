"""RuntimeContext - 任务运行时上下文

聚合任务执行所需的全部依赖，替代 BaseTask 旧的 7 参数构造注入
（task_name/config/transition_manager/operationer/activate_another_task_func/callback/parent_logger）。
调度器在实例化任务时组装一个 RuntimeContext 传入，任务内部仍以 self.xxx 访问。
"""
from dataclasses import dataclass
from typing import Any, Callable


@dataclass
class RuntimeContext:
    """任务运行时依赖集合。"""

    task_name: str
    config: Any
    transition_manager: Any
    operationer: Any
    # 任务请求立即执行 / 激活其他任务的回调（调度器注入）
    # 调用形式：func(task_name, next_execute_time=None)——
    # next_execute_time 为 None 表示立即执行，否则指定被激活任务的下次执行时间
    activate_another_task_func: Callable
    # 任务完成回调（调度器注入，原 BaseTask.callback）
    callback: Callable
    parent_logger: Any
    # 任务请求“结束后关闭模拟器和调度器”（可选；调度器注入）。
    # 调用形式：func(source_task_name, wait_for_task_name)——wait_for_task_name 为空
    # 表示立即关闭；非空表示等该任务执行结束（例如“叛忍来袭”）。
    request_task_finish_func: Callable | None = None
    # 任务 → UI 横幅通知（可选；调度器注入）。payload 含 key/task_name/action/level/message 等。
    notify_task_notice_func: Callable | None = None
