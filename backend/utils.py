"""后端工具函数 - 路径、图像IO、日志等（不依赖 PySide6）"""
import logging
import os
from pathlib import Path

import cv2
import numpy as np


def get_project_root() -> Path:
    """当前 app 代码根目录（V18 为 app/versions/<slot>，开发模式为项目根）。"""
    from backend.runtime import app_paths
    return app_paths.app_root()


def get_real_path(relative_path: str = "") -> str:
    """获取 app 或用户数据文件的绝对路径。

    V18 部署模式下，用户数据目录（config/setting.ini/log/database.db）
    被映射到 data/；app 代码与默认资源仍在 app_root。
    开发/旧测试环境没有 launcher 注入路径时保持旧行为（都在项目根）。
    """
    from backend.runtime import app_paths

    rel = str(relative_path or "").replace("\\", "/").lstrip("/")
    root = app_paths.app_root()
    # 测试批的日志隔离：开发/旧布局 data_mode 为 False 时也要让 XUAN_LOG_ROOT
    # 生效，否则测试会继续写项目根 log/<日期>/。数据库/配置仍按原开发布局走。
    if (rel == "log" or rel.startswith("log/")) and os.environ.get("XUAN_LOG_ROOT"):
        root = app_paths.log_root()
        rel = rel[len("log"):].lstrip("/")
        return os.path.normpath(os.path.join(str(root), rel))
    data_mode = (app_paths.is_v18_layout()
                 or bool(os.environ.get("XUAN_DATA_ROOT")))
    if data_mode:
        if rel == "config" or rel.startswith("config/"):
            root = app_paths.config_dir()
            rel = rel[len("config"):].lstrip("/")
        elif rel == "setting.ini":
            root = app_paths.setting_path().parent
            rel = app_paths.setting_path().name
        elif rel == "log" or rel.startswith("log/"):
            root = app_paths.log_root()
            rel = rel[len("log"):].lstrip("/")
        elif rel in ("data", "data/"):
            root = app_paths.data_root()
            rel = ""
        elif rel.startswith("data/"):
            root = app_paths.data_root()
            rel = rel[len("data/"):]
        elif rel in ("src/database.db", "src\\database.db"):
            root = app_paths.database_path().parent
            rel = app_paths.database_path().name
        elif rel == "bin" or rel.startswith("bin/ppocrv5"):
            root = app_paths.assets_root()
            rel = rel[len("bin"):].lstrip("/")
    return os.path.normpath(os.path.join(str(root), rel))


def cv_imread(file_path):
    """使用 cv2 读取图像，支持中文路径"""
    return cv2.imdecode(np.fromfile(file_path, dtype=np.uint8), -1)


def cv_save(image_path, image_array, params=None):
    """保存图像，支持中文路径"""
    if params is None:
        params = [cv2.IMWRITE_PNG_COMPRESSION, 0]
    cv2.imencode('.png', image_array, params)[1].tofile(image_path)


def setup_logging():
    """简易日志配置（与原版兼容）"""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )