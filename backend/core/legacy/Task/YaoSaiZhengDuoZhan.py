import datetime

from backend.core.legacy.Enums import KEY_INDEX
from backend.core.legacy.Exceptions import TaskCompleted
from backend.core.legacy.Task.BaseTask import BaseTask, TransitionOn
from backend.core.legacy.Task.schedule import Custom, Weekday, WeeklySlot
from backend.core.legacy.Task.window_advance import (
    advance_windows,
    read_advance_seconds,
)

YS_list = [
    "火之要塞", "水之要塞", "土之要塞", "风之要塞", "雷之要塞", "汤之要塞", "田之要塞", "铁之要塞", "熊之要塞",
    "草之要塞", "雨之要塞", "海之要塞", "川之要塞", "泷之要塞", "云之要塞", "鸟之要塞", "涡之要塞", "霜之要塞"
]

PARAM_HAS_PANREN = "执行结束后是否有叛忍"
PARAM_PANREN_MINUTE = "本任务执行多少分钟后执行叛忍"
PARAM_CLOSE_AFTER = "执行结束后关闭模拟器和调度器"


def _saturday_slot(base, ctx):
    """每周六 20:00 起的窗口；开启"执行结束后有叛忍"时终点改为 20:{N}（默认 20:30）。

    起点可按任务参数「提前多少秒进入界面」整体提前（0~120 秒，默认 0），
    用于"寻路到要塞界面较慢、怕错过入场时机"的情况；**终点不受该参数影响**。
    """
    minute = 30
    if ctx is not None and ctx.param("要塞争夺战", PARAM_HAS_PANREN, False):
        running = ctx.param("要塞争夺战", PARAM_PANREN_MINUTE, 0)
        if running:
            minute = running
    slot = WeeklySlot(Weekday.SAT, datetime.time(20, 0), datetime.time(20, minute))
    return advance_windows(slot.windows(base), read_advance_seconds(ctx, "要塞争夺战"))


# Todo：适配跨服要塞战部分
class YaoSaiZhengDuoZhan(BaseTask):
    source_scene = "主场景-组织"
    task_max_duration=datetime.timedelta(minutes=30)
    # 每周六 20:00 起的固定时段；窗口终点受"叛忍"联动参数影响
    schedule = Custom(_saturday_slot,
                      cycle=lambda base: base + datetime.timedelta(weeks=1),
                      describe_text="每周六 20:00 起（起点可按参数提前，终点受叛忍参数影响）")


    def run(self):
        self.fight_sum = 0
        self._panren_delay = None
        self.joystick = self.config.get_config("键位")[KEY_INDEX.JoyStick]
        self.operationer.clicker.update_coordinates([
            self.config.get_config("键位")[KEY_INDEX.BasicAttack],
            self.config.get_config("键位")[KEY_INDEX.FirstSkill],
            self.config.get_config("键位")[KEY_INDEX.SecondSkill],
            self.config.get_config("键位")[KEY_INDEX.UltimateSkill],
            self.config.get_config("键位")[KEY_INDEX.SecretScroll],
            self.config.get_config("键位")[KEY_INDEX.Summon],
            self.config.get_config("键位")[KEY_INDEX.Substitution]
        ])
        super().run()

    @TransitionOn()
    def _(self):
        if self._bool_kuafuyaosaizhan():
            return "跨服要塞战"
        else:
            return "要塞战略图"

    # =========================本服要塞战部分==========================
    @TransitionOn("要塞战略图")
    def _(self):
        target = YS_list[self.config.get_task_exe_param(
            self.task_name, "[本服要塞战]目标要塞", 0)]
        move = None
        match target:
            case "田之要塞" | "铁之要塞" | "熊之要塞":
                move = [(100, 100), (1400, 800)]
            case "汤之要塞" | "涡之要塞" | "霜之要塞":
                move = [(1400, 100), (100, 800)]
            case "海之要塞" | "草之要塞" | "雨之要塞" | "川之要塞":
                move = [(100, 800), (1400, 100)]
            case "泷之要塞" | "云之要塞" | "鸟之要塞":
                move = [(1400, 800), (100, 100)]
        if move:
            self.operationer.swipe_and_wait(move[0], move[1], duration=0.4)
        self.operationer.click_and_wait(target)
        return False

    @TransitionOn("X之要塞")
    def _(self):
        self.operationer.clicker.stop()
        self.operationer.click_and_wait("攻击")
        return False

    @TransitionOn("要塞内部")
    def _(self):
        self.operationer.clicker.stop()
        self.operationer.long_press(self.joystick[0] + 100, self.joystick[1], 1.0)
        self.logger.info(f"[本服要塞战]已战斗 {self.fight_sum} 次")
        return False
    
    # =========================跨服要塞战部分==========================
    @TransitionOn("跨服要塞战")
    def _(self):
        # 跨服周不在这里直接激活叛忍：统一由 on_complete 发起一次激活，
        # 避免“延迟激活 + 立即激活”双路径（旧实现会重复登记）。
        if self.config.get_task_exe_param(self.task_name, PARAM_HAS_PANREN, False):
            running_time = self.config.get_task_exe_param(
                self.task_name, PARAM_PANREN_MINUTE, 0)
            self._panren_delay = datetime.timedelta(
                minutes=int(running_time or 30))
        raise TaskCompleted("本周为跨服要塞战周且有[叛忍来袭]，跨服要塞战奖励已改为不需要战斗，故激活叛忍来袭后跳过要塞争夺战任务")
    
    @TransitionOn("跨服要塞战-要塞内部")
    def _(self):
        self.operationer.click_and_wait("诱敌")
        return False
    
    @TransitionOn("决斗场-匹配中")
    def _(self):
        self.operationer.clicker.stop()
        return False

    @TransitionOn("决斗场-结算")
    def _(self):
        self.operationer.clicker.stop()
        self.operationer.click_and_wait("X")
        return False

    @TransitionOn("决斗场-战斗中")
    def _(self):
        self.operationer.clicker.start()
        return False

    @TransitionOn("决斗场-单局结算")
    def _(self):
        self.fight_sum += 1
        self.operationer.clicker.stop()
        return False

    @TransitionOn("你的对手离开了游戏")
    def _(self):
        self.fight_sum += 1
        self.operationer.clicker.stop()
        self.operationer.click_and_wait("确定")
        return False

    
    def _bool_kuafuyaosaizhan(self, now: datetime.datetime | None = None) -> bool:
        """
        检测当前周是否为跨服要塞战周（以 2025-09-20 为基准，每 5 周一次）。
        返回 True 表示本周为跨服要塞战周，应跳过本任务。
        """
        if now is None:
            now = datetime.datetime.now(self.tz_info)
        now = self._ensure_tz_aware(now)

        # 以当天为基准；若时间早于 05:00 则视为前一天
        today = now.date()
        if now.time() < datetime.time(5, 1):
            today -= datetime.timedelta(days=1)

        # 计算本周的周六日期
        days_ahead = (5 - today.weekday()) % 7
        this_saturday = today + datetime.timedelta(days=days_ahead)

        base_date = datetime.date(2025, 9, 20)
        delta_weeks = (this_saturday - base_date).days // 7
        return delta_weeks >= 0 and (delta_weeks % 5) == 0
    
    def on_complete(self, current_time: datetime.datetime):
        has_panren = self.config.get_task_exe_param(
            self.task_name, PARAM_HAS_PANREN, False)
        if has_panren:
            self._activate_another_task(
                "叛忍来袭", delay=getattr(self, "_panren_delay", None))
        if self.config.get_task_exe_param(
                self.task_name, PARAM_CLOSE_AFTER, False):
            self._request_task_finish(
                wait_for_task="叛忍来袭" if has_panren else "")
        return self.get_cycle_execute_time(current_time, completed=True)

    def on_timeout(self, current_time: datetime.datetime):
        return self.on_complete(current_time)
