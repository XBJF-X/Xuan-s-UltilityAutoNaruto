from datetime import timedelta

from backend.core.legacy.Exceptions import TaskCompleted, StepFailedError
from backend.core.legacy.fortune_progress import (
    extract_number_pairs as extract_number_pairs,
    parse_fortune_progress,
    single_number_pair as single_number_pair,
)
from backend.core.legacy.Task.BaseTask import BaseTask, TransitionOn


class JinBiZhaoCai(BaseTask):
    source_scene = "招财"
    task_max_duration = timedelta(minutes=3)

    def run(self):
        self.target_times = self.config.get_task_exe_param("金币招财", "招财次数")
        self.process_times = 0
        self._last_click_progress = None
        return super().run()

    @TransitionOn()
    def _(self):
        (current_round, total_round), (current_coin, total_coin) = parse_fortune_progress(
            self.operationer.ocr_recognize)
        self.process_times = total_coin * (current_round - 1) + current_coin
        self.logger.info(f"识别到当前已金币招财 {self.process_times} 次")

        if self.process_times >= self.target_times:
            raise TaskCompleted("已招满金币招财")

        if self.process_times >= total_round * total_coin:
            raise StepFailedError("已达到可招财次数上限，无法继续招财")
        if self._last_click_progress is not None and self.process_times <= self._last_click_progress:
            raise StepFailedError("无法确认上次招财进度，停止重复点击")
        if not self.operationer.click_and_wait("金币招财"):
            raise StepFailedError("招财点击失败，停止招财")
        self._last_click_progress = self.process_times
        self.logger.info("已点击金币招财，等待确认进度")
        return False
