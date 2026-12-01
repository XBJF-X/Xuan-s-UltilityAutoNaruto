from datetime import timedelta, datetime, time

from backend.core.enums import ElementType
from backend.core.legacy.Exceptions import TaskCompleted
from backend.core.legacy.Task.BaseTask import BaseTask, TransitionOn
from backend.core.legacy.Task.schedule import DAY_RESET
from backend.tools.models import Element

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
        # 「扫荡」连续点击却始终不推进的计数（见 _dismiss_level_locked_notice 的调用处）
        self._material_sweep_count = 0
        self._material_sweep_last_ts = None
        # 本次任务里已确认材料「未开启」的装备，避免在候选之间反复空转
        self._equipment_unopened = set()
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

        # 点击配置设置中选中的装备
        self.operationer.click_and_wait(
            armor_coordinates[self.config.get_task_exe_param(self.task_name, "合成目标装备", 0)])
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
        if self.operationer.click_and_wait("可装备"):
            if self.operationer.click_and_wait("一键添加") or self._click_one_key_add_by_ocr():
                self.logger.info("存在[可装备]装备，已一键添加")
            else:
                self.logger.warning("识别到[可装备]但未能点击[一键添加]")
        elif self.operationer.click_and_wait("可合成"):
            self.logger.debug("存在[可合成]装备，将合成")
        elif self.operationer.click_and_wait("可扫荡"):
            self.logger.debug("点击[装备]")
        elif self._skip_when_materials_unopened():
            return self.__set_next_scene()
        return False

    def _click_one_key_add_by_ocr(self) -> bool:
        """「一键添加」图片模板匹配不到时，用同一 ROI 的 OCR 兜底点击。

        实测按钮图片匹配值只有 0.79（阈值 0.80），但 OCR 能稳定识别到
        「一键添加」(0.99)，因此复用按钮 ROI 做精确文本匹配。
        """
        area = self._equipment_material_area("一键添加")
        if area is None:
            return False
        return self.operationer.click_and_wait(area, match_text="一键添加", full_match=True)

    def _equipment_material_area(self, anchor_name: str):
        """复用装备界面材料栏的模板 ROI，构造 OCR 区域读材料状态文案。"""
        anchor = self.operationer.get_element(anchor_name)
        if anchor is None:
            return None
        return Element(
            name=f"{anchor_name}_OCR",
            scene_id=anchor.scene_id,
            type=ElementType.OCR_AREA,
            ratio_x=anchor.ratio_x,
            ratio_y=anchor.ratio_y,
            roi_x=anchor.roi_x,
            roi_y=anchor.roi_y,
            roi_width=anchor.roi_width,
            roi_height=anchor.roi_height,
            ocr_min_score=getattr(anchor, "ocr_min_score", None) or 0.6,
        )

    def _skip_when_materials_unopened(self) -> bool:
        """材料显示「未开启」时换装备，返回是否需要跳过本次装备合成。

        当前装备材料未开启就再也合不出东西，停在原装备只会空转。按
        armor_switch_candidates 换一件未确认未开启的装备，并把选择写回
        「合成目标装备」，否则下一轮又会切回原装备。
        """
        area = self._equipment_material_area("可扫荡")
        if area is None:
            return False
        texts = [item.text for item in self.operationer.ocr_recognize(area)]
        if not any("未开启" in text for text in texts):
            return False

        current_index = self.config.get_task_exe_param(self.task_name, "合成目标装备", 0)
        current_name = armor_coordinates[current_index]
        self._equipment_unopened.add(current_name)

        for name in armor_switch_candidates:
            if name == current_name or name in self._equipment_unopened:
                continue
            next_index = armor_coordinates.index(name)
            if not self.operationer.click_and_wait(name):
                continue
            self.config.set_task_exe_param(self.task_name, "合成目标装备", next_index)
            self.logger.info(f"装备[{current_name}]材料未开启，已切换合成为[{name}]")
            return False

        self.logger.warning("候选装备的材料都未开启，跳过本次装备合成")
        self.__update_progress()
        return True

    def _click_material_sweep_by_ocr(self) -> bool:
        """模板没匹配到「一键扫荡」时，按同一 ROI 用 OCR 找界面上的「扫荡」。"""
        source = self.operationer.get_element("一键扫荡")
        if source is None:
            return False
        fallback = Element(
            name="一键扫荡_OCR",
            scene_id=source.scene_id,
            type=ElementType.OCR_AREA,
            ratio_x=source.ratio_x,
            ratio_y=source.ratio_y,
            roi_x=source.roi_x,
            roi_y=source.roi_y,
            roi_width=source.roi_width,
            roi_height=source.roi_height,
            ocr_min_score=getattr(source, "ocr_min_score", None) or 0.6,
        )
        return self.operationer.click_and_wait(fallback, match_text="扫荡")

    def _click_material_submit_by_ocr(self) -> bool:
        source = self.operationer.get_element("一键扫荡")
        if source is None:
            return False
        fallback = Element(
            name="提交_OCR",
            scene_id=source.scene_id,
            type=ElementType.OCR_AREA,
            ratio_x=source.ratio_x,
            ratio_y=source.ratio_y,
            roi_x=source.roi_x,
            roi_y=source.roi_y,
            roi_width=source.roi_width,
            roi_height=source.roi_height,
            ocr_min_score=getattr(source, "ocr_min_score", None) or 0.6,
        )
        return self.operationer.click_and_wait(fallback, match_text="提交", full_match=True)

    def _material_sweep_area(self):
        """以「一键扫荡」元素为锚点构造整屏 OCR 区域（探测/关闭未知提示用）。"""
        anchor = self.operationer.get_element("一键扫荡")
        if anchor is None:
            return None
        return Element(
            name="整屏OCR",
            scene_id=anchor.scene_id,
            type=ElementType.OCR_AREA,
            roi_x=0,
            roi_y=0,
            roi_width=1600,
            roi_height=900,
            ocr_min_score=0.5,
        )

    def _dismiss_level_locked_notice(self) -> bool:
        """点[扫荡]后若弹「关卡未开放」类提示，关闭它并返回 True。

        低练度账号点击[扫荡]时，关卡未开放会弹提示且画面不跳转，导致
        「装备-材料详情」处理函数被反复触发。此处只做「探测 + 关闭」，
        是否跳过子任务由调用方决定。
        """
        area = self._material_sweep_area()
        if area is None:
            return False
        texts = [item.text for item in self.operationer.ocr_recognize(area)]
        if not any("未开放" in text or "暂未开放" in text for text in texts):
            return False
        # 若画面其实是「是否退出游戏」确认框，绝不点「确定」，否则会直接退出游戏
        if any("退出游戏" in text or "退出登录" in text for text in texts):
            self.logger.warning("检测到退出游戏确认框，跳过自动点击以避免退出游戏")
            return False
        for button in ("确定", "知道了", "关闭"):
            if self.operationer.click_and_wait(area, match_text=button, max_time=0.4):
                self.logger.info(f"已关闭[关卡未开放]提示（按钮[{button}]）")
                return True
        # 不按系统返回键：场景识别可能慢半拍，画面实际已进入扫荡界面，
        # 此时按 BACK 会退回主场景并弹出「是否退出游戏」，随后整屏匹配「确定」
        # 又会把该确认框点掉，导致游戏被退出。
        return False

    @TransitionOn("装备-材料详情")
    def _(self):
        # 本场景每次被触发都记一次：正常流程点完[扫荡]会跳到「材料详情-扫荡」
        # 并在那里清零；只有一直跳不走（被「关卡未开放」提示挡住）才会累积。
        now = datetime.now()
        last = self._material_sweep_last_ts
        if last is None or (now - last).total_seconds() > 20:
            self._material_sweep_count = 0
        self._material_sweep_last_ts = now
        self._material_sweep_count += 1

        if self.operationer.click_and_wait("一键扫荡"):
            self.logger.debug("点击[一键扫荡]")
        elif self._click_material_sweep_by_ocr():
            self.logger.info("未匹配到[一键扫荡]模板，按同一区域识别并点击[扫荡]")
        elif self.operationer.click_and_wait("合成"):
            self.logger.debug("点击[合成]")
        elif self.operationer.click_and_wait("装备"):
            self.logger.debug("点击[装备]")
        elif self._click_material_submit_by_ocr():
            self.logger.info("已识别并点击材料详情[提交]")
            self._material_sweep_count = 0
            self._material_sweep_last_ts = None
            return False

        # 第二次进来还没跳走，才开始整屏 OCR 找提示（省掉正常路径的额外识别）
        if self._material_sweep_count >= 2 and self._dismiss_level_locked_notice():
            self.logger.warning("当前关卡未开放，无法扫荡，已跳过该子任务")
            self._material_sweep_count = 0
            self._material_sweep_last_ts = None
            self.__update_progress()
            return self.__set_next_scene()
        if self._material_sweep_count >= 3:
            # OCR 始终没读到提示文案时的兜底：反复停留本场景按关卡未开放处理。
            # 不按系统返回键（会在主场景弹出「是否退出游戏」并误点确定），
            # 直接标记完成并推进下一场景即可。
            self.logger.warning("连续点击[扫荡]后画面未跳转，判定关卡未开放，已跳过该子任务")
            self._material_sweep_count = 0
            self._material_sweep_last_ts = None
            self.__update_progress()
            return self.__set_next_scene()
        return False

    @TransitionOn("材料详情-扫荡")
    def _(self):
        # 能进到扫荡界面说明上一次点[扫荡]是成功的，清掉「连续点击未跳转」计数，
        # 避免正常扫荡多次后被误判成关卡未开放
        self._material_sweep_count = 0
        self._material_sweep_last_ts = None
        match self.current_task:
            case "装备合成":
                # 勾选自动停止
                if self.operationer.click_and_wait("材料足够后自动停止-未选中"):
                    self.logger.warning("未勾选自动停止，已经勾选")
                self.operationer.click_and_wait("开始扫荡")
            case "修罗副本":
                if not self.operationer.detect_element("扫荡10次-选中"):
                    self.logger.warning("未选中[扫荡10次]，已自动选择")
                    self.operationer.click_and_wait("扫荡10次")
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