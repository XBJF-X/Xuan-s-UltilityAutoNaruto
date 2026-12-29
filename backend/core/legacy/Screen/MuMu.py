import ctypes
import functools
import os
import threading
from ctypes import wintypes, c_char_p, c_ubyte

import cv2
import numpy as np

from backend.core.legacy.Config import Config
from backend.core.legacy.Screen import Screen
from backend.core.legacy.Screen.emulator_state import EmulatorRuntimeState


# ---------------------------------------------------------------------------
# 进程级 MuMu IPC 协调（2026-12-29 反馈：Config_10 实例5 截到 Config_7 实例3 的画面）
# ---------------------------------------------------------------------------
# external_renderer_ipc.dll 的 RPC 连接是进程级共享资源：
#   * 多个配置的调度器线程同时调用 nemu_connect / nemu_capture_display /
#     nemu_disconnect 时，DLL 的句柄/连接状态会互相影响（现场：一次
#     nemu_disconnect 让另一实例的 nemu_get_display_id 返回 -1 并报
#     "cannot find rpc connection"）。
#   * 因此所有原生调用（含 load/connect/screencap/disconnect/reload 序列）
#     必须用进程级 RLock 串行化；同时显式 release 后递增连接 epoch，让其它
#     MuMu 实例在下一帧前主动重连，不能继续用可能已失效的 handle。
#
# 约束：持锁期间不做 numpy 转换/cv2 缩放/翻转；这些放到锁外。
_NEMU_IPC_LOCK = threading.RLock()
_NEMU_EPOCH_LOCK = threading.Lock()
_NEMU_IPC_EPOCH = 0


def _nemu_ipc_locked(fn):
    """把一次 MuMu 外部渲染器原生调用（或原生调用序列）放入进程级 RLock。"""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with _NEMU_IPC_LOCK:
            return fn(*args, **kwargs)
    return wrapper


def _current_nemu_ipc_epoch() -> int:
    """当前进程级 MuMu IPC 连接世代（整数只读快照）。"""
    with _NEMU_EPOCH_LOCK:
        return _NEMU_IPC_EPOCH


def _advance_nemu_ipc_epoch() -> tuple[int, int]:
    """递增连接世代；调用方必须已经持有 ``_NEMU_IPC_LOCK``。"""
    global _NEMU_IPC_EPOCH
    with _NEMU_EPOCH_LOCK:
        before = _NEMU_IPC_EPOCH
        _NEMU_IPC_EPOCH = before + 1
        return before, _NEMU_IPC_EPOCH


class MuMu(Screen):
    """
    MuMu特化截图，调用MuMu内置的库函数实现截图，特点：
    1.速度快（约7-10ms）
    2.不受模拟器窗口大小位置和可视性的限制，最小化或调整窗口大小或窗口边界超出范围依旧生效
    """

    def __init__(self, config: Config, parent_logger=None):
        super().__init__(config, parent_logger)
        self.mumu_handle = 0
        self.display_width = 0
        self.display_height = 0
        self.display_buffer = None
        self.current_mumu_path = None
        self.current_inst_index = None
        self.inited = False
        # 该对象当前 handle 建立/校验时的进程级 IPC 世代。与
        # _current_nemu_ipc_epoch() 不一致 → 下一帧前必须重连。
        self._ipc_epoch = None
        self.package_name = "com.tencent.KiHan"  # 默认包名
        self._ready = False

        # 函数指针
        self.connect_func = None
        self.disconnect_func = None
        self.get_display_id_func = None
        self.capture_display_func = None
        self.input_text_func = None
        self.input_event_touch_down_func = None
        self.input_event_touch_up_func = None
        self.input_event_key_down_func = None
        self.input_event_key_up_func = None

        # 定义函数类型
        self.NEMU_HANDLE = ctypes.c_void_p

        # 加载 Windows 库
        self.kernel32 = ctypes.windll.kernel32
        self.LoadLibrary = self.kernel32.LoadLibraryW
        self.GetProcAddress = self.kernel32.GetProcAddress
        self.FreeLibrary = self.kernel32.FreeLibrary

        # 设置函数参数和返回类型
        self.LoadLibrary.argtypes = [wintypes.LPCWSTR]
        self.LoadLibrary.restype = wintypes.HMODULE

        self.GetProcAddress.argtypes = [wintypes.HMODULE, ctypes.c_char_p]
        self.GetProcAddress.restype = ctypes.c_void_p

        self.FreeLibrary.argtypes = [wintypes.HMODULE]
        self.FreeLibrary.restype = wintypes.BOOL

    @_nemu_ipc_locked
    def init(self):
        """初始化 MuMu 模拟器连接（load→connect→init_screencap 全程在 IPC 锁内）。"""
        try:
            # 路径键统一收成字符串；空值/异常类型交给 _load_mumu_library 明确报错，
            # 不能把 {} 传进 os.path.join（V17→V18.7 迁移丢失路径时的崩溃点）。
            self.current_mumu_path = str(self.config.get_config('MuMu安装路径') or "").strip()
            self.current_inst_index = self.config.get_config('MuMu实例索引')
            self.package_name = str(
                self.config.get_config('MuMu操作应用包名') or "com.tencent.KiHan")

            # 尝试加载 DLL；未完成初始化时 ready 必须为 False，让 ScreenManager
            # 按既有回退流程处理，而不是假装就绪后在 screencap 里反复失败。
            self.inited = bool(
                self._load_mumu_library() and self._connect_mumu(entry="init")
                and self._init_screencap())
            self._ready = self.inited
            if self.inited:
                self._ipc_epoch = _current_nemu_ipc_epoch()

        except Exception as e:
            self._ready = False
            raise e

    def _ipc_diag_fields(self, entry: str = "") -> str:
        """MuMu IPC 诊断字段（不打印凭据）。取不到的项标 ``?``/缺省值。"""
        config = getattr(self, "config", None)
        config_id = str(getattr(config, "config_id", "") or "")
        if not config_id:
            config_id = str(getattr(getattr(config, "config_path", None), "stem", "") or "")
        serial = str(getattr(self, "_effective_serial", "") or "")
        return (f"config_id={config_id or '?'} | 实例={getattr(self, 'current_inst_index', '?')} | "
                f"serial={serial or '?'} | handle={getattr(self, 'mumu_handle', 0)} | "
                f"epoch={_current_nemu_ipc_epoch()} | 入口={entry or '?'}")

    @_nemu_ipc_locked
    def _reload(self):
        """重新加载库并连接。

        这是本实例看到旧 handle 失效后的局部修复，**不抬升进程 epoch**：否则
        每个实例的 _reload 都会再让其它实例过期，形成无限重连阶梯。显式
        release 才抬升 epoch（见 release()）。
        """
        self.inited = (self._load_mumu_library() and self._connect_mumu(entry="reload")
                       and self._init_screencap())
        self._ready = bool(self.inited)
        if self.inited:
            self._ipc_epoch = _current_nemu_ipc_epoch()
        self.logger.debug(f"重新加载库和连接模拟器: {self.inited}")
        if self.inited:
            self.logger.info("MuMu IPC 重连完成 | %s",
                             self._ipc_diag_fields("reload"))
        return self.inited


    @_nemu_ipc_locked
    def _load_mumu_library(self):
        """加载 MuMu 模拟器的 DLL 库"""
        # DLL 候选相对路径由 core/emulator_env.py 单点提供（阶段 3 去重：
        # 此前 MuMu.py 的候选顺序与 validate/device/scheduler_service 不同）
        from backend.core.emulator_env import MUMU_DLL_CANDIDATES
        mumu_path = str(self.current_mumu_path or "").strip()
        self.current_mumu_path = mumu_path
        if not mumu_path:
            self.logger.warning(
                "未配置 MuMu安装路径，无法初始化 MuMu 截图；请在「设置 → 助手设置 → "
                "MuMu 安装路径」选择 MuMu 根目录（目录内含 MuMuManager.exe）")
            return False
        lib_paths = [os.path.join(mumu_path, rel)
                     for rel in MUMU_DLL_CANDIDATES]
        no_exist_lib_paths = []
        load_failed_lib_paths = []
        dll_handle = None
        for lib_path in lib_paths:
            if os.path.exists(lib_path):
                # 只记录成功加载的 handle，避免"前面成功、后面失败"被覆盖成 0 而误报
                handle = self.LoadLibrary(lib_path)
                if handle:
                    dll_handle = handle
                else:
                    load_failed_lib_paths.append(lib_path)
            else:
                no_exist_lib_paths.append(lib_path)

        if not dll_handle:
            for lib_path in no_exist_lib_paths:
                self.logger.warning(f"加载库失败: {lib_path}")
            for lib_path in load_failed_lib_paths:
                self.logger.warning(f"动态库存在但加载失败（可能依赖缺失/位数不匹配/被占用）: {lib_path}")
            self.logger.warning("请仔细检查MuMu安装路径和实例索引配置，如果不知道怎么配置请认真参考README！！！")
            return False

        # 获取函数地址
        def get_function(func_name, argtypes, restype):
            func_ptr = self.GetProcAddress(dll_handle, func_name.encode('ascii'))
            if not func_ptr:
                return None

            func = ctypes.CFUNCTYPE(restype, *argtypes)(func_ptr)
            return func

        # 定义函数参数和返回类型
        self.connect_func = get_function(
            "nemu_connect",
            [wintypes.LPCWSTR, ctypes.c_int],
            self.NEMU_HANDLE
        )

        self.disconnect_func = get_function(
            "nemu_disconnect",
            [self.NEMU_HANDLE],
            ctypes.c_void_p
        )

        self.get_display_id_func = get_function(
            "nemu_get_display_id",
            [self.NEMU_HANDLE, ctypes.c_char_p, ctypes.c_int],
            ctypes.c_int
        )

        self.capture_display_func = get_function(
            "nemu_capture_display",
            [self.NEMU_HANDLE, ctypes.c_int, ctypes.c_int,
                ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int),
                ctypes.POINTER(ctypes.c_ubyte)],
            ctypes.c_int
        )

        self.input_text_func = get_function(
            "nemu_input_text",
            [self.NEMU_HANDLE, ctypes.c_char_p],
            ctypes.c_int
        )

        # 触摸事件函数
        self.input_event_touch_down_func = get_function(
            "nemu_input_event_touch_down",
            [self.NEMU_HANDLE, ctypes.c_int, ctypes.c_int, ctypes.c_int],
            ctypes.c_int
        )

        self.input_event_touch_up_func = get_function(
            "nemu_input_event_touch_up",
            [self.NEMU_HANDLE, ctypes.c_int, ctypes.c_int, ctypes.c_int],
            ctypes.c_int
        )

        # 按键事件函数
        self.input_event_key_down_func = get_function(
            "nemu_input_event_key_down",
            [self.NEMU_HANDLE, ctypes.c_int],
            ctypes.c_int
        )

        self.input_event_key_up_func = get_function(
            "nemu_input_event_key_up",
            [self.NEMU_HANDLE, ctypes.c_int],
            ctypes.c_int
        )

        # 检查必要的函数是否加载成功
        if not self.connect_func:
            self.logger.warning("函数指针获取失败: nemu_connect")
            return False

        if not self.disconnect_func:
            self.logger.warning("函数指针获取失败: nemu_disconnect")
            return False

        if not self.capture_display_func:
            self.logger.warning("函数指针获取失败: nemu_capture_display")
            return False

        # get_display_id 函数在旧版本中可能不存在，这里只是警告
        if not self.get_display_id_func:
            self.logger.warning("加载 nemu_get_display_id 函数指针失败，请更新模拟器版本")

        return True

    @_nemu_ipc_locked
    def _connect_mumu(self, entry: str = ""):
        """连接到 MuMu 模拟器实例（调用方 init/_reload 已在进程级 IPC 锁内）。"""
        if not self.connect_func:
            self.logger.warning("connect_func 函数指针为空")
            return False

        # 连接到模拟器
        self.mumu_handle = self.connect_func(self.current_mumu_path, self.current_inst_index)

        if not self.mumu_handle:
            self.logger.error(
                f"连接到MuMu模拟器失败: 安装路径={self.current_mumu_path}, "
                f"实例化序号={self.current_inst_index} | {self._ipc_diag_fields(entry)}")
            return False
        self.logger.info(
            f"连接到MuMu模拟器成功: 安装路径={self.current_mumu_path}, "
            f"实例化序号={self.current_inst_index} | {self._ipc_diag_fields(entry)}")
        return True

    @_nemu_ipc_locked
    def _init_screencap(self):
        """初始化屏幕捕获功能"""
        if not self.capture_display_func:
            self.logger.warning("capture_display_func 函数指针为空")
            return False

        display_id = self._get_display_id()
        self.logger.debug(f"获取 Display id: {display_id} | {self._ipc_diag_fields('init_screencap')}")

        # 先获取屏幕尺寸
        width = ctypes.c_int()
        height = ctypes.c_int()
        ret = self.capture_display_func(self.mumu_handle, display_id, 0, ctypes.byref(width), ctypes.byref(height), None)

        # 根据文档，这里返回 0 表示成功
        if ret:
            self.logger.warning(f"捕获显示画面失败: ret={ret}, handle={self.mumu_handle}, display_id={display_id}")
            return False

        self.display_width = width.value
        self.display_height = height.value

        # 分配缓冲区 (RGBA 格式)
        buffer_size = self.display_width * self.display_height * 4
        self.display_buffer = (c_ubyte * buffer_size)()

        self.logger.debug(f"Display 初始化: width={self.display_width}, height={self.display_height}, buffer_size={buffer_size}")
        return True

    @_nemu_ipc_locked
    def _get_display_id(self):
        if not self.get_display_id_func:
            self.logger.warning("get_display_id_func_ 函数指针为空，MuMu模拟器版本过低，请升级")
            return 0
        display_id = self.get_display_id_func(self.mumu_handle, c_char_p(self.package_name.encode('utf-8')), 0)
        # self.logger.debug(f"获取Display id : {display_id}")
        if display_id < 0:
            self.logger.warning(
                f"获取Display id失败：{display_id} | {self._ipc_diag_fields('get_display_id')}")
            return 0
        return display_id

    @_nemu_ipc_locked
    def _disconnect_mumu(self):
        """断开与模拟器的连接"""
        self.logger.debug(
            f"断开MuMu模拟器连接: Handle={self.mumu_handle} | {self._ipc_diag_fields('release')}")

        if self.mumu_handle:
            self.disconnect_func(self.mumu_handle)
            self.mumu_handle = 0

    def _manager_path(self):
        """定位 MuMuManager.exe（候选目录由 core/emulator_env.py 单点提供）。"""
        mumu_path = self.config.get_config("MuMu安装路径", "")
        if not mumu_path:
            self.logger.warning("未配置 MuMu安装路径，无法控制模拟器")
            return None
        from backend.core.emulator_env import find_mumu_manager
        manager = find_mumu_manager(mumu_path)
        if not manager:
            self.logger.warning(f"未找到 MuMuManager.exe: {mumu_path}")
        return manager

    def _manager_cmd(self, action: str, timeout: int = 30) -> bool:
        """执行 MuMuManager 启动/关闭（兼容新版 ``control`` 与旧版直接动作）。

        失败返回 False；新版 JSON 的 ``errmsg``（如实例索引不存在）会记录到日志。
        """
        manager = self._manager_path()
        if not manager:
            return False
        inst_index = self.config.get_config("MuMu实例索引", 0)
        from backend.core.emulator_env import run_mumu_manager_action

        ok, detail = run_mumu_manager_action(
            manager, action, inst_index, timeout=timeout)
        if not ok:
            self.logger.error(f"MuMuManager {action} 执行失败: {detail}")
        return ok

    def emulator_state(self) -> EmulatorRuntimeState:
        """MuMuManager info 状态；统一走 emulator_env 解析器，失败回退 adb boot_completed。"""
        from backend.core.emulator_env import probe_mumu_instance
        manager = self._manager_path()
        index = self.config.get_config("MuMu实例索引", 0)
        if not manager:
            return EmulatorRuntimeState(
                supported=False, present=bool(self.ready),
                booted=bool(self.ready), window_ready=bool(self.ready),
                detail="未找到 MuMuManager.exe")
        info = probe_mumu_instance(manager, int(index), timeout=30)
        if info is not None:
            running = bool(info.running)
            detail = "MuMuManager info: running"
            if info.resolution:
                detail += f", resolution={info.resolution[0]}x{info.resolution[1]}"
            return EmulatorRuntimeState(
                supported=True, present=running, booted=running,
                window_ready=running, detail=detail)

        booted = self.adb_boot_completed()
        if booted is None:
            return EmulatorRuntimeState(
                supported=False, present=bool(self.ready),
                booted=bool(self.ready), window_ready=bool(self.ready),
                detail="MuMuManager/adb 状态均不可用")
        return EmulatorRuntimeState(
            supported=True, present=bool(booted), booted=bool(booted),
            window_ready=bool(booted), detail="adb boot_completed 回退")

    def stop_emulator(self) -> bool:
        """按实例序号关闭 MuMu 模拟器（v0.18 卡死恢复 L3 使用）。"""
        self.logger.info("通过 MuMuManager 关闭模拟器: 实例索引=%s",
                         self.config.get_config("MuMu实例索引", 0))
        return self._manager_cmd("shutdown")

    def start_emulator(self) -> bool:
        """按实例序号启动 MuMu 模拟器。"""
        self.logger.info("通过 MuMuManager 启动模拟器: 实例索引=%s",
                         self.config.get_config("MuMu实例索引", 0))
        return self._manager_cmd("launch")

    def restart_emulator(self):
        """
        重启 MuMu 模拟器：通过安装目录下的 MuMuManager.exe 命令行实现。
        命令格式参考 https://mumu.163.com/help/20240726/35047_1170006.html#a1
        使用实例索引序号（MuMu实例索引）定位目标实例。
        """
        import time
        stopped = self.stop_emulator()
        if not stopped:
            return False
        time.sleep(3)
        return self.start_emulator()

    @_nemu_ipc_locked
    def release(self):
        """释放资源并断开连接。

        显式 release 会执行 nemu_disconnect；现场证明它会打断同进程其它
        配置正在使用的共享 RPC。因此这里递增进程级 epoch，其它 MuMu 实例
        下一帧前会感知并有序重连。_reload 不改 epoch，避免互相触发无限重连。
        """
        self.inited = False
        self._ready = False
        had_handle = bool(getattr(self, "mumu_handle", 0))
        self._disconnect_mumu()
        if had_handle:
            before, after = _advance_nemu_ipc_epoch()
            self._ipc_epoch = after
            self.logger.info(
                "MuMu IPC 连接世代递增（同进程其它实例下一帧前重连）: epoch %s→%s | %s",
                before, after, self._ipc_diag_fields("release"))

    @_nemu_ipc_locked
    def _capture_raw_locked(self):
        """[持有进程级 IPC 锁] epoch 校验 → 原生截图 → 复制独立像素缓冲。

        同一实例可能同时被识别线程与缩略图/预览线程调用；在锁内 copy 一份
        像素，释放锁后再做 cvtColor/resize/flip，避免下一帧覆盖共享缓冲。
        """
        if not self.capture_display_func:
            self.logger.warning("capture_display_func 函数指针为空")
            return None
        if not getattr(self, "mumu_handle", 0):
            self.logger.warning("MuMu 连接已释放，无法截图（需重新 init/连接） | %s",
                                self._ipc_diag_fields("screencap"))
            return None

        current_epoch = _current_nemu_ipc_epoch()
        seen_epoch = getattr(self, "_ipc_epoch", None)
        if seen_epoch is None:
            # 兼容 bare_new/旧对象：第一次只登记当前世代，不触发重连。
            self._ipc_epoch = current_epoch
        elif seen_epoch != current_epoch:
            # 同进程另一 MuMu 实例 release 过：共享 RPC 可能已失效或错绑。
            # 在下一帧前按本实例的配置重连；_reload 不改 epoch，不会来回震荡。
            self.logger.info(
                "MuMu IPC 连接世代变化（epoch %s→%s），下一帧前重连 | %s",
                seen_epoch, current_epoch, self._ipc_diag_fields("screencap"))
            if not self._reload():
                return None

        display_id = self._get_display_id()

        ret = self.capture_display_func(
            self.mumu_handle,
            display_id,
            len(self.display_buffer),
            ctypes.byref(ctypes.c_int(self.display_width)),
            ctypes.byref(ctypes.c_int(self.display_height)),
            self.display_buffer
        )

        if ret:
            # 尝试重新加载
            if not self._reload():
                self.logger.warning(
                    f"获取屏幕截图失败，Reload失败. ret={ret}, handle={self.mumu_handle}, "
                    f"display_id={display_id}, buffer_size={len(self.display_buffer)}, "
                    f"width={self.display_width}, height={self.display_height} | "
                    f"{self._ipc_diag_fields('screencap/reload')}")
                return None

            # 重新尝试；重连后重新取 display id（不能沿用重连前的旧值）
            display_id = self._get_display_id()
            ret = self.capture_display_func(
                self.mumu_handle,
                display_id,
                len(self.display_buffer),
                ctypes.byref(ctypes.c_int(self.display_width)),
                ctypes.byref(ctypes.c_int(self.display_height)),
                self.display_buffer
            )

            if ret:
                self.logger.warning(
                    f"Reload之后截图失败. ret={ret}, handle={self.mumu_handle}, "
                    f"display_id={display_id}, buffer_size={len(self.display_buffer)}, "
                    f"width={self.display_width}, height={self.display_height} | "
                    f"{self._ipc_diag_fields('screencap/reload')}")
                return None

        height = int(self.display_height)
        width = int(self.display_width)
        try:
            # 锁内复制，防止释放锁后其它线程的下一帧覆盖 self.display_buffer。
            raw = np.frombuffer(self.display_buffer, dtype=np.uint8).reshape(height, width, 4).copy()
        except (TypeError, ValueError):
            self.logger.warning(
                "MuMu 截图缓冲不可用: width=%s height=%s buffer=%s | %s",
                width, height, type(self.display_buffer).__name__,
                self._ipc_diag_fields("screencap"))
            return None
        return raw

    def screencap(self):
        """获取屏幕截图（原生调用在锁内；颜色转换/缩放/翻转在锁外）。"""
        raw = self._capture_raw_locked()
        if raw is None:
            return None

        # 纯 Python/OpenCV 计算不持全局 IPC 锁，避免阻塞其它 MuMu 实例。
        bgr = cv2.cvtColor(raw, cv2.COLOR_RGBA2BGR)
        if bgr.shape[:2] < (900, 1600):
            bgr = cv2.resize(bgr, (1600, 900), interpolation=cv2.INTER_CUBIC)
        elif bgr.shape[:2] > (900, 1600):
            bgr = cv2.resize(bgr, (1600, 900), interpolation=cv2.INTER_AREA)
        dst = cv2.flip(bgr, 0)  # 垂直翻转

        return dst

if __name__ == "__main__":
    # 创建实例并初始化
    mumu = MuMu(Config())
    if mumu.init():
        print("MuMu emulator initialized successfully!")
        # 捕获屏幕
        # start = time.perf_counter()
        # for i in range(200):
        #     screenshot = mumu.screencap()
        # print(f"{(time.perf_counter() - start) * 1000 / 200:.2f}")
        screenshot = mumu.screencap()
        if screenshot is not None:
            print(f"Captured screenshot: {screenshot.shape}")
            cv2.imshow("MuMu Screenshot", screenshot)
            cv2.waitKey(0)
            cv2.destroyAllWindows()
        else:
            print("Failed to capture screenshot")

        # 释放资源
        mumu.release()
    else:
        print("Failed to initialize MuMu emulator")
