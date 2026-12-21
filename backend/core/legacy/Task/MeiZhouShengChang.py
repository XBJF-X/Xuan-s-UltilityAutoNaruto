from datetime import timedelta

from backend.core.legacy.Enums import KEY_INDEX
from backend.core.legacy.Task import MeiRiShengChang
from backend.core.legacy.Exceptions import TaskCompleted
from backend.core.legacy.Task.BaseTask import TransitionOn
from backend.core.legacy.Task.schedule import Custom, Weekday, Weekly

PARAM_WEEKDAY = "每周几"


def _weekly_windows(base, ctx):
    """每周胜场窗口：按任务参数“每周几”决定起始星期（缺省/非法回退周一）。

    参数为 COMBOX 索引 0~6（周一~周日）；越界或非数字一律回退周一。
    单 weekday 为**整周窗口** ``[所选星期几 5:01, 下周同日 5:01)``：当天没赶上时
    可在本周内补跑（与原固定周一的行为一致，只是起始星期可配）。
    """
    index = Weekday.MON.value
    if ctx is not None:
        raw = ctx.param("每周胜场", PARAM_WEEKDAY, Weekday.MON.value)
        try:
            value = int(raw)
        except (TypeError, ValueError):
            value = Weekday.MON.value
        if 0 <= value <= 6:
            index = value
    return Weekly(Weekday(index)).windows(base)


class MeiZhouShengChang(MeiRiShengChang):
    source_scene = "忍术对战"
    task_max_duration = timedelta(hours=2)
    # “开战”失联保护：累计点击 5 次仍停留“忍术对战” → 点 X 退出并声明回忍术对战重试
    OPEN_WAR_MAX_CLICKS = 5
    # 每周任务：窗口 [所选星期几 5:01, 下周同日 5:01)，星期由任务参数"每周几"决定
    schedule = Custom(_weekly_windows,
                      cycle=lambda base: base + timedelta(weeks=1),
                      describe_text="每周所选星期几 5:01 起整周（默认周一）")

    def _reset_open_war_clicks(self) -> None:
        """清零“开战”连续点击计数（新一次尝试/新执行周期时调用）。"""
        self._open_war_clicks = 0

    def _click_open_war_or_escape(self):
        """点击“开战”并计数；5 次点击后仍在本场景则点 X 并声明回“忍术对战”。

        返回 None 表示继续当前默认处理循环；返回 ``"忍术对战"`` 由 BaseTask 的字符串
        落点约定声明下一轮目标（复用既有 pending jump 寻路与 JumpStalled 保护）。
        保留正常每轮双点节奏，第 5 次只补一次（2+2+1）。
        """
        used = int(getattr(self, "_open_war_clicks", 0) or 0)
        if used >= self.OPEN_WAR_MAX_CLICKS:
            self.logger.warning(
                "忍术对战累计点击[开战] %s 次仍未进入匹配/战斗，"
                "点击 X 退出并重新进入忍术对战重试", used)
            self.operationer.click_and_wait("X")
            self._reset_open_war_clicks()
            return "忍术对战"
        self.operationer.click_and_wait("开战")
        self._open_war_clicks = used + 1
        if self._open_war_clicks < self.OPEN_WAR_MAX_CLICKS:
            self.operationer.click_and_wait("开战")
            self._open_war_clicks += 1
        self.bool_click = True
        return None

    def run(self):
        self.checked = False
        self.finished = False
        self._reset_open_war_clicks()
        self.operationer.clicker.update_coordinates([
            self.config.get_config("键位")[KEY_INDEX.BasicAttack],
            self.config.get_config("键位")[KEY_INDEX.FirstSkill],
            self.config.get_config("键位")[KEY_INDEX.SecondSkill],
            self.config.get_config("键位")[KEY_INDEX.UltimateSkill],
            self.config.get_config("键位")[KEY_INDEX.SecretScroll],
            self.config.get_config("键位")[KEY_INDEX.Summon],
            self.config.get_config("键位")[KEY_INDEX.Substitution]
        ])
        return super().run()

    @TransitionOn()
    def _(self):
        self.operationer.clicker.stop()
        self.bool_click = False
        if not self.checked:
            self._reset_open_war_clicks()
            self.operationer.click_and_wait("决斗任务")
            return False
        if not self.finished:
            escaped = self._click_open_war_or_escape()
            if escaped:
                return escaped
            return False
        self._reset_open_war_clicks()
        self.operationer.click_and_wait("X")
        self.logger.info("结束执行")
        raise TaskCompleted("任务执行完成")

    @TransitionOn("忍术对战-决斗任务")
    def _(self):
        self._reset_open_war_clicks()
        self.bool_click = False
        self.operationer.clicker.stop()
        scs=self.operationer.ocr_recognize("本周胜场数")
        wins = scs.get_first_number() if scs else None
        if wins is None:
            # 读不到数字：不再走严格比较（旧 is_equal_to/is_greater_than 会抛 ValueError）
            self.logger.warning(
                "未识别到[本周胜场数]数字（识别文本=%s），按未满胜场处理",
                scs.texts() if scs else [])
        elif wins >= 10:
        # if self.operationer.detect_element("满胜场"):
            self.logger.info("每周胜场已满")
            self.checked = True
            self.finished = True
            for i in ["2", "5", "7", "10"]:
                self.operationer.click_and_wait(f"胜场{i}场", wait_time=0.5)
                self.operationer.click_and_wait(f"胜场{i}场", wait_time=0.5)
            self.logger.info("每周胜场奖励已领取")
            self.operationer.click_and_wait("X", click_times=2)
            raise TaskCompleted("任务执行完成")
        self.checked = True
        self.operationer.click_and_wait("X")
        return False

    def reset_task_exe_prog(self) -> bool:
        self.checked = False
        self.finished = False
        self._reset_open_war_clicks()
        return True
