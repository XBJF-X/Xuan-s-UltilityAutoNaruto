import enum
import logging
import threading
from typing import Any

from backend.core.legacy.Config import Config
from backend.core.legacy.Control import Control, ControlMode, resolve_control_mode


class ControlState(enum.Enum):
    """控制实例状态（v0.19：ready 由 state 派生）。"""

    EMPTY = "empty"
    NOT_READY = "not_ready"
    READY = "ready"


class ControlManager:
    """
    控制实例管理器
    负责：实例初始化、模式切换、统一调用控制接口
    """

    def __init__(self, config: Config, parent_logger=None, *,
                 target=None, authority=None):
        self.logger = parent_logger.getChild(self.__class__.__name__) if parent_logger else logging.getLogger(self.__class__.__name__)
        self.config = config
        # 启动边界解析出的串口快照 + 权威解析器：透传给 MiniTouch，避免各层再读原始空串。
        self.target = target
        self._authority = authority
        # U2 已弃用：存量配置里的 1 在这里被归一化为 MiniTouch（见 resolve_control_mode）
        self.control_mode = resolve_control_mode(
            self.config.get_config('控制模式'), self.logger)
        self._control_lock = threading.RLock()
        # "控制实例不可用"告警的边沿标记（避免重试循环把 WARNING 刷成日志洪水）
        self._not_ready_lock = threading.Lock()
        self._not_ready_warned = False
        self.current_control: Control | Any = self.create_control_instance()

    def __del__(self):
        """析构函数：自动释放资源"""
        self.release()

    @property
    def state(self) -> ControlState:
        """当前控制状态（单一只读快照）。"""
        with self._control_lock:
            control = self.current_control
            if control is None:
                return ControlState.EMPTY
            return (ControlState.READY if getattr(control, "ready", False)
                    else ControlState.NOT_READY)

    @property
    def ready(self):
        """统一的就绪判断（对外接口，派生自 state）。"""
        return self.state is ControlState.READY

    def create_control_instance(self):
        """初始化控制实例（U2 已弃用，统一创建 MiniTouch）。"""
        self.logger.info(f"当前控制模式：[{self.control_mode.name}]")
        try:
            # 懒导入：避免未安装 minidevice 时阻塞调度器启动。
            # MiniTouch 初始化失败时直接抛出，不降级——
            # 降级会导致"配置为 MiniTouch、实际实例为 U2"，Clicker 连点
            # 按配置走 MiniTouch 分支却拿到 U2 实例调用 multi_tap 崩溃刷屏；
            # 失败由上层 Device.device_ready / 调度器启动检测拦截，停止调度器。
            from backend.core.legacy.Control.MiniTouch import MiniTouch
            control = MiniTouch(self.config, self.logger,
                                target=getattr(self, "target", None),
                                authority=getattr(self, "_authority", None))

            if control.ready:
                self.logger.info(f"[{self.control_mode.name}]控制实例初始化完成")
            self.config.set_config('控制模式', self.control_mode.value)
            return control

        except Exception as e:
            self.logger.error(f"【{self.control_mode.name}】 初始化失败: {e}")
            self.logger.error(
                "控制实例初始化失败，调度器将停止。请检查[助手设置]中的串口连接与模拟器状态。")
            return None

    def switch_control_mode(self, new_mode: ControlMode):
        """切换控制模式（核心方法）。

        U2 已弃用：请求切到弃用模式时归一化为 MiniTouch（等价于 MiniTouch 模式下的
        空操作），不再创建 U2 实例。
        """
        new_mode = resolve_control_mode(new_mode, self.logger)
        self.logger.info(f"即将切换控制模式：[{new_mode.name}]")
        if new_mode == self.control_mode:
            self.logger.info(f"已经是[{new_mode.name}]模式")
            return

        # 顺序铁律（v0.17.49 修正）：先抬起并释放旧实例，再创建新实例。
        # 设备端只有一个 minitouch 进程，``MiniTouch.release()``（停旧）与
        # ``MiniTouchCore.__init__``（建新）都会 kill 它：若先建新实例再释放旧实例，
        # 旧实例的释放会把新实例刚启动的设备端进程一起杀掉，之后每次触摸发包都是
        # WinError 10053（每点一次就重建一次）。
        with self._control_lock:
            previous = self.current_control
            self.current_control = None
        if previous is not None:
            if hasattr(previous, "up_all_contacts"):
                try:
                    previous.up_all_contacts()
                except Exception as e:
                    self.logger.warning(f"切换控制模式前抬起触点失败: {e}")
            try:
                previous.release()
            except Exception as e:
                self.logger.warning(f"切换控制模式时释放旧实例失败: {e}")

        old_mode = self.control_mode
        self.control_mode = new_mode
        new_control = self.create_control_instance()
        if new_control is None:
            # 新实例创建失败：回滚控制模式，并尝试按原模式恢复一个可用实例
            self.logger.warning("控制实例创建失败，回滚控制模式并尝试恢复原实例")
            self.control_mode = old_mode
            restored = self.create_control_instance()
            with self._control_lock:
                self.current_control = restored
            if restored is None:
                self.logger.error(
                    f"控制实例不可用（[{old_mode.name}] 恢复失败），请检查串口与模拟器状态")
            return

        with self._control_lock:
            self.current_control = new_control

        self.config.set_config('控制模式', self.control_mode.value)

    def release(self):
        """释放当前实例"""
        lock = getattr(self, "_control_lock", None)
        if lock is None:
            return
        with lock:
            control = self.current_control
            self.current_control = None
        if control:
            control.release()
            self.logger.debug("当前控制实例已释放")

    def reconnect(self) -> bool:
        """模拟器重启后重建控制实例（v0.18 卡死恢复 L3 使用）。

        顺序固定为"先释放旧实例、再创建新实例"：设备端只有一个 minitouch 进程，
        先建新会被旧实例的 release 杀掉（见 `switch_control_mode` 的说明）。
        """
        self.logger.info("重建控制实例（模拟器重启后重连）")
        self.release()
        new_control = self.create_control_instance()
        with self._control_lock:
            self.current_control = new_control
        ready = bool(new_control is not None and getattr(new_control, "ready", False))
        if not ready:
            self.logger.error("控制实例重连失败（模拟器可能尚未就绪）")
        return ready

    def recover_control(self) -> bool:
        """启动就绪门禁期间主动恢复控制实例（用户 2026-12-09 反馈）。

        优先让现有 MiniTouch 做“忽略冷却”的重建（只关本地 socket，避免重复
        kill 设备端进程）；没有可用实例时退回 ``reconnect()``。
        """
        control = self.get_current_control()
        recover = getattr(control, "recover_now", None)
        if callable(recover):
            try:
                if recover():
                    return True
            except Exception as e:
                self.logger.warning("主动重建控制实例失败: %s", e)
        # 当前实例已经释放/无法自行恢复：退回“先释放再新建”。
        return self.reconnect()

    def get_current_control(self):
        with self._control_lock:
            return self.current_control

    def replace_current_control(self, new_control: Control | Any):
        with self._control_lock:
            old_control = self.current_control
            self.current_control = new_control
            return old_control

    # ------------------- 统一对外控制接口 -------------------
    def _warn_not_ready(self, action: str) -> None:
        """控制实例不可用：**每个"从就绪到不可用"的状态变化只告警一次**。

        现场教训（2026-12-07 19:40）：控制实例失效后，任务的重试循环每 45 次/秒
        调一次 ``click``，每次打一条 WARNING → 94 秒刷了 1.2 万行日志。这里改成
        边沿触发（附带原因），真正的"点不动"由 watchdog 的 CONTROL_LOST 统一处理。
        """
        reason = "未知"
        try:
            control = self.current_control
            if control is None:
                reason = "未创建"
            else:
                released = getattr(control, "_released", None)
                core = getattr(control, "_mt_core", "n/a")
                reason = (f"已释放={released} 核心={'空' if core is None else '在'}")
        except Exception:
            pass
        with self._not_ready_lock:
            if self._not_ready_warned:
                return
            self._not_ready_warned = True
        self.logger.warning(f"控制实例未就绪，{action}被丢弃（{reason}）；"
                            f"恢复前不再重复告警（由监视器判定输入通道失效）")

    def _mark_ready_again(self) -> None:
        with self._not_ready_lock:
            if self._not_ready_warned:
                self._not_ready_warned = False
                self.logger.info("控制实例恢复可用")

    def click(self, x, y) -> bool:
        with self._control_lock:
            if not self.ready:
                self._warn_not_ready("点击")
                return False
            try:
                ok = self.current_control.click(x, y)
                # 老控制后端可能返回 None（视为成功）；显式 False 表示连接已断开、
                # 未就绪等已上报健康总线的失败，无需每帧再打一条 WARNING。
                if ok is False:
                    return False
                self._mark_ready_again()
                return True
            except Exception as e:
                # 连接断开已由 MiniTouch 内部转为 False，不会走到这里；
                # 这里只保留非连接类的真实异常，避免 10054 刷屏。
                if getattr(e, "winerror", None) in (10053, 10054, 10055, 10060, 10061):
                    return False
                self.logger.warning(f"控制点击失败: {e}")
                return False

    def swipe(self, start_coordinate, end_coordinate, duration=0.5) -> bool:
        with self._control_lock:
            if not self.ready:
                self._warn_not_ready("滑动")
                return False
            try:
                ok = self.current_control.swipe(start_coordinate, end_coordinate, duration)
                if ok is False:
                    return False
                self._mark_ready_again()
                return True
            except Exception as e:
                if getattr(e, "winerror", None) in (10053, 10054, 10055, 10060, 10061):
                    return False
                self.logger.warning(f"控制滑动失败: {e}")
                return False

    def app_stop(self, package_name) -> bool:
        with self._control_lock:
            if not self.ready:
                return False
            self.current_control.app_stop(package_name)
            return True

    def app_start(self, package_name) -> bool:
        with self._control_lock:
            if not self.ready:
                return False
            self.current_control.app_start(package_name)
            return True

    def current_app(self):
        with self._control_lock:
            return self.current_control.current_app() if self.ready else None

    def input(self, input_text):
        with self._control_lock:
            if self.ready:
                self.current_control.input(input_text)

    def press_key(self, key):
        with self._control_lock:
            if self.ready:
                self.current_control.press_key(key)

    def touch_down(self, x, y):
        with self._control_lock:
            if self.ready:
                self.current_control.touch_down(x, y)

    def touch_up(self, x, y):
        with self._control_lock:
            if self.ready:
                self.current_control.touch_up(x, y)

    def long_press(self, x, y, duration):
        with self._control_lock:
            if self.ready:
                self.current_control.long_press(x, y, duration)

    @property
    def rotated(self):
        with self._control_lock:
            if self.ready:
                return self.current_control.rotated
