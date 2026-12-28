import datetime
from datetime import timedelta

from backend.core.legacy.Enums import KEY_INDEX
from backend.core.legacy.Task import MeiRiShengChang
from backend.core.legacy.Exceptions import StepFailedError, TaskCompleted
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
    # 自动超时落在战斗中时，继续收尾当前整场对局（不再开新局）的最长宽限。
    BATTLE_DRAIN_GRACE = timedelta(minutes=5)
    # 连续多少场完整对局 OCR 胜场数仍未增长时横幅提醒 / 停止本次任务。
    WIN_STAGNATION_WARN_MATCHES = 5
    WIN_STAGNATION_STOP_MATCHES = 8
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
            self._battle_in_progress = False
            return "忍术对战"
        # 一旦点击开战就按“对局已开始”保护：匹配/加载/战斗中发生自动抢占或
        # 超时时应先完成本场，不能把尚未弹出战斗画面的半开局留给下一个任务。
        self._battle_in_progress = True
        self.operationer.click_and_wait("开战")
        self._open_war_clicks = used + 1
        if self._open_war_clicks < self.OPEN_WAR_MAX_CLICKS:
            self.operationer.click_and_wait("开战")
            self._open_war_clicks += 1
        self.bool_click = True
        return None

    def _check_timeout(self, current_time: datetime.datetime) -> bool:
        """自动超时不截断正在进行的整场对局；只收尾当前对局，不开新局。"""
        if not super()._check_timeout(current_time):
            return False
        if not self.battle_in_progress:
            return True
        started = getattr(self, "_battle_drain_started_at", None)
        if started is None:
            self._battle_drain_started_at = current_time
            self.logger.warning(
                "每周胜场达到最长执行时长，但当前整场对局尚未结束：继续连点收尾当前对局"
                "（不再开启新对局，最多宽限 %s 秒）",
                int(self.BATTLE_DRAIN_GRACE.total_seconds()))
            self._log_clicker_snapshot("进入战斗收尾")
            return False
        if current_time - started >= self.BATTLE_DRAIN_GRACE:
            self.logger.warning(
                "每周胜场战斗收尾已超过宽限 %s 秒仍未结束，按执行超时停止",
                int(self.BATTLE_DRAIN_GRACE.total_seconds()))
            self._log_clicker_snapshot("战斗收尾超限")
            return True
        return False

    def _observe_win_count(self, wins: int) -> None:
        """记录一次成功的 OCR 胜场读数；只有读数变化才清除无增长计数。"""
        self._win_read_ok_for_cycle = True
        previous = getattr(self, "_last_observed_wins", None)
        if previous is None:
            self._last_observed_wins = int(wins)
            return
        if int(wins) == int(previous):
            return
        if int(wins) > int(previous):
            self.logger.info(
                "本周胜场数 %s → %s，重置连续未增长计数",
                previous, wins)
        else:
            self.logger.warning(
                "本周胜场数从 %s 降为 %s（周重置/读数变化），重置连续未增长计数",
                previous, wins)
        self._last_observed_wins = int(wins)
        self._matches_without_win_gain = 0
        self._win_stagnation_warned = False
        if getattr(self, "_weekly_notice_active", False):
            self._notify_weekly_win_notice("clear")

    def _on_match_finished(self) -> None:
        """整场结算钩子：基于上一次成功 OCR 的胜场数统计连续未增长场次。"""
        if getattr(self, "_battle_drain_started_at", None) is not None:
            self._win_read_ok_for_cycle = False
            return
        if not getattr(self, "_win_read_ok_for_cycle", False):
            return
        self._win_read_ok_for_cycle = False
        if getattr(self, "_last_observed_wins", None) is None:
            return
        self._matches_without_win_gain = int(
            getattr(self, "_matches_without_win_gain", 0) or 0) + 1
        count = self._matches_without_win_gain
        wins = self._last_observed_wins
        if count >= self.WIN_STAGNATION_STOP_MATCHES:
            message = (
                f"每周胜场连续 {count} 场完整对局胜场数未增加（当前 {wins} 胜），"
                "已停止本次任务；请检查键位、阵容或“只匹配玩家”设置后手动重试")
            self.logger.warning("%s", message)
            self._notify_weekly_win_notice("stopped", wins=wins, count=count,
                                           message=message)
            raise StepFailedError(message)
        if (count >= self.WIN_STAGNATION_WARN_MATCHES
                and not getattr(self, "_win_stagnation_warned", False)):
            self._win_stagnation_warned = True
            message = (
                f"每周胜场连续 {count} 场完整对局胜场数未增加（当前 {wins} 胜），"
                "请检查键位、阵容或“只匹配玩家”设置；若继续不增长，将自动停止本次任务")
            self.logger.warning("%s", message)
            try:
                self._auto_screenshot("WeeklyWinStagnant")
            except Exception as e:
                self.logger.warning("每周胜场无增长现场截图保存失败: %s", e)
            self._notify_weekly_win_notice("warning", wins=wins, count=count,
                                           message=message)

    def _notify_weekly_win_notice(self, action: str, *, wins: int | None = None,
                                  count: int | None = None,
                                  message: str = "") -> None:
        """向 UI 发送每周胜场无增长横幅事件（失败不影响点击/任务）。"""
        callback = getattr(self, "notify_task_notice_func", None)
        if not callable(callback):
            return
        self._weekly_notice_active = action != "clear"
        payload = {
            "key": "weekly_win_stagnation",
            "task_name": getattr(self, "task_name", "每周胜场"),
            "action": action,
            "level": "error" if action == "stopped" else "warning",
            "current_wins": wins,
            "stagnant_matches": count,
            "warn_matches": self.WIN_STAGNATION_WARN_MATCHES,
            "stop_matches": self.WIN_STAGNATION_STOP_MATCHES,
            "message": message,
        }
        try:
            callback(payload)
        except Exception as e:
            self.logger.warning("发送每周胜场无增长横幅通知失败: %s", e)

    def run(self):
        previous_notice = bool(getattr(self, "_weekly_notice_active", False))
        self._battle_drain_started_at = None
        self._battle_in_progress = False
        self._last_observed_wins = None
        self._win_read_ok_for_cycle = False
        self._matches_without_win_gain = 0
        self._win_stagnation_warned = False
        self._weekly_notice_active = False
        if previous_notice:
            self._notify_weekly_win_notice("clear")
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
        if getattr(self, "_battle_drain_started_at", None) is not None:
            # 已进入超时收尾且回到大厅：不再点决斗任务/开战，下一轮超时退出。
            self._battle_in_progress = False
            return False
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
        if getattr(self, "_battle_drain_started_at", None) is not None:
            self._battle_in_progress = False
            return False
        scs=self.operationer.ocr_recognize("本周胜场数")
        wins = scs.get_first_number() if scs else None
        if wins is None:
            self._win_read_ok_for_cycle = False
            # 读不到数字：不再走严格比较（旧 is_equal_to/is_greater_than 会抛 ValueError）
            self.logger.warning(
                "未识别到[本周胜场数]数字（识别文本=%s），按未满胜场处理",
                scs.texts() if scs else [])
        elif wins >= 10:
            self._observe_win_count(wins)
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
        else:
            self._observe_win_count(wins)
        self.checked = True
        self.operationer.click_and_wait("X")
        return False

    def reset_task_exe_prog(self) -> bool:
        self.checked = False
        self.finished = False
        self._reset_open_war_clicks()
        self._battle_drain_started_at = None
        self._battle_in_progress = False
        self._last_observed_wins = None
        self._win_read_ok_for_cycle = False
        self._matches_without_win_gain = 0
        self._win_stagnation_warned = False
        return True
