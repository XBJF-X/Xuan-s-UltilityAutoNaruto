import re
from datetime import timedelta

from backend.core.legacy.Exceptions import StepFailedError, TaskCompleted
from backend.core.legacy.Task.BaseTask import BaseTask, TransitionOn

PARAM_CONSUME_STAMINA = "购买后消耗体力"


class GouMaiTiLi(BaseTask):
    source_scene = "主场景"
    task_max_duration = timedelta(minutes=3)

    def run(self):
        self._expected_remaining = None
        self.target_buy_times = 0
        return super().run()

    @TransitionOn()
    def _(self):
        if self._expected_remaining is not None:
            # 购买后可能返回主场景，不重置本轮的确认进度。
            return "购买体力"

        limit = self.config.get_task_exe_param(self.task_name, "购买体力次数", 0)
        if isinstance(limit, str) and limit.strip().isdecimal():
            limit = int(limit.strip())
        if type(limit) is not int or not 0 <= limit <= 100:
            raise StepFailedError("购买体力次数配置无效")
        if limit == 0:
            self.logger.info("购买体力次数设为 0，跳过购买")
            self._finish()

        if not self.operationer.click_and_wait("体力信息"):
            raise StepFailedError("未能打开体力信息，停止购买")
        info = self.operationer.ocr_recognize("已购体力次数")
        text = "，".join(item.text for item in info or [])
        # 只接受一个完整的已购/上限，不能按 OCR 置信度挑选第一个数字对。
        match = re.fullmatch(r"[^\d/／+＋−－-]*(\d+)\s*[/／]\s*(\d+)[^\d/／+＋−－-]*", text)
        if not match:
            raise StepFailedError("无法确认已购体力次数，停止购买")
        bought, maximum = map(int, match.groups())
        if not 0 <= bought <= maximum or maximum == 0:
            raise StepFailedError("已购体力次数或每日上限无效，停止购买")
        self.logger.info("已购体力次数：%s/%s", bought, maximum)
        self.target_buy_times = max(0, maximum - limit)
        self._expected_remaining = maximum - bought
        if self._expected_remaining <= self.target_buy_times:
            self._finish()
        return "购买体力"

    @TransitionOn("购买体力")
    def _(self):
        if self._expected_remaining is None:
            raise StepFailedError("未确认今日已购体力次数，停止购买")
        result = self.operationer.ocr_recognize("剩余购买次数")
        text = "，".join(result.texts()).strip() if result else ""
        match = re.fullmatch(r"(\d+)\s*次?", text)
        if not match or int(match[1]) != self._expected_remaining:
            raise StepFailedError("剩余购买次数不明确或与预期不符，停止购买")

        if self._expected_remaining > self.target_buy_times:
            if not self.operationer.click_and_wait("购买", wait_time=1.5):
                raise StepFailedError("购买体力点击失败")
            # 要求下一帧确认这一次的扣减。即使是最后一次也不能跳过确认。
            self._expected_remaining -= 1
            return False

        self.operationer.click_and_wait("X")
        self._finish()

    def _finish(self):
        # 参数缺省视为开启：保持购买流程结束后激活消耗体力的既有语义。
        if self.config.get_task_exe_param(
                self.task_name, PARAM_CONSUME_STAMINA, True):
            self._activate_another_task("消耗体力")
        else:
            self.logger.info("已按参数设置跳过[消耗体力]任务")
        raise TaskCompleted("任务执行完成")
