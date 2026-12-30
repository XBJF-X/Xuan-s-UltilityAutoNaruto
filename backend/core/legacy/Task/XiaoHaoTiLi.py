from datetime import timedelta, datetime, time

from backend.core.legacy.Exceptions import StepFailedError, TaskCompleted
from backend.core.legacy.Task.BaseTask import BaseTask, TransitionOn
from backend.core.legacy.Task.schedule import DAY_RESET

armor_coordinates = [
    "武器",
    "头盔",
    "胸甲",
    "忍之书",
    "项链",
    "戒指"
]

# 材料显示「未开启」时轮换的候选装备（头盔不参与轮换）
armor_switch_candidates = ("武器", "胸甲", "忍之书", "项链", "戒指")

task_execute_order = [
    "精英副本>装备合成>修罗副本",
    "精英副本>修罗副本>装备合成",
    "装备合成>精英副本>修罗副本",
    "装备合成>修罗副本>精英副本",
    "修罗副本>精英副本>装备合成",
    "修罗副本>装备合成>精英副本"
]


class XiaoHaoTiLi(BaseTask):
    source_scene = "主场景"
    task_max_duration = timedelta(minutes=10)

    def run(self):
        self.current_task = ""
        self.execute_progress={
            "精英副本": {
                "是否完成": False,
                "场景":"精英副本-便捷扫荡",
            },
            "修罗副本": {
                "是否完成": False,
                "场景":"冒险-修罗副本",
                "最新章节一关未通":False
            },
            "装备合成": {
                "是否完成": False,
                "场景":"装备",
            },
        }
        self.check=False
        self.execute_order = task_execute_order[self.config.get_task_exe_param(self.task_name, "体力消耗方式", 0)].split(">")
        # 本次任务里已确认不可用（材料未开启 / 关卡未开放）的装备，避免反复空转
        self._equipment_unavailable = set()
        return super().run()

    @TransitionOn()
    def _(self):
        if not self.check:
            return "冒险-冒险副本"
        return self.__set_next_scene()
    
    @TransitionOn("冒险-冒险副本")
    def _(self):
        if not self.check:
            self.logger.debug("检查修罗副本是否解锁")
            if not self.operationer.detect_element("修罗副本_OCR",match_text="修"):
                self.logger.warning("当前账号没有修罗副本选项，已自动调整任务执行顺序")
                self.execute_progress["修罗副本"]["是否完成"] = True
                self.execute_order = [task for task in self.execute_order if task != "修罗副本"]
            else:
                self.logger.info("当前账号已解锁修罗副本选项，无需调整任务执行顺序")
            self.check=True
        return self.__set_next_scene()

    @TransitionOn("装备")
    def _(self):
        # 配置里选中的装备本轮已确认不可用 → 先换一件候选；候选都用完才放弃子任务
        if not self._ensure_available_armor():
            self.logger.warning("候选装备都不可用（材料未开启/关卡未开放），跳过本次装备合成")
            self.__update_progress()
            return self.__set_next_scene()

        # 点击配置设置中选中的装备
        self.operationer.click_and_wait(self._current_armor_name())
        if self.operationer.detect_element("已满阶"):
            self.logger.warning("当前装备已满阶，请在配置设置中选择其他装备")
            self.__update_progress()
            return self.__set_next_scene()
        if self.operationer.click_and_wait("超影扫荡"):
            self.logger.info("存在超影扫荡选项，自动使用")
            self.__update_progress()
            return self.__set_next_scene()
        # 先看看当前装备能不能进阶，毕竟进阶说明没有能扫荡的了
        if self.operationer.click_and_wait("进阶",max_time=0.5):
            self.logger.info("当前装备可进阶，已点击进阶")
            return False

        # [可装备]→[一键添加]：「一键添加」点不到时不算处理完成，继续尝试后面两个入口
        if self.operationer.click_and_wait("可装备"):
            if (self.operationer.click_and_wait("一键添加")
                    or self.operationer.click_and_wait(
                        "一键添加_OCR", match_text="一键添加", full_match=True)):
                self.logger.info("存在[可装备]装备，已一键添加")
                return False
            self.logger.warning("识别到[可装备]但未能点击[一键添加]，继续尝试其它入口")
        if self.operationer.click_and_wait("可合成"):
            self.logger.debug("存在[可合成]装备，将合成")
            return False
        if self.operationer.click_and_wait("可扫荡"):
            self.logger.debug("点击[装备]")
            return False
        # 三个入口都没命中：可能是材料「未开启」→ 标记该装备不可用，下一轮换一件
        self._skip_when_materials_unopened()
        return False

    def _current_armor_name(self) -> str:
        """配置「合成目标装备」当前指向的装备名。"""
        return armor_coordinates[
            self.config.get_task_exe_param(self.task_name, "合成目标装备", 0)]

    def _ensure_available_armor(self) -> bool:
        """确保配置里的装备本轮可用：已确认不可用时切到下一件候选。

        返回 False 表示候选装备都不可用，调用方应跳过整个装备合成子任务。
        """
        if self._current_armor_name() not in self._equipment_unavailable:
            return True
        for name in armor_switch_candidates:
            if name in self._equipment_unavailable:
                continue
            if not self.config.set_task_exe_param(
                    self.task_name, "合成目标装备", armor_coordinates.index(name)):
                raise StepFailedError(f"无法保存目标装备[{name}]，停止使用不可用的装备")
            self.logger.info(f"当前装备不可用，改用[{name}]继续合成")
            return True
        return False

    def _mark_armor_unavailable(self, reason: str) -> None:
        """把当前装备记为本次任务不可用（材料未开启 / 关卡未开放），供下一轮换装备。"""
        name = self._current_armor_name()
        if name not in self._equipment_unavailable:
            self.logger.warning(f"装备[{name}]{reason}，将换一件继续合成")
        self._equipment_unavailable.add(name)

    def _skip_when_materials_unopened(self) -> bool:
        """材料显示「未开启」时把当前装备标记为不可用，返回是否命中。

        文案读取走资源库「装备」场景的 OCR 元素 `可扫荡_OCR`（覆盖材料状态行）。
        当前装备材料未开启就再也合不出东西；标记后由 `_ensure_available_armor`
        在下一轮换一件候选，候选都用完才会跳过整个装备合成子任务。
        """
        texts = [item.text for item in self.operationer.ocr_recognize("可扫荡_OCR")]
        if not any("未开启" in text for text in texts):
            return False
        self._mark_armor_unavailable("材料未开启")
        return True

    @TransitionOn("装备-材料详情")
    def _(self):
        swept = self.operationer.click_and_wait("一键扫荡")
        if swept:
            self.logger.debug("点击[一键扫荡]")
        else:
            # 低等级账号按钮文案是「扫荡」，整颗按钮模板匹配不到，用同位置的模板元素兜底
            swept = self.operationer.click_and_wait(
                "材料详情按钮_OCR", match_text="扫荡", full_match=True,wait_time=0)
            if swept:
                self.logger.info("未匹配到[一键扫荡]模板，已识别并点击[扫荡]")

        if swept:
            # 两种[扫荡]按钮之后都可能弹「关卡未开放」（提示会自动消失，不点它）。
            # 命中就把当前装备记为不可用并退出材料详情，下一轮在「装备」场景换一件再试。
            if self.operationer.detect_element("关卡未开放", max_time=0.5):
                self._mark_armor_unavailable("关卡未开放")
                self.operationer.click_and_wait("X")
            return False

        if self.operationer.click_and_wait("合成"):
            self.logger.debug("点击[合成]")
        elif self.operationer.click_and_wait("装备"):
            self.logger.debug("点击[装备]")
        elif self.operationer.click_and_wait(
                "材料详情按钮_OCR", match_text="提交", full_match=True):
            self.logger.info("已识别并点击材料详情[提交]")
        return False

    @TransitionOn("材料详情-扫荡")
    def _(self):
        match self.current_task:
            case "装备合成":
                selected, toggle = "材料足够后自动停止-选中", "材料足够后自动停止-未选中"
            case "修罗副本":
                selected, toggle = "扫荡10次-选中", "扫荡10次"
            case _:
                return False
        # 点击只代表操作已发出。自动停止或次数不明确时，不继续消耗体力。
        if not self.operationer.detect_element(selected):
            if (not self.operationer.click_and_wait(toggle)
                    or not self.operationer.detect_element(selected)):
                raise StepFailedError(f"无法确认[{selected}]，停止扫荡")
        self.operationer.click_and_wait("开始扫荡")
        return False

    @TransitionOn("扫荡-继续扫荡")
    def _(self):
        self.operationer.click_and_wait("继续扫荡")
        return False

    @TransitionOn("扫荡-已足够")
    def _(self):
        self.operationer.click_and_wait("X")
        return False

    @TransitionOn("精英副本-便捷扫荡")
    def _(self):

        if not self.operationer.detect_element("星级"):
            self.logger.warning("不存在可扫荡的关卡，跳过精英副本扫荡")
            self.__update_progress()
            return self.__set_next_scene()

        self.logger.info("检查是否选择[勾选上次扫荡副本]")
        if self.operationer.click_and_wait("勾选上次扫荡副本-未选中"):
            self.logger.warning("未选中[勾选上次扫荡副本]，已自动选择")

        self.logger.info("点击扫荡")
        self.operationer.click_and_wait("扫荡")
        flag = self.operationer.search_and_detect(
            [
                self.operationer.get_element("勾选的副本都已经扫荡完毕"),
                self.operationer.get_element("扫荡-请选中至少一个需要扫荡的副本")
            ],
            [],
            search_max_time=1,
            once_max_time=0.2,
            wait_time=0
        )
        match flag:
            case 1:
                self.__update_progress()
                return self.__set_next_scene()
            case 2:
                self.logger.warning("未勾选需要扫荡的副本，即将全选")
                self.operationer.click_and_wait("一键全选-未选中")
                self.operationer.click_and_wait("扫荡")
                return False

    @TransitionOn("便捷扫荡-扫荡结束")
    def _(self):
        self.operationer.click_and_wait("确定")
        self.__update_progress()
        return self.__set_next_scene()

    @TransitionOn("便捷扫荡-继续扫荡")
    def _(self):
        self.operationer.click_and_wait("继续扫荡")
        self.logger.info("扫荡开始，等待扫荡结束")
        return False

    @TransitionOn("冒险-修罗副本")
    def _(self):
        if self.execute_progress["修罗副本"]["最新章节一关未通"]:
            self.operationer.swipe_and_wait(
                (370,418),
                (800,418),
                duration=0.5
            )
        self.operationer.click_and_wait("卷轴")
        return False
    @TransitionOn("修罗副本-关卡详情")
    def _(self):
        self.operationer.click_and_wait("扫荡")
        return False
    @TransitionOn("修罗副本-章节")
    def _(self):
        if self.execute_progress["修罗副本"]["最新章节一关未通"]:
            if not self.operationer.click_and_wait("关卡"):
                self.operationer.click_and_wait("X")
                self.logger.warning("找不到一个可以执行的修罗副本关卡")
                self.__update_progress()
                return self.__set_next_scene()
        else:
            if not self.operationer.click_and_wait("关卡"):
                self.execute_progress["修罗副本"]["最新章节一关未通"] = True
                self.logger.warning("修罗副本最新章节一关未通，将前往上一章节")
                self.operationer.click_and_wait("X")
        return False

    @TransitionOn("体力不足")
    def _(self):
        self.operationer.click_and_wait("X")
        self.__update_progress()
        return self.__set_next_scene()

    @TransitionOn("铜币不足")
    def _(self):
        self.operationer.click_and_wait("X")
        self.__update_progress()
        return self.__set_next_scene()
    
    

    def on_complete(self, current_time: datetime) -> datetime:
        """体力消耗的补跑排期（与统一日界 DAY_RESET = 5:01 对齐）：

        - 早于当天日界 → 当天日界（早上跑完再回来收尾）；
        - 日界 ~ 16:00 → 最多 3 小时后再来（但不越过 16:00）；
        - 16:00 之后 → 次日日界。
        """
        china_tz = current_time.tzinfo
        today = current_time.date()
        today_reset = datetime.combine(today, DAY_RESET, tzinfo=china_tz)
        today_16pm = datetime.combine(today, time(16, 0), tzinfo=china_tz)

        if current_time < today_reset:
            return today_reset
        if current_time < today_16pm:
            to_16pm = today_16pm - current_time
            return current_time + min(to_16pm, timedelta(hours=3))
        next_day = current_time + timedelta(days=1)
        return datetime.combine(next_day.date(), DAY_RESET, tzinfo=china_tz)

    def reset_task_exe_prog(self) -> bool:
        self.current_task = ""
        self.execute_progress={
            "精英副本": {
                "是否完成": False,
                "场景":"精英副本-便捷扫荡",
            },
            "修罗副本": {
                "是否完成": False,
                "场景":"冒险-修罗副本",
                "最新章节一关未通":False
            },
            "装备合成": {
                "是否完成": False,
                "场景":"装备",
            },
        }
        self.execute_order = []
        return True

    def __set_next_scene(self):
        for task in self.execute_order:
            if self.execute_progress[task]["是否完成"] == False:
                self.operationer.next_scene = self.execute_progress[task]["场景"]
                self.current_task = task
                return False
        raise TaskCompleted("任务执行完成")

    def __update_progress(self):
        self.execute_progress[self.current_task]["是否完成"] = True
