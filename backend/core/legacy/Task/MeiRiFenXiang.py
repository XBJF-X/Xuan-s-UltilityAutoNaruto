import time
from datetime import timedelta

from backend.core.legacy.Exceptions import TaskCompleted
from backend.core.legacy.Task.BaseTask import BaseTask, TransitionOn
from backend.core.legacy.Task.power_shot import save_power_screenshot

#: 任务执行参数：分享前是否保存战力截图（默认关闭，见 Todo T3）
PARAM_SAVE_POWER_SHOT = "保存战力截图"


class MeiRiFenXiang(BaseTask):
    source_scene = "个人信息-分享"
    task_max_duration = timedelta(minutes=3)

    def _save_power_shot_if_enabled(self) -> None:
        """分享跳转前保存当前画面（战力分享页）——参数关闭时零开销。

        产物在 screen_shot/<用户名>/战力截图/，按用户名独立保存：不计入截图配额/清理，
        不发反馈包，也不随删除配置归档。
        任何失败都只记警告、**不阻断分享任务**（截图属附赠产物）。
        """
        try:
            enabled = bool(self.config.get_task_exe_param(
                self.task_name, PARAM_SAVE_POWER_SHOT, False))
        except Exception as e:
            self.logger.debug("读取「%s」参数失败（按关闭处理）: %s",
                              PARAM_SAVE_POWER_SHOT, e)
            return
        if not enabled:
            return
        try:
            frame = self.operationer.screen_cap()
            username = str(self.config.get_config("用户名", "unknown") or "unknown")
            path = save_power_screenshot(frame, username)
            self.logger.info("已保存战力截图：%s", path)
        except Exception as e:
            self.logger.warning("保存战力截图失败（不影响分享）: %s", e)

    @TransitionOn()
    def _(self):
        # 分享跳转前先把战力画面存下来（share 预览页此刻还停在游戏内）
        self._save_power_shot_if_enabled()

        # 点击发给好友
        self.operationer.click_and_wait("发给好友", wait_time=2)

        timeout = 30
        start_time = time.perf_counter()
        while self.operationer.is_naruto_frontend:
            self.logger.debug("火影忍者仍处于前台...")
            self.operationer.click_and_wait("发给好友", wait_time=0)
            time.sleep(2)
            if time.perf_counter() - start_time > timeout:
                self.logger.debug("跳转分享失败，未能跳出游戏，请检查是否安装QQ/微信(与游戏账号对应)")
                raise
        start_time = time.perf_counter()
        share_app = ""
        while not self.operationer.is_naruto_frontend:
            # 采样前台包名（必须在 app_start 之前）：识别本次分享跳转到的 QQ/微信
            front_package = self.operationer.current_app_package
            if front_package in self.operationer.SHARE_APP_PACKAGES:
                share_app = front_package
            self.logger.debug("跳转成功，将返回游戏...")
            time.sleep(2)
            self.operationer.app_start()
            time.sleep(2)
            if not self.operationer.is_naruto_frontend:
                self.logger.debug("返回游戏失败，将尝试点击[Esc]键")
                self.operationer.press_key("BACK")
                time.sleep(1)

            if time.perf_counter() - start_time > timeout:
                self.logger.debug("返回游戏失败，请自行检查...")
                raise

        # 分享结束（游戏已回到前台）后关闭 QQ/微信后台，避免第三方应用常驻
        self.operationer.close_share_app_background(share_app)
        raise TaskCompleted("任务执行完成")
