# -*- coding: utf-8 -*-
"""阶段 3.5 回归：BaseTask 收敛（内置场景处理函数外移 + 清理钩子合并）

覆盖：
1. 27 个内置"公共弹窗/独立场景"处理函数仍全部注册（场景名集合与
   `DefaultTransitionHandlers.transition_func` 逐一对应，且是同一个函数对象），
   注册方式是 `@TransitionOn("场景名")` + `def _`（类创建时由描述符写入字典，
   不再维护手写映射表 / install 函数）；
2. **MRO 合并语义不变**：实例侧按 `reversed(mro)` 合并 `transition_func`，
   子类同名场景覆盖默认实现、未覆盖的默认项仍可用（这是 41 个任务文件依赖的行为）；
3. BaseTask 类体内不再有 `_` 处理函数（`@TransitionOn` 装饰的方法），
   注册集中在 `Task/default_transitions.py::DefaultTransitionHandlers`；
   `TransitionOn` 下沉到 `transition_registry` 后仍从 BaseTask 再导出（任务模块依赖）；
4. 五个 `_cleanup_on_*` 钩子合并为 `_cleanup(reason)`，别名保留且行为一致
   （停止连点 + 复位进度，调用点 `handle_task_exceptions` 无需改动）。
"""
import inspect
import logging
import re
import sys
import unittest
from pathlib import Path

logging.basicConfig(level=logging.CRITICAL)
_PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_PROJECT_ROOT))

from backend.core.legacy.Task.BaseTask import BaseTask, TransitionOn  # noqa: E402
from backend.core.legacy.Task import default_transitions as default_transitions_mod  # noqa: E402
from backend.core.legacy.Task.default_transitions import DefaultTransitionHandlers  # noqa: E402
from backend.core.legacy.Task.schedule import AnyTime  # noqa: E402
from backend.core.legacy.Task.transition_registry import TransitionOn as RegistryTransitionOn  # noqa: E402


class DefaultHandlersTest(unittest.TestCase):

    def test_all_default_handlers_registered(self):
        registry = DefaultTransitionHandlers.transition_func
        # 24 → 26：新增「恭喜获得新称号」「团队挑战邀请」（2026-12-16）
        # 26 → 27：新增「切磋邀请」弹窗（2026-12-23 用户提交 404d63b2）
        self.assertEqual(len(registry), 27)
        for scene, func in registry.items():
            with self.subTest(scene=scene):
                self.assertIs(BaseTask.transition_func.get(scene), func,
                              f"场景 {scene} 未被注册或注册成了别的函数")

    def test_expected_scene_set(self):
        expected = {
            "二级密码", "升级", "公告", "登录界面-开始游戏", "登录奖励",
            "好友排名至X位", "重连提示", "响应超时", "安装包更新异常", "对方数据异常",
            "网络不畅通", "登录授权过期", "版本更新1", "版本更新2", "是否隐藏气泡",
            "网络连接失败", "聊天频道", "网络异常重连失败", "退出游戏",
            "恭喜获得新徽章", "恭喜获得新称号", "没有响应", "团队挑战邀请",
            "切磋邀请", "未知含X场景", "未知场景", "未注册场景",
        }
        self.assertEqual(set(DefaultTransitionHandlers.transition_func), expected)

    def test_new_title_and_team_invite_popups(self):
        """新增弹窗：称号弹窗点「确定」，团队挑战邀请点「拒绝」，处理后继续任务。"""
        for scene, expected_click in (("恭喜获得新称号", "确定"),
                                      ("团队挑战邀请", "拒绝")):
            func = BaseTask.transition_func[scene]
            clicks = []

            class FakeOperationer:
                def click_and_wait(self, element, *args, **kwargs):
                    clicks.append(element)
                    return True

            task = type("FakeTask", (), {
                "operationer": FakeOperationer(),
                "logger": logging.getLogger("fake"),
            })()
            with self.subTest(scene=scene):
                self.assertFalse(func(task), "处理后应返回 False 继续任务")
                self.assertEqual(clicks, [expected_click])

    def test_registry_is_class_level_dict_from_mixin(self):
        """注册表就是 BaseTask 从 mixin 继承的同一个 dict；不再有 install 函数改写类属性"""
        self.assertIs(BaseTask.transition_func, DefaultTransitionHandlers.transition_func)
        self.assertFalse(hasattr(default_transitions_mod, "install_default_handlers"),
                         "安装式注册（install_default_handlers）已被 @TransitionOn 取代")
        self.assertFalse(hasattr(default_transitions_mod, "DEFAULT_TRANSITION_HANDLERS"),
                         "手写映射表已被 @TransitionOn 取代")

    def test_exit_game_handler_clicks_cancel_not_confirm(self):
        """「退出游戏」默认处理必须点 X（取消），绝不能点「确定」直接退出。"""
        func = BaseTask.transition_func["退出游戏"]
        clicks = []

        class FakeOperationer:
            def click_and_wait(self, element, *args, **kwargs):
                clicks.append(element)
                return True

        task = type("FakeTask", (), {
            "operationer": FakeOperationer(),
            "logger": logging.getLogger("fake"),
        })()
        self.assertFalse(func(task), "处理后应返回 False 继续任务")
        self.assertEqual(clicks, ["X"], "只能点 X 取消，不能点「确定」")
        self.assertNotIn("确定", clicks)

    def test_mro_merge_semantics(self):
        """复刻 BaseTask.__init__ 的合并逻辑：默认项 + 子类覆盖同时可用"""
        class Sub(BaseTask):
            source_scene = "主场景"
            schedule = AnyTime()

            @TransitionOn("公告")
            def _(self):
                return "sub"

        merged: dict = {}
        for cls in reversed(Sub.mro()):
            if hasattr(cls, "transition_func"):
                merged.update(cls.transition_func)
        self.assertIn("Sub", merged["公告"].__qualname__,
                      "子类同名场景必须覆盖默认实现")
        self.assertIn("升级", merged, "未被覆盖的默认场景仍应可用")
        self.assertIs(merged["升级"], DefaultTransitionHandlers.transition_func["升级"])
        self.assertIsNot(Sub.transition_func, DefaultTransitionHandlers.transition_func,
                         "子类注册必须落在自己的 dict 上，不能污染默认表")

    def test_transition_on_reexported_from_base_task(self):
        """`from ...Task.BaseTask import TransitionOn` 是 40+ 个任务模块的既有写法"""
        self.assertIs(TransitionOn, RegistryTransitionOn)


class BaseTaskSourceTest(unittest.TestCase):

    def setUp(self):
        task_dir = _PROJECT_ROOT / "backend" / "core" / "legacy" / "Task"
        self.src = (task_dir / "BaseTask.py").read_text(encoding="utf-8")
        self.default_src = (task_dir / "default_transitions.py").read_text(encoding="utf-8")

    def test_no_decorated_handlers_in_base_task(self):
        self.assertNotIn("\n    @TransitionOn(", self.src,
                         "BaseTask 类体内不应再有 @TransitionOn 处理函数（已外移到 mixin）")
        self.assertIn("class BaseTask(DefaultTransitionHandlers)", self.src)
        self.assertNotIn("install_default_handlers", self.src,
                         "安装式注册已废弃，默认处理函数由 @TransitionOn 直接注册")

    def test_default_handlers_registered_by_decorator(self):
        """注册方式必须是 `@TransitionOn("场景名")` + `def _`，不再是普通函数 + 手写表"""
        self.assertIn("class DefaultTransitionHandlers", self.default_src)
        self.assertEqual(len(re.findall(r"\n    @TransitionOn\(", self.default_src)), 27,
                         "27 个默认处理函数都应逐个用 @TransitionOn 注册")
        self.assertEqual(len(re.findall(r"\n    def _\(self\):", self.default_src)), 27)
        self.assertNotIn("DEFAULT_TRANSITION_HANDLERS", self.default_src,
                         "手写映射表已废弃（新增/查询都走 @TransitionOn）")
        self.assertNotIn("install_default_handlers", self.default_src)
        self.assertNotIn("def on_", self.default_src,
                         "处理函数应改回类内 `def _`（不再用 on_xxx 具名函数）")

    def test_transition_on_reexported_from_base_task(self):
        self.assertIn(
            "from backend.core.legacy.Task.transition_registry import TransitionOn",
            self.src)
        self.assertNotIn("class TransitionOn:", self.src,
                         "TransitionOn 已下沉到 transition_registry（避免循环导入）")

    def test_cleanup_hooks_merged(self):
        self.assertIn("def _cleanup(self, reason", self.src)
        for alias, reason in (("_cleanup_on_stop", "stop"),
                              ("_cleanup_on_error", "error"),
                              ("_cleanup_on_timeout", "timeout"),
                              ("_cleanup_on_complete", "complete"),
                              ("_cleanup_on_too_early", "too_early")):
            with self.subTest(alias=alias):
                self.assertIn(f'self._cleanup("{reason}")', self.src,
                              f"{alias} 应转发到 _cleanup")
        # 五个别名的方法体应只有一行转发（不再各自复制实现）
        self.assertEqual(self.src.count("self.operationer.clicker.stop()"), 1,
                         "停止连点只应出现在 _cleanup 一处")

    def test_exception_matrix_still_calls_aliases(self):
        """handle_task_exceptions 的调用点未变（别名必须保留）"""
        for alias in ("_cleanup_on_complete", "_cleanup_on_too_early",
                      "_cleanup_on_error", "_cleanup_on_stop", "_cleanup_on_timeout"):
            self.assertIn(f"self.{alias}()", self.src)


class CleanupBehaviorTest(unittest.TestCase):

    class _FakeClicker:
        def __init__(self):
            self.stops = 0

        def stop(self):
            self.stops += 1

    class _Task:
        """最小替身：只提供 _cleanup 需要的能力 + 真实方法绑定"""

        def __init__(self):
            self.logger = logging.getLogger("verify_cleanup")
            self.operationer = type("Op", (), {"clicker": CleanupBehaviorTest._FakeClicker()})()
            self.reset_calls = 0

        def reset_task_exe_prog(self):
            self.reset_calls += 1
            return True

        _cleanup = BaseTask._cleanup
        _cleanup_on_stop = BaseTask._cleanup_on_stop
        _cleanup_on_error = BaseTask._cleanup_on_error
        _cleanup_on_timeout = BaseTask._cleanup_on_timeout
        _cleanup_on_complete = BaseTask._cleanup_on_complete
        _cleanup_on_too_early = BaseTask._cleanup_on_too_early

    def test_all_aliases_do_same_cleanup(self):
        for alias in ("_cleanup_on_stop", "_cleanup_on_error", "_cleanup_on_timeout",
                      "_cleanup_on_complete", "_cleanup_on_too_early"):
            with self.subTest(alias=alias):
                task = self._Task()
                getattr(task, alias)()
                self.assertEqual(task.operationer.clicker.stops, 1, "应停止连点")
                self.assertEqual(task.reset_calls, 1, "应复位执行进度")
        self.assertIs(inspect.ismethod(self._Task()._cleanup), True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
