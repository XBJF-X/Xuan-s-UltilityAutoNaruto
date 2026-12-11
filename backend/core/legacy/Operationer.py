import contextlib
import logging
import random as _random  # 方法参数名 random 会遮蔽同名模块，故用别名导入
import threading
import time
from typing import Any, List

from backend.tools.resource_model import Scene, Element
from backend.core.legacy.Clicker import Clicker
from backend.core.legacy.Config import Config
from backend.core.legacy.Device import Device
from backend.core.legacy.Enums import ElementType
from backend.core.legacy.Exceptions import (
    ElementNotDefinedError,
    Stop,
)
from backend.core.legacy.OcrText import OcrResultList, OcrText
from backend.core.legacy.Recognizer import Recognizer
from backend.core.legacy.Scene.SceneGraph import SceneGraph

# 模块级日志器：类外（如 _SearchMetrics）也要留痕时使用
_logger = logging.getLogger("Operationer")

# 一次查找最多展示几个匹配值（超出折叠为计数，避免长重试把日志行拉长）
_MAX_LOGGED_MATCH_VALUES = 8


def _format_match_values(values: List[float]) -> str:
    """把一次查找的各次匹配值格式化为 ``[0.62, 0.71, 0.83]``（超出上限折叠）。"""
    if not values:
        return "无"
    shown = [f"{value:.2f}" for value in values[:_MAX_LOGGED_MATCH_VALUES]]
    if len(values) > _MAX_LOGGED_MATCH_VALUES:
        shown.append(f"…共{len(values)}次")
    return "[" + ", ".join(shown) + "]"


def _format_ocr_texts(texts: List[tuple]) -> str:
    """把 OCR 识别结果格式化为 ``['12'(0.98), '挑战券'(0.96)]``。"""
    if not texts:
        return "[]"
    return "[" + ", ".join(f"'{text}'({score:.2f})" for text, score in texts) + "]"


class _SearchMetrics:
    """一次元素查找的过程汇总（匹配值 / OCR 文本），用于输出"一条总述"日志。

    每次查找（`detect_element` / `click_and_wait` 的整轮重试）只输出一条 **DEBUG**：

    - 图片元素：收集每次尝试的**最高匹配值**（未命中也有值 → 能看出"离阈值差多少"）；
    - OCR 区域：保留最近一次识别到的**文本列表**（文本 + 置信度）。

    取代原先"逐次尝试各一条 DEBUG、命中时又什么都不说"的散乱记录：
    查找失败时用户/开发者能直接从一条日志里判断是阈值、ROI 还是确实没出现。
    """

    def __init__(self, element: Element):
        self.element = element
        self.kind = ("OCR" if element.type == ElementType.OCR_AREA
                     else "坐标" if element.type == ElementType.COORDINATE else "图片")
        self.attempts = 0
        self.values: List[float] = []
        self.threshold: float | None = None
        self.method: str | None = None
        self.texts: List[tuple] = []
        self.match_text = ""

    def note_attempt(self, metrics: dict | None = None) -> None:
        """记录一次图片匹配尝试（`Recognizer.collect_element_match` 的指标）。"""
        self.attempts += 1
        if not metrics:
            return
        if metrics.get("method"):
            self.method = metrics["method"]
        if metrics.get("threshold") is not None:
            self.threshold = float(metrics["threshold"])
        if metrics.get("max_val") is not None:
            self.values.append(float(metrics["max_val"]))

    def note_ocr(self, results) -> None:
        """记录一次 OCR 识别尝试（`OcrText` 列表）。"""
        self.attempts += 1
        try:
            # 结果项可能不完整（None / 非 OcrText），逐项安全取值，避免汇总日志把任务打断
            self.texts = [
                (getattr(r, "text", "") or "",
                 float(getattr(r, "score", 0.0) or 0.0))
                for r in (results or [])
            ]
        except Exception as e:
            # 汇总日志属"尽力而为"：取值失败只退化为不显示文本列表，不影响识别结果
            _logger.debug("汇总 OCR 文本列表失败：%s", e)
            self.texts = []

    def describe(self, hit: bool) -> str:
        """一条总述：元素 / 尝试次数 / 匹配值（或 OCR 文本）/ 阈值 / 结果。"""
        parts = [f"查找[{self.element.name}]", f"类型={self.kind}",
                 f"尝试={self.attempts}次"]
        if self.kind == "OCR":
            parts.append(f"识别文本={_format_ocr_texts(self.texts)}")
            parts.append(f"匹配文本='{self.match_text}'")
        else:
            best = f"{max(self.values):.2f}" if self.values else "-"
            parts.append(f"最高匹配值={best}")
            parts.append(f"匹配值={_format_match_values(self.values)}")
            if self.threshold is not None:
                parts.append(f"阈值={self.threshold:.2f}")
            if self.method:
                parts.append(f"方式={self.method}")
        parts.append(f"结果={'命中' if hit else '未命中'}")
        return " | ".join(parts)


class Operationer:
    current_scene: Scene | None = None
    next_scene: str | None = None
    # 分享跳转常见的第三方应用包名（QQ / 微信），用于分享流程结束后清理后台
    SHARE_APP_PACKAGES = ("com.tencent.mobileqq", "com.tencent.mm")
    # 任务参数名：分享结束后是否关闭 QQ/微信后台（BOOL，参数缺失时视为开启）
    SHARE_APP_STOP_PARAM = "分享后关闭QQ微信后台"

    def __init__(self, task_name: str, config: Config, device: Device,
                 scene_graph: SceneGraph, screen_save_func: Any,
                 parent_logger):
        self.stop_event = threading.Event()
        self.task_name = task_name
        self.config = config
        self.device = device
        self.scene_graph = scene_graph
        self.screen_save_func = screen_save_func
        self.logger = parent_logger.getChild(self.__class__.__name__)
        self.recognizer = Recognizer(scene_graph, self.logger)
        self.clicker = Clicker(self, parent_logger=self.logger)
        # 连续点击日志去重（批次 C2：显式字段，不再 __dict__ 动态写入）
        self._last_click_key = None

    def _should_stop(self):
        """检查是否收到停止请求"""
        return self.stop_event.is_set()

    def stop(self):
        """
        停止当前正在执行的任务
        """
        self.logger.info(f"正在停止任务: {self.task_name}")
        # 设置停止标志
        self.stop_event.set()

    @contextlib.contextmanager
    def ignoring_stop(self):
        """临时忽略停止标志（**仅用于告警救援**这类"停止之外"的设备操作）。

        背景：卡死处理的旧实现先 ``stop_task``（置 stop_event）再调用
        ``search_and_click`` 做脱困点击，而 ``_search_loop`` / ``swipe_and_wait``
        首轮就会 ``raise Stop``（`Operationer.py` 的停止检查），救援必然失败并留下
        一条 ERROR traceback。

        救援期间用本上下文临时清掉停止标志，退出时**原样恢复**（原本已置位就重新
        置位），因此任务的停止语义不变——只是让脱困动作真正有机会执行。
        """
        was_set = self.stop_event.is_set()
        self.stop_event.clear()
        try:
            yield
        finally:
            if was_set:
                self.stop_event.set()

    def get_element(self, element_name, scene_name: str | None = None):
        if scene_name:
            return self.scene_graph.get_element(scene_name, element_name)
        if self.current_scene is None:
            raise ElementNotDefinedError(
                f"当前场景未设置，无法获取元素 [{element_name}]")
        return self.scene_graph.get_element(self.current_scene.name,
                                            element_name)

    def get_scene(self, scene_name):
        return self.scene_graph.get_scene(scene_name)

    def detect_element(self, element, match_text='', full_match=False, **kwargs):
        """
        检测并等待一段时间

        Args:
            element(str|Element): 元素（元素名或 Element 对象）
            match_text(str): OCR 匹配文本，为空时默认用 element.name
            full_match(bool): OCR 是否全字匹配（去首尾空白后完全相等），默认 False 为子串包含；
                仅对 OCR_AREA 元素生效
            **kwargs: 可选参数：
            - wait_time: 检测到之后的等待时间
            - max_time: 最大尝试时间，默认为2.0
            - max_attempts: 最大尝试次数，如果定义则优先，不定义则按最大时间
            - stable_duration：画面需要保持稳定多长时间
            - stable_max_time：最多等待画面稳定多长时间
            - stable_wait_for_new_scene：是否希望画面稳定至新场景出现
        """
        element = self._resolve_element(element)
        match_text = match_text or element.name

        wait_time: float = kwargs.get("wait_time", 1.0)
        max_time: float = kwargs.get("max_time", 1.0)
        max_attempts: int | None = kwargs.get("max_attempts")
        stable_kwargs = self._extract_stable_kwargs(kwargs)

        metrics = _SearchMetrics(element)
        metrics.match_text = match_text
        self.screen_save_func(self.task_name)
        result = self._retry_until(
            lambda: self._match_element_once(element, match_text, full_match,
                                             metrics),
            wait_time=wait_time,
            max_time=max_time,
            max_attempts=max_attempts,
            stable_kwargs=stable_kwargs)
        self._log_search_summary(metrics, result)
        return result

    def detect_scene(self, scene, **kwargs):
        """
            检测并等待一段时间
            Args:
                scene(str|Scene): 元素名
                ** kwargs: 可选参数：
                - wait_time: 检测到之后的等待时间
                - max_time: 最大尝试时间，默认为2.0
                - max_attempts: 最大尝试次数，如果定义则优先，不定义则按最大时间
                - stable_duration：画面需要保持稳定多长时间
                - stable_max_time：最多等待画面稳定多长时间
                - stable_wait_for_new_scene：是否希望画面稳定至新场景出现
            """
        if isinstance(scene, str):
            scene = self.scene_graph.get_scene(scene)

        wait_time: float = kwargs.get("wait_time", 1.0)
        max_time: float = kwargs.get("max_time", 1.0)
        max_attempts: int | None = kwargs.get("max_attempts")
        stable_kwargs = self._extract_stable_kwargs(kwargs)

        self.screen_save_func(self.task_name)

        def _match_scene_once():
            return self.recognizer.scene_match(self.device.screen_cap(),
                                               scene, False)

        return self._retry_until(
            _match_scene_once,
            wait_time=wait_time,
            max_time=max_time,
            max_attempts=max_attempts,
            stable_kwargs=stable_kwargs)

    def ocr_recognize(self, element, **kwargs) -> OcrResultList:
        """
        对指定 OcrArea 区域执行 OCR 识别，返回所有识别结果（按置信度降序排序）

        Args:
            element(str|Element): OcrArea 元素（可传元素名或 Element 对象）
            **kwargs: 可选参数：
                - bool_debug(bool): 是否回报日志，默认为 False

        Returns:
            List[OcrText]: 识别结果列表，按置信度从高到低排序；若无结果则返回空列表
        """
        self.screen_save_func(self.task_name)
        results = self._ocr_results(element, **kwargs)
        # 恒返回 OcrResultList（空结果也返回空表）：调用方无需区分"空列表 / 结果列表"，
        # 避免下游 ocr_texts.extract_all_numbers() 因类型不符抛 AttributeError 中断任务
        return OcrResultList(sorted(results, key=lambda r: r.score, reverse=True))

    def _ocr_results(self, element, **kwargs) -> List[OcrText]:
        """
        对指定 OcrArea 区域执行 OCR 识别，返回全部结果

        Args:
            element(str|Element): OcrArea 元素（可传元素名或 Element 对象）
            **kwargs: 可选参数：
                - bool_debug(bool): 是否回报日志，默认为 False

        Returns:
            List[OcrText]: 识别结果列表，异常或非 OCR_AREA 类型返回 []
        """
        if isinstance(element, str):
            element_name = element
            element = self.get_element(element)
            if element is None:
                self.logger.warning(f"元素 [{element_name}] 不存在，无法执行 OCR 识别")
                return []

        if element.type != ElementType.OCR_AREA:
            self.logger.warning(
                f"[{element.name}] 不是 OCR_AREA 类型，无法执行 OCR 识别")
            return []

        bool_debug: bool = kwargs.get("bool_debug", False)
        # 截图异常按"无结果"返回（不再让 ROI 切片把异常抛到任务层）
        try:
            scene_img = self.device.screen_cap()
        except Exception as e:
            self.logger.error(f"[{element.name}] OCR 前截图失败：{e}")
            return []
        if scene_img is None:
            # 空截图仍交给识别器处理：真实识别器会在裁剪阶段安全失败（由下方 try 兜住），
            # 而以"假识别器"驱动的验证脚本可忽略图像内容 → 保持既有测试语义
            self.logger.warning(f"[{element.name}] OCR 前截图为空，仍尝试识别")
        try:
            results = self.recognizer.area_ocr(scene_img, element, bool_debug)
        except Exception as e:
            self.logger.error(f"[{element.name}] OCR 识别异常：{e}")
            return []

        # 识别明细压成**一条** DEBUG（原先 1+N 条，每次 OCR 都刷屏）；
        # 文本列表汇总由调用方 `_log_search_summary`（同为 DEBUG）输出
        ocr_texts = []
        for item in results or []:
            try:
                text, box, score = item
            except Exception as e:
                # 单条结果结构异常不应打断整次识别（记 WARNING 后跳过该条）
                self.logger.warning(
                    f"[{element.name}] 跳过异常 OCR 结果项（{item!r}）：{e}")
                continue
            ocr_texts.append(OcrText(text, box, score))
        if ocr_texts:
            self.logger.debug(
                f"[{element.name}] OCR 识别到 {len(ocr_texts)} 条："
                + "，".join(
                    f"'{t.text}'({t.score:.2f})@[{t.box[0]},{t.box[1]},"
                    f"{t.box[2]},{t.box[3]}]" for t in ocr_texts))
        else:
            self.logger.debug(f"[{element.name}] OCR 未识别到任何文本")
        return ocr_texts

    def _log_click(self, element_name: str) -> None:
        """点击日志：**连续点击同一元素的同一任务**只首条 INFO，其余降 DEBUG。

        点击类日志按次输出（一次搜索可能点几十次），长循环（如 while not
        search_and_click(...)）会把日志刷满；元素名变化（或换了任务）时重新输出 INFO，
        保证用户仍能看到"点了什么"。文件日志仍保留完整 DEBUG 明细。
        """
        key = (getattr(self, "task_name", ""), element_name)
        if getattr(self, "_last_click_key", None) == key:
            self.logger.debug(f"[Click] [{element_name}]")
            return
        self._last_click_key = key
        self.logger.info(f"[Click] [{element_name}]")

    def click_and_wait(self, element, match_text='', all_coordinates=False,
                       full_match=False, random=False, **kwargs):
        """
        点击并等待一段时间

        Args:
            element(str|Element): 元素
            match_text(str): OCR 匹配文本，为空时默认用 element.name
            all_coordinates(bool): 是否依次点击检测到的所有元素图标，默认 False（只点第一个）；
                IMG 元素点击模板匹配到的全部位置，OCR_AREA 元素点击全部文本命中位置
            full_match(bool): OCR 是否全字匹配（去首尾空白后完全相等），默认 False 为子串包含；
                仅对 OCR_AREA 元素生效
            random(bool): 随机点击，默认 False；all_coordinates=False 时从全部命中中随机选一个
                点击（否则取识别顺序的第一个），all_coordinates=True 时打乱命中顺序后依次点击
            ** kwargs: 可选参数：
            - wait_time: 检测到之后的等待时间，默认为None,表示将等待画面稳定，支持自定义
            - max_time: 最大尝试时间，默认为2.0
            - max_attempts: 最大尝试次数，如果定义则优先，不定义则按最大时间
            - click_times：点击次数，默认为1
            - ratio_x/ratio_y: OCR_AREA 点击文本框内比例，默认取 element.ratio_x/ratio_y
            - click_interval: all_coordinates=True 时相邻两次点击的间隔秒数，默认0.5

            - stable_duration：画面需要保持稳定多长时间
            - stable_max_time：最多等待画面稳定多长时间
            - stable_wait_for_new_scene：是否希望画面稳定至新场景出现
        """
        element = self._resolve_element(element)
        match_text = match_text or element.name
        self._log_click(element.name)

        wait_time: float | None = kwargs.get("wait_time", None)
        max_time: float = kwargs.get("max_time", 0.7)
        max_attempts: int | None = kwargs.get("max_attempts")
        click_times: int = kwargs.get("click_times", 1)
        ratio_x: float = kwargs.get("ratio_x", element.ratio_x)
        ratio_y: float = kwargs.get("ratio_y", element.ratio_y)
        click_interval: float = kwargs.get("click_interval", 0.5)
        stable_kwargs = self._extract_stable_kwargs(kwargs)

        metrics = _SearchMetrics(element)
        metrics.match_text = match_text
        self.screen_save_func(self.task_name)
        result = self._retry_until(
            lambda: self._click_element_once(
                element, click_times, match_text, ratio_x, ratio_y,
                all_coordinates, full_match, click_interval, random, metrics),
            wait_time=wait_time,
            max_time=max_time,
            max_attempts=max_attempts,
            stable_kwargs=stable_kwargs)
        self._log_search_summary(metrics, result)
        return result

    def swipe_and_wait(self, start_coordinate, end_coordinate, **kwargs):
        """
        滑动并等待一段时间

        Args:
            start_coordinate(Tuple[int,int]): 滑动起始点
            end_coordinate(Tuple[int,int]): 滑动终点
            **kwargs:
            - wait_time: 检测到之后的等待时间
            - duration: 滑动过程时间
            - times: 滑动的次数
            - stable_duration：画面需要保持稳定多长时间
            - stable_max_time：最多等待画面稳定多长时间
            - stable_wait_for_new_scene：是否希望画面稳定至新场景出现

        Returns:
            bool
        """
        wait_time: float | None = kwargs.get("wait_time", None)
        duration: float = kwargs.get("duration", 1.0)
        times: int = kwargs.get("times", 1)
        stable_kwargs = {
            k: v
            for k, v in kwargs.items() if k.startswith('stable_')
        }
        self.screen_save_func(self.task_name)
        for _ in range(times):
            if self._should_stop():
                raise Stop

            self.device.swipe(start_coordinate, end_coordinate, duration)
            if wait_time is not None:
                time.sleep(wait_time)
            else:
                self.wait_until_stable(**stable_kwargs)
        self.screen_save_func(self.task_name)
        return True

    def search_and_click(self, element_list, search_actions, match_text='',
                         all_coordinates=False, full_match=False, random=False,
                         **kwargs):
        """
        循环执行元素点击搜索，支持多轮次、多位置尝试，并在过程中执行辅助操作（如点击或滑动）

        Args:
            element_list: (List[str]): 待点击的元素参数列表，每个元素是一个element_id
            search_actions: (List[Dict]): 搜索过程中执行的辅助动作列表，支持两种操作：
                    - {'click': 点击参数}：执行点击操作
                    - {'swipe': 滑动参数}：执行滑动操作
            match_text(str): OCR 匹配文本，为空时默认用 element.name
            all_coordinates(bool): 是否依次点击检测到的所有元素图标，默认 False（只点第一个）
            full_match(bool): OCR 是否全字匹配（去首尾空白后完全相等），默认 False 为子串包含
            random(bool): 随机点击，默认 False；all_coordinates=False 时随机选一个命中点击，
                all_coordinates=True 时打乱命中顺序后依次点击
            **kwargs:
            - click_interval: (float): all_coordinates=True 时相邻两次点击的间隔秒数，默认0.5
            - search_max_time: (float): 搜索尝试的最大时间，默认None，即不限时间
            - max_attempts: (int):尝试搜索的最大次数，默认None，即不限次数
            - once_max_time: (float):单次搜索点击的最大时间
            - wait_time: (float): 点击后等待的时间

            - stable_duration：画面需要保持稳定多长时间
            - stable_max_time：最多等待画面稳定多长时间
            - stable_wait_for_new_scene：是否希望画面稳定至新场景出现

        Returns:
            int: 是否成功找到并点击了element_list中的1-based元素
        """
        # 搜索内容清单属于调试信息（每次调用 1+N 条），降为 DEBUG 避免刷屏
        self.logger.debug("元素点击搜索内容：")
        for element_id in element_list:
            if isinstance(element_id, Element):
                self.logger.debug(f"[元素] {element_id.name}")
            else:
                self.logger.debug(f"[元素] {element_id}")

        click_interval: float = kwargs.pop("click_interval", 0.5)

        def _check_once(item, **opt):
            # all_coordinates/full_match/random/click_interval 必须闭包转发：_search_loop
            # 只透传 wait_time/max_time/max_attempts/stable_*，不会把这些开关带下去
            return self.click_and_wait(
                item, match_text=match_text, all_coordinates=all_coordinates,
                full_match=full_match, random=random,
                click_interval=click_interval, **opt)

        # 辅助 click 未指定 wait_time 时等待画面稳定（与原逻辑一致）
        return self._search_loop(element_list, search_actions, _check_once,
                                 **kwargs)

    def search_and_detect(self, item_list, search_actions, match_text='',
                          full_match=False, **kwargs):
        """
        循环执行元素检测，支持多轮次、多位置尝试，并在过程中执行辅助操作（如点击或滑动）

        Args:
            item_list: (List): 搜索的对象列表，每个对象是Element/Str或者Scene
            search_actions: (List[Dict]): 搜索过程中执行的辅助动作列表，支持两种操作：
                    - {'click': 点击参数}：执行点击操作
                    - {'swipe': 滑动参数}：执行滑动操作
            match_text(str): OCR 匹配文本，为空时默认用 element.name
            full_match(bool): OCR 是否全字匹配（去首尾空白后完全相等），默认 False 为子串包含
            **kwargs:
            - search_max_time: (float): 搜索尝试的最大时间，默认None，即不限时间
            - max_attempts: (int):尝试搜索的最大次数，默认None，即不限次数
            - once_max_time: (float):单次搜索的最大时长，默认1.0，定义与detect_and_wait()一致
            - wait_time: (int): 如果寻找到了，要等待几秒，默认1.0

            - stable_duration：画面需要保持稳定多长时间
            - stable_max_time：最多等待画面稳定多长时间
            - stable_wait_for_new_scene：是否希望画面稳定至新场景出现

        Returns:
            int: 未找到返回0，找到返回1-based索引，表示找到了params_list中哪个元素
        """
        # bool_debug: bool = kwargs.get("bool_debug", True)
        # 搜索内容清单属于调试信息（每次调用 1+N 条），降为 DEBUG 避免刷屏
        self.logger.debug("元素检测搜索内容：")
        for item in item_list:
            if isinstance(item, Scene):
                self.logger.debug(f"[场景] {item.name}")
            elif isinstance(item, Element):
                if item.type == ElementType.IMG:
                    self.logger.debug(f"[图像] {item.name}")
                elif item.type == ElementType.COORDINATE:
                    self.logger.debug(
                        f"[坐标] ({item.coordinate_x},{item.coordinate_y})")
            elif isinstance(item, str):
                self.logger.debug(f"[元素] {item}")

        def _check_once(item, **opt):
            if isinstance(item, Scene):
                return self.detect_scene(item, **opt)
            return self.detect_element(item, match_text=match_text,
                                       full_match=full_match, **opt)

        search_kwargs = dict(kwargs)
        search_kwargs.setdefault("wait_time", 1.0)
        return self._search_loop(item_list, search_actions, _check_once,
                                 action_click_wait_time=2, **search_kwargs)

    def click_and_input(self, input_edit: Element, input_text):
        """
        第一个参数为需要点击的输入框的对象，第二个为要输入的文字
        """
        self.screen_save_func(self.task_name)
        if self.click_and_wait(input_edit):
            self.screen_save_func(self.task_name)
            self.device.input(input_text)
            self.screen_save_func(self.task_name)
            self.click_and_wait(input_edit)
            self.screen_save_func(self.task_name)
            return True
        return False

    def press_key(self, key, wait_time=0):
        """
        模拟设备按键，输入key即为按键名称
        """
        self.logger.info(f"[Press] {key}")
        self.device.press_key(key)
        if wait_time:
            time.sleep(wait_time)

    def long_press(self, x, y, duration=1.0):
        """
        长按

        Args:
            x(int): 长按位置的x坐标
            y(int): 长按位置的y坐标
            duration(float): 长按持续时间

        Returns:

        """
        self.screen_save_func(self.task_name)
        self.logger.info(f"[LongPress] ({x},{y}) {duration}s")
        self.device.long_press(x, y, duration)
        self.screen_save_func(self.task_name)

    def app_restart(self):
        """
        重启火影忍者
        """
        self.logger.info("重启火影忍者")
        self.device.app_restart()

    def app_start(self):
        # 启动应用
        self.logger.info("[App Start]")
        self.device.app_start()

    def app_stop(self, package_name: str | None = None):
        self.logger.info(f"[App Stop] {package_name or self.device.package_name}")
        # 停止应用（默认停止游戏本体；传入包名时停止指定应用）
        self.device.app_stop(package_name)

    @property
    def is_naruto_frontend(self):
        front_app = self.device.current_app()
        if front_app:
            return front_app["package"] == self.device.package_name
        else:
            return False

    @property
    def current_app_package(self) -> str:
        """当前前台应用包名；取不到时返回空字符串"""
        return self.device.current_app_package

    def close_share_app_background(self, share_app_package: str) -> bool:
        """分享流程结束后关闭本次跳转使用的 QQ/微信后台。

        Args:
            share_app_package(str): 分享跳转期间记录到的前台应用包名

        Returns:
            bool: 是否实际执行了关闭操作

        说明：
        - 受任务参数 `分享后关闭QQ微信后台` 控制（BOOL，参数缺失时视为开启）；
        - 仅当包名属于 SHARE_APP_PACKAGES（QQ/微信）时才执行，未识别到目标应用时
          只告警跳过，避免对未安装应用盲发 `am force-stop` 刷错误日志。
        """
        if not self.config.get_task_exe_param(self.task_name,
                                              self.SHARE_APP_STOP_PARAM, True):
            self.logger.debug(
                f"任务参数[{self.SHARE_APP_STOP_PARAM}]已关闭，跳过关闭分享应用后台")
            return False
        if share_app_package not in self.SHARE_APP_PACKAGES:
            self.logger.warning(
                f"未识别到本次分享跳转的应用（前台包名: {share_app_package or '未知'}），跳过关闭后台")
            return False
        self.logger.info(f"分享结束，关闭分享应用后台: {share_app_package}")
        self.app_stop(share_app_package)
        return True

    @property
    def rotated(self):
        return self.device.rotated

    def screen_cap(self):
        return self.device.screen_cap()

    def wait_until_stable(self, **kwargs):
        """
        等待画面稳定（连续多帧变化小于阈值）

        Args:
            **kwargs: 可选参数：
                - stable_duration: 需要稳定的持续时间（秒，默认1.0）
                - stable_max_time: 最大等待时间（秒，默认10.0）
                - stable_wait_for_new_scene: 是否需要等待稳定后出现新场景（默认False）

        Returns:
            bool: 是否在最大时间内达到稳定
        """
        import cv2
        import numpy as np
        import time

        threshold = 0.2  # 默认20%的像素变化
        check_interval = 0.1  # 默认每0.1s检查一次
        invalid_threshold = 0.8  # 无效帧判断阈值
        # 获取参数
        stable_duration = kwargs.get("stable_duration", 1)  # 默认需要稳定1秒
        stable_max_time = kwargs.get("stable_max_time", 10.0)  # 默认最多等待10秒
        stable_wait_for_new_scene = kwargs.get("stable_wait_for_new_scene",
                                               False)  # 默认不需要等待稳定后出现新场景

        def is_invalid_frame(frame):
            """判断帧是否为无效帧（全黑、大部分黑、全白、大部分白）"""
            # 计算黑色像素比例（低于10的像素视为黑色）
            black_pixels = np.sum(frame < 10)
            black_ratio = black_pixels / frame.size

            # 计算白色像素比例（高于245的像素视为白色）
            white_pixels = np.sum(frame > 245)
            white_ratio = white_pixels / frame.size

            # 如果黑色或白色像素占比超过阈值，则视为无效帧
            if black_ratio > invalid_threshold or white_ratio > invalid_threshold:
                # self.logger.debug(f"检测到无效帧 - 黑色占比: {black_ratio:.4f}, 白色占比: {white_ratio:.4f}")
                return True
            return False

        start_time = time.perf_counter()
        stable_frame_count = 0
        last_valid_frame = None

        # 将稳定持续时间转换为需要连续稳定的帧数
        stable_frames_needed = max(1, int(stable_duration / check_interval))

        # self.logger.debug(f"等待画面稳定，阈值: {threshold}, 需要稳定帧数: {stable_frames_needed}")

        while time.perf_counter() - start_time < stable_max_time:
            if self._should_stop():
                raise Stop("操作被用户中断")

            # 获取当前帧
            start_check_time = time.perf_counter()
            current_frame = self.device.screen_cap()

            # 转换为灰度图并调整大小以减少计算量
            current_gray = cv2.cvtColor(np.array(current_frame),
                                        cv2.COLOR_RGB2GRAY)
            # current_gray = cv2.resize(current_gray, (300, 300))  # 调整到较小尺寸

            # 检查是否为无效帧
            if is_invalid_frame(current_gray):
                # 无效帧不参与稳定性判断，但仍需等待检查间隔
                pass
            else:
                if last_valid_frame is not None:
                    # 计算帧间差异
                    diff = cv2.absdiff(last_valid_frame, current_gray)
                    _, diff_thresh = cv2.threshold(diff, 10, 255,
                                                   cv2.THRESH_BINARY)

                    # 计算变化比例
                    change_ratio = np.count_nonzero(
                        diff_thresh) / diff_thresh.size

                    # self.logger.debug(f"帧间变化比例: {change_ratio:.4f}")

                    # 检查是否低于阈值
                    if change_ratio < threshold:
                        stable_frame_count += 1
                        if stable_frame_count >= stable_frames_needed:
                            if stable_wait_for_new_scene and self.detect_scene(
                                    self.current_scene):
                                stable_frame_count = 0  # 重置稳定计数
                                continue
                            self.logger.debug("画面已稳定")
                            return True
                    else:
                        stable_frame_count = 0  # 重置稳定计数

                # 更新上一帧为当前有效帧
                last_valid_frame = current_gray

            # 计算需要休眠的时间（确保检查间隔的准确性）
            elapsed = time.perf_counter() - start_check_time
            sleep_time = max(0.0, check_interval - elapsed)
            time.sleep(sleep_time)

        self.logger.warning("等待画面稳定超时")
        return False

    def _resolve_element(self, element) -> Element:
        """将元素名解析为 Element 对象；解析失败抛出 ElementNotDefinedError"""
        if isinstance(element, str):
            element_name = element
            element = self.get_element(element)
            if element is None:
                raise ElementNotDefinedError(f"元素 [{element_name}] 未定义")
        return element

    def _extract_stable_kwargs(self, kwargs) -> dict:
        """抽取 stable_ 前缀关键字，用于等待画面稳定"""
        return {k: v for k, v in kwargs.items() if k.startswith('stable_')}

    def _after_action(self, wait_time, stable_kwargs):
        """动作成功后的收尾：保存截图并按 wait_time 等待或等待画面稳定"""
        self.screen_save_func(self.task_name)
        if wait_time is not None:
            time.sleep(wait_time)
        else:
            self.wait_until_stable(**stable_kwargs)

    def _retry_until(self, attempt_once, wait_time, max_time, max_attempts,
                     stable_kwargs) -> bool:
        """
        统一重试循环：成功即返回，max_attempts 优先于 max_time。
        保持原 detect/click 语义：max_attempts 用 `is not None` 判断。
        """
        interval: float = 0.08
        start_time = time.perf_counter()

        if max_attempts is not None:
            for _ in range(max_attempts):
                if self._should_stop():
                    raise Stop
                time_1 = time.perf_counter()
                if attempt_once():
                    self._after_action(wait_time, stable_kwargs)
                    return True
                sleep_time = max(0.0,
                                 interval - (time.perf_counter() - time_1))
                time.sleep(sleep_time)
        else:
            while time.perf_counter() - start_time < max_time:
                if self._should_stop():
                    raise Stop
                time_1 = time.perf_counter()
                if attempt_once():
                    self._after_action(wait_time, stable_kwargs)
                    return True
                sleep_time = max(0.0,
                                 interval - (time.perf_counter() - time_1))
                time.sleep(sleep_time)
        return False

    def _text_matches(self, text: str, match_text: str, full_match: bool) -> bool:
        """OCR 文本匹配：full_match=True 时全字匹配（去首尾空白后完全相等），否则子串包含。

        text / match_text 为空或非字符串时安全返回 False（不再抛 AttributeError/TypeError）。
        """
        if text is None:
            text = ""
        elif not isinstance(text, str):
            text = str(text)
        match_text = "" if match_text is None else str(match_text)
        if not match_text:
            return False
        if full_match:
            return text.strip() == match_text.strip()
        return match_text in text

    def _arrange_click_targets(self, targets, all_coordinates, random):
        """按 all_coordinates / random 整理点击目标序列（IMG 坐标或 OCR 结果）。

        - all_coordinates=False：只保留一个目标；random=True 时从全部命中中随机取一个，
          否则取识别顺序的第一个（保持原有行为）
        - all_coordinates=True：保留全部目标；random=True 时先打乱顺序再依次点击
        """
        if not targets:
            return []
        if not all_coordinates:
            return [_random.choice(targets)] if random else list(targets[:1])
        if random:
            shuffled = list(targets)
            _random.shuffle(shuffled)
            return shuffled
        return list(targets)

    def _click_element_once(self, element, click_times, match_text,
                            ratio_x, ratio_y, all_coordinates=False,
                            full_match=False, click_interval=0.5,
                            random=False, metrics=None) -> bool:
        """单次点击尝试：按 ElementType 分派 COORDINATE/IMG/OCR_AREA

        - all_coordinates=True 时依次点击全部命中位置（相邻点击间隔 click_interval 秒），
          否则只点击一个命中位置（保持原有行为）；
        - random=True 时随机化：单目标取随机命中，多目标先打乱顺序再依次点击；
        - metrics(`_SearchMetrics`)：记录本次尝试的匹配值 / OCR 文本，供整轮查找汇总成一条 DEBUG 日志。
        """
        if element.type == ElementType.COORDINATE:
            # 只有一个坐标，all_coordinates/random 对其无意义
            return self.device.click(element.coordinate_x,
                                     element.coordinate_y,
                                     times=click_times)

        if element.type == ElementType.OCR_AREA:
            results = self._ocr_results(element)
            if metrics is not None:
                metrics.note_ocr(results)
            results = [
                r for r in results
                if self._text_matches(r.text, match_text, full_match)
            ]
            results = self._arrange_click_targets(results, all_coordinates,
                                                  random)
            clicked = False
            for index, result in enumerate(results):
                if index:
                    time.sleep(click_interval)
                x, y = result.get_inner_point(ratio_x, ratio_y)
                clicked = self.device.click(x, y, times=click_times) or clicked
            return clicked

        coordinates, record = self.recognizer.collect_element_match(
            self.device.screen_cap(), element)
        if metrics is not None:
            metrics.note_attempt(record)
        if not coordinates:
            return False
        coordinates = self._arrange_click_targets(coordinates, all_coordinates,
                                                  random)
        clicked = False
        for index, coordinate in enumerate(coordinates):
            if index:
                time.sleep(click_interval)
            x_ratio, y_ratio = element.ratio_x, element.ratio_y
            # 按照元素可点击位置相对于模版左上角，相对整体的比例确定点击坐标
            x, y = (coordinate[0] * (1 - x_ratio) +
                    coordinate[2] * x_ratio), (
                        coordinate[1] * (1 - y_ratio) +
                        coordinate[3] * y_ratio)
            clicked = self.device.click(x, y, times=click_times) or clicked
        return clicked

    def _match_element_once(self, element, match_text, full_match=False,
                            metrics=None) -> bool:
        """单次元素匹配：OCR_AREA 走 OCR 文本匹配，其余走模板匹配

        ``metrics``（`_SearchMetrics`）：记录本次尝试的匹配值 / OCR 文本，
        由调用方在整轮查找结束后汇总成一条 DEBUG 日志（见 `_log_search_summary`）。
        """
        if element.type == ElementType.OCR_AREA:
            results = self._ocr_results(element)
            if metrics is not None:
                metrics.note_ocr(results)
            if not results:
                return False
            return any(self._text_matches(r.text, match_text, full_match)
                       for r in results)
        coordinates, record = self.recognizer.collect_element_match(
            self.device.screen_cap(), element)
        if metrics is not None:
            metrics.note_attempt(record)
        return len(coordinates) != 0

    def _log_search_summary(self, metrics: "_SearchMetrics", hit: bool) -> None:
        """把一次元素查找汇总成**一条 DEBUG**日志（过程明细不再逐条输出）。

        图片元素给出每次尝试的最高匹配值与阈值，OCR 区域给出识别到的文本列表，
        使"没找到元素"时能一条日志判断原因（阈值过高 / ROI 不对 / 画面确实没有）。
        纯坐标元素（无匹配过程，attempts=0）不产生汇总。

        级别为 DEBUG：这类明细是"每次查找一条"持续产生的（一次任务可达上百条），
        放进 INFO 会把流程日志重新刷满；日志文件（DEBUG 全量落盘）与前端面板的
        「调试模式」开关（关闭时只看 INFO 及以上）可按需查看。
        """
        if metrics is None or not metrics.attempts:
            return
        self.logger.debug(f"[识别] {metrics.describe(hit)}")

    def _search_loop(self, item_list, search_actions, check_once,
                     action_click_wait_time=None, **kw) -> int:
        """统一的搜索重试循环骨架，返回 1-based 索引或 0"""
        search_max_time: float | None = kw.get("search_max_time")
        max_attempts: int | None = kw.get("max_attempts")
        once_max_time: float = kw.get("once_max_time", 1)
        once_max_attempts: int | None = kw.get("once_max_attempts")
        wait_time: float | None = kw.get("wait_time", None)
        stable_kwargs = self._extract_stable_kwargs(kw)

        start = time.perf_counter()
        attempts = 0
        while True:
            self.screen_save_func(self.task_name)
            if self._should_stop():
                raise Stop
            if search_max_time:
                if time.perf_counter() - start > search_max_time:
                    self.logger.warning(
                        f"搜索超时：{time.perf_counter() - start:.1f}s")
                    return 0
            elif max_attempts:
                if attempts >= max_attempts:
                    self.logger.warning(f"搜索次数已达{max_attempts}次")
                    return 0
            for index, item in enumerate(item_list):
                if self._should_stop():
                    raise Stop
                if check_once(
                        item,
                        wait_time=wait_time,
                        max_time=once_max_time,
                        max_attempts=once_max_attempts,
                        **stable_kwargs):
                    self.screen_save_func(self.task_name)
                    return index + 1
            for action in search_actions:
                if self._should_stop():
                    raise Stop
                if "click" in action:
                    self.click_and_wait(
                        action['click'],
                        max_time=1,
                        wait_time=action_click_wait_time,
                        **stable_kwargs)
                elif "swipe" in action:
                    self.swipe_and_wait(
                        action['swipe']['start_coordinate'],
                        action['swipe']['end_coordinate'],
                        duration=action['swipe']['duration'],
                        **stable_kwargs)
            attempts += 1
