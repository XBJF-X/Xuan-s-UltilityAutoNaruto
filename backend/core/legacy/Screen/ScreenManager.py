import logging
from dataclasses import dataclass

from backend.core.legacy.Config import Config
from backend.core.legacy.Screen import Screen, ScreenMode
from backend.core.legacy.Screen.DroidCastRaw import DroidCastRaw
from backend.core.legacy.Screen.LD import LD
from backend.core.legacy.Screen.MuMu import MuMu
from backend.core.legacy.Screen.U2 import U2
from backend.core.legacy.Screen.WindowCapture import WindowCapture


@dataclass(frozen=True)
class ScreenSelection:
    """截图后端选择结果：配置模式与实际模式分离，回退不再静默。"""

    requested: ScreenMode
    active: ScreenMode | None = None
    fallback: bool = False
    error: str = ""

    def as_dict(self) -> dict:
        return {
            "requested": self.requested.name,
            "active": self.active.name if self.active is not None else "",
            "fallback": self.fallback,
            "error": self.error,
        }


class ScreenManager:
    """截图实例管理器"""

    def __init__(self, config: Config, parent_logger=None, *, serial: str = ""):
        self.config = config
        self.logger = parent_logger.getChild(self.__class__.__name__) if parent_logger else logging.getLogger(self.__class__.__name__)
        # 启动边界解析出的有效串口：旧截图/回退后端（adb 重启、boot_completed、U2 等）共用，
        # 不再各自读原始配置空串。
        self.serial = str(serial or "").strip().replace("：", ":")
        self.requested_mode = ScreenMode(self.config.get_config('截图模式'))
        # 兼容既有消费方：control_mode 表示当前实际生效的模式。
        self.control_mode = self.requested_mode
        self.selection = ScreenSelection(self.requested_mode)
        self.current_screen: Screen | None = self.create_screen_instance()

    @property
    def ready(self):
        return (self.current_screen is not None) and self.current_screen.ready

    def create_screen_instance(self):
        """根据模式创建截图实例；回退到 U2 时记录明确的 selection。"""
        requested = self.requested_mode
        try:
            screen = self._try_create(requested)
            if screen and screen.ready:
                self.control_mode = requested
                self.selection = ScreenSelection(requested, requested)
                return screen

            reason = f"{requested.name} 初始化失败"
            self.logger.warning("%s，回退到 U2 截图模式（仅本次运行）", reason)
            screen = self._try_create(ScreenMode.U2)
            if screen and screen.ready:
                self.control_mode = ScreenMode.U2
                self.selection = ScreenSelection(requested, ScreenMode.U2, True, reason)
            else:
                self.control_mode = requested
                self.selection = ScreenSelection(
                    requested, None, True, f"{reason}；U2 回退也失败")
            return screen
        except Exception as e:
            self.logger.error(f"创建截图实例失败: {e}")
            self.control_mode = requested
            self.selection = ScreenSelection(requested, None, True, str(e))
            return None

    def selection_snapshot(self) -> dict:
        """截图后端选择快照（诊断/日志用）。"""
        return self.selection.as_dict()

    def _try_create(self, mode: ScreenMode):
        """尝试创建指定模式的截图实例"""
        if mode == ScreenMode.DroidCastRaw:
            screen = DroidCastRaw(self.config, self.logger, serial=self.serial)
        elif mode == ScreenMode.MuMu:
            screen = MuMu(self.config, self.logger)
        elif mode == ScreenMode.LD:
            screen = LD(self.config, self.logger)
        elif mode == ScreenMode.WindowCapture:
            screen = WindowCapture(self.config, self.logger)
        elif mode == ScreenMode.U2:
            screen = U2(self.config, self.logger, serial=self.serial)
        else:
            screen = U2(self.config, self.logger, serial=self.serial)
        # 旧基类 adb 重启/boot_completed 也统一使用有效串口
        screen._effective_serial = self.serial
        screen.init()
        if screen.ready:
            self.logger.info(f"[{mode.name}] 截图实例创建并初始化完成")
        else:
            self.logger.warning(f"[{mode.name}] 初始化失败（ready=False）")
        return screen

    def screencap(self):
        """统一对外提供截图接口（含自动回退）"""
        if self.current_screen and self.current_screen.ready:
            try:
                return self.current_screen.screencap()
            except Exception as e:
                self.logger.warning(f"当前截图实例执行失败，尝试创建新实例: {e}")
                self.current_screen = self.create_screen_instance()
                if self.current_screen and self.current_screen.ready:
                    return self.current_screen.screencap()
                return None
        self.logger.warning("截图实例未初始化或未就绪，尝试重新创建")
        self.current_screen = self.create_screen_instance()
        if self.current_screen and self.current_screen.ready:
            return self.current_screen.screencap()
        return None

    def release(self):
        """释放当前截图实例"""
        if self.current_screen:
            self.current_screen.release()
            self.current_screen = None

    # ---------------- v0.18：模拟器启停（卡死恢复 L3） ----------------

    def stop_emulator(self) -> bool:
        """按当前截图实例的实现关闭模拟器实例（不支持返回 False）。"""
        from backend.services.emulator_control import EmulatorController
        controller = EmulatorController.from_config(self.config, serial=self.serial)
        if not controller.supported:
            return False
        ok, detail = controller.stop()
        if not ok:
            self.logger.warning("关闭模拟器失败: %s", detail)
        return bool(ok)

    def start_emulator(self) -> bool:
        """按当前截图实例的实现启动模拟器实例（不支持返回 False）。"""
        from backend.services.emulator_control import EmulatorController
        controller = EmulatorController.from_config(self.config, serial=self.serial)
        if not controller.supported:
            return False
        ok, detail = controller.start()
        if not ok:
            self.logger.warning("启动模拟器失败: %s", detail)
        return bool(ok)

    def restart_emulator(self) -> bool:
        return bool(self.stop_emulator() and self.start_emulator())

    def recreate(self) -> bool:
        """释放并重新创建截图实例（模拟器重启后重连）。"""
        self.logger.info("重建截图实例（模拟器重启后重连）")
        self.release()
        self.current_screen = self.create_screen_instance()
        return bool(self.current_screen and self.current_screen.ready)

    def emulator_state(self):
        """当前截图后端对应的模拟器运行时状态。"""
        if self.current_screen is None:
            from backend.core.legacy.Screen.emulator_state import EmulatorRuntimeState
            return EmulatorRuntimeState(supported=False, detail="没有截图实例")
        return self.current_screen.emulator_state()
