import datetime
from datetime import time, timedelta

from backend.core.legacy.Exceptions import TaskCompleted
from backend.core.legacy.Task.BaseTask import BaseTask, TransitionOn
from backend.core.legacy.Task.schedule import Weekday, Weekly


class ZhuiJiXiaoZuZhi(BaseTask):
    source_scene = "追击晓组织"
    task_max_duration = timedelta(minutes=3)
    # 每周任务：窗口 [本周一 12:00, 下周一 5:01)
    schedule = Weekly(Weekday.MON, at=time(12, 0))

    def run(self):
        # 每次执行重新记录：本轮是否成功点到过“领取”按钮，以及是否需要次日12点复查。
        self._claimed_this_run = False
        self._defer_to_next_day_noon = False
        return super().run()

    def on_complete(self, current_time: datetime.datetime) -> datetime.datetime:
        """若本轮完全没找到可领取按钮，次日 12:00 再检查；成功领取后仍按周排期。"""
        if not getattr(self, "_defer_to_next_day_noon", False):
            return super().on_complete(current_time)
        self._defer_to_next_day_noon = False
        self._claimed_this_run = False
        tomorrow = current_time.date() + timedelta(days=1)
        tz = current_time.tzinfo or self.tz_info
        return datetime.datetime.combine(tomorrow, time(12, 0), tzinfo=tz)

    @TransitionOn()
    def _(self):
        self.operationer.click_and_wait("奖励")
        return False

    @TransitionOn("追击晓组织-奖励")
    def _(self):
        if self.operationer.search_and_click(
            ["领取"],
            [
                {
                    "swipe": {
                        "start_coordinate": [1317, 744],
                        "end_coordinate": [1317, 271],
                        "duration": 0.5
                    }
                }
            ],
            max_attempts=1
        ):
            self._claimed_this_run = True
            self.logger.info("存在可领取奖励，已点击领取")
            return False
        self.operationer.click_and_wait("X")
        if not getattr(self, "_claimed_this_run", False):
            # 任务到点时可能尚未达到领取要求、页面根本没有“领取”按钮。
            # 不能按本周已完成排到下周，改为次日 12:00 再检查。
            self._defer_to_next_day_noon = True
            self.logger.info(
                "未找到[领取]按钮（可能尚未达到领取要求），"
                "本次不顺延到下周，改为次日 12:00 再检查")
            raise TaskCompleted("未找到领取按钮，次日 12:00 再检查")
        raise TaskCompleted("任务执行完成")
    @TransitionOn("任务奖励-一键领取")
    def _(self):
        self.operationer.click_and_wait("确定")
        return False
