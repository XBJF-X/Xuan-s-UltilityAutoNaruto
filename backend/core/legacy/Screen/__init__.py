import abc
import logging
from enum import Enum

from backend.core.legacy.Config import Config
from backend.core.legacy.Screen.emulator_state import EmulatorRuntimeState


class ScreenMode(Enum):
    DroidCastRaw = 0
    WindowCapture = 1
    U2 = 2
    MuMu = 3
    LD = 4


class Screen(abc.ABC):
    """
    截图类抽象基类，定义所有截图类必须实现的核心接口
    """

    def __init__(self, config: Config, parent_logger):
        self.config = config
        self.logger = parent_logger.getChild(self.__class__.__name__) if parent_logger else logging.getLogger(self.__class__.__name__)
        self._ready = False

    @property
    def ready(self):
        """通用属性：判断实例是否就绪"""
        return self._ready

    @abc.abstractmethod
    def init(self):
        """抽象方法：初始化截图实例（子类必须实现）"""
        pass

    @abc.abstractmethod
    def release(self):
        """抽象方法：释放截图实例资源（子类必须实现）"""
        pass

    @abc.abstractmethod
    def screencap(self):
        """抽象方法：执行截图（子类必须实现），返回截图数据"""
        pass

    def restart_emulator(self):
        """
        重启模拟器（子类按需重载）。
        基类默认实现：通过 adb 命令重启（适用于普通模拟器截图模式 0/1/2）。
        返回 True 表示重启指令已发出。
        """
        serial = str(getattr(self, "_effective_serial", "")
                     or self.config.get_config("串口", "") or "").strip().replace("：", ":")
        if not serial:
            self.logger.warning("未配置串口，无法通过 adb 重启模拟器")
            return False
        try:
            from backend.runtime.adb_env import get_adb_executable
            import xuan_process as xp
            self.logger.info(f"通过 adb 重启模拟器: {serial}")
            done = xp.run_hidden(
                [get_adb_executable(), "-s", serial, "reboot"],
                capture_output=True, timeout=30)
            return int(getattr(done, "returncode", 1)) == 0
        except Exception as e:
            self.logger.error(f"adb 重启模拟器失败: {e}")
            return False

    def stop_emulator(self) -> bool:
        """关闭模拟器实例（v0.18：仅支持按实例序号控制的模拟器覆写）。

        基类不支持"单独关闭"（adb 只能 reboot），返回 False 让恢复流程升级到
        "重启模拟器" 或直接通知用户。
        """
        return False

    def start_emulator(self) -> bool:
        """启动模拟器实例（与 `stop_emulator` 成对；基类不支持，返回 False）。"""
        return False

    def emulator_state(self) -> EmulatorRuntimeState:
        """查询模拟器运行时状态（基类只有截图 ready，无法精确判断进程/启动）。"""
        return EmulatorRuntimeState(
            supported=False,
            present=bool(self.ready),
            booted=bool(self.ready),
            window_ready=bool(self.ready),
            detail="该截图后端不支持精确模拟器状态",
        )

    def adb_boot_completed(self) -> bool | None:
        """通过 adb 查询系统启动完成；查询失败返回 None。"""
        serial = str(getattr(self, "_effective_serial", "")
                     or self.config.get_config("串口", "") or "").strip().replace("：", ":")
        if not serial:
            return None
        try:
            from backend.runtime.adb_env import get_adb_executable
            import xuan_process as xp
            result = xp.run_hidden(
                [get_adb_executable(), "-s", serial, "shell",
                 "getprop", "sys.boot_completed"],
                capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=10,
            )
            if int(getattr(result, "returncode", 1)) != 0:
                return None
            return str(result.stdout or "").strip() == "1"
        except Exception as e:
            self.logger.debug("查询 adb 启动完成失败: %s", e)
            return None

    def __del__(self):
        """通用析构方法：自动释放资源"""
        self.release()
