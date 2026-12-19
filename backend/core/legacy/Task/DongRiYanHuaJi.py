from datetime import timedelta, time

from backend.core.legacy.Exceptions import StepFailedError
from backend.core.legacy.Task.BaseTask import BaseTask, TransitionOn
from backend.core.legacy.Task.schedule import Daily


class DongRiYanHuaJi(BaseTask):
    source_scene = "冬日烟花季-主页"
    # 每日限时活动：窗口 19:00 ~ 22:00
    schedule = Daily(at=time(19, 0), until=time(22, 0))
    task_max_duration = timedelta(hours=3)
    # 任务设计：点亮烟火后持续连点领取/关闭红包，整个过程约 3 小时停留在「冬日烟花季-主页」，
    # 画面可能长时间完全静止；声明允许静止，避免看门狗把正常活动等待误判为 PICTURE_FROZEN。
    static_picture_scenes = ("冬日烟花季-主页",)

    def run(self):
        self.bool_light_fireworks = False
        receive_btn = self.operationer.get_element("领取", "冬日烟花季-主页")
        close_red_packet_btn = self.operationer.get_element("关闭红包", "冬日烟花季-主页")
        if receive_btn is None or close_red_packet_btn is None:
            raise StepFailedError("冬日烟花季关键元素缺失，无法初始化连点坐标")
        self.operationer.clicker.update_coordinates([
            (receive_btn.coordinate_x, receive_btn.coordinate_y),
            (close_red_packet_btn.coordinate_x, close_red_packet_btn.coordinate_y)
        ])
        super().run()
        

    @TransitionOn()
    def _(self):
        if not self.bool_light_fireworks:
            self.operationer.clicker.stop()
            self.operationer.click_and_wait("点燃烟火")
            self.operationer.click_and_wait("免费烟火")
            self.bool_light_fireworks = True
            return False
        self.operationer.clicker.start()
        return False

    @TransitionOn("冬日烟花季-点燃免费爆竹")
    def _(self):
        self.operationer.click_and_wait("是")
        return False

    def reset_task_exe_prog(self) -> bool:
        self.bool_light_fireworks = False
        return True
