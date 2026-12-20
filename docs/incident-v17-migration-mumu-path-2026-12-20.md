# 事故记录：V17→V18.7 升级后 MuMu 用户“连接不上模拟器”

- 日期：2026-12-20
- 现场：`C:\Users\ATRI_Robots\Desktop\更新后连接不上模拟器`（用户1、用户2 的日志副本，仅只读分析，未触碰用户数据）
- 涉及版本：客户端 `0.18.7`（commit `c04b32d`），由 V17 同目录升级（launcher 日志均有 `LegacyMigration: V17 配置迁移完成 ... setting=True`）
- 结论：**不是串口/ADB/MiniTouch 问题，而是 V17→V18 设置迁移把 `MuMu安装路径` 键名小写化后丢弃，导致值为空；`MuMu` 截图后端把空值 `{}` 当路径传给 `os.path.join` 抛 TypeError，截图实例创建失败，设备就绪判定一直“截图为空”。**

---

## 1. 用户侧现象与证据

两名用户共同现象：

1. launcher 日志确认是 V17 同目录升级，且 setting 迁移“成功”：
   - 用户1 `launcher.log:13`：`LegacyMigration: V17 配置迁移完成：4 个配置，setting=True`
   - 用户2 `launcher.log:13`：`LegacyMigration: V17 配置迁移完成：7 个配置，setting=True`
2. MiniTouch 初始化能成功（证明 ADB 串口与设备在线），随后截图创建必失败：
   - 用户1 `mumu模拟器1\Xuan.log:18`：`MiniTouch 初始化成功 | 分辨率:1600x900...`
   - 用户1 `Xuan.log:21`：`创建截图实例失败: expected str, bytes or os.PathLike object, not dict`
   - 用户1 `Xuan.log:27`：`设备未就绪，请检查[助手设置]中串口和截图模式方案设置（单次初始化失败：截图为空）`
   - 用户2 `别再错过\Xuan.log:9`：`MiniTouch 初始化成功`；`:12` 同样 `创建截图实例失败: expected str, bytes or os.PathLike object, not dict`；`:18` 截图为空 → 设备未就绪。
3. 用户1 尝试“启动模拟器”时直接暴露路径未配置：
   - 用户1 `Main.log:94`：`启动模拟器失败：未找到模拟器控制台程序（mumu安装路径=未配置）`
4. 用户2 的串口链路正常（`Main.log` 多次解析到 `emulator-5558`，无串口冲突），仍同样在“创建截图实例失败”处卡住 → 排除串口冲突为主因。
5. 用户1 在排查过程中手填了 `串口=127.0.0.1:16384`、改过 `MuMu实例索引`，引发 V18.7 串口归属冲突拦截（`Main.log` 多处 `手动串口 127.0.0.1:16384 与MuMu实例 0 的实际串口 emulator-5554 不一致`，API 409）。这是次生问题/误操作，不是最初连接不上的原因。

---

## 2. 根因链（代码与复现）

1. **V17 设置迁移把混合大小写键名小写化写入 `data/setting.ini`**
   - `backend/runtime/legacy_migration.py:90-108` `_merge_setting()` 使用默认 `configparser.ConfigParser()`（`optionxform` 默认 `str.lower`），读取旧 `setting.ini` 并以小写 key 写出。
   - 旧键 `MuMu安装路径` 被写成 `mumu安装路径`。
2. **V18 `Setting` 大小写敏感合并时丢弃小写旧键**
   - `backend/core/setting_model.py:172-192` `_merge_configs()` 只把与 `DefaultSetting.ini` 完全同名的用户键合并；`mumu安装路径` 与默认 `MuMu安装路径` 不匹配，被丢弃。
   - `backend/core/setting_model.py:49` 的 `_normalize_legacy_keys()`（别名 `mumu安装路径 → MuMu安装路径`）在合并**之后**才调用，此时旧键已不在合并结果里，无法恢复。
   - 隔离复现（临时目录，不触碰生产数据）：旧 setting 中 `MuMu安装路径=D:\MuMuPlayer-12.0` 迁移后文件内是 `mumu安装路径 = D:\MuMuPlayer-12.0`，`Setting.get("助手设置","MuMu安装路径")` 返回 `''`，`has_user_option` 为 `False`。`GithubPAT` 等含大写字母的旧键同样受影响（V18 不使用 PAT）。
3. **路径键为空时 `Config.get_config` 返回 `{}`，`MuMu.init` 未校验类型**
   - `backend/core/config_model.py:91-104`：`get_config(key, empty=None)` 默认 `empty={}`；路径键读取 setting 为空时 `return value if value else empty` 返回 `{}`（不是 `""`）。
   - `backend/core/legacy/Screen/MuMu.py:65`：`self.current_mumu_path = self.config.get_config('MuMu安装路径')` 拿到 `{}`。
   - `MuMu.py:89`：`os.path.join(self.current_mumu_path, rel)` 抛 `TypeError: expected str, bytes or os.PathLike object, not dict`。
4. **截图实例创建失败 → 设备未就绪**
   - `backend/core/legacy/Screen/ScreenManager.py:50-73`：`create_screen_instance()` 捕获异常仅记录 `创建截图实例失败: ...` 并返回 `None`，不会再尝试其他截图后端。
   - 后续 `screencap()`（`ScreenManager.py:111/116`）反复重建仍失败 → 返回 `None` → 调度器报 `设备未就绪（截图为空）`，启动中止；并非模拟器/ADB 离线。
   - 失败对象被 GC 时 `Screen.__del__` 调用 `release()`，因此日志紧跟着出现 `断开MuMu模拟器连接: Handle=0`。

**影响范围**：经 V17→V18 同目录升级、旧 `setting.ini` 中带 `MuMu安装路径`（且使用 MuMu 截图模式）的用户。`雷电安装路径` 全是中文无大小写变化，LD 用户不受此键丢失影响。

---

## 3. 用户侧最快解决办法（无需等新版本）

### 方案 A（推荐，最快）：重新填写一次 MuMu 安装路径

1. 打开 Xuan 顶栏「设置」（齿轮）→ **助手设置** → **助手依赖**。
2. 在 **MuMu 安装路径** 点「浏览…」，选择 MuMu 模拟器根目录（该目录里能直接看到 `MuMuManager.exe`；例如 `D:\Program Files (x86)\MuMuPlayer-12.0` 或 `C:\Program Files\Netease\MuMuPlayer-12.0`，以实际安装位置为准；不要选到 exe 本身）。
3. 点 **保存修改**。
4. 完全退出 Xuan（托盘「退出」/关闭窗口后确认进程结束）再重新启动；或至少先停止调度器→保存→重新启动调度器，确保重新创建截图实例。

隔离临时文件复现验证：用户重新保存后 `setting.ini` 写入正确大写键 `MuMu安装路径 = D:\...`，下次加载能读到有效值。若用户忘记 MuMu 路径，可查看升级备份 `安装根\data\migration\v17\setting.ini`（旧设置备份，其中 `mumu安装路径`/`MuMu安装路径` 即为原路径）或 MuMu 快捷方式属性。

### 方案 B（仅用户1这类改过串口/索引的额外清理）

路径恢复后，配置页确认：

- **模拟器类型**：`MuMu`；
- **MuMu 实例索引**：与 MuMu 多开器一致（单开为 `0`，用户1 日志中运行实例实际串口为 `emulator-5554`）；
- **串口**：**清空留空**（自动解析），或仅填与实际实例一致的 `emulator-5554`；不要保留手填的 `127.0.0.1:16384`（与实例 0 实际串口冲突，会被 V18.7 拦截 409）。

用户2 串口解析正常（`emulator-5558`），只需做方案 A。

---

## 4. 0.18.8 修复（已实施）

复用既有机制、不新增并行机制：

1. `backend/runtime/legacy_migration.py::_merge_setting`：迁移读写 parser 改为与 `Setting._new_parser` 同口径的大小写保留模式；旧小写键（`mumu安装路径` / `githubpat`）按 V18 默认键**大小写不敏感归一**为规范键；旧文件同时有规范键时规范键优先（与 `_normalize_legacy_keys` 一致）。
2. `backend/core/setting_model.py`：`_normalize_legacy_keys(parser=None)` 可在合并**之前**对 `user_config`（及备份恢复 parser）执行；既修复新迁移，也能让已升级到 0.18.7、`data/setting.ini` 已残留小写 `mumu安装路径` 的用户在升级后自动恢复路径。
3. `backend/core/config_model.py`：路径键 `get_config()` 空值/异常统一返回 `str`（`""` 或显式 `empty` 字符串），不再返回默认 `{}`。
4. `backend/core/legacy/Screen/MuMu.py`：路径读取强制 `str(... or "").strip()`；`_load_mumu_library` 对空路径给出明确“未配置 MuMu安装路径，请在设置选择根目录”告警并返回 False；`_ready` 与实际 `inited` 一致，初始化失败按既有流程交给 `ScreenManager` 处理，不再把 `{}` 传入 `os.path.join`。
5. 回归测试（`test_scene/verify_v18_legacy_migration.py`）：
   - 旧 `mumu安装路径`/`githubpat` 迁移后写成 `MuMu安装路径`/`GithubPAT`，`Setting` 可读到值；
   - 规范键与小写别名并存时规范键优先；
   - 已升级 0.18.7 的 `data/setting.ini` 残留小写 `mumu安装路径` 时，0.18.8 `Setting` 读取自动恢复；
   - 路径键空值返回 `""` 而非 `{}`；
   - `MuMu.init` 遇到空值/`None`/`{}` 路径不抛 TypeError 且 `ready=False`。

