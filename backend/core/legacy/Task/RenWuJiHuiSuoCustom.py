"""任务集会所（自选模板匹配 + 动态规划与贪心最优决策版）

独立二创模块，不改动原版 RenWuJiHuiSuo 的任何逻辑。

核心机制：
1. 每日最多接取 9 个任务，开局 3 个 + 每日 6 次免费刷新（共 7 批 / 21 个可选任务）。
2. 自动通过数据库内置「接取」元素定位当前画面所有可接取行，避免手填坐标点偏及列表重排误点。
3. 使用多尺度模板匹配识别 custom_templates/jhs/tier1（一类）与 tier2（二类）模板。
4. 通过有限视野随机动态规划（DP）计算期望收益表 V(k, r)，结合在线贪心在「必须接满 9 个」
   的硬保底约束下，最大化每日接取的一类任务期望总数。
"""

import json
import math
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import cv2
import numpy as np

from backend.core.legacy.Exceptions import TaskCompleted
from backend.core.legacy.Task.BaseTask import BaseTask, TransitionOn


# 项目根目录（相对于 backend/core/legacy/Task/RenWuJiHuiSuoCustom.py）
_PROJECT_ROOT = Path(__file__).resolve().parents[4]
_TEMPLATE_ROOT = _PROJECT_ROOT / "custom_templates" / "jhs"

# 基准分辨率（与 Device.resolution 保持一致）
_BASE_W = 1600
_BASE_H = 900

# 任务集会所右侧待接列表的卡片区基准坐标（1600x900）
# 黄色「接取」按钮位于每行下半部（上方有「时间:X小时0分」），因此卡片纵坐标相对按钮中心 cy 上偏
_LIST_ROI_X1 = 640
_LIST_ROI_X2 = 915
_ROW_TOP_OFFSET = 105
_ROW_BOTTOM_OFFSET = 60

# 多尺度模板匹配候选缩放因子（步进 0.05，兼容不同分辨率与轻微纵横比差异）
_MATCH_SCALES = (1.0, 0.95, 0.90, 0.85, 0.80, 0.75, 1.05, 1.10, 0.70)
_MAX_UNKNOWN_CROPS_PER_DAY = 30

# 尚未收集模板但明确属于一类任务的标题关键词（OCR 兜底命中后自动晋升并保存模板到 tier1/）
# 键为标准模板文件名，值为允许命中的 OCR 子串（兼容竖排 OCR 偶发漏字）
_TIER1_OCR_KEYWORDS: Dict[str, Tuple[str, ...]] = {
    "写轮眼": ("写轮眼", "写轮", "轮眼"),
}

# 紧致模板裁切框（1600x900 基准，与 tier1/ 现有 ~202x120 模板完全对齐）
_TIGHT_CARD_X1 = 668
_TIGHT_CARD_X2 = 874
_TIGHT_CARD_TOP_OFFSET = 86
_TIGHT_CARD_BOTTOM_OFFSET = 36


@dataclass
class ScannedSlot:
    """单个可接取任务槽位的识别结果。"""

    slot_index: int
    name: str
    tier: str  # "tier1" | "tier2" | "unknown"
    template_name: str
    score: float
    matched_scale: float
    accept_xy_base: Tuple[int, int]  # 1600x900 基准坐标系下的「接取」点击点
    row_roi: Tuple[int, int, int, int]  # 实际截图坐标系下的行级 ROI (x1, y1, x2, y2)


@dataclass
class RoundDecision:
    """单轮 DP + 贪心决策结果。"""

    selected_slots: List[ScannedSlot]
    pick_tier1: int
    pick_tier2: int
    should_refresh_after: bool
    expected_future_tier1: float
    reason: str


class JhsDecisionEngine:
    """任务集会所动态规划 + 贪心决策引擎。

    状态定义：
    - k (0..max_need): 今日剩余需要接取的任务数
    - r (0..max_refresh): 剩余免费刷新次数

    DP 价值函数 V(k, r) 表示：在还有 k 个名额、未来还有 r 次免费刷新（每次独立出 3 个任务，
    每个任务以概率 p_tier1 为一类任务）时，满足「必须接满 k 个（只要总供给足够）」约束下，
    能获得的最大期望总价值（默认 tier1=1.0, tier2=0.0，即期望接取的一类任务总数）。
    """

    def __init__(
        self,
        max_need: int = 9,
        max_refresh: int = 6,
        slots_per_batch: int = 3,
        p_tier1: float = 0.30,
        tier1_weight: float = 1.0,
        tier2_weight: float = 0.0,
        must_fill: bool = True,
    ):
        self.max_need = max(0, int(max_need))
        self.max_refresh = max(0, int(max_refresh))
        self.slots_per_batch = max(1, int(slots_per_batch))
        self.p_tier1 = min(1.0, max(0.0, float(p_tier1)))
        self.tier1_weight = float(tier1_weight)
        self.tier2_weight = float(tier2_weight)
        self.must_fill = bool(must_fill)

        # V[k][r]: 还差 k 个名额、未来还有 r 次免费刷新时的最大期望收益
        self.dp: List[List[float]] = self._build_dp_table()

    def _binom_pmf(self, n: int, m: int, p: float) -> float:
        return math.comb(n, m) * (p ** m) * ((1.0 - p) ** (n - m))

    def _build_dp_table(self) -> List[List[float]]:
        neg_inf = -1e18
        dp = [[neg_inf for _ in range(self.max_refresh + 1)] for _ in range(self.max_need + 1)]

        # 边界 r = 0：没有更多免费刷新，未来收益为 0（仅 k=0 为严格可行；非强制填满时任意 k 均为 0）
        for k in range(self.max_need + 1):
            if k == 0 or not self.must_fill:
                dp[k][0] = 0.0
            else:
                dp[k][0] = neg_inf

        # 递推 r = 1..max_refresh
        for r in range(1, self.max_refresh + 1):
            dp[0][r] = 0.0
            future_cap_after_next = self.slots_per_batch * (r - 1)
            for k in range(1, self.max_need + 1):
                if self.must_fill and k > self.slots_per_batch * r:
                    dp[k][r] = neg_inf
                    continue

                expected_val = 0.0
                for m in range(self.slots_per_batch + 1):
                    prob = self._binom_pmf(self.slots_per_batch, m, self.p_tier1)
                    if prob <= 0.0:
                        continue
                    best_action_val = neg_inf
                    max_a1 = min(m, k)
                    for a1 in range(max_a1 + 1):
                        rem_after_t1 = k - a1
                        max_a2 = min(self.slots_per_batch - m, rem_after_t1)
                        min_a2 = (
                            max(0, rem_after_t1 - future_cap_after_next)
                            if self.must_fill
                            else 0
                        )
                        if min_a2 > max_a2:
                            continue
                        for a2 in range(min_a2, max_a2 + 1):
                            next_k = rem_after_t1 - a2
                            future_v = dp[next_k][r - 1]
                            if future_v <= neg_inf / 2:
                                continue
                            val = (
                                a1 * self.tier1_weight
                                + a2 * self.tier2_weight
                                + future_v
                            )
                            if val > best_action_val:
                                best_action_val = val
                    expected_val += prob * best_action_val
                dp[k][r] = expected_val
        return dp

    def expected_value(self, need: int, remaining_refreshes: int) -> float:
        """查询状态 (need, remaining_refreshes) 的未来期望收益。"""
        k = max(0, min(self.max_need, int(need)))
        r = max(0, min(self.max_refresh, int(remaining_refreshes)))
        v = self.dp[k][r]
        return 0.0 if v < -1e17 else v

    def decide(
        self,
        slots: Sequence[ScannedSlot],
        need: int,
        remaining_refreshes: int,
    ) -> RoundDecision:
        """基于 DP 价值表 + 贪心排序，对当前可接取槽位给出最优接取方案。"""
        need = max(0, int(need))
        r = max(0, int(remaining_refreshes))

        if need == 0 or not slots:
            return RoundDecision(
                selected_slots=[],
                pick_tier1=0,
                pick_tier2=0,
                should_refresh_after=(need > 0 and r > 0),
                expected_future_tier1=self.expected_value(need, r),
                reason="无需继续接取或当前无可接取槽位",
            )

        # 组内按匹配置信度从高到低贪心排序（同类任务优先点置信度最高的一类）
        tier1_slots = sorted(
            [s for s in slots if s.tier == "tier1"],
            key=lambda s: (-s.score, s.slot_index),
        )
        tier2_slots = sorted(
            [s for s in slots if s.tier != "tier1"],
            key=lambda s: s.slot_index,
        )

        m = len(tier1_slots)
        n2 = len(tier2_slots)
        future_cap = self.slots_per_batch * r

        # 枚举当前批所有合法接取组合 (a1, a2)，用 DP 表评估：本轮价值 + 未来期望 V(k', r)
        best_tuple: Optional[Tuple[int, float, int, int]] = None
        best_choice = (0, 0)
        best_future_v = 0.0

        max_a1 = min(m, need)
        for a1 in range(max_a1 + 1):
            rem_after_t1 = need - a1
            max_a2 = min(n2, rem_after_t1)
            for a2 in range(max_a2 + 1):
                rem_k = rem_after_t1 - a2
                # 硬保底可行性：剩余需求是否不超过未来所有刷新槽位上限
                feasible = 1 if (not self.must_fill or rem_k <= future_cap) else 0
                if feasible:
                    future_v = self.expected_value(rem_k, r)
                else:
                    # 极端情况（即使本批全接也不够 future_cap）：尽可能多接以逼近目标
                    future_v = self.expected_value(min(rem_k, future_cap), r) - 1000.0 * (
                        rem_k - future_cap
                    )
                total_v = a1 * self.tier1_weight + a2 * self.tier2_weight + future_v
                # 排序优先级：1) 满足保底可行 2) 总期望价值最高 3) 多接一类 4) 少接二类
                score_tuple = (feasible, round(total_v, 9), a1, -a2)
                if best_tuple is None or score_tuple > best_tuple:
                    best_tuple = score_tuple
                    best_choice = (a1, a2)
                    best_future_v = future_v

        pick_t1, pick_t2 = best_choice
        selected = tier1_slots[:pick_t1] + tier2_slots[:pick_t2]
        rem_after = need - pick_t1 - pick_t2
        should_refresh = rem_after > 0 and r > 0 and len(selected) == 0

        if pick_t1 > 0 and pick_t2 > 0:
            reason = f"贪心接取 {pick_t1} 个一类 + DP 保底补接 {pick_t2} 个二类"
        elif pick_t1 > 0:
            reason = f"贪心接取 {pick_t1} 个一类，留名额给后续刷新"
        elif pick_t2 > 0:
            reason = f"触发保底边界（剩余需求 {need} > 未来槽位 {future_cap}），补接 {pick_t2} 个二类"
        else:
            reason = f"本批无一类且未来槽位充足（{need} <= {future_cap}），跳过并刷新"

        return RoundDecision(
            selected_slots=selected,
            pick_tier1=pick_t1,
            pick_tier2=pick_t2,
            should_refresh_after=should_refresh,
            expected_future_tier1=pick_t1 * self.tier1_weight + best_future_v,
            reason=reason,
        )


class RenWuJiHuiSuoCustom(BaseTask):
    """
    任务集会所（自选模板匹配 + 动态规划与贪心版）
    独立新增模块，不改动原版 RenWuJiHuiSuo 的任何逻辑。
    """

    source_scene = "任务集会所"
    task_max_duration = timedelta(minutes=8)

    def run(self):
        # 1. 通过框架标准接口读取前端可配置参数
        self.target_total = int(self._get_param("每日目标接取数", 9))
        self.max_refresh = int(self._get_param("超影免费刷新次数", 6))
        threshold_cfg = float(self._get_param("模板匹配阈值", 68))
        # 兼容百分比（50~99）与小数（0.50~0.99）两种写法
        self.match_threshold = threshold_cfg / 100.0 if threshold_cfg > 1.0 else threshold_cfg
        self.avoid_margin = int(self._get_param("整点半点避让分钟数", 2))
        p_cfg = float(self._get_param("一类任务出现概率", 30))
        self.p_tier1 = p_cfg / 100.0 if p_cfg > 1.0 else p_cfg

        # 2. 初始化目录、加载模板、构建 DP 决策引擎与当日状态（凌晨 5:00 重置）
        #    注意：不在 run() 中直接 raise TaskCompleted，否则会绕过 _execute() 上的
        #    @handle_task_exceptions 装饰器，导致回调未执行、调度器卡在运行态。
        #    避让窗口与今日已满检查统一放在 transition() 入口（受 @handle_task_exceptions 保护）。
        self._ensure_dirs()
        self.tier1_templates = self._load_templates(_TEMPLATE_ROOT / "tier1")
        self.tier2_templates = self._load_templates(_TEMPLATE_ROOT / "tier2")
        self.state = self._load_daily_state()
        self.engine = JhsDecisionEngine(
            max_need=self.target_total,
            max_refresh=self.max_refresh,
            slots_per_batch=3,
            p_tier1=self.p_tier1,
            tier1_weight=1.0,
            tier2_weight=0.0,
            must_fill=True,
        )

        # 当前正在尝试接取的槽位上下文（用于进入「任务集会所-接取」子场景后更新计数）
        self._pending_slot: Optional[ScannedSlot] = None
        self._precheck_done = False
        self._ocr_warned = False

        need = max(0, self.target_total - self.state["accepted_count"])
        rem_ref = max(0, self.max_refresh - self.state["refresh_count"])
        self.logger.info(
            f"[集会所自选] 启动 | 逻辑日期={self.state['biz_date']} | "
            f"今日已接={self.state['accepted_count']}/{self.target_total} | "
            f"今日已刷新={self.state['refresh_count']}/{self.max_refresh} | "
            f"DP预计后续一类={self.engine.expected_value(need, rem_ref):.2f} | "
            f"模板数: 一类={len(self.tier1_templates)}, 二类={len(self.tier2_templates)} | "
            f"阈值={self.match_threshold:.2f}"
        )

        return super().run()

    def transition(self):
        """在 @handle_task_exceptions 保护下做前置拦截（避让窗口 / 今日已满），无需进场景即可安全收尾。"""
        if not self._precheck_done:
            self._precheck_done = True
            delay_seconds = self._calc_avoid_delay_seconds(datetime.now())
            if delay_seconds > 0:
                self.logger.info(
                    f"[集会所自选] 当前时间临近整点/半点自动刷新窗口（±{self.avoid_margin}分钟），"
                    f"推迟 {delay_seconds} 秒后再执行"
                )
                self.schedule_next_with_delay(timedelta(seconds=delay_seconds))
                raise TaskCompleted("避让整点/半点自动刷新窗口，已自动推迟")
            if self.state["accepted_count"] >= self.target_total:
                self.logger.info("[集会所自选] 今日已达到目标接取数，直接结束")
                raise TaskCompleted("今日目标接取数已满")
        return super().transition()

    # ------------------------------------------------------------------
    # 主场景：任务集会所
    # ------------------------------------------------------------------
    @TransitionOn()
    def _(self):
        # 1. 优先领取已完成任务的奖励
        if self.operationer.click_and_wait("可领取"):
            self.logger.info("[集会所自选] 检测到可领取奖励，已点击领取")
            return False

        # 2. 检查是否已领完今日全部任务
        if self.operationer.detect_element("今天所有任务已经领完", max_time=0.8):
            self.logger.info("[集会所自选] 检测到「今天所有任务已经领完」，提前结束")
            self.state["accepted_count"] = self.target_total
            self._save_daily_state()
            raise TaskCompleted("今日任务已经领完")

        # 3. 再次检查是否已达目标
        if self.state["accepted_count"] >= self.target_total:
            self.logger.info(
                f"[集会所自选] 今日已接取 {self.state['accepted_count']}/{self.target_total}，达成目标退出"
            )
            self.operationer.click_and_wait("X")
            raise TaskCompleted("今日目标接取数已满")

        # 4. 每次回到主界面都实时截屏、动态定位当前所有「接取」行并重新决策
        #    （避免接完 1 个后列表重排导致旧队列坐标点错）
        screen = self.operationer.screen_cap()
        if screen is None or screen.size == 0:
            self.logger.warning("[集会所自选] 截屏失败，稍后重试")
            return False

        scanned_slots = self._scan_available_slots(screen)
        need = max(0, self.target_total - self.state["accepted_count"])
        remaining_refreshes = max(0, self.max_refresh - self.state["refresh_count"])

        decision = self.engine.decide(scanned_slots, need, remaining_refreshes)
        self.logger.info(
            f"[集会所自选] [DP决策] 已接={self.state['accepted_count']}/{self.target_total}, "
            f"还差={need}, 剩余刷新={remaining_refreshes}次 | "
            f"当前可接={len(scanned_slots)}行 (一类={sum(1 for s in scanned_slots if s.tier == 'tier1')}) | "
            f"方案: {decision.reason} | 预期最终新增一类≈{decision.expected_future_tier1:.2f}"
        )

        # 5. 若本轮有推荐接取的槽位，先接第 1 个（优先级最高），接完返回后再重新扫描
        if decision.selected_slots:
            target_slot = decision.selected_slots[0]
            self._click_slot_accept(target_slot)
            return False

        # 6. 本轮没有需要接取的任务，判断是否还能免费刷新
        if remaining_refreshes > 0:
            self.logger.info(
                f"[集会所自选] 本轮无待接任务，尝试点击「超影免费」刷新 "
                f"(当前 {self.state['refresh_count']}/{self.max_refresh})"
            )
            if self.operationer.click_and_wait("超影免费"):
                self.state["refresh_count"] += 1
                self._save_daily_state()
                self.logger.info(
                    f"[集会所自选] 刷新成功！今日刷新计数更新为 "
                    f"{self.state['refresh_count']}/{self.max_refresh}"
                )
                return False
            else:
                self.logger.warning(
                    "[集会所自选] 未检测到「超影免费」按钮（可能免费次数已用完或非超影），"
                    "退出并 1 小时后再检查"
                )
        else:
            self.logger.info(
                f"[集会所自选] 今日超影免费刷新已达上限 ({self.state['refresh_count']}/{self.max_refresh})，"
                "退出并 1 小时后再检查"
            )

        self.operationer.click_and_wait("X")
        self.schedule_next_with_delay(timedelta(hours=1))
        raise TaskCompleted("本轮无可接任务且无法继续刷新，延迟 1 小时")

    # ------------------------------------------------------------------
    # 子场景：任务集会所-接取
    # ------------------------------------------------------------------
    @TransitionOn("任务集会所-接取")
    def _(self):
        slot_desc = self._pending_slot.name if self._pending_slot else "未知槽位"
        tier_desc = self._pending_slot.tier if self._pending_slot else "unknown"

        if not self.operationer.search_and_click(
            ["推荐小队", "默认忍者"],
            [],
            max_attempts=2,
        ):
            self.logger.error(f"[集会所自选] {slot_desc} 分派忍者失败，延迟 10 分钟重试")
            self.schedule_next_with_delay(timedelta(minutes=10))
            raise TaskCompleted("任务分派失败，延迟重试")

        self.operationer.click_and_wait("出发", wait_time=0)
        flag = self.operationer.search_and_detect(
            [
                self.operationer.get_element("任务栏满了"),
                self.operationer.get_element("请选择忍者"),
            ],
            [],
            search_max_time=1,
            once_max_time=0.2,
            wait_time=0,
        )
        match flag:
            case 0:
                self.state["accepted_count"] += 1
                if tier_desc == "tier1":
                    self.state["accepted_tier1"] = self.state.get("accepted_tier1", 0) + 1
                self._save_daily_state()
                self.logger.info(
                    f"[集会所自选] 接取成功！[{slot_desc} | {tier_desc}] "
                    f"今日进度={self.state['accepted_count']}/{self.target_total} "
                    f"(其中一类={self.state.get('accepted_tier1', 0)})"
                )
                self._pending_slot = None
                return False
            case 1:
                self.logger.info("[集会所自选] 任务栏已满，退出并 1 小时后再检查")
                self._pending_slot = None
                self.operationer.click_and_wait("X")
                self.schedule_next_with_delay(timedelta(hours=1))
                raise TaskCompleted("任务栏已满，等待下次检查")
            case 2:
                self.logger.warning(
                    f"[集会所自选] {slot_desc} 提示「请选择忍者」（人物不足），退出并 10 分钟后重试"
                )
                self._pending_slot = None
                self.operationer.click_and_wait("X")
                self.schedule_next_with_delay(timedelta(minutes=10))
                raise TaskCompleted("无法为当前任务分派忍者，延迟重试")

    @TransitionOn("任务奖励-一键领取")
    def _(self):
        self.operationer.click_and_wait("确定")
        return False

    @TransitionOn("恭喜你获得")
    def _(self):
        self.operationer.click_and_wait("X")
        return False

    # ------------------------------------------------------------------
    # 核心视觉识别：动态锚定「接取」按钮 + 行级多尺度模板匹配
    # ------------------------------------------------------------------
    def _locate_accept_buttons(self, screen: np.ndarray) -> List[Tuple[int, int, int, int]]:
        """复用数据库内置「接取」元素，查找当前画面所有可接取按钮框 (x1, y1, x2, y2)。"""
        accept_elem = self.operationer.get_element("接取")
        if accept_elem is None:
            return []
        boxes = self.operationer.recognizer.template_match(
            accept_elem, screen, bool_debug=False
        )
        if not boxes:
            return []
        # 按纵坐标从上到下排序，并合并同一行可能重复的框（y 差值 < 40px 视为同一行）
        sorted_boxes = sorted(boxes, key=lambda b: (b[1] + b[3]) / 2.0)
        deduped: List[Tuple[int, int, int, int]] = []
        for box in sorted_boxes:
            cy = (box[1] + box[3]) / 2.0
            if not deduped or abs(cy - (deduped[-1][1] + deduped[-1][3]) / 2.0) >= 40:
                deduped.append(tuple(int(v) for v in box))
        return deduped[:3]

    def _scan_available_slots(self, screen: np.ndarray) -> List[ScannedSlot]:
        """扫描当前画面中所有带「接取」按钮的待接任务行。"""
        h, w = screen.shape[:2]
        sx = w / float(_BASE_W)
        sy = h / float(_BASE_H)

        accept_boxes = self._locate_accept_buttons(screen)
        if not accept_boxes:
            self.logger.info("[集会所自选] 当前画面未检测到任何「接取」按钮")
            return []

        results: List[ScannedSlot] = []
        for idx, (bx1, by1, bx2, by2) in enumerate(accept_boxes, start=1):
            # 按钮中心映射回 1600x900 基准坐标系（供 Device.click 做一次缩放）
            btn_cx_img = (bx1 + bx2) / 2.0
            btn_cy_img = (by1 + by2) / 2.0
            accept_base_x = int(round(btn_cx_img / sx))
            accept_base_y = int(round(btn_cy_img / sy))

            # 以「接取」按钮纵坐标为锚点，精确截取左侧「标题 + 圆形图标」任务卡片 ROI
            roi_x1 = max(0, int(_LIST_ROI_X1 * sx))
            roi_x2 = min(w, int(_LIST_ROI_X2 * sx))
            roi_y1 = max(0, int(btn_cy_img - _ROW_TOP_OFFSET * sy))
            roi_y2 = min(h, int(btn_cy_img + _ROW_BOTTOM_OFFSET * sy))
            crop = screen[roi_y1:roi_y2, roi_x1:roi_x2]

            t1_name, t1_score, t1_scale = self._match_best_multiscale(crop, self.tier1_templates)
            t2_name, t2_score, t2_scale = self._match_best_multiscale(crop, self.tier2_templates)

            if t1_score >= self.match_threshold and t1_score >= t2_score:
                tier, tpl_name, score, scale = "tier1", t1_name, t1_score, t1_scale
            elif t2_score >= self.match_threshold:
                tier, tpl_name, score, scale = "tier2", t2_name, t2_score, t2_scale
            else:
                # 模板未命中时，对未知任务做一次标题 OCR 兜底（如首次遇到「写轮眼」自动晋升为一类并保存模板）
                promoted = self._try_ocr_promote_tier1(crop, screen, btn_cy_img, sx, sy)
                if promoted is not None:
                    tier = "tier1"
                    tpl_name, score = promoted
                    scale = 1.0
                else:
                    tier = "unknown"
                    if t1_score >= t2_score:
                        tpl_name, score, scale = t1_name, t1_score, t1_scale
                    else:
                        tpl_name, score, scale = t2_name, t2_score, t2_scale
                    self._save_unknown_crop(crop, f"行{idx}")

            slot_name = f"待接行{idx}"
            self.logger.info(
                f"[集会所自选] 扫描 {slot_name} (接取基准={accept_base_x},{accept_base_y}) -> "
                f"判定={tier} | 最佳模板={tpl_name or '无'} | 得分={score:.3f} (scale={scale:.2f}, 阈值={self.match_threshold:.2f})"
            )
            results.append(
                ScannedSlot(
                    slot_index=idx,
                    name=slot_name,
                    tier=tier,
                    template_name=tpl_name,
                    score=score,
                    matched_scale=scale,
                    accept_xy_base=(accept_base_x, accept_base_y),
                    row_roi=(roi_x1, roi_y1, roi_x2, roi_y2),
                )
            )
        return results

    def _click_slot_accept(self, slot: ScannedSlot):
        cx, cy = slot.accept_xy_base
        self._pending_slot = slot
        self.logger.info(
            f"[集会所自选] 点击接取 {slot.name} ({slot.tier}, 模板={slot.template_name or '未知'}, "
            f"得分={slot.score:.3f}) -> 基准坐标=({cx}, {cy})"
        )
        self.operationer.device.click(cx, cy)
        time.sleep(0.8)

    # ------------------------------------------------------------------
    # 工具方法：参数读取、模板加载、多尺度匹配、避让时间、每日状态持久化
    # ------------------------------------------------------------------
    def _get_param(self, key: str, default):
        # 优先走 BaseTask 标准的 config.get_task_exe_param（读取「当前值」）
        if hasattr(self, "config") and self.config is not None:
            try:
                val = self.config.get_task_exe_param(self.task_name, key, None)
                if val is not None:
                    return val
            except Exception:
                pass
        # 兼容旧配置结构
        params = getattr(self, "task_params", None) or {}
        val = params.get(key, default)
        if isinstance(val, dict):
            if "当前值" in val:
                return val["当前值"]
            if "值" in val:
                return val["值"]
        return val if val is not None else default

    def _calc_avoid_delay_seconds(self, now: datetime) -> int:
        """
        检查是否处于整点/半点避让窗口（默认 ±2 分钟，即 :28~:31 与 :58~:01）。
        若命中，返回需要推迟的秒数（推迟到 :32 或 :02）；否则返回 0。
        """
        m = self.avoid_margin
        if m <= 0:
            return 0
        minute = now.minute

        if (30 - m) <= minute <= (30 + m - 1):
            target = now.replace(minute=30 + m, second=5, microsecond=0)
            return max(10, int((target - now).total_seconds()))

        if minute >= (60 - m):
            target = (now + timedelta(hours=1)).replace(minute=m, second=5, microsecond=0)
            return max(10, int((target - now).total_seconds()))
        if minute <= (m - 1):
            target = now.replace(minute=m, second=5, microsecond=0)
            return max(10, int((target - now).total_seconds()))

        return 0

    def _ensure_dirs(self):
        for sub in ("tier1", "tier2", "unknown"):
            (_TEMPLATE_ROOT / sub).mkdir(parents=True, exist_ok=True)

    def _load_templates(self, folder: Path) -> Dict[str, np.ndarray]:
        templates: Dict[str, np.ndarray] = {}
        if not folder.exists():
            return templates
        for p in sorted(folder.glob("*.png")):
            img = cv2.imdecode(np.fromfile(str(p), dtype=np.uint8), cv2.IMREAD_COLOR)
            if img is not None:
                templates[p.stem] = img
        return templates

    def _match_best_multiscale(
        self, crop: np.ndarray, templates: Dict[str, np.ndarray]
    ) -> Tuple[str, float, float]:
        """多尺度模板匹配，兼容不同分辨率截取的模板图片。"""
        if crop is None or crop.size == 0 or not templates:
            return "", 0.0, 1.0

        best_name = ""
        best_score = 0.0
        best_scale = 1.0
        ch, cw = crop.shape[:2]

        for name, tpl in templates.items():
            th0, tw0 = tpl.shape[:2]
            for scale in _MATCH_SCALES:
                tw = int(round(tw0 * scale))
                th = int(round(th0 * scale))
                if tw < 16 or th < 16 or tw > cw or th > ch:
                    continue
                if scale == 1.0:
                    resized = tpl
                else:
                    interp = cv2.INTER_AREA if scale < 1.0 else cv2.INTER_CUBIC
                    resized = cv2.resize(tpl, (tw, th), interpolation=interp)
                res = cv2.matchTemplate(crop, resized, cv2.TM_CCOEFF_NORMED)
                _, max_val, _, _ = cv2.minMaxLoc(res)
                if max_val > best_score:
                    best_score = float(max_val)
                    best_name = name
                    best_scale = scale
                    # 高置信度提前剪枝，减少无谓尺度遍历
                    if best_score >= 0.94:
                        return best_name, best_score, best_scale

        return best_name, best_score, best_scale

    def _get_ocr_engine(self):
        """惰性获取项目共享的 OnnxOcr 实例；环境缺少模型时静默降级为 None。"""
        rec = getattr(getattr(self, "operationer", None), "recognizer", None)
        if rec is not None and getattr(rec, "_onnx_ocr", None) is not None:
            return rec._onnx_ocr
        try:
            from backend.core.legacy.Recognizer import get_shared_onnx_ocr

            ocr = get_shared_onnx_ocr()
            if rec is not None:
                rec._onnx_ocr = ocr
            return ocr
        except Exception as e:
            if not getattr(self, "_ocr_warned", False):
                self._ocr_warned = True
                self.logger.warning(f"[集会所自选] OCR 兜底不可用（将跳过关键词自动入库）: {e}")
            return None

    @staticmethod
    def _extract_ocr_text(ocr_engine, img: np.ndarray) -> str:
        """从单张图片提取合并后的纯文本（去除空白）。
        优先使用项目 OnnxOcr 原生 `raw_json=True` 接口，同时兼容标准 PaddleOCR 列表返回。
        """
        if img is None or img.size == 0:
            return ""
        h, w = img.shape[:2]
        try:
            raw = ocr_engine.ocr(img, None, (w, h), raw_json=True)
        except TypeError:
            raw = ocr_engine.ocr(img)
        if not raw:
            return ""
        parts: List[str] = []

        def _collect(obj):
            if isinstance(obj, dict):
                txt = obj.get("text")
                if txt:
                    parts.append(str(txt))
            elif isinstance(obj, (list, tuple)):
                # 形如 (text, score) 或 [box, (text, score)]
                if len(obj) == 2 and isinstance(obj[0], str) and isinstance(obj[1], (int, float)):
                    parts.append(obj[0])
                else:
                    for sub in obj:
                        _collect(sub)

        _collect(raw)
        return "".join("".join(parts).split())

    def _try_ocr_promote_tier1(
        self,
        row_crop: np.ndarray,
        screen: np.ndarray,
        btn_cy_img: float,
        sx: float,
        sy: float,
    ) -> Optional[Tuple[str, float]]:
        """对未命中模板的行执行标题 OCR 兜底：若命中一类关键词（如「写轮眼」），
        自动裁出标准卡片模板写入 custom_templates/jhs/tier1/ 并热加载，本轮直接判为一类。
        """
        if not _TIER1_OCR_KEYWORDS or row_crop is None or row_crop.size == 0:
            return None

        ocr_engine = self._get_ocr_engine()
        if ocr_engine is None:
            return None

        # 优先识别左侧竖排标题区（约前 36% 宽度，2x 放大提升小字识别率），未命中再扫整张卡片
        ch, cw = row_crop.shape[:2]
        title_strip = row_crop[:, : max(1, int(cw * 0.36))]
        title_up = cv2.resize(
            title_strip,
            (title_strip.shape[1] * 2, title_strip.shape[0] * 2),
            interpolation=cv2.INTER_CUBIC,
        )

        texts_checked: List[str] = []
        matched_target: Optional[str] = None
        for probe in (title_up, row_crop):
            try:
                text = self._extract_ocr_text(ocr_engine, probe)
            except Exception as e:
                self.logger.debug(f"[集会所自选] OCR 识别单行异常: {e}")
                continue
            if text:
                texts_checked.append(text)
            for target_name, keywords in _TIER1_OCR_KEYWORDS.items():
                if any(kw in text for kw in keywords):
                    matched_target = target_name
                    break
            if matched_target:
                break

        if not matched_target:
            return None

        # 自动裁出标准紧致模板并写入 tier1/ + 热加载到内存
        sh, sw = screen.shape[:2]
        tx1 = max(0, int(_TIGHT_CARD_X1 * sx))
        tx2 = min(sw, int(_TIGHT_CARD_X2 * sx))
        ty1 = max(0, int(btn_cy_img - _TIGHT_CARD_TOP_OFFSET * sy))
        ty2 = min(sh, int(btn_cy_img + _TIGHT_CARD_BOTTOM_OFFSET * sy))
        tight_card = screen[ty1:ty2, tx1:tx2]
        if tight_card is not None and tight_card.size > 0:
            tch, tcw = tight_card.shape[:2]
            if tcw != 202 and tcw > 0:
                new_h = max(16, int(round(tch * 202.0 / tcw)))
                tight_card = cv2.resize(tight_card, (202, new_h), interpolation=cv2.INTER_AREA)
            out_path = _TEMPLATE_ROOT / "tier1" / f"{matched_target}.png"
            if not out_path.exists():
                ok, buf = cv2.imencode(".png", tight_card)
                if ok:
                    buf.tofile(str(out_path))
                    self.logger.info(
                        f"[集会所自选] OCR 发现新的一类任务「{matched_target}」(识别文本={texts_checked})，"
                        f"已自动保存模板至 {out_path} 并热加载！"
                    )
            self.tier1_templates[matched_target] = tight_card

        return matched_target, 0.99

    def _save_unknown_crop(self, crop: np.ndarray, slot_name: str):
        if crop is None or crop.size == 0:
            return
        unknown_dir = _TEMPLATE_ROOT / "unknown"
        today_prefix = datetime.now().strftime("%Y%m%d_")
        existing_today = list(unknown_dir.glob(f"{today_prefix}*.png"))
        if len(existing_today) >= _MAX_UNKNOWN_CROPS_PER_DAY:
            return
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        out_path = unknown_dir / f"{ts}_{slot_name}.png"
        ok, buf = cv2.imencode(".png", crop)
        if ok:
            buf.tofile(str(out_path))
            self.logger.info(f"[集会所自选] 已保存未知任务截图供归类: {out_path}")

    def _current_biz_date(self) -> str:
        """按火影日常刷新时间（凌晨 5:00）计算逻辑日期。"""
        now = datetime.now()
        if now.hour < 5:
            now = now - timedelta(days=1)
        return now.strftime("%Y-%m-%d")

    def _state_file_path(self) -> Path:
        cfg_path = getattr(getattr(self, "config", None), "config_path", None)
        if cfg_path:
            cfg_name = Path(cfg_path).stem
        else:
            cfg_name = getattr(self, "config_name", None) or "default"
        safe_name = "".join(c if c.isalnum() or c in "-_" else "_" for c in str(cfg_name))
        return _TEMPLATE_ROOT / f"state_{safe_name}.json"

    def _load_daily_state(self) -> dict:
        biz_date = self._current_biz_date()
        path = self._state_file_path()
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if data.get("biz_date") == biz_date:
                    data.setdefault("accepted_tier1", 0)
                    return data
            except Exception as e:
                self.logger.warning(f"[集会所自选] 读取状态文件失败，已重置: {e}")
        state = {
            "biz_date": biz_date,
            "accepted_count": 0,
            "accepted_tier1": 0,
            "refresh_count": 0,
        }
        self._save_daily_state(state)
        return state

    def _save_daily_state(self, state: Optional[dict] = None):
        data = state if state is not None else self.state
        path = self._state_file_path()
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
