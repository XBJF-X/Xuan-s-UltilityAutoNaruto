import enum
import logging
import time
from dataclasses import dataclass

from backend.core.frame_hub import frame_hub
from backend.core.legacy.Config import Config
from backend.core.legacy.Control.ControlManager import ControlManager
from backend.core.legacy.Screen.ScreenManager import ScreenManager

#: 控制通道不可用时每次点击的主动降速（秒）：防止上层搜索循环空转刷屏
_CONTROL_UNAVAILABLE_SLEEP = 0.4


class DeviceHealth(enum.Enum):
    """设备健康快照（v0.19：门禁/看门狗/UI 共用的只读判断）。"""

    READY = "ready"          # 控制 + 截图都可用
    DEGRADED = "degraded"    # 初始化过，但当前控制/截图不可用
    LOST = "lost"            # 初始化失败（init_error 非空）


@dataclass
class ReconnectResult:
    """`Device.reconnect()` 的结构化结果（bool 兼容入口之外的可诊断信息）。"""

    ok: bool = False
    screen_recreated: bool = False
    control_reconnected: bool = False
    capture_attempts: int = 0
    control_ready: bool = False
    error: str = ""


class Device:
    resolution = (1600, 900)

    def __init__(self, config: Config, parent_logger=None, *,
                 target=None, authority=None, serial: str = ""):
        self.logger = parent_logger.getChild(self.__class__.__name__) if parent_logger else logging.getLogger(self.__class__.__name__)
        self.package_name = "com.tencent.KiHan"
        # 帧中枢的键（同一配置的识别线程与推送线程共用一条"最新帧"）
        self.config_id = str(getattr(config, "config_id", "") or "")
        # 串口权威：启动边界解析出的快照随构造链透传；直接调用/测试未传时由权威类解析一次。
        from backend.core.serial_authority import get_serial_authority

        self._authority = authority or get_serial_authority()
        self.target = target
        if self.target is None:
            try:
                self.target = self._authority.resolve_target(config)
            except Exception as e:
                self.logger.debug("Device 初始串口快照解析失败（继续按配置串口）: %s", e)
        # 串口：输入通道健康总线按它分桶（多配置并行时互不干扰）。
        # LD/MuMu 只接受 SerialAuthority 从实例实际监听端口得到的 actual_serial，
        # 无监听事实时保持空串（不回落旧手动串口/实例索引推算）。
        effective = ""
        if self.target is not None:
            family = str(getattr(self.target, "family", "") or "")
            effective = str(getattr(self.target, "actual_serial", "") or "")
            if not effective and family not in ("ld", "mumu"):
                effective = str(getattr(self.target, "configured_serial", "") or "")
        elif not effective:
            effective = str(serial or "")
        if not effective:
            try:
                from backend.core.emulator_env import detect_emulator_kind
                if detect_emulator_kind(config) not in ("ld", "mumu"):
                    effective = str(config.get_config("串口", "") or "")
            except Exception as e:
                self.logger.debug("读取配置串口失败（按空处理）: %s", e)
        self.serial = effective.strip().replace("：", ":")
        # 两个子管理器都**先置 None**：任何一边构造抛异常时，device_ready / screen_cap
        # 必须能安全判空。旧实现只 `self.logger.error(e)`，属性根本没被赋值 →
        # `device.device_ready` 属性访问抛 AttributeError → /scheduler/start 变 500，
        # 用户只看到"服务器内部错误"而看不到真正原因（例如截图模式配置非法）。
        self.control_manager = None
        self.screen_manager = None
        # 最新帧回调（由调度器注入）：识别循环每帧截图后顺手喂给缩略图缓存。
        # 形如 ``callable(frame)``；为 None 表示没人在看卡片墙，不做任何额外工作。
        self.frame_sink = None
        # 初始化失败原因（供调度器 start_with_outcome 的错误提示使用）
        self.init_error = ""
        # 最近一次 reconnect() 的结构化结果（bool 入口之外供恢复链诊断）
        self.last_reconnect_result: ReconnectResult | None = None
        # "分辨率回退"告警的边沿标记（控制实例失效时避免高频刷屏）
        self._size_warned = False
        try:
            from backend.runtime.memory_probe import memory_probe
            memory_probe.mark("device:init:begin", logger_=self.logger)
        except Exception:
            pass
        try:
            self.control_manager = ControlManager(
                config, self.logger, target=self.target,
                authority=self._authority)
        except Exception as e:
            self.init_error = f"控制实例初始化异常: {type(e).__name__}: {e}"
            self.logger.error(self.init_error)
        try:
            from backend.runtime.memory_probe import memory_probe
            memory_probe.mark("device:control_ready", logger_=self.logger,
                              control_ready=bool(getattr(self.control_manager, "ready", False)))
        except Exception:
            pass
        try:
            self.screen_manager = ScreenManager(
                config, self.logger, serial=self.serial)
        except Exception as e:
            msg = f"截图实例初始化异常: {type(e).__name__}: {e}"
            if isinstance(e, ValueError):
                msg += "（通常是[助手设置]的截图模式取值非法，应为 0~4）"
            self.init_error = f"{self.init_error}；{msg}" if self.init_error else msg
            self.logger.error(msg)
        try:
            from backend.runtime.memory_probe import memory_probe
            memory_probe.mark("device:screen_ready", logger_=self.logger,
                              screen_ready=bool(getattr(self.screen_manager, "ready", False)))
        except Exception:
            pass
        self.logger.debug("Device初始化完成...")

    @property
    def health(self) -> DeviceHealth:
        """统一健康快照；device_ready 由它派生，避免两套判断。"""
        if getattr(self, "init_error", ""):
            return DeviceHealth.LOST
        if self.control_manager is None or self.screen_manager is None:
            return DeviceHealth.DEGRADED
        if self.control_manager.ready and self.screen_manager.ready:
            return DeviceHealth.READY
        return DeviceHealth.DEGRADED

    @property
    def device_ready(self):
        return self.health is DeviceHealth.READY

    @property
    def screen_size(self):
        control = self.control_manager.get_current_control()
        if control is None or not control.ready:
            # 只告警一次（state 变化）：控制实例失效时坐标换算会被高频调用，
            # 每次都打 WARNING 会在几十秒内刷出上万行日志（2026-12-07 现场）。
            if not self._size_warned:
                self._size_warned = True
                self.logger.warning("控制实例为空或未就绪，使用默认分辨率"
                                    "（恢复前不再重复告警）")
            return self.resolution
        if self._size_warned:
            self._size_warned = False
            self.logger.info("控制实例已恢复，改用真实分辨率")
        try:
            return control.screen_size
        except Exception as e:
            self.logger.warning(f"读取控制实例分辨率失败，使用默认分辨率: {e}")
            return self.resolution

    @property
    def rotated(self):
        if self.control_manager is None:
            return False
        return self.control_manager.rotated

    def regularize_coordinate(self, coordinate_x, coordinate_y):
        screen_size = self.screen_size
        scale = screen_size[0] / self.resolution[0]
        x, y = int(scale * coordinate_x), int(scale * coordinate_y)

        # 确保坐标在屏幕范围内
        x = max(0, min(x, screen_size[0] - 1))  # 宽度最大为 screen_size[0]-1
        y = max(0, min(y, screen_size[1] - 1))  # 高度最大为 screen_size[1]-1

        return x, y

    def screen_cap(self, allow_reuse: bool = True):
        """截一帧当前画面。

        ``allow_reuse=True`` 时先看帧中枢：**30ms 内**已经有别的线程截过图就直接复用
        （识别与实时画面推送共用同一次截图，既省一次截图开销，也避免两条流时序错开
        导致的"画面闪回一帧"）。实时画面要"一定是新的"时可传 ``allow_reuse=False``。
        """
        if self.screen_manager is None:
            # 截图实例构造失败（如截图模式配置非法）：返回 None 让上层按"截图为空"处理，
            # 而不是抛 AttributeError 把 /scheduler/start 变成 500
            return None
        config_id = self.config_id
        if allow_reuse and config_id:
            hit = frame_hub.take(config_id)
            if hit is not None:
                return hit.frame
        frame = self.screen_manager.screencap()
        if frame is not None and config_id:
            frame_hub.publish(config_id, frame)
        sink = self.frame_sink
        if sink is not None and frame is not None:
            try:
                sink(frame)
            except Exception as e:
                # 缩略图是"顺带"的能力，绝不能影响识别主流程；但要留痕便于排查
                self.logger.debug("缩略图帧回调失败（忽略）: %s", e)
        if frame is not None:
            try:
                from backend.runtime.memory_probe import memory_probe
                memory_probe.note_screenshot(config_id, logger_=self.logger)
            except Exception as e:
                self.logger.debug("内存采样失败（忽略）: %s", e)
        return frame

    def click(self, coordinate_x, coordinate_y, times=1):
        if self.control_manager is None:
            return False
        x, y = self.regularize_coordinate(coordinate_x, coordinate_y)
        success = True
        for _ in range(times):
            self.logger.debug(f"[Click] ({coordinate_x},{coordinate_y})[{x},{y}]")
            success = self.control_manager.click(x, y) and success
        if not success:
            # 控制通道不可用：**主动降速**。旧实现返回 False 后调用方（元素的
            # 搜索循环 + "画面已稳定"立即返回）会以 ~45 次/秒重试，把日志和 CPU
            # 一起打满（2026-12-07 现场：94 秒 1.2 万行）。这里只做节流，
            # 真正的"输入通道失效"由 watchdog 的 CONTROL_LOST 判定并停任务。
            time.sleep(_CONTROL_UNAVAILABLE_SLEEP)
        return success


    def swipe(self, start_coordinate, end_coordinate, duration=0.5, times=1):
        if self.control_manager is None:
            return False
        x1, y1 = self.regularize_coordinate(start_coordinate[0], start_coordinate[1])
        x2, y2 = self.regularize_coordinate(end_coordinate[0], end_coordinate[1])
        success = True
        for _ in range(times):
            self.logger.debug(f"[Swipe] ({start_coordinate[0]},{start_coordinate[1]})->({end_coordinate[0]},{end_coordinate[1]}) [ ({x1},{y1})->({x2},{y2}) ]")
            success = self.control_manager.swipe(
                (x1, y1),
                (x2, y2),
                duration
            ) and success
        return success

    def app_restart(self):
        # 停止应用
        self.app_stop()
        # 启动应用
        self.app_start()

    # ---------------- v0.18：模拟器启停与重连（卡死恢复 L3） ----------------

    def stop_emulator(self) -> bool:
        """统一薄委托 EmulatorController 按实例序号关闭模拟器（M-06）。"""
        try:
            from backend.core.emulator_control import EmulatorController
            controller = EmulatorController.from_config(
                self.config, serial=str(getattr(self, "serial", "") or ""))
            if not controller.supported:
                return False
            ok, _detail = controller.stop()
            return bool(ok)
        except Exception as e:
            self.logger.error(f"关闭模拟器失败: {e}")
            return False

    def start_emulator(self) -> bool:
        """统一薄委托 EmulatorController 按实例序号启动模拟器（M-06）。"""
        try:
            from backend.core.emulator_control import EmulatorController
            controller = EmulatorController.from_config(
                self.config, serial=str(getattr(self, "serial", "") or ""))
            if not controller.supported:
                return False
            ok, _detail = controller.start()
            return bool(ok)
        except Exception as e:
            self.logger.error(f"启动模拟器失败: {e}")
            return False

    def restart_emulator(self) -> bool:
        """重启模拟器（统一委托 stop→start；不支持时返回 False 交恢复状态机兜底）。"""
        try:
            return bool(self.stop_emulator() and self.start_emulator())
        except Exception as e:
            self.logger.error(f"重启模拟器失败: {e}")
            return False

    def emulator_state(self):
        """模拟器运行时状态（恢复状态机使用）；没有截图实例时返回 unsupported。"""
        manager = self.screen_manager
        if manager is None:
            from backend.core.legacy.Screen.emulator_state import EmulatorRuntimeState
            return EmulatorRuntimeState(supported=False, detail="没有截图实例")
        try:
            return manager.emulator_state()
        except Exception as e:
            from backend.core.legacy.Screen.emulator_state import EmulatorRuntimeState
            self.logger.debug("查询模拟器状态失败: %s", e)
            return EmulatorRuntimeState(supported=False, detail=str(e))

    def device_ready_for_use(self) -> bool:
        """截图/控制都就绪，且能取到新帧。"""
        try:
            manager = getattr(self, "control_manager", None)
            if manager is None or not bool(getattr(manager, "ready", False)):
                return False
            screen = getattr(self, "screen_manager", None)
            if screen is None or not bool(getattr(screen, "ready", False)):
                return False
            return self.screen_cap(allow_reuse=False) is not None
        except Exception as e:
            self.logger.debug("设备可用性检查失败: %s", e)
            return False

    def reconnect(self) -> bool:
        """模拟器重启后重建截图/控制连接，并做可用性校验。

        恢复链专用：不是“启动就绪”的通用重试（启动由 DeviceReadiness 负责）。
        本方法负责重建截图/控制组件，并用**新帧**连续校验 3 次；每次失败短退避，
        3 次都失败才返回 False。

        Returns:
            bool: 截图连续成功 3 次且控制实例就绪才算重连成功。
        """
        result = ReconnectResult()
        self.last_reconnect_result = result

        try:
            result.screen_recreated = bool(self.screen_manager.recreate())
        except Exception as e:
            result.error = f"重建截图实例失败: {e}"
            self.logger.error(result.error)

        try:
            result.control_reconnected = bool(self.control_manager.reconnect())
        except Exception as e:
            result.error = f"重建控制实例失败: {e}"
            self.logger.error(result.error)

        if not (result.screen_recreated and result.control_reconnected):
            if not result.error:
                result.error = (f"截图重建={result.screen_recreated}，"
                                f"控制重建={result.control_reconnected}")
            self.logger.error("模拟器重连失败：截图=%s 控制=%s",
                              result.screen_recreated, result.control_reconnected)
            return False

        for attempt in range(1, 4):
            result.capture_attempts = attempt
            try:
                # 必须用新帧：默认 allow_reuse=True 可能复用 frame_hub 里重启前的旧帧
                if self.screen_cap(allow_reuse=False) is None:
                    raise RuntimeError("截图为空")
            except Exception as e:
                result.error = f"截图校验第 {attempt}/3 次失败: {e}"
                self.logger.warning(result.error)
                if attempt < 3:
                    time.sleep(0.3)
                continue
            manager = getattr(self, "control_manager", None)
            result.control_ready = bool(getattr(manager, "ready", False))
            if not result.control_ready:
                result.error = f"截图校验第 {attempt}/3 次通过，但控制实例未就绪"
                self.logger.warning(result.error)
                if attempt < 3:
                    time.sleep(0.3)
                continue
            result.ok = True
            result.error = ""
            self.logger.info("模拟器重连完成（截图 %d 次成功 + 控制实例就绪）",
                             attempt)
            return True

        self.logger.error("模拟器重连失败：%s", result.error or "截图/控制校验未通过")
        return False

    def app_start(self):
        # 启动应用
        self.control_manager.app_start(self.package_name)

    def app_stop(self, package_name: str | None = None):
        # 停止应用（默认停止游戏本体；传入包名时停止指定应用，如分享后残留的 QQ/微信）
        self.control_manager.app_stop(package_name or self.package_name)

    def current_app(self):
        return self.control_manager.current_app()

    @property
    def current_app_package(self) -> str:
        """当前前台应用包名；取不到时返回空字符串。

        兼容不同控制后端的返回类型：
        - MiniTouch / U2：dict（{"package": ..., "activity": ...}）
        - ADB（独立实现）：(包名, Activity) 元组
        """
        front_app = self.current_app()
        if not front_app:
            return ""
        if isinstance(front_app, dict):
            return front_app.get("package") or ""
        if isinstance(front_app, (tuple, list)):
            return front_app[0] or ""
        return getattr(front_app, "package", "") or ""

    def input(self, input_text):
        self.control_manager.input(input_text)

    def press_key(self, key):
        self.control_manager.press_key(key)

    def long_press(self, coordinate_x, coordinate_y, duration):
        x, y = self.regularize_coordinate(coordinate_x, coordinate_y)
        self.control_manager.long_press(x, y, duration)
