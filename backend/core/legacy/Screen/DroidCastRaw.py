import os
import signal
import time

import cv2
import numpy as np
from requests import Session

from backend.utils import get_real_path
from backend.core.legacy.Config import Config
from backend.core.legacy.Screen import Screen
from backend.runtime.adb_env import ensure_bundled_adb, get_adb_executable
import xuan_process as xp

# 统一使用依赖库自带的 adb（避免与用户本机 adb 争用 server）
ensure_bundled_adb()


class DroidCastRaw(Screen):
    adb_command = ['adb']

    class DeviceConnect(Exception):
        pass

    class PushApk(Exception):
        pass

    class StartService(Exception):
        pass

    class CheckService(Exception):
        pass

    class ForwardPort(Exception):
        pass

    def __init__(self, config: Config, parent_logger, *, serial: str = ""):
        super().__init__(config, parent_logger)
        self.serial = str(serial or config.get_config("串口", "") or "").strip().replace("：", ":")
        self.init_error = ""
        # 实例级覆盖：统一使用项目自带 adb（类属性保留仅为兼容旧引用）
        self.adb_command = [get_adb_executable()]
        self.device_port = 8080  # 设备上的服务端口
        self.pc_port = 53516  # 电脑上的转发端口
        self.session = Session()
        self.service_thread = None

    def init(self):
        self._ready = False
        self.init_error = ""
        try:
            signal.signal(signal.SIGINT, self._handler)
        except (ValueError, OSError):
            # 非主线程初始化时不能安装信号处理器；不影响截图主流程。
            pass
        try:
            self._cleanup_ports()
            self._identify_device()
            self._push_apk()
            self._start_droidcastraw_service()
            if self.STARTUP_DELAY_SECONDS > 0:
                time.sleep(self.STARTUP_DELAY_SECONDS)
            self._forward_port()
            self._ready = True
        except self.DeviceConnect as e:
            self.init_error = str(e)
            self._ready = False
            self.logger.error(f"设备连接错误：{e}")
        except self.PushApk as e:
            self.init_error = str(e)
            self._ready = False
            self.logger.error(f"安装包推送错误：{e}")
        except self.ForwardPort as e:
            self.init_error = str(e)
            self._ready = False
            self.logger.error(f"端口转发错误: {e}")
        except self.StartService as e:
            self.init_error = str(e)
            self._ready = False
            self.logger.error(f"DroidCast 服务启动错误：{e}")
        except Exception as e:
            self.init_error = str(e)
            self._ready = False
            self.logger.error(f"未知错误：{e}")

    STARTUP_DELAY_SECONDS = 2.0

    def _cleanup_ports(self):
        """连接前清理设备和电脑上的端口占用"""
        self.logger.info("开始清理端口资源...")

        # 1. 清除电脑上的ADB端口转发规则
        self.logger.debug(f"清理电脑上的端口转发：tcp:{self.pc_port}")
        return_code, _, stderr = self._run_adb(["forward", "--remove", f"tcp:{self.pc_port}"])
        if return_code != 0 and "not found" not in stderr:
            self.logger.warning(f"清理端口转发失败：{stderr.strip()}")

        # 2. 清除设备上占用目标端口的进程
        self.logger.debug(f"清理设备上占用端口 {self.device_port} 的进程")
        # 通过netstat查找占用端口的进程PID（需要设备支持netstat）
        return_code, output, stderr = self._run_adb([
            "shell", f"netstat -tulnp | grep :{self.device_port} | awk '{{print $7}}' | cut -d'/' -f1"
        ])
        if return_code == 0 and output.strip():
            pids = output.strip().split()
            for pid in pids:
                rc, _, err = self._run_adb(["shell", f"kill {pid}"])
                if rc == 0:
                    self.logger.debug(f"已终止设备上占用端口的进程：{pid}")
                else:
                    self.logger.debug(f"终止设备端口占用进程 {pid} 失败（忽略）: {err}")
        else:
            self.logger.debug(f"设备端口 {self.device_port} 未被占用或清理失败")

        # 3. 不在此处 kill-server：ADB server 是主机级共享进程，单个截图实例
        #    初始化时重启会连带打断其他配置的 MiniTouch 连接（2026-12-15 现场）。
        #    后面 forward / shell 命令会按需启动/复用 server；需要重置时统一走
        #    AdbSupervisor 或用户显式“重启 ADB 服务”操作。
        self.logger.debug("跳过重启ADB服务（共享 server，避免影响其他配置）")

    def _start_droidcastraw_service(self):
        """启动 DroidCast 服务（统一 hidden adb + 明确返回码判定）。"""
        if not self.serial:
            raise self.DeviceConnect("缺少在线设备 serial，无法启动 DroidCast 服务")
        # 先清理可能存在的旧进程
        self._run_adb(["shell", "pkill -f DroidCast_raw"])

        # 启动服务并重定向输出到文件；_run_adb 会附带 -s <serial> 并检查返回码。
        return_code, output, stderr = self._run_adb([
            "shell",
            "CLASSPATH=/data/local/tmp/DroidCast_raw-release-1.1.apk",
            "app_process",
            "/",
            "ink.mol.droidcast_raw.Main",
            f"--port={self.device_port}",
            "> /sdcard/droidcast.log 2>&1 &",
        ])
        if return_code != 0:
            raise self.StartService(
                f"启动 DroidCast 服务失败（退出码 {return_code}）："
                f"{(stderr or output or '').strip()}")
        self.logger.info("DroidCast服务启动命令已执行")

    def _run_adb(self, args, pipe_output=True, timeout: float = 15.0):
        """统一走 hidden helper 执行 adb（带 -s 设备串口），返回 (rc, stdout, stderr)。"""
        argv = list(self.adb_command)
        if self.serial:
            argv += ["-s", self.serial]
        elif any(str(arg) in ("shell", "push", "forward") for arg in args):
            return 1, "", "缺少设备 serial"
        argv += [str(arg) for arg in args]
        try:
            done = xp.run_hidden(argv, capture_output=True, text=True,
                                 encoding="utf-8", errors="replace", timeout=timeout)
        except Exception as e:
            return 124, "", f"adb 命令执行失败: {e}"
        return (int(getattr(done, "returncode", 1) or 0),
                str(getattr(done, "stdout", "") or ""),
                str(getattr(done, "stderr", "") or ""))

    def _identify_device(self):
        """M-01：直接接受启动边界/权威解析出的在线 serial，不再自行执行 adb devices。"""
        if self.serial:
            self.logger.debug(f"已选择设备：{self.serial}")
            return
        try:
            from backend.core.serial_authority import get_serial_authority
            online = get_serial_authority().list_adb_serials()
        except Exception as e:
            raise self.DeviceConnect(f"串口权威查询在线设备失败：{e}") from e
        if not online:
            raise self.DeviceConnect("未发现任何在线设备，请确保设备已连接并开启USB调试")
        if len(online) == 1:
            self.serial = online[0]
            self.logger.debug(f"自动选择权威在线唯一设备：{self.serial}")
            return
        raise self.DeviceConnect(f"发现多个在线设备，请传入设备序列号（可选：{', '.join(online)}）")

    def _push_apk(self):
        apk_local_path = get_real_path("_internal/minidevice/bin/DroidCast_1.3.1.apk")
        return_code, output, stderr = self._run_adb(["push", apk_local_path, "/data/local/tmp/"])
        if return_code != 0:
            raise self.PushApk(f"推送安装包出错：{stderr.strip()}")
        else:
            self.logger.info("推送安装包成功")

    def _forward_port(self):
        return_code, output, stderr = self._run_adb(
            [
                "forward",
                f"tcp:{self.pc_port}",
                f"tcp:{self.device_port}"
            ]
        )
        if return_code != 0:
            raise self.ForwardPort((stderr or output or "").strip())
        else:
            self.logger.info(f"转发端口成功：{output}")

    def _handler(self, signum, frame):
        self.logger.debug(f'\n>>> Signal caught: {signum}')
        return_code, _, _ = self._run_adb(["forward", "--remove", f"tcp:{self.pc_port}"])
        self.logger.debug(f">>> adb unforward tcp:{self.pc_port}")
        if self.service_thread and self.service_thread.is_alive():
            self.logger.debug(">>> 等待服务线程结束...")

    def screencap(self):
        image = self.session.get(f'http://127.0.0.1:{self.pc_port}/screenshot?width=1600&height=900', timeout=3).content
        shape = (900, 1600)
        try:
            arr = np.frombuffer(image, dtype=np.uint16)
            arr = arr.reshape(shape)
        except ValueError:
            if len(image) < 500:
                self.logger.warning(f'Unexpected screenshot: {image}')
        r = cv2.bitwise_and(arr, 0b1111100000000000)
        r = cv2.convertScaleAbs(r, alpha=0.00390625)
        m = cv2.convertScaleAbs(r, alpha=0.03125)
        cv2.add(r, m, dst=r)

        g = cv2.bitwise_and(arr, 0b0000011111100000)
        g = cv2.convertScaleAbs(g, alpha=0.125)
        m = cv2.convertScaleAbs(g, alpha=0.015625, dst=m)
        cv2.add(g, m, dst=g)

        b = cv2.bitwise_and(arr, 0b0000000000011111)
        b = cv2.convertScaleAbs(b, alpha=8)
        m = cv2.convertScaleAbs(b, alpha=0.03125, dst=m)
        cv2.add(b, m, dst=b)
        image = cv2.merge([b, g, r])

        return image

    def release(self):
        self._ready = False
        try:
            db = getattr(self, "adb_command", None)
            if db and getattr(self, "pc_port", 0):
                self._run_adb(["forward", "--remove", f"tcp:{self.pc_port}"], timeout=5.0)
        except Exception as e:
            self.logger.debug("释放 DroidCast 端口转发失败（忽略）: %s", e)


if __name__ == "__main__":
    os.environ['PATH'] = os.pathsep.join(["D:/Program Files (x86)/leidian/LDPlayer9",
                                             os.environ.get('PATH', '')])
    d = DroidCastRaw(Config())
    d.init()
    time.sleep(3)
    start = time.perf_counter()
    screen = d.screencap()
    for i in range(100):
        screen = d.screencap()
    print(f"单张耗时：{(time.perf_counter() - start) * 1000 / 100}ms")
