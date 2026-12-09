# -*- coding: utf-8 -*-
"""设备档案数据资源（批次 2）。

目的：把“用户配置里的串口”和“实际解析到的串口”分开记录。MuMu 端口被占时
`MiniTouch` 会自动改用 +1 的串口；把这个实际值持久化后，下次启动/预检/一键启动
可以直接读取，不必每次重新猜端口。

文件：``src/device_profiles.json``（不存在时自动创建，损坏时按空档案处理，
不阻塞启动）。结构：

```json
{
  "Config_1": {"serial": "emulator-5561", "emulator_kind": "", "updated_at": 0}
}
```
"""
from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path

from backend.utils import get_real_path

logger = logging.getLogger("DeviceProfiles")
_LOCK = threading.Lock()


def _profile_path() -> Path:
    return Path(get_real_path("src")) / "device_profiles.json"


def load_profiles() -> dict:
    """读取全部设备档案；缺失/损坏返回空 dict（不抛异常）。"""
    path = _profile_path()
    try:
        if not path.is_file():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception as e:
        logger.warning("读取设备档案失败（按空档案处理）: %s", e)
        return {}


def save_profiles(profiles: dict) -> bool:
    """原子写回设备档案；失败只记日志，不影响启动。"""
    path = _profile_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        payload = json.dumps(profiles, ensure_ascii=False, indent=2)
        with _LOCK:
            tmp.write_text(payload, encoding="utf-8")
            tmp.replace(path)
        return True
    except Exception as e:
        logger.warning("保存设备档案失败（忽略）: %s", e)
        return False


def get_profile(config_id: str) -> dict:
    cid = str(config_id or "")
    if not cid:
        return {}
    profile = load_profiles().get(cid)
    return profile if isinstance(profile, dict) else {}


def remember_serial(config_id: str, serial: str,
                    emulator_kind: str = "") -> bool:
    """记住某配置实际解析到的串口（成功解析后调用）。"""
    cid = str(config_id or "")
    serial = str(serial or "").strip().replace("：", ":")
    if not cid or not serial:
        return False
    with _LOCK:
        profiles = load_profiles()
        old = profiles.get(cid) if isinstance(profiles.get(cid), dict) else {}
        if old.get("serial") == serial and (not emulator_kind
                                            or old.get("emulator_kind") == emulator_kind):
            return False
        profiles[cid] = {
            "serial": serial,
            "emulator_kind": emulator_kind or str(old.get("emulator_kind") or ""),
            "updated_at": int(time.time()),
        }
    save_profiles(profiles)
    logger.info("设备档案已记录：%s -> %s", cid, serial)
    return True


__all__ = ["load_profiles", "save_profiles", "get_profile", "remember_serial"]
