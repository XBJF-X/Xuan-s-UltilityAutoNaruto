# -*- coding: utf-8 -*-
"""场景处理函数注册装饰器（``TransitionOn``）。

从 ``BaseTask`` 下沉为独立叶子模块（本模块不导入任何 Task 内部模块），供
``BaseTask``（再导出，兼容 40+ 个任务模块的 ``from ...Task.BaseTask import TransitionOn``）
与 ``Task/default_transitions.py``（内置公共弹窗处理函数）共用。

下沉原因：``default_transitions`` 需要在**类创建时**用 ``@TransitionOn`` 注册处理函数，
若 ``TransitionOn`` 仍定义在 ``BaseTask`` 里，则
``BaseTask -> default_transitions -> BaseTask`` 形成循环导入。

用法（与改造前完全一致）：在类体内用 ``@TransitionOn("场景名")`` 修饰名为 ``_`` 的方法，
描述符在 ``__set_name__`` 时把这些函数按场景名写进 ``owner.transition_func`` 字典。
"""


class TransitionOn:
    scenes = []
    funcs = []

    def __init__(self, scene: str | list[str] | None = None):
        self.__class__.scenes.append(scene)

    def __call__(self, func):
        if func.__name__ != "_":
            self.__class__.scenes = []
            self.__class__.funcs = []
            raise Exception('TransitionOn装饰的函数名必须是"_"')
        self.__class__.funcs.append(func)

        return self

    def __set_name__(self, owner, name):
        if not hasattr(owner, "source_scene"):
            raise Exception(f"{owner.__name__}没有设置source_scene属性")
        owner.transition_func = {}
        for scene, func in zip(self.scenes, self.funcs):
            if scene is None:
                scene = owner.source_scene
            if not isinstance(scene, list):
                scene = [scene]
            for s in scene:
                owner.transition_func[s] = func
        self.__class__.scenes = []
        self.__class__.funcs = []
