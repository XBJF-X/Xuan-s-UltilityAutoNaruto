# -*- coding: utf-8 -*-
"""场景/元素识别器。

识别链：截图 → 弹窗优先 → 候选场景快扫 →（未命中时）全量兜底 → 同屏子场景下沉
→ 返回 `Scene` 对象，或 `"未知场景"` / `"未知含X场景"` 字符串。

## 性能（2026-09-12 实测：1600×900 截图 / 193 场景 / 314 条转移边）
- 优化前：每帧全量遍历 193 个场景，最坏帧 0.64s / 193 次 `scene_match`，
  常规帧均值 ≈0.18s，单次 `scene_match` ≈3.4ms（其中 `matchTemplate` 占 ~60%）。
- 优化后：只扫描「当前场景的入/出边邻居 + 弹窗」（见 `SceneIndex`），候选集 ≈4~25 个场景；
  Tier-1 未命中则全量兜底（**保证不漏判**）并把新跳转记为学习边，使兜底逐步归零。
- 单帧固定开销：整幅截图的灰度转换**按帧缓存**（原先每个元素各转一次，全量扫描 ≈135 次/帧
  ≈61ms），模板匹配尾部改为「`isfinite` + 阈值」一次筛候选（省掉 `nan_to_num` 整块拷贝
  与单独的 `minMaxLoc` 全图扫描）；未命中时的最大响应只在调试模式采集。
- 一键回退：`Recognizer(..., enable_pruning=False)` 恢复旧的全量扫描行为。

## 日志（2026-09-13）
识别过程日志（弹窗/候选场景/子场景逐项检查、hint 裁剪与兜底、模板匹配统计）**默认关闭**
（`ENABLE_RECOGNITION_DEBUG_LOG = False`）：一帧可达几十行，日志文件被迅速灌满且任务流程
反而看不清。开发调试时把该常量或 `Recognizer(..., enable_debug_log=True)` 置 True 即可。
需要"离阈值差多少"这类指标时，用 `collect_element_match()` —— 它只回填一条结构化指标，
不输出过程日志。
"""
import logging
import os
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Set, Tuple, Union

import cv2
import numpy as np

from backend.utils import cv_imread
from backend.utils import get_real_path
from backend.utils import setup_logging
from backend.tools.resource_db import ResourceDBManager
from backend.tools.resource_model import Element, Scene
from backend.core.legacy.Enums import ElementType, MatchType
from backend.runtime.ocr_worker_client import get_ocr_client
from backend.runtime import runtime_stats as _runtime_stats
from backend.core.legacy.RecognizerDebug import (
    DebugScope,
    capture_logs,
    replay_buffered_logs,
    scoped,
)
from backend.core.legacy.Scene.SceneGraph import SceneGraph
from backend.core.legacy.Scene.SceneIndex import get_scene_index
from backend.core.legacy.Scene.SceneMeta import (
    COINCIDENT_SCENES,
    POPUP_SCENES,
    UNKNOWN_SCENE,
    UNKNOWN_SCENES,
    UNKNOWN_WITH_X_SCENE,
)

# OCR 小区域预放大参数（2026-08-25 实测校准）：
# 极小文本区域（如"剩余挑战券数量"数字角标）直接送模型时，det 预处理会先 padding 到
# 32x32 再线性放大到短边 736，文字信息损失严重导致检测/识别失败（表现为"识别不到且极快返回"）。
# 实测 3 张不同数字截图对比：原始 ROI 识别不稳定（数字 9/6 丢失），预放大到短边 256
# （约 3 倍）三张全部稳定识别出数字；放大到 512/736 反而因插值失真导致数字丢失。
_OCR_UPSCALE_MIN_SHORT_SIDE = 128   # ROI 短边低于该像素视为"小区域"，触发预放大
_OCR_UPSCALE_TARGET_SIDE = 256      # 放大目标：短边放大到 256（实测识别最稳定）
_OCR_UPSCALE_MAX_RATIO = 16.0       # 放大倍数上限，防止极小区域放大过猛（内存/耗时保护）

# OCR 增强候选阶梯（2026-09-15 实测新增）：
# "秘境探险-匹配/剩余挑战券数量" 实测（1600×900 截图）：原图链路只识别到 "过期"（数字被
# ROI 左侧裁掉 + det 漏检），而 **Otsu 二值化** 变体识别出 "9"(0.998)；把 ROI 左移到数字区
# 后原图链路本身即可 1.0 命中。故当**原图链路一个数字都没读出来**时，依次尝试下列增强级；
# 任一级读出数字即采用"其与首级去重合并"的结果，全部无数字则回退首级结果——
# 保证原本识别正常的场景 **结果与耗时完全不变**。
ENABLE_OCR_ENHANCE = True
_OCR_ENHANCE_LEVELS = ("otsu", "clahe", "expand")
_OCR_ENHANCE_EXPAND_PX = 24   # expand 级：ROI 四周外扩像素（裁到画面内）
_OCR_BOX_IOU_DEDUP = 0.5      # 合并时"同位置不同文本"的去重阈值（IoU）

# 是否启用「按场景转移图裁剪待匹配场景集」（置 False 或构造参数 enable_pruning=False
# 即回到"每帧全量扫描"的旧行为）。
ENABLE_SCENE_PRUNING = True

# 识别过程调试日志总开关（**默认关闭**）。
#
# 打开后每次识别会逐条输出：弹窗场景逐项检查（19~22 行）、候选场景/子场景逐项检查、
# hint 裁剪与全量兜底、模板匹配统计（最大值/阈值/命中框）等；这些属于"识别器内部细节"，
# 生产运行只需保留"识别到场景: X"（BaseTask 输出）这类流程日志即可。
# 排查识别问题时把此常量置 True（或 `Recognizer(..., enable_debug_log=True)`）。
ENABLE_RECOGNITION_DEBUG_LOG = False

# 弹窗场景的成员判断用 frozenset（self.popup_scenes 保持有序 tuple 供顺序匹配）
_POPUP_SCENE_SET = frozenset(POPUP_SCENES)


@dataclass
class _MatchContext:
    """一次 `scene()` 调用的上下文。

    替代原先散落在实例属性上的隐式状态（`_current_debug_scope` /
    `_debug_match_records` / `_last_successful_scene_details` /
    `_excluded_popups_in_current_recognition`），避免跨帧/跨线程互相串味。
    """

    debug: bool = False
    # 采集模式：不输出过程日志，但把"最大响应值"等指标完整写进 records
    # （供 Operationer 汇总成一条 DEBUG 日志：未命中时也能看到"离阈值差多少"）
    collect: bool = False
    scope: Optional[DebugScope] = None
    records: Dict[str, dict] = field(default_factory=dict)
    success_details: Optional[dict] = None
    excluded_popups: Set[str] = field(default_factory=set)
    # 本帧灰度图缓存：同一帧内所有元素匹配共用一次 BGR→GRAY 转换（见 _scene_gray）
    gray: Optional[np.ndarray] = None


def _scene_name(result) -> Optional[str]:
    """把识别结果（Scene / str / None）归一为场景名。"""
    if result is None:
        return None
    return getattr(result, "name", None) or str(result)


def _is_unknown(result) -> bool:
    """是否为"未识别到已知场景"（None 或两个未知标记字符串）。"""
    if result is None:
        return True
    return isinstance(result, str) and result in UNKNOWN_SCENES


def _box_iou(box_a: Sequence, box_b: Sequence) -> float:
    """两个 `[x1, y1, x2, y2]` 框的交并比（IoU）；任一框非法时返回 0.0。

    用于 OCR 增强级结果去重（同位置不同文本只保留高分条目）。
    """
    try:
        ax1, ay1, ax2, ay2 = (float(box_a[0]), float(box_a[1]),
                              float(box_a[2]), float(box_a[3]))
        bx1, by1, bx2, by2 = (float(box_b[0]), float(box_b[1]),
                              float(box_b[2]), float(box_b[3]))
    except (TypeError, ValueError, IndexError, KeyError):
        return 0.0
    inter_w = min(ax2, bx2) - max(ax1, bx1)
    inter_h = min(ay2, by2) - max(ay1, by1)
    if inter_w <= 0 or inter_h <= 0:
        return 0.0
    inter = inter_w * inter_h
    area_a = max(ax2 - ax1, 0.0) * max(ay2 - ay1, 0.0)
    area_b = max(bx2 - bx1, 0.0) * max(by2 - by1, 0.0)
    union = area_a + area_b - inter
    if union <= 0:
        return 0.0
    return inter / union


class Recognizer:
    """场景识别器：全量兜底的候选集裁剪识别（详见模块 docstring）。"""

    def __init__(self, scene_graph: SceneGraph, parent_logger: str | logging.Logger = "",
                 *, enable_pruning: bool = ENABLE_SCENE_PRUNING,
                 enable_debug_log: bool = ENABLE_RECOGNITION_DEBUG_LOG,
                 enable_ocr_enhance: bool = ENABLE_OCR_ENHANCE):
        if isinstance(parent_logger, str):
            self.logger = logging.getLogger("识别器")
        else:
            self.logger = parent_logger.getChild("识别器")
        self.scene_graph = scene_graph
        # 元数据（纯数据外移到 SceneMeta：弹窗为有序 tuple，匹配顺序 = 定义顺序）
        self.popup_scenes = POPUP_SCENES
        self.coincident_scenes = COINCIDENT_SCENES
        self.enable_pruning = enable_pruning
        # 识别过程日志开关（默认关闭，见模块 docstring）
        self.enable_debug_log = bool(enable_debug_log)
        # OCR 增强候选阶梯开关（默认开启；置 False 恢复"只跑原图一级"的旧行为）
        self.enable_ocr_enhance = bool(enable_ocr_enhance)
        # OCR 识别器（惰性初始化，仅在首次使用 OCR 时加载模型）
        self._onnx_ocr = None
        # 本实例上一帧命中的场景名：调用方未传 hint 时的裁剪依据
        self._last_matched_scene: Optional[str] = None
        # 当前帧上下文 + 兼容旧实例属性名（调试脚本/旧代码可能直接读取）
        self._ctx = _MatchContext()
        self._excluded_popups_in_current_recognition: Set[str] = self._ctx.excluded_popups
        self._debug_match_records: Dict[str, dict] = self._ctx.records
        self._last_successful_scene_details: Optional[dict] = None

    # ============================================================= 对外入口

    def scene(self, scene_img, bool_debug: bool = False, hint: Optional[str] = None,
              allow_full_scan: bool = True) -> Union[str, Scene, None]:
        """识别截图所属场景。

        Args:
            scene_img: BGR 截图（numpy 数组）
            bool_debug: 调试模式：缓冲匹配日志并按匹配结果筛选回放（正常路径不付该开销）
            hint: 当前所处场景名。给出时（且与本实例上一帧识别一致，即"可信"）启用
                "按转移图裁剪"，只匹配 hint 自身、其入/出边邻居、同屏子场景与弹窗；
                不可信（hint 与本实例上一帧识别不一致，说明状态走样）或未给出时，
                退回全量扫描仲裁（与优化前行为一致）。
            allow_full_scan: Tier-1 候选集未命中时是否退化为全量扫描。默认 True
                （保证不漏判）；置 False 表示只信任候选集（更快，仅供对照测试）。

        Returns:
            Scene 对象（命中）；`"未知场景"` / `"未知含X场景"`（未命中）；
            None（既无命中场景，也没有 X 标记元素）
        """
        if not bool_debug:
            return self._recognize(scene_img, _MatchContext(), hint, allow_full_scan)

        # 调试模式：识别过程日志先缓冲，返回前按匹配结果筛选回放
        ctx = self._make_ctx(True)
        with capture_logs(self.logger, ctx.scope) as buffered:
            result = self._recognize(scene_img, ctx, hint, allow_full_scan)
        replay_buffered_logs(self.logger, buffered, result, self._last_successful_scene_details)
        return result

    def _make_ctx(self, debug: bool, collect: bool = False) -> _MatchContext:
        """构造一次识别调用的上下文（debug 时带日志作用域载体；collect 时采集指标）。"""
        return _MatchContext(debug=debug, collect=collect,
                             scope=DebugScope() if debug else None)

    def _debug_log_enabled(self, bool_debug: bool) -> bool:
        """过程调试日志是否输出：调用方要求（``bool_debug``）**且**总开关已打开。

        识别链内部大量位置默认 `bool_debug=True`（旧行为），统一经此收敛，
        使 `ENABLE_RECOGNITION_DEBUG_LOG=False` 时生产路径完全不输出过程日志。
        """
        return bool(bool_debug) and self.enable_debug_log

    def _ensure_ctx(self, ctx: Optional[_MatchContext], debug: bool) -> _MatchContext:
        """取调用方传入的帧上下文；未传（外部直接调 scene_match/element_match 等）时
        新建并挂到实例上——保证 `self._debug_match_records` 等兼容属性仍能读到本次记录。
        """
        if isinstance(ctx, _MatchContext):
            return ctx
        ctx = self._make_ctx(bool(debug))
        self._bind_context(ctx)
        return ctx

    def _bind_context(self, ctx: _MatchContext) -> None:
        """把本帧上下文挂到实例上（并同步旧的属性名，保持外部可读）。"""
        self._ctx = ctx
        self._excluded_popups_in_current_recognition = ctx.excluded_popups
        self._debug_match_records = ctx.records

    def _scene_gray(self, ctx: _MatchContext, scene_img) -> np.ndarray:
        """取当前帧的灰度图（按帧缓存：整幅截图只做一次 BGR→GRAY）。

        原先每个元素的 `template_match`/`sift_match` 都各自对整幅截图转一次灰度：
        全量扫描时每帧 ~135 次（实测 ≈0.45ms/次 ≈ 61ms/帧，约占单帧成本 17%）。
        缓存挂在帧上下文里，形状不一致时自动重算（防御 ctx 被跨图复用）。
        """
        gray = ctx.gray
        if gray is None or gray.shape != scene_img.shape[:2]:
            gray = cv2.cvtColor(scene_img, cv2.COLOR_BGR2GRAY).astype(np.uint8)
            ctx.gray = gray
        return gray

    # ============================================================= 识别主流程

    def _recognize(self, scene_img, ctx: _MatchContext, hint: Optional[str],
                   allow_full_scan: bool) -> Union[str, Scene, None]:
        """两级识别：候选集快扫（Tier-1）→ 全量兜底（Tier-2）。"""
        self._bind_context(ctx)
        hint = hint or self._last_matched_scene
        index = get_scene_index(self.scene_graph, self.logger)

        # 可信 hint：调用方给的 hint 与本实例上一帧的识别结果一致（说明跟踪的状态没走样）。
        # 不可信时不裁剪——一个陈旧/错误的 hint 所在场景**可能恰好也能匹配当前画面**
        # （库中存在重叠标志元素），从而抢在真实场景之前被采纳（误判）。此时退回全量扫描
        # 仲裁（与优化前行为一致）；只有稳定帧（hint 与自身状态一致）才享受裁剪收益。
        trusted = hint is not None and hint == self._last_matched_scene
        candidates = index.candidates(hint) if (self.enable_pruning and trusted) else None
        if candidates is not None:
            if self.enable_debug_log:
                self.logger.debug(
                    "候选集裁剪：hint=%s，候选 %d 个（%s）",
                    hint, len(candidates), "、".join(candidates),
                )
        elif self.enable_pruning and hint and not trusted:
            index.full_scan_untrusted += 1
            if self.enable_debug_log:
                self.logger.debug(
                    "hint=%s 与上一帧识别（%s）不一致 → 不做裁剪，走全量仲裁",
                    hint, self._last_matched_scene)

        result = self._detect_popup_first(scene_img, ctx)
        if result is None:
            result = self._detect_normal_scene(scene_img, ctx, candidates)

        if _is_unknown(result) and candidates is not None and allow_full_scan:
            # 候选集未命中（图上缺边 / 新场景 / 跳到了远端）→ 全量兜底，保证不漏判。
            # 注意：弹窗扫描无需重做——上面已对**同一帧**扫过全部弹窗且未命中，
            # 重复一遍只会白付 19 次模板匹配。
            index.full_scan_fallbacks += 1
            if self.enable_debug_log:
                self.logger.debug(
                    "候选集未命中（hint=%s，候选 %d 个）→ 全量兜底扫描",
                    hint, len(candidates))
            result = self._detect_normal_scene(scene_img, ctx, None)
        elif candidates is not None and not _is_unknown(result):
            index.tier1_hits += 1

        if not _is_unknown(result):
            # 学习边：把"我们真实观察到的一次跳转"补进索引（图上没有这条边时才记），
            # 让同一处缺边只需付一次全量兜底代价。以自身上一帧识别为起点，
            # 避免把陈旧的调用方 hint 当成真实跳转学进去。
            index.note_observed(self._last_matched_scene, _scene_name(result))
            self._last_matched_scene = _scene_name(result)
        self._last_successful_scene_details = ctx.success_details
        ctx.gray = None      # 释放本帧灰度缓存（别让实例长期持有 ~4MB 的整帧灰度）
        return result

    def _detect_popup_first(self, scene_img, ctx=None) -> Optional[Scene]:
        """优先识别弹窗场景（弹窗遮挡下层场景，必须先判）。

        Args:
            scene_img: 场景图像
            ctx: `_MatchContext`；为兼容旧调用也可直接传 bool（= bool_debug）

        Returns:
            命中弹窗（或其同屏子场景）返回 Scene，否则 None
        """
        ctx = self._ensure_ctx(ctx, bool(ctx))
        for scene_id in self.popup_scenes:
            scene = self.scene_graph.scenes.get(scene_id)
            if not scene or not scene.elements:
                self.logger.warning(f"{scene_id}不存在或其下无元素")
                continue

            with scoped(ctx, f"scene:{scene.name}"):
                if self.enable_debug_log:
                    self.logger.debug(f"检查弹窗场景: {scene.name}")
                flag = self.scene_match(scene_img, scene,
                                        self.enable_debug_log, ctx=ctx)
            if flag:
                # 本次识别后续下沉时不再重复检查该弹窗
                ctx.excluded_popups.add(scene_id)
                return self._check_sub_scenes(scene_img, scene_id, ctx, is_popup=True)
        return None

    def _detect_normal_scene(self, scene_img, ctx=None,
                             candidates: Optional[Sequence[str]] = None):
        """在候选集（candidates=None 时为全量）内找首个匹配场景并下沉同屏子场景。

        Args:
            scene_img: 场景图像
            ctx: `_MatchContext`（兼容旧调用可直接传 bool = bool_debug）
            candidates: 候选场景名序列（Tier-1）；None = 全量扫描（顺序同旧实现）

        Returns:
            Scene / `"未知场景"` / `"未知含X场景"`
        """
        ctx = self._ensure_ctx(ctx, bool(ctx))
        scene_ids = candidates if candidates is not None else self.scene_graph.scenes
        current_scene = None
        for scene_id in scene_ids:
            if scene_id in _POPUP_SCENE_SET:      # 弹窗已在上一步检查过
                continue
            scene = self.scene_graph.scenes.get(scene_id)
            if not scene or not scene.elements:
                continue

            with scoped(ctx, f"scene:{scene.name}"):
                if self.enable_debug_log:
                    self.logger.debug(f"开始匹配场景: {scene.name}")
                flag = self.scene_match(scene_img, scene,
                                        self.enable_debug_log, ctx=ctx)
            if flag:
                current_scene = scene_id
                break

        if not current_scene:
            return self._check_unknown_with_x(scene_img, ctx)

        final_scene = self._check_sub_scenes(scene_img, current_scene, ctx, is_popup=False)
        # 主场景页可能残留广告/活动弹层的 X 标记 → 仍按"未知含X场景"上报
        if _scene_name(final_scene) == "主场景":
            if self._check_unknown_with_x(scene_img, ctx) == UNKNOWN_WITH_X_SCENE:
                return UNKNOWN_WITH_X_SCENE
        return final_scene

    def _check_sub_scenes(self, scene_img, current_scene_id, ctx=None,
                          is_popup: bool = False):
        """沿同屏共存表（COINCIDENT_SCENES）逐层下沉子场景。

        Args:
            scene_img: 场景图像
            current_scene_id: 当前已匹配的场景名
            ctx: `_MatchContext`（兼容旧调用可直接传 bool = bool_debug）
            is_popup: 当前起点是否为弹窗（弹窗场景不加入"已排除弹窗"）

        Returns:
            最终场景（Scene；若场景名不在库中则返回名字本身）
        """
        ctx = self._ensure_ctx(ctx, bool(ctx))
        checked_scenes = set()
        current_scene = current_scene_id

        while current_scene in self.coincident_scenes and current_scene not in checked_scenes:
            checked_scenes.add(current_scene)
            found_sub_scene = None

            for sub_scene_name in self.coincident_scenes[current_scene]:
                if sub_scene_name in checked_scenes:
                    continue
                # 本轮识别中已被排除的弹窗不再重复检查
                if sub_scene_name in ctx.excluded_popups:
                    continue
                sub_scene = self.scene_graph.scenes.get(sub_scene_name)
                if not sub_scene:
                    continue

                with scoped(ctx, f"scene:{sub_scene_name}"):
                    if self.enable_debug_log:
                        self.logger.debug(f"检查子场景: {sub_scene_name}")
                    flag = self.scene_match(scene_img, sub_scene,
                                            self.enable_debug_log, ctx=ctx)
                if flag:
                    if sub_scene_name in _POPUP_SCENE_SET and not is_popup:
                        ctx.excluded_popups.add(sub_scene_name)
                    found_sub_scene = sub_scene_name
                    break      # 命中第一个子场景即继续深入

            if found_sub_scene:
                current_scene = found_sub_scene
            else:
                break

        return self.scene_graph.scenes.get(current_scene, current_scene)

    def _check_unknown_with_x(self, scene_img, ctx=None) -> str:
        """用主场景的 X 标记元素区分"未知含X场景"与"未知场景"。"""
        ctx = self._ensure_ctx(ctx, bool(ctx))
        for x in (
            self.scene_graph.get_element("主场景", "X-普通"),
            self.scene_graph.get_element("主场景", "X-广告-1"),
            self.scene_graph.get_element("主场景", "X-广告-2"),
        ):
            if x and self.element_match(scene_img, x, ctx=ctx):
                return UNKNOWN_WITH_X_SCENE
        return UNKNOWN_SCENE

    # ============================================================= 元素/区域识别

    def area_ocr(self, scene_img, ocr_area: Element, bool_debug: bool = False) -> List:
        """对指定 OcrArea 区域执行 OCR 识别。

        Args:
            scene_img(np.ndarray): 场景图像（BGR，如截图）
            ocr_area(Element): OCR_AREA 类型元素
            bool_debug(bool): 是否回报日志

        Returns:
            List[Tuple[str, List[int], float]]：识别结果列表，每项为
            (识别文本, [x1, y1, x2, y2], 置信度)；坐标为原图坐标（已叠加 ROI 偏移）
        """
        if ocr_area.type != ElementType.OCR_AREA:
            self.logger.warning(f"[{ocr_area.name}] 不是 OcrArea 类型，跳过 OCR 识别")
            return []

        # OCR 通道在 _ocr_roi_once 里按每次 ROI 取（F 项：优先常驻子进程 ocr_worker，
        # 不可用时自动回落进程内引擎）；不要存到 self 上，否则多一个长生命周期引用会拖住释放。

        # 第 1 级：原图链路（与历史行为一致：原 ROI + 必要预放大 + 原图识别）
        primary = self._ocr_roi_once(scene_img, ocr_area)

        # 已读出数字（或关闭了增强）→ 直接返回：老场景结果与耗时完全不变
        if not self.enable_ocr_enhance or self._has_digit(primary):
            if self._debug_log_enabled(bool_debug):
                self.logger.debug(
                    f"[{ocr_area.name}] OCR 识别到 {len(primary)} 条文本")
            return primary

        # 增强候选阶梯：**仅在原图链路一个数字都没读出来**时启用（UI 微调 / 极小字体兜底）
        for level in _OCR_ENHANCE_LEVELS:
            try:
                enhanced = self._ocr_roi_once(
                    scene_img, ocr_area,
                    region=(self._ocr_expand_region(scene_img, ocr_area)
                            if level == "expand" else None),
                    preprocess=("" if level == "expand" else level))
            except Exception as e:
                # 单级失败不影响其它增强级，也不影响首级结果（任务继续执行）
                self.logger.warning(
                    f"[{ocr_area.name}] OCR 增强级[{level}]识别失败：{e}")
                continue
            if not self._has_digit(enhanced):
                continue
            merged = self._merge_ocr_results(primary, enhanced)
            if self._debug_log_enabled(bool_debug):
                self.logger.debug(
                    f"[{ocr_area.name}] OCR 增强级[{level}]读出数字，"
                    f"去重合并后 {len(merged)} 条")
            return merged

        # 增强级都没读出数字 → 回退首级结果（文本型元素的匹配行为保持不变）
        if self._debug_log_enabled(bool_debug):
            self.logger.debug(
                f"[{ocr_area.name}] OCR 增强级未读出数字，回退首级结果")
        return primary

    @staticmethod
    def _has_digit(results) -> bool:
        """识别结果中是否含阿拉伯数字（决定是否需要启用增强级）。"""
        return any(any(ch.isdigit() for ch in text)
                   for text, _box, _score in results)

    def _ocr_expand_region(self, scene_img, ocr_area: Element):
        """`expand` 增强级的裁剪区域：原 ROI 四周外扩（裁到画面内）。"""
        scene_h, scene_w = scene_img.shape[:2]
        x0 = max(ocr_area.roi_x - _OCR_ENHANCE_EXPAND_PX, 0)
        y0 = max(ocr_area.roi_y - _OCR_ENHANCE_EXPAND_PX, 0)
        x1 = min(ocr_area.roi_x + ocr_area.roi_width + _OCR_ENHANCE_EXPAND_PX,
                 scene_w)
        y1 = min(ocr_area.roi_y + ocr_area.roi_height + _OCR_ENHANCE_EXPAND_PX,
                 scene_h)
        return x0, y0, x1, y1

    def _ocr_roi_once(self, scene_img, ocr_area: Element,
                      region: Optional[Tuple[int, int, int, int]] = None,
                      preprocess: str = "") -> List:
        """执行"一级"OCR：裁剪（可按 region 覆盖）→ 预处理 → 预放大 → 识别 → 过滤 → 坐标还原。

        Args:
            scene_img(np.ndarray): 原图（BGR 截图）
            ocr_area(Element): OCR_AREA 元素（提供 ROI / ocr_min_score）
            region(Optional[Tuple[int, int, int, int]]): 覆盖裁剪区域
                (x_start, y_start, x_end, y_end)，用于增强候选（如 ROI 外扩）；None 用元素 ROI
            preprocess(str): 预处理方式，""=原图 / "otsu"=Otsu 二值化 / "clahe"=CLAHE

        Returns:
            List[Tuple[str, List[int], float]]：[(文本, [x1, y1, x2, y2], 置信度)]，坐标为原图
            坐标；ROI 非法、识别异常或无结果时返回 []
        """
        if region is None:
            x_start, y_start = ocr_area.roi_x, ocr_area.roi_y
            x_end = ocr_area.roi_x + ocr_area.roi_width
            y_end = ocr_area.roi_y + ocr_area.roi_height
        else:
            x_start, y_start, x_end, y_end = region
        scene_h, scene_w = scene_img.shape[:2]
        x_end = min(x_end, scene_w)
        y_end = min(y_end, scene_h)
        x_start = max(x_start, 0)
        y_start = max(y_start, 0)
        if x_end <= x_start or y_end <= y_start:
            self.logger.warning(f"[{ocr_area.name}] ROI 区域非法，跳过 OCR 识别")
            return []
        roi_img = scene_img[y_start:y_end, x_start:x_end]
        if roi_img is None or roi_img.size == 0:
            self.logger.warning(f"[{ocr_area.name}] ROI 裁剪为空，跳过 OCR 识别")
            return []
        # png 底图/截图可能带 alpha 通道（4 通道 BGRA），而 OCR 检测预处理
        # NormalizeImage 仅支持 3 通道（mean/std 为 1x1x3），4 通道会触发
        # numpy 广播错误（(H,W,4) - (1,1,3)）导致 OCR 识别失败，统一转 3 通道 BGR。
        if roi_img.ndim == 3 and roi_img.shape[2] == 4:
            roi_img = cv2.cvtColor(roi_img, cv2.COLOR_BGRA2BGR)
        # 单通道灰度输入（如灰度底图）统一转 3 通道，避免模型侧形状不匹配
        elif roi_img.ndim == 2:
            roi_img = cv2.cvtColor(roi_img, cv2.COLOR_GRAY2BGR)
        # 增强级预处理（原图级 preprocess="" 时不做事）
        if preprocess:
            roi_img = self._preprocess_roi(roi_img, preprocess)


        # 过小区域识别前放大：短边 < 128px 的 ROI 直接送模型时，det 内部 padding + 放大
        # 会导致文字模糊、检测不到文本（表现为"识别不到且极快返回"）。
        up_scale = 1.0
        roi_h, roi_w = roi_img.shape[:2]
        if min(roi_h, roi_w) < _OCR_UPSCALE_MIN_SHORT_SIDE:
            up_scale = min(
                _OCR_UPSCALE_TARGET_SIDE / float(min(roi_h, roi_w)),
                _OCR_UPSCALE_MAX_RATIO,
            )
            new_w = max(int(round(roi_w * up_scale)), 1)
            new_h = max(int(round(roi_h * up_scale)), 1)
            roi_img = cv2.resize(roi_img, (new_w, new_h), interpolation=cv2.INTER_CUBIC)

        # 内存归因（E 项）：记一次 OCR。这里记"实际送检尺寸"（含预放大），
        # 因为 ORT 的 arena 高水位由它决定；增强级（expand/otsu/clahe）另计。
        try:
            _runtime_stats.note_ocr(
                roi_img.shape[1], roi_img.shape[0],
                enhance=1 if (preprocess or region is not None) else 0)
        except Exception as e:
            self.logger.debug(f"[{ocr_area.name}] OCR 计数失败（忽略）: {e}")

        # F 项：优先走常驻子进程（杀进程即可把 OCR 的 300MB 真正还回去），
        # 子进程不可用时客户端内部自动回落进程内引擎；不要把它存到 self 上。
        ocr_engine = get_ocr_client()

        try:
            # 注意：OnnxOcr.ocr 第二个参数是裁剪框 box，而非阈值。
            # 此处 roi_img 已是裁剪后的区域，传 None 表示无需坐标偏移复原；
            # raw_json=True 获取结构化列表 [{"text", "score", "box"}, ...]。
            results = ocr_engine.ocr(
                roi_img, None, (scene_w, scene_h), raw_json=True) or []
        except Exception as e:
            self.logger.error(f"[{ocr_area.name}] OCR 识别失败：{e}")
            return []

        # 文本框坐标除以放大比例还原到 ROI 原坐标，再叠加 ROI 偏移得到原图坐标
        min_score = getattr(ocr_area, "ocr_min_score", 0.5)
        area_results = []
        for item in results:
            try:
                # 框格式遵循项目惯例：[[x1, y1], [x2, y2], [x3, y3], [x4, y4]]
                text = item.get("text", "")
                score = float(item.get("score", 0.0))
                box = list(item.get("box", []) or [])
            except Exception as e:
                # 单条结果结构异常不应打断整次识别（记 WARNING 后跳过该条）
                self.logger.warning(
                    f"[{ocr_area.name}] 跳过异常 OCR 结果项（{item!r}）：{e}")
                continue
            if score < min_score or not box:
                continue
            xs = [float(p[0]) / up_scale for p in box]
            ys = [float(p[1]) / up_scale for p in box]
            area_results.append((text, [
                x_start + int(min(xs)), y_start + int(min(ys)),
                x_start + int(max(xs)), y_start + int(max(ys))
            ], score))
        return area_results

    @staticmethod
    def _preprocess_roi(roi_img, mode: str):
        """增强级预处理：`otsu`=Otsu 二值化 / `clahe`=CLAHE 局部对比度增强。

        两者都把结果统一成 3 通道 BGR 再送模型（与推理侧输入约定一致）。

        实测依据（2026-09-15，秘境探险-匹配/剩余挑战券数量）：同一 ROI 下原图与 CLAHE
        都只读到 "过期"，Otsu 二值化可稳定读出数字 "9"(0.998)。
        """
        gray = (roi_img if roi_img.ndim == 2
                else cv2.cvtColor(roi_img, cv2.COLOR_BGR2GRAY))
        if mode == "otsu":
            _threshold, binary = cv2.threshold(
                gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
            return cv2.cvtColor(binary, cv2.COLOR_GRAY2BGR)
        if mode == "clahe":
            enhanced = cv2.createCLAHE(
                clipLimit=3.0, tileGridSize=(8, 8)).apply(gray)
            return cv2.cvtColor(enhanced, cv2.COLOR_GRAY2BGR)
        raise ValueError(f"未知的 OCR 预处理方式：{mode}")

    @staticmethod
    def _merge_ocr_results(primary, enhanced) -> List:
        """合并"原图级"与"增强级"识别结果（两者坐标同为原图量纲）。

        - 文本归一化（去空白）相同：保留置信度更高的条目；
        - 框重叠 IoU >= `_OCR_BOX_IOU_DEDUP` 但文本不同（实测如 "过期" / "天过期"）：
          保留高分条目，避免增强级噪声污染调用方的文本匹配；
        - 其余条目追加；最终按置信度降序返回（与 `ocr_recognize` 的排序语义一致）。
        """
        merged = list(primary)
        for text, box, score in enhanced:
            key = "".join(str(text).split())
            matched = False
            for index, (old_text, old_box, old_score) in enumerate(merged):
                same_text = key == "".join(str(old_text).split())
                if not same_text and _box_iou(box, old_box) < _OCR_BOX_IOU_DEDUP:
                    continue
                if score > old_score:
                    merged[index] = (text, box, score)
                matched = True
                break
            if not matched:
                merged.append((text, box, score))
        merged.sort(key=lambda item: item[2], reverse=True)
        return merged


    def _record_match_debug(self, ctx: _MatchContext, name: str, **fields) -> None:
        """合并记录元素匹配调试信息（替代原先 6 处重复的 try/except 写字典）。"""
        ctx.records.setdefault(name, {}).update(fields)

    def scene_match(self, scene_img, template: Scene, bool_debug: bool = True,
                    ctx: Optional[_MatchContext] = None) -> bool:
        """只对传入的场景做匹配（与 `scene()` 区分）。

        判定规则：场景的**全部**标志元素（`symbol=True`）都命中才算匹配成功，
        任一标志元素不命中立即短路返回 False。

        Args:
            scene_img(np.ndarray): 场景图像
            template(Scene): 待匹配场景
            bool_debug(bool): 是否回报日志
            ctx(_MatchContext): 内部传递的帧上下文（外部调用无需传）

        Returns:
            True = 命中；False = 未命中
        """
        ctx = self._ensure_ctx(ctx, bool_debug)
        result = []
        matched_elements_info = []
        for element in template.elements:
            if not element.symbol:
                continue
            # 2026-12-08：标志元素可能尚未上传图片（新建元素允许先建后选图）。
            # 没有 gray/mask 的标志元素永远无法命中：直接判定本场景不匹配，
            # 并在日志里点名，避免 AttributeError 打断整轮识别/拖垮调度器。
            if (element.type == ElementType.IMG
                    and getattr(element, "gray", None) is None):
                warn_key = (str(template.name), str(element.name))
                warned = getattr(self, "_missing_image_warned", None)
                if warned is None:
                    warned = self._missing_image_warned = set()
                if warn_key not in warned:
                    warned.add(warn_key)
                    self.logger.warning(
                        "场景[%s]的标志元素[%s]缺少图片（gray/mask 为空），"
                        "已跳过该场景匹配；请上传图片或取消「标志元素」",
                        template.name, element.name)
                return False
            with scoped(ctx, f"scene:{template.name}|element:{element.name}"):
                if element.type == ElementType.OCR_AREA:
                    # OCR 标志元素：识别 ROI 内文本，元素名作为子串出现即视为匹配
                    matches = self._ocr_element_match(scene_img, element, bool_debug)
                else:
                    matches = self.element_match(scene_img, element, bool_debug, ctx=ctx)
            if not matches:
                return False
            result.append(len(matches))
            matched_elements_info.append({
                "element_name": element.name,
                "match_count": len(matches),
                "boxes": matches,
                "debug": ctx.records.get(element.name),
            })

        if result and max(result) > 0:
            if ctx.debug:
                # 结构化详情始终保留（调试/采集模式的数据入口，供上层/脚本读取）；
                # 只有"过程日志开关"打开时才真正刷这条日志
                ctx.success_details = {
                    "scene": template.name,
                    "elements": matched_elements_info,
                }
                if self.enable_debug_log:
                    self.logger.info(f"匹配成功: {template.name}")
            return True
        # 场景没有任何标志元素（`result` 为空）→ 视为不匹配（与旧实现一致）
        return False

    def _ocr_element_match(self, scene_img, element: Element,
                           bool_debug: bool = False) -> List:
        """OCR 标志元素匹配：ROI 内任一识别文本包含元素名即命中。

        匹配机制与其他类型标志元素一致（全部标志元素都要命中场景才算命中）：
        - 命中返回对应文本框列表（`[x1, y1, x2, y2]`，原图坐标）；
        - 无命中返回 []（等价于模板匹配失败，场景整体不匹配）。

        Args:
            scene_img(np.ndarray): 场景图像
            element(Element): OCR_AREA 类型的标志元素
            bool_debug(bool): 是否回报日志

        Returns:
            List[List[int]]: 命中的文本框列表
        """
        results = self.area_ocr(scene_img, element, bool_debug)
        return [box for text, box, _score in results if element.name in text]

    def element_match(self, scene_img, template: Element, bool_debug: bool = True,
                      ctx: Optional[_MatchContext] = None) -> List:
        """按元素的匹配方式分派匹配（TEMPLATE / SIFT）。

        Args:
            scene_img(np.ndarray): 场景图像
            template(Element): 模板元素
            bool_debug(bool): 是否回报日志
            ctx(_MatchContext): 内部传递的帧上下文（外部调用无需传）

        Returns:
            List[Tuple[int, int, int, int]]：命中的框坐标列表（x1, y1, x2, y2）
        """
        ctx = self._ensure_ctx(ctx, bool_debug)
        if getattr(template, "gray", None) is None:
            self.logger.warning(
                "元素[%s]缺少图片（gray/mask 为空），匹配返回未命中",
                getattr(template, "name", ""))
            return []
        if template.match_type == MatchType.SIFT:
            return self.sift_match(template, scene_img, ctx=ctx)
        return self.template_match(template, scene_img, bool_debug, ctx=ctx)

    def collect_element_match(self, scene_img, element: Element,
                              bool_debug: bool = False) -> Tuple[List, dict]:
        """单次元素匹配 + 汇总指标（供上层把一次查找报成"一条总述"）。

        与 `element_match` 的差别：使用**采集模式**帧上下文——不输出过程日志，
        但未命中时也把"最大响应值"记进指标（`template_match` 只在调试/采集模式才付
        这一次全图扫描的代价），使上层能报出"离阈值差多少"，而不是只说"没找到"。

        Args:
            scene_img: 场景图像（BGR）
            element(Element): 模板元素
            bool_debug(bool): 是否回报日志（默认 False，不影响指标采集）

        Returns:
            ``(matches, metrics)``：``matches`` 同 `element_match` 返回值；
            ``metrics`` 形如 ``{"method": "TEMPLATE", "max_val": 0.83,
            "threshold": 0.8, "match_count": 1, "hit": True}``
            （SIFT 元素为 ``num_template_features`` / ``good_matches`` 等）
        """
        ctx = self._make_ctx(bool_debug, collect=True)
        self._bind_context(ctx)
        try:
            matches = self.element_match(scene_img, element, bool_debug, ctx=ctx)
            metrics = dict(ctx.records.get(element.name) or {})
        finally:
            ctx.gray = None      # 与 scene() 一致：用完立即释放整帧灰度缓存
        metrics["match_count"] = len(matches)
        metrics["hit"] = bool(matches)
        return matches, metrics

    def sift_match(self, template: Element, scene_img, ratio: float = 0.75,
                   ctx: Optional[_MatchContext] = None) -> List:
        """SIFT 特征匹配（ROI 限定）。

        Args:
            template(Element): 模板元素（`match_type == MatchType.SIFT`）
            scene_img(np.ndarray): 场景图像
            ratio(float): Lowe's ratio 测试阈值
            ctx(_MatchContext): 内部传递的帧上下文

        Returns:
            List[Tuple[int, int, int, int]]：命中的外接矩形（0 或 1 个）
        """
        ctx = self._ensure_ctx(ctx, False)
        template_gray = getattr(template, "gray", None)
        if template_gray is None:
            self.logger.warning(
                "SIFT 元素[%s]缺少图片（gray/mask 为空），匹配返回未命中",
                getattr(template, "name", ""))
            return []
        min_match_ratio = template.threshold
        scene_gray = self._scene_gray(ctx, scene_img)

        x, y, w_roi, h_roi = template.roi_x, template.roi_y, template.roi_width, template.roi_height
        scene_gray_roi = scene_gray[y:y + h_roi, x:x + w_roi]

        h, w = template_gray.shape[:2]  # 模板尺寸
        sift = cv2.SIFT_create()

        # 检测特征点并计算描述符
        start_time = time.perf_counter()
        kp1, des1 = sift.detectAndCompute(template_gray, None)      # 模板特征
        kp2, des2 = sift.detectAndCompute(scene_gray_roi, None)     # 场景特征（ROI 内）
        feature_time = time.perf_counter() - start_time

        # 最小匹配点数 = 模板特征数 × 比例（至少 4 个，单应性矩阵最低要求）
        num_template_features = len(kp1)
        min_good_matches = max(4, int(num_template_features * min_match_ratio))
        if self.enable_debug_log:
            self.logger.debug(
                f"[{template.name}] 模板特征数: {num_template_features}, "
                f"所需最小匹配: {min_good_matches}（特征提取 {feature_time * 1000:.1f}ms）"
            )
        self._record_match_debug(
            ctx, template.name,
            method="SIFT",
            num_template_features=int(num_template_features),
            min_good_matches=int(min_good_matches),
        )

        # 特征点/描述符不足 → 直接判不匹配
        if des1 is None or des2 is None or len(kp1) < 4 or len(kp2) < 4:
            if self.enable_debug_log:
                self.logger.debug(
                    f"[{template.name}] 特征点不足: 模板={len(kp1) if kp1 else 0}, "
                    f"场景={len(kp2) if kp2 else 0}"
                )
            self._record_match_debug(
                ctx, template.name,
                kp_template=len(kp1) if kp1 else 0,
                kp_scene=len(kp2) if kp2 else 0,
            )
            return []

        # FLANN 快速匹配 + Lowe's ratio 过滤误匹配
        start_time = time.perf_counter()
        flann = cv2.FlannBasedMatcher(dict(algorithm=1, trees=5), dict(checks=70))
        matches = flann.knnMatch(des1, des2, k=2)   # 每个特征的两个最佳匹配
        match_time = time.perf_counter() - start_time

        good_matches = [m for m, n in matches if m.distance < ratio * n.distance]
        if self.enable_debug_log:
            self.logger.debug(
                f"[{template.name}] 有效匹配点数：{len(good_matches)}（匹配 {match_time * 1000:.1f}ms）")
        self._record_match_debug(
            ctx, template.name,
            kp_template=len(kp1),
            kp_scene=len(kp2),
            good_matches=len(good_matches),
        )

        if len(good_matches) < min_good_matches:
            return []

        # 提取匹配点坐标并求单应性矩阵（RANSAC 过滤异常值）
        src_pts = np.float32([kp1[m.queryIdx].pt for m in good_matches]).reshape(-1, 1, 2)
        dst_pts = np.float32([kp2[m.trainIdx].pt for m in good_matches]).reshape(-1, 1, 2)
        H, _mask = cv2.findHomography(src_pts, dst_pts, cv2.RANSAC, 5.0)

        if H is None:
            self.logger.debug(f"[{template.name}] 无法计算单应性矩阵")
            self._record_match_debug(ctx, template.name, H=None)
            return []

        # 模板四角映射到场景图，再叠加 ROI 偏移还原成原图坐标
        pts = np.float32([[0, 0], [0, h - 1], [w - 1, h - 1], [w - 1, 0]]).reshape(-1, 1, 2)
        dst = cv2.perspectiveTransform(pts, H)
        for point in dst:
            point[0][0] += x
            point[0][1] += y

        corners_2d = [point[0] for point in dst]      # [(x1,y1), (x2,y2), (x3,y3), (x4,y4)]
        x_coords = [p[0] for p in corners_2d]
        y_coords = [p[1] for p in corners_2d]
        location = (int(min(x_coords)), int(min(y_coords)),
                    int(max(x_coords)), int(max(y_coords)))
        self._record_match_debug(ctx, template.name, location=location)
        return [location]

    def _template_match_raw(self, template: Element, scene_img,
                            ctx: Optional[_MatchContext] = None):
        """执行一次原始模板匹配（不筛阈值、不做 NMS），供命中/指标/热力图共用。

        返回 ``(result, info)``：
        * ``result``：`cv2.matchTemplate` 的响应矩阵（错误/ROI 非法时为 None）；
        * ``info``：ROI（越界收敛后的绝对坐标）、阈值、模板 gray/mask/尺寸、
          模板原始 x/y（命中框换算用）。

        说明：掩码匹配会在边缘/平坦区产生 NaN/±Inf，调用方必须自行用
        ``np.isfinite`` 过滤（与 ``template_match`` 原逻辑一致）。
        """
        ctx = self._ensure_ctx(ctx, False)
        # 2026-12-08：新建元素允许"先建 IMG 元素、稍后再选图片"，此时元素没有
        # gray/mask（SceneGraph 只在有 bgra 时预处理）。识别/热力图必须把这种
        # 元素当作"无法匹配"处理，而不是抛 AttributeError 把整个调度器打挂。
        template_img = getattr(template, "gray", None)
        mask = getattr(template, "mask", None)
        threshold = float(getattr(template, "threshold", 0.0) or 0.0)
        if template_img is None:
            return None, {
                "roi": (0, 0, 0, 0), "roi_width": 0, "roi_height": 0,
                "threshold": threshold, "template_img": None,
                "template_size": (0, 0), "x": 0, "y": 0,
                "error": "元素缺少图片（gray/mask 为空），无法执行模板匹配",
            }

        # 取本帧灰度图（按帧缓存：同一帧内所有元素共用一次转换）
        scene_gray = self._scene_gray(ctx, scene_img)
        scene_h, scene_w = scene_gray.shape

        # ROI 裁剪（越界收敛，保证框合法）
        x, y = template.roi_x, template.roi_y
        roi_w, roi_h = template.roi_width, template.roi_height
        x_end = min(x + roi_w, scene_w)
        y_end = min(y + roi_h, scene_h)
        x_start = max(x, 0)
        y_start = max(y, 0)
        tmpl_h, tmpl_w = template_img.shape[:2]
        info = {
            "roi": (x_start, y_start, x_end, y_end),
            "roi_width": max(0, x_end - x_start),
            "roi_height": max(0, y_end - y_start),
            "threshold": threshold,
            "template_img": template_img,
            "template_size": (tmpl_w, tmpl_h),
            "x": x,
            "y": y,
        }
        if info["roi_width"] <= 0 or info["roi_height"] <= 0:
            return None, info
        scene_gray_roi = scene_gray[y_start:y_end, x_start:x_end]
        if scene_gray_roi.shape[0] < tmpl_h or scene_gray_roi.shape[1] < tmpl_w:
            return None, info

        try:
            result = cv2.matchTemplate(
                image=scene_gray_roi,
                templ=template_img,
                method=cv2.TM_CCOEFF_NORMED,
                mask=mask,
            )
        except cv2.error as e:
            self.logger.error(f"[{template.name}] 模板匹配执行错误：{e}")
            return None, info
        return result, info

    @staticmethod
    def _max_finite_response(result) -> Tuple[float, Tuple[int, int]]:
        """响应矩阵的最大有限值及其位置（无有限值返回 (-1.0, (0, 0))）。"""
        finite = np.isfinite(result)
        if not finite.any():
            return -1.0, (0, 0)
        masked = np.where(finite, result, -np.inf)
        index = int(np.argmax(masked))
        row, col = np.unravel_index(index, result.shape)
        return float(masked[row, col]), (int(col), int(row))

    def template_match_metrics(self, template: Element, scene_img) -> dict:
        """单次模板匹配的结构化指标（不筛阈值），用于失败原因/阈值调整。

        返回字段：``method / max_val / threshold / hit / roi / template_size /
        best_box``；匹配无法执行时 ``error`` 非空。
        """
        result, info = self._template_match_raw(template, scene_img)
        roi = info.get("roi") or (0, 0, 0, 0)
        threshold = float(info.get("threshold", 0.0))
        tmpl_w, tmpl_h = info.get("template_size", (0, 0))
        metrics = {
            "method": "TEMPLATE",
            "max_val": -1.0,
            "threshold": threshold,
            "hit": False,
            "roi": [int(roi[0]), int(roi[1]), int(roi[2] - roi[0]), int(roi[3] - roi[1])],
            "template_size": [int(tmpl_w), int(tmpl_h)],
            "best_box": None,
        }
        if result is None:
            metrics["error"] = str(
                info.get("error")
                or "模板匹配无法执行（ROI 越界/模板大于 ROI/图像解码失败）")
            return metrics
        max_val, (dx, dy) = self._max_finite_response(result)
        x = int(info.get("x", roi[0]))
        y = int(info.get("y", roi[1]))
        metrics.update({
            "max_val": round(float(max_val), 4),
            "hit": bool(max_val >= threshold),
            "best_box": [x + dx, y + dy, x + dx + tmpl_w, y + dy + tmpl_h],
        })
        return metrics

    def template_match_heatmap(self, template: Element, scene_img,
                               max_width: int = 1000) -> Tuple[Optional[bytes], dict]:
        """生成"模板匹配失败"热力图（PNG bytes）+ 指标。

        热力图 = ROI 原图（灰度转 BGR）叠加 JET 响应图（alpha 0.55），并画出最高
        响应框；颜色越暖相似度越高，方便在底图上定位问题/调整阈值。
        返回 ``(png_bytes, metrics)``；无法生成时 ``png_bytes=None``。
        """
        result, info = self._template_match_raw(template, scene_img)
        metrics = self.template_match_metrics(template, scene_img)
        if result is None:
            return None, metrics
        roi = info.get("roi") or (0, 0, 0, 0)
        x_start, y_start, x_end, y_end = roi
        if x_end <= x_start or y_end <= y_start:
            return None, metrics

        safe = np.where(np.isfinite(result), result, -1.0)
        normalized = np.clip(safe, 0.0, 1.0)
        color_map = cv2.applyColorMap(np.uint8(normalized * 255.0), cv2.COLORMAP_JET)
        color_map = cv2.resize(
            color_map,
            (max(1, x_end - x_start), max(1, y_end - y_start)),
            interpolation=cv2.INTER_LINEAR,
        )

        scene_gray = self._scene_gray(self._make_ctx(False), scene_img)
        roi_gray = scene_gray[y_start:y_end, x_start:x_end]
        roi_bgr = cv2.cvtColor(roi_gray, cv2.COLOR_GRAY2BGR)
        overlay = cv2.addWeighted(roi_bgr, 0.45, color_map, 0.55, 0.0)

        best_box = metrics.get("best_box")
        if best_box:
            bx1, by1, bx2, by2 = [int(v) for v in best_box]
            local_box = (bx1 - x_start, by1 - y_start, bx2 - x_start, by2 - y_start)
            color = (0, 200, 0) if metrics.get("hit") else (0, 0, 255)
            cv2.rectangle(overlay, local_box[:2], local_box[2:], color, 2)

        if max_width and overlay.shape[1] > max_width:
            ratio = max_width / float(overlay.shape[1])
            overlay = cv2.resize(
                overlay,
                (max_width, max(1, int(round(overlay.shape[0] * ratio)))),
                interpolation=cv2.INTER_AREA,
            )
        ok, encoded = cv2.imencode(".png", overlay)
        if not ok:
            return None, metrics
        return encoded.tobytes(), metrics

    def scene_failure_details(self, scene: Scene, scene_img) -> dict:
        """场景识别失败时，逐个标志元素给出"差多少"的指标（供编辑器展示）。

        只对 ``symbol=True`` 的元素计算；IMG/TEMPLATE 额外给出 ``heatmap_available``
        （热力图由独立接口按需生成），SIFT/OCR 标志元素只报指标/原因。
        """
        symbols: List[dict] = []
        for element in getattr(scene, "elements", []) or []:
            if not getattr(element, "symbol", False):
                continue
            entry = {
                "element_id": str(getattr(element, "id", "") or ""),
                "name": str(getattr(element, "name", "") or ""),
                "type": int(getattr(element, "type", ElementType.IMG)),
                "match_type": int(getattr(element, "match_type", MatchType.TEMPLATE)),
                "heatmap_available": False,
                "hit": False,
                "max_score": None,
                "threshold": None,
                "roi": None,
                "best_box": None,
                "match_count": 0,
                "reason": "",
            }
            try:
                element_type = int(getattr(element, "type", ElementType.IMG))
                match_type = int(getattr(element, "match_type", MatchType.TEMPLATE))
                if element_type == int(ElementType.OCR_AREA):
                    matches = self._ocr_element_match(scene_img, element, False)
                    entry.update({
                        "hit": bool(matches),
                        "match_count": len(matches),
                        "reason": "OCR 标志元素无模板匹配热力图",
                    })
                elif match_type == int(MatchType.SIFT):
                    matches = self.element_match(scene_img, element, False)
                    entry.update({
                        "hit": bool(matches),
                        "match_count": len(matches),
                        "threshold": float(getattr(element, "threshold", 0.0) or 0.0),
                        "reason": ("" if getattr(element, "gray", None) is not None
                                   else "元素缺少图片（gray/mask 为空）"),
                    })
                elif getattr(element, "gray", None) is None:
                    entry.update({
                        "heatmap_available": False,
                        "reason": "元素缺少图片（gray/mask 为空），无法匹配/生成热力图",
                    })
                else:
                    metrics = self.template_match_metrics(element, scene_img)
                    entry.update({
                        "heatmap_available": True,
                        "hit": bool(metrics.get("hit")),
                        "max_score": metrics.get("max_val"),
                        "threshold": metrics.get("threshold"),
                        "roi": metrics.get("roi"),
                        "best_box": metrics.get("best_box"),
                        "match_count": 1 if metrics.get("hit") else 0,
                        "reason": metrics.get("error") or "",
                    })
            except Exception as e:  # noqa: BLE001 - 单个元素失败不应拖垮整个诊断
                self.logger.warning("场景失败诊断元素 %s 出错：%s",
                                    getattr(element, "name", ""), e)
                entry["reason"] = f"诊断失败：{e}"
            symbols.append(entry)

        if not symbols:
            reason = "no_symbol"
        elif any(not item.get("hit") for item in symbols):
            reason = "template_below_threshold"
        else:
            reason = "recognized_other"
        return {"reason": reason, "symbols": symbols}

    def template_match(self, template: Element, scene_img, bool_debug: bool = True,
                       ctx: Optional[_MatchContext] = None) -> List:
        """模板匹配（TM_CCOEFF_NORMED + 掩码，忽略模板透明像素），支持多目标 + NMS 去重。

        Args:
            template(Element): 模板元素
            scene_img(np.ndarray): 场景图像（BGR）
            bool_debug(bool): 是否回报日志
            ctx(_MatchContext): 内部传递的帧上下文（外部调用无需传）

        Returns:
            List[Tuple[int, int, int, int]]：去重后的命中框（x1, y1, x2, y2）
        """
        ctx = self._ensure_ctx(ctx, bool_debug)
        result, info = self._template_match_raw(template, scene_img, ctx)
        if result is None:
            return []
        template_img = info["template_img"]
        threshold = info["threshold"]
        x_start, y_start, x_end, y_end = info["roi"]
        x, y = info["x"], info["y"]

        # 4. 一次筛出候选：掩码匹配在边缘/平坦区会产生 NaN/±Inf，用 isfinite 与阈值一并排除
        #    （省掉 nan_to_num 的整块拷贝，也不再单独跑一次 minMaxLoc 全图扫描）
        finite = np.isfinite(result)
        locations = np.where(finite & (result >= threshold))
        if locations[0].size == 0:
            # 未命中：仅调试/采集模式再取一次最大响应，便于排查"离阈值差多少"
            #（生产路径不付这次全图扫描的代价，也不留调试记录）
            if ctx.debug or ctx.collect:
                finite_values = result[finite]
                self._record_match_debug(
                    ctx, template.name,
                    method="TEMPLATE",
                    max_val=float(finite_values.max()) if finite_values.size else -1.0,
                    roi=(x_start, y_start, x_end, y_end),
                    threshold=float(threshold),
                )
            return []

        # 5. 按置信度降序排序（命中框 = ROI 内坐标 + ROI 偏移）
        confidences = result[locations[0], locations[1]]
        tmpl_h, tmpl_w = template_img.shape[:2]
        matches_with_conf = [
            (float(conf), int(x + dx), int(y + dy), int(x + dx + tmpl_w), int(y + dy + tmpl_h))
            for dx, dy, conf in zip(locations[1], locations[0], confidences)
        ]
        matches_with_conf.sort(reverse=True, key=lambda item: item[0])

        if self._debug_log_enabled(bool_debug):
            self.logger.debug(f"[{template.name}] 匹配结果统计：最大值={matches_with_conf[0][0]:.2f}")
        self._record_match_debug(
            ctx, template.name,
            method="TEMPLATE",
            max_val=matches_with_conf[0][0],
            roi=(x_start, y_start, x_end, y_end),
            threshold=float(threshold),
        )

        sorted_matches = [(x1, y1, x2, y2) for (_conf, x1, y1, x2, y2) in matches_with_conf]
        sorted_confidences = [conf for (conf, *_rest) in matches_with_conf]

        # 6. NMS 去重（保留置信度更高的框）
        keep_boxes = self._non_max_suppression(
            sorted_matches, iou_threshold=0.3, confidences=sorted_confidences)
        conf_map = dict(zip(sorted_matches, sorted_confidences))
        self._record_match_debug(
            ctx, template.name,
            kept_boxes=keep_boxes,
            kept_confidences=[conf_map.get(box) for box in keep_boxes],
            sorted_matches_len=len(sorted_matches),
        )
        return keep_boxes

    # ============================================================= 工具方法

    @staticmethod
    def _non_max_suppression(boxes: List[Tuple[int, int, int, int]],
                             iou_threshold: float = 0.3,
                             confidences: Optional[List[float]] = None) -> List[Tuple[int, int, int, int]]:
        """去除重叠度高的重复检测框（按置信度优先保留）。

        Args:
            boxes: 检测框列表 [(x1, y1, x2, y2), ...]
            iou_threshold: IOU 阈值（> 该值的框视为重复）
            confidences: 与 boxes 一一对应的置信度；缺省时按 y2 排序

        Returns:
            去重后的框列表
        """
        if not boxes:
            return []

        boxes_np = np.array(boxes, dtype=np.float32)
        x1, y1, x2, y2 = boxes_np[:, 0], boxes_np[:, 1], boxes_np[:, 2], boxes_np[:, 3]
        area = (x2 - x1 + 1) * (y2 - y1 + 1)

        # 关键：按置信度降序排序（无置信度时兼容旧逻辑，按 y2 升序取反）
        if confidences is not None:
            indices = np.argsort(np.array(confidences))[::-1]
        else:
            indices = np.argsort(y2)

        keep = []
        while indices.size > 0:
            idx = indices[0]              # 当前置信度最高的框
            keep.append(boxes[idx])
            indices = indices[1:]         # 移除当前框，处理剩余框

            xx1, yy1 = np.maximum(x1[idx], x1[indices]), np.maximum(y1[idx], y1[indices])
            xx2, yy2 = np.minimum(x2[idx], x2[indices]), np.minimum(y2[idx], y2[indices])
            w, h = np.maximum(0, xx2 - xx1 + 1), np.maximum(0, yy2 - yy1 + 1)
            overlap = (w * h) / (area[idx] + area[indices] - w * h)
            indices = indices[overlap <= iou_threshold]   # 只保留 IOU 小于阈值的框
        return keep

    def _rgb_average(self, img, mask=None):
        """计算图像在掩码有效区域内的 RGB 平均颜色。

        Args:
            img: BGR(A) 图像
            mask: 外部掩码（可选）；缺省时用 alpha 通道，无 alpha 则整图

        Returns:
            (r, g, b) 平均颜色元组；出错返回 None
        """
        try:
            channels = cv2.split(img)
            b, g, r = channels[0:3]      # OpenCV 默认 BGR(A)

            if mask is not None:
                final_mask = mask
            elif img.shape[2] == 4:
                _, final_mask = cv2.threshold(channels[3], 1, 255, cv2.THRESH_BINARY)
            else:
                final_mask = np.ones_like(b) * 255

            if final_mask.ndim > 2:      # 掩码必须是二值单通道
                final_mask = cv2.cvtColor(final_mask, cv2.COLOR_BGR2GRAY)

            masked_pixels = final_mask > 0
            return (int(np.mean(r[masked_pixels])),
                    int(np.mean(g[masked_pixels])),
                    int(np.mean(b[masked_pixels])))
        except Exception as e:
            self.logger.error(f"计算平均颜色时出错: {str(e)}")
            return None


if __name__ == "__main__":
    import sys

    logger = setup_logging()
    graph = SceneGraph(ResourceDBManager())

    # 图片目录路径（基于项目根目录，兼容中文路径）
    image_dir = get_real_path("test_scene")
    image_extensions = ('.jpg', '.jpeg', '.png', '.bmp', '.gif')
    image_files = [
        f for f in os.listdir(image_dir)
        if os.path.isfile(os.path.join(image_dir, f))
        and os.path.splitext(f)[1].lower() in image_extensions
    ]
    # 用法：
    #   python -m backend.core.legacy.Recognizer                       全量跑 test_scene
    #   python -m backend.core.legacy.Recognizer "场景A.png" "场景B.png"  只跑指定图片
    #   追加 --compare                                                  同时跑"裁剪模式"并对比一致性/耗时
    argv = sys.argv[1:]
    compare = "--compare" in argv
    names = [a for a in argv if not a.startswith("--")]
    if names:
        image_files = [a for a in names if a in image_files]

    # 全量模式：每张图新建识别器（无 hint、无历史）→ 与优化前的行为完全一致
    # 裁剪模式：复用同一识别器（内部保留上一帧命中场景作为 hint），模拟任务循环
    live_recognizer = Recognizer(graph)

    ok_count = mismatch_count = error_count = 0
    total_full = total_live = 0.0
    for img_file in sorted(image_files):
        scene_name = os.path.splitext(img_file)[0]
        img = cv_imread(os.path.join(image_dir, img_file))
        if img is None:
            error_count += 1
            print(f"[ERR] 无法读取图片: {img_file}", flush=True)
            continue

        try:
            start = time.perf_counter()
            full = Recognizer(graph).scene(img, False)
            full_time = time.perf_counter() - start
            full_name = full.name if isinstance(full, Scene) else full
            total_full += full_time

            live_name, live_time = full_name, 0.0
            if compare:
                start = time.perf_counter()
                live = live_recognizer.scene(img, False)
                live_time = time.perf_counter() - start
                live_name = live.name if isinstance(live, Scene) else live
                total_live += live_time
        except Exception as e:
            error_count += 1
            print(f"[ERR] 出错 - 图片: {img_file} | 错误: {str(e)}", flush=True)
            continue

        if live_name != scene_name:
            mismatch_count += 1
            print(
                f"[FAIL] 不一致 - 图片: {img_file} | 预期: {scene_name} | "
                f"实际: {live_name} | 全量: {full_name}({full_time:.2f}s) | "
                f"裁剪: {live_time:.2f}s", flush=True)
        elif compare and live_name != full_name:
            mismatch_count += 1
            print(
                f"[FAIL] 裁剪与全量结果不一致 - 图片: {img_file} | "
                f"全量: {full_name} | 裁剪: {live_name}", flush=True)
        else:
            ok_count += 1
            print(
                f"[OK] 一致 - 图片: {img_file} | 全量: {full_time:.2f}s"
                + (f" | 裁剪: {live_time:.2f}s" if compare else ""), flush=True)

    print("=" * 60)
    print(f"验证完成: 共 {len(image_files)} 张 | 一致 {ok_count} | "
          f"不一致 {mismatch_count} | 出错 {error_count}")
    print(f"全量耗时: {total_full:.2f}秒"
          + (f" | 裁剪耗时: {total_live:.2f}秒" if compare else ""))
    if compare:
        print(f"索引统计: {get_scene_index(graph).stats()}")

