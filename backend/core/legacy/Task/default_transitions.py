# -*- coding: utf-8 -*-
"""BaseTask 内置的「公共弹窗 / 独立场景」处理函数（阶段 3 从 BaseTask 类体外移）

注册方式与任务类完全一致：``@TransitionOn("场景名")`` + ``def _(self)``，
由 ``TransitionOn.__set_name__`` 在类创建时写入 ``transition_func`` 字典
（查询 = 搜 ``@TransitionOn("场景名")``；新增 = 在本类里加一个同写法的处理函数）。

``BaseTask`` 继承本类，于是：
- 实例侧 ``BaseTask.__init__`` 仍按 MRO 合并 ``transition_func``，子类同名场景覆盖默认实现；
- ``transition_func[scene](self)`` 的调用形态不变（字典里存普通函数，显式传入 self）；
- ``_record_transition_source`` 仍能取到 ``co_firstlineno``（定位到本文件具体行）。

本模块只放处理函数，不承载排期 / 路由 / 自救等框架逻辑。
"""
import time

from backend.core.legacy.Exceptions import (
    ConfigInvalidError,
    ElementNotDefinedError,
)
from backend.core.legacy.Task.transition_registry import TransitionOn


class DefaultTransitionHandlers:
    """内置公共弹窗 / 独立场景处理函数集合（只提供 ``transition_func``，不实例化）。"""

    source_scene = None
    """``TransitionOn.__set_name__`` 要求 owner 具备该属性；本类不做寻路，保持 None。"""

    transition_func: dict = {}
    """场景名 → 处理函数；由下面各 ``@TransitionOn`` 描述符在类创建时填充。"""

    @TransitionOn("二级密码")
    def _(self):
        """二级密码弹窗：输入密码并确认"""
        self.logger.info("出现二级密码窗口")
        password = self.config.get_config("二级密码")
        if len(password) != 6:
            raise ConfigInvalidError("请检查二级密码！")
        # 输入操作
        input_el = self.operationer.get_element("输入框")
        if input_el is None:
            raise ElementNotDefinedError("未找到二级密码输入框")
        self.operationer.click_and_input(input_el, password)
        # 点击二级密码-确定
        confirm_el = self.operationer.get_element("确定")
        if confirm_el is None:
            self.logger.error("未找到二级密码确认按钮")
            return False
        if not self.operationer.click_and_wait(confirm_el):
            self.logger.error("二级密码验证失败")
        return False

    @TransitionOn("升级")
    def _(self):
        """升级提示：点 X 关闭"""
        self.operationer.click_and_wait("X")
        return False

    @TransitionOn("公告")
    def _(self):
        """公告：点 X 关闭"""
        self.operationer.click_and_wait("X")
        return False

    @TransitionOn("登录界面-开始游戏")
    def _(self):
        """登录界面：点开始游戏"""
        self.operationer.click_and_wait("开始游戏")
        return False

    @TransitionOn("登录奖励")
    def _(self):
        """登录奖励：点领取"""
        self.operationer.click_and_wait("领取")
        return False

    @TransitionOn("好友排名至X位")
    def _(self):
        """好友排名至 X 位：点确定"""
        self.operationer.click_and_wait("确定")
        return False

    @TransitionOn("重连提示")
    def _(self):
        """重连提示：点继续"""
        self.logger.warning("即将尝试网络重连...")
        self.operationer.click_and_wait("继续")
        return False

    @TransitionOn("响应超时")
    def _(self):
        """响应超时"""
        self.operationer.click_and_wait("确定")
        self.logger.warning("响应超时！")
        return False

    @TransitionOn("安装包更新异常")
    def _(self):
        """安装包更新异常：点重试"""
        self.operationer.click_and_wait("重试")
        return False

    @TransitionOn("对方数据异常")
    def _(self):
        """对方数据异常"""
        self.operationer.click_and_wait("确定")
        self.logger.warning("对方数据异常，即将退出战斗...")
        return False

    @TransitionOn("网络不畅通")
    def _(self):
        """网络不畅通"""
        self.operationer.click_and_wait("确定")
        self.logger.warning("网络不通畅！")
        return False

    @TransitionOn("登录授权过期")
    def _(self):
        """登录授权过期：点忽略"""
        self.operationer.click_and_wait("忽略")
        self.logger.warning("登陆授权过期，已自动忽略并继续执行...")
        return False

    @TransitionOn("版本更新1")
    def _(self):
        """版本更新1：点重启游戏（更新重启期间冻结监视器，避免被判卡死）"""
        with self.expect_restart("版本更新"):
            self.operationer.click_and_wait("重启游戏")
        self.logger.warning("游戏出现版本更新，请重启游戏更新")
        return False

    @TransitionOn("版本更新2")
    def _(self):
        """版本更新2：点重启（同上）"""
        with self.expect_restart("版本更新"):
            self.operationer.click_and_wait("重启")
        self.logger.warning("游戏出现版本更新，此更新必须重启")
        return False

    @TransitionOn("是否隐藏气泡")
    def _(self):
        """是否隐藏气泡：关闭所有气泡 + 确定"""
        self.operationer.click_and_wait("关闭所有气泡")
        self.operationer.click_and_wait("确定")
        return False

    @TransitionOn("网络连接失败")
    def _(self):
        """网络连接失败（决斗场）"""
        self.operationer.click_and_wait("确定")
        self.logger.warning("决斗场网络连接失败，已退出战斗")
        return False

    @TransitionOn("聊天频道")
    def _(self):
        """聊天频道：点 X 关闭"""
        self.operationer.click_and_wait("X")
        return False

    @TransitionOn("网络异常重连失败")
    def _(self):
        """网络异常重连失败"""
        self.operationer.click_and_wait("确定")
        self.logger.warning("网络异常重连失败，已退出战斗")
        return False

    @TransitionOn("退出游戏")
    def _(self):
        """退出游戏：只点 X 取消"""
        self.operationer.click_and_wait("X")
        self.logger.warning("检测到退出游戏弹窗，自动取消")
        return False
    
    @TransitionOn("恭喜获得新徽章")
    def _(self):
        self.operationer.click_and_wait("确定")
        return False
    
    @TransitionOn("恭喜获得新称号")
    def _(self):
        self.operationer.click_and_wait("确定")
        return False
    
    @TransitionOn("团队挑战邀请")
    def _(self):
        self.operationer.click_and_wait("拒绝")
        return False
    
    @TransitionOn("切磋邀请")
    def _(self):
        self.operationer.click_and_wait("X")
        return False
    
    @TransitionOn("没有响应")
    def _(self):
        self.operationer.click_and_wait("等待")
        return False

    @TransitionOn("未知含X场景")
    def _(self):
        """未知含 X 场景：依次尝试三种 X 元素关闭（只点一次）"""
        if self.operationer.search_and_click(
                [
                    self.operationer.get_element("X-普通", "主场景"),
                    self.operationer.get_element("X-广告-1", "主场景"),
                    self.operationer.get_element("X-广告-2", "主场景"),
                ],
                [],
                once_max_attempts=1,
                max_attempts=1):
            self.logger.info("点击X关闭")
        return False

    @TransitionOn("未知场景")
    def _(self):
        """未知场景：停连点并短暂等待（避免高速空转）"""
        self.operationer.clicker.stop()
        time.sleep(1)
        return False

    @TransitionOn("未注册场景")
    def _(self):
        """未注册场景：停连点并短暂等待（避免高速空转）"""
        self.operationer.clicker.stop()
        time.sleep(1)
        return False
