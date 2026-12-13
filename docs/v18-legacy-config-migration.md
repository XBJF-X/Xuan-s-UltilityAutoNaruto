# V18 旧配置迁移与旧文件清理方案

> 状态：方案稿，待评审后实施  
> 关联文档：[V18 发布与更新体系重构方案](v18-update-and-release-refactor-plan.md)  
> 核心约束：**新版本必须能读取 V17 的 `config/Config_*.json` 与 `setting.ini`；清理只能发生在旧 Xuan 安装根目录内部，绝不允许删除安装目录以外的任何文件。**

---

## 1. 总体原则

1. **配置优先**：`config/`、`setting.ini`、可选的用户数据库是迁移重点；
2. **只读旧版本**：迁移过程不修改旧配置原文，先复制、验证，再考虑清理；
3. **失败不清理**：任一配置无法读取/验证时，保留旧安装目录，只报告问题；
4. **旧程序文件可删除**：旧 `backend/`、`ui/`、`_internal/`、旧日志、旧更新包等属于旧版本程序文件，迁移成功后可清理；
5. **只删已知项**：清理使用 allowlist；未知文件保留并记录，禁止 `rmtree(整个安装目录)`；
6. **不碰安装目录外**：所有删除路径 resolve 后必须位于旧 Xuan 安装根目录内；
7. **留迁移备份**：将旧配置、设置、数据库备份到 `data/migration/v17/`，至少保留一个 V18 周期。

---

## 2. 旧版目录盘点

V17 安装根目录（通常为 `%LOCALAPPDATA%\Xuan`，以注册表为准）：

```text
Xuan/
  Xuan.exe
  _internal/venv/             # 旧运行时
  backend/
  ui/
  src/
    DefaultConfig.json
    DefaultSetting.ini
    database.db               # 场景资源数据库
  bin/ppocrv5/                # OCR 模型
  config/                     # 用户配置
    Config_1.json
    Config_1.json.bak
    ...
  setting.ini                 # 全局设置
  log/                        # 旧日志/截图
  update_packages/            # 旧更新包
  .update_backup/             # 旧更新备份
  .update_tmp/
  version.json
  _build_info.py
  _version.py
  MIN_RELEASE_TAG
  ...
```

`config/Config_*.json` 的关键结构：

- `配置文件版本`：当前为 `"V3"`；
- `用户名`、`配置类型`；
- `串口`、`截图模式`、`控制模式`、`模拟器类型` 等连接参数；
- `任务执行顺序`；
- `任务`：任务启用状态、执行参数、`下次执行时间` 等；
- `键位`、`二级密码` 等配置。

这些字段必须原样保留给 V18。

---

## 3. V18 数据目录

```text
Xuan/
  app/versions/...
  runtime/...
  deps/...
  assets/...

  data/
    config/
      Config_1.json
      Config_2.json
    setting.ini
    database.db
    log/
    screenshots/

  state/
    install.json
    update.json
    migration.json

  cache/
    manifests/
    packages/
    staging/
```

V18 的 `ConfigService` 读取 `data/config/`，`SettingsService` 读取 `data/setting.ini`，资源数据库读取 `data/database.db`。

---

## 4. 迁移契约

### 4.1 必须保留

| 旧位置 | 新位置 | 规则 |
|---|---|---|
| `config/Config_N.json` | `data/config/Config_N.json` | 原样复制，保留配置 ID 和用户名 |
| `config/Config_N.json.bak` | `data/migration/v17/config/Config_N.json.bak` | 只作为恢复备份，不自动加载 |
| `setting.ini` | `data/setting.ini` | 合并到 V18 设置；旧键值优先，未知键保留 |
| `src/database.db` | `data/migration/v17/database.db` | 先备份；是否导入 V18 由数据库迁移策略决定 |

V18 **不迁移**：

- 旧 `log/`、旧任务截图、旧用户截图（默认清理；可在迁移向导中选择保留用户截图）；
- 旧 `update_packages/`、`.update_backup/`、`.update_tmp/`；
- `version.json`、`_build_info.py`、`_version.py`、`MIN_RELEASE_TAG`；
- 旧 `backend/`、`ui/`、`_internal/`、`bin/`（V18 安装包自带新版本）。

### 4.2 配置格式兼容

V18 继续接受 `配置文件版本 == "V3"`。

迁移时：

1. 读取 JSON；
2. 校验顶层是对象、`配置文件版本 == "V3"`；
3. 复制到 `data/config/`；
4. V18 `Config.load_and_merge_config()` 负责与 V18 `src/DefaultConfig.json` 合并：
   - 旧配置中存在的 V18 已知键直接保留；
   - V18 新增键使用新默认值；
   - V18 已移除的键不静默丢弃，写入 `data/migration/v17/unknown-config-keys.json`；
   - `任务执行顺序` 保留；
   - `任务` 中同名任务保留；
   - V18 新增任务用默认值；
   - V18 已不存在的任务归档到迁移备份，不直接删除旧文件。

建议在 `Config` 加载时增加一个**迁移模式**：

```text
Config(migration_mode=True)
  → 记录被剪枝的旧键
  → 写入 archive
  → 正常合并
```

### 4.3 `setting.ini`

`setting.ini` 使用 `[助手设置]` 段，当前键包括：

```text
自动更新
更新源
githubpat
mumu安装路径
雷电安装路径
ocr加速
ocr加速设备
ocr低内存模式
ocr子进程
任务通知
启动提示
每日截图上限
结束后执行
连点间隔
```

迁移规则：

- 以旧 `setting.ini` 为基准读取；
- V18 新增键用 `DefaultSetting.ini` 默认值补齐；
- 旧键不存在的新键追加；
- 未知键保留在迁移备份 `data/migration/v17/unknown-setting-keys.json`；
- `githubpat` 继续作为敏感项，不写日志、不进接口响应；
- 文件写盘使用临时文件 + `os.replace`。

### 4.4 用户数据库

`src/database.db` 不是 `config`，但可能是用户通过场景编辑器修改过的资源库。

V18 策略：

1. 始终把旧文件复制到：
   ```text
   data/migration/v17/database.db
   ```
2. 不自动覆盖 V18 安装包自带的新默认 `data/database.db`；
3. 如果检测到旧库有用户修改，提供迁移选项：
   - “保留旧场景资源” → 尝试 V18 schema 迁移；
   - “使用 V18 新资源” → 旧库仅作为备份；
4. schema 不兼容时不得强行打开，保留备份并提示用户。

配置迁移成功与否不依赖数据库迁移。

---

## 5. 旧版本目录发现

### 5.1 注册表

旧安装器写入：

```text
HKCU\Software\Xuan\Xuan\InstallLocation
```

V18 installer / launcher 读取该值作为候选旧根。

### 5.2 目录标记

旧根必须满足：

- 存在 `backend/` 或 `ui/` 或 `_internal/`；
- 存在 `config/` 或 `setting.ini`；
- 不是 V18 新结构。

V18 根标记：

```text
state/install.json
app/versions/
runtime/
```

如果目录同时有 V17/V18 标记，视为“升级中的根”，走升级迁移流程。

### 5.3 不扫描整个磁盘

禁止为了找旧配置递归扫描 `C:\`、用户目录等。  
只允许：

1. 注册表记录的安装路径；
2. installer 当前所在路径；
3. 用户在迁移向导中显式选择的路径。

---

## 6. 迁移流程

### 6.1 阶段 A：安装 V18

V18 安装器安装新文件，但**不删除旧 user 数据**：

- 保留旧 `config/`、`setting.ini`、`src/database.db`；
- 允许覆盖旧 `Xuan.exe`、旧 `_internal/`、旧 `backend/` 等程序文件；
- 新目录 `app/`、`runtime/`、`deps/`、`data/`、`state/`、`cache/` 创建。

### 6.2 阶段 B：首次启动迁移

```text
launcher 启动
  → 检测 V18 未初始化（无 state/install.json 或无 migration 完成标记）
  → 查找旧根
  → 获取 state/migration.lock
  → 将旧用户数据复制到 data/migration/v17/
  → 复制 config → data/config/
  → 合并 setting.ini → data/setting.ini
  → 备份 database.db
  → 校验 JSON/INI
  → 写 state/migration.json（status=validated）
  → 启动 backend/UI
```

### 6.3 阶段 C：配置加载验证

backend `/api/ready` 增加字段：

```json
{
  "status": "ok",
  "configs_ok": true,
  "config_count": 6,
  "migration": {
    "from": "v17",
    "status": "loaded"
  }
}
```

只有：

- `configs_ok == true`；
- 配置数量与迁移文件数量一致；
- 关键配置可加载；

launcher 才允许进入阶段 D。

### 6.4 阶段 D：清理旧版本

清理条件：

1. migration 校验通过；
2. backend `/api/ready` 返回 `configs_ok=true`；
3. 用户数据备份已存在；
4. 清理任务只针对旧安装根。

清理范围（allowlist）：

```text
旧程序/资源目录：
  backend/
  ui/
  _internal/
  bin/
  src/
  config/
  log/
  update_packages/
  .update_backup/
  .update_tmp/
  .venv/
  .venv-build/
  build/
  del/
  archive/
  node_modules/
  v18 旧更新临时目录

旧根文件：
  Xuan.exe
  launcher.py
  version.json
  _version.py
  _build_info.py
  MIN_RELEASE_TAG
  setting.ini
  start_backend.bat
  start_frontend.bat
  rollback.bat
  旧日志文件（*.log / *.txt / 旧 pytest 结果等）
```

保护名单：

```text
app/
runtime/
deps/
assets/
data/
state/
cache/
Xuan.exe（新）
_internal/（新 bootstrap）
```

注意：`Xuan.exe` 和 `_internal/` 旧/新同名，清理必须在安装完成后、且只删除旧布局中确认存在的入口；实际实施时建议先把旧入口重命名/记录，再由 installer 或 launcher 处理，避免把新文件删掉。

### 6.5 未知文件处理

旧根中不属于 allowlist、也不属于保护名单的文件：

```text
保留
记录到 data/migration/v17/unknown-files.json
不自动删除
```

理由：用户可能在 Xuan 安装目录里放了个人文件；虽然约束允许清理安装目录，但保留未知文件更安全。

---

## 7. 迁移状态文件

`state/migration.json`：

```json
{
  "schema": 1,
  "from": "v17",
  "status": "started|validated|loaded|cleaned|failed",
  "legacy_root": "C:\\...\\Xuan",
  "started_at": "...",
  "validated_at": "...",
  "cleaned_at": "...",
  "config_files": 6,
  "setting_migrated": true,
  "database_backup": "data/migration/v17/database.db",
  "backup_dir": "data/migration/v17",
  "errors": []
}
```

`state/install.json` 中记录：

```json
{
  "migrated_from_v17": true,
  "migration_completed_at": "..."
}
```

迁移幂等：

- 有 `migration.json status=cleaned` → 不再扫描旧目录；
- `status=failed` → 不自动清理，显示问题；
- 迁移前已有 `data/config/Config_N.json` → 默认以新数据为准，把旧文件放入备份，不覆盖新配置。

---

## 8. 清理安全实现

### 8.1 路径安全

所有删除必须：

```python
root = Path(legacy_root).resolve()
target = (root / relative).resolve()
if not target.is_relative_to(root):
    refuse()
```

- 不跟随符号链接；
- 目录本身是 junction/symlink 时拒绝删除；
- 不递归扫描磁盘；
- 不执行旧目录中的 `.bat` / `.exe` / 卸载器；
- 禁止 `shell=True`。

### 8.2 只删 allowlist

```python
LEGACY_DELETE_DIRS = (...)
LEGACY_DELETE_FILES = (...)
PROTECTED_TOP_LEVEL = {"app", "runtime", "deps", "assets", "data", "state", "cache"}
```

删除前：

1. 检查路径在旧根内；
2. 检查不是保护目录；
3. 检查不是 unknown 文件；
4. 删除失败只记录，不阻断程序启动；
5. 清理结果写入 `state/migration.json`。

### 8.3 禁止操作

- 禁止 `shutil.rmtree(legacy_root)`；
- 禁止删除 `%LOCALAPPDATA%` 的父目录；
- 禁止清理 `C:\Users\...` 下的非 Xuan 目录；
- 禁止调用旧 uninstaller 清理用户数据（旧 uninstaller 可能删 config）；
- 禁止通过注册表/快捷键路径推测并清理其他位置。

### 8.4 旧注册表

清理完成后：

- 保留/更新 `HKCU\Software\Xuan\Xuan\InstallLocation` 为 V18 根；
- 删除旧 `Uninstall\Xuan` 遗留键前先确认属于旧版本；
- 旧 NSIS/Inno 卸载器遗留只清理已知键；
- 不删除系统其他键。

---

## 9. 删除清单

### 9.1 相对安全，可自动删除

```text
旧 backend/
旧 ui/
旧 _internal/
旧 bin/（V18 会安装新的 assets/ppocrv5）
旧 src/（database 已备份）
旧 config/（已迁移 + 备份）
旧 setting.ini（已迁移 + 备份）
旧 log/（旧日志、旧截图）
旧 update_packages/
旧 .update_backup/
旧 .update_tmp/
旧 version.json
旧 _build_info.py
旧 _version.py
旧 MIN_RELEASE_TAG
旧的启动/回滚 bat
```

### 9.2 默认保留

```text
data/migration/v17/     # 迁移备份
data/config/
data/setting.ini
data/database.db
新 app/runtime/deps/assets
state/
cache/
```

### 9.3 默认不删

```text
V18 保护目录
未知用户文件
安装目录外任何文件
```

### 9.4 旧截图策略

- 默认：旧日志和旧截图随旧日志目录清理；
- 若用户/迁移向导选择“保留用户截图”，只复制：
  ```text
  旧 log/**/screenshot/用户截图/
  → data/migration/v17/user-screenshots/
  ```
- 任务截图不保留；
- 不复制整个旧日志目录。

---

## 10. 与安装器/更新器的衔接

### 10.1 安装器

V18 installer：

1. 读取旧注册表路径；
2. 记录 `legacy_root` 到临时文件供首次启动迁移；
3. 安装 V18 新文件；
4. **不主动删除旧 config/setting/database**；
5. 启动 V18 后由 launcher 完成迁移和清理。

### 10.2 从 V17 在线升级

V17 更新器下载 V18 installer：

```text
V17 launcher 关闭旧程序
  → 启动 V18 installer
  → V18 installer 安装/记录旧根
  → V18 首次启动迁移
  → 清理旧文件
```

V18 不再回退到 V17 程序；但迁移备份保留，必要时可手工恢复 config。

### 10.3 全新安装

没有旧根：

- 不执行迁移；
- 直接创建 `data/`；
- `state/install.json` 初始化；
- 不扫描磁盘。

### 10.4 卸载

V18 uninstaller：

- 默认询问是否保留 `data/`；
- 保留时只删除程序目录（app/runtime/deps/assets/cache/state），不删 data；
- 彻底卸载才删除 data；
- 永远不删除安装目录外的用户文件。

---

## 11. 实施任务拆分

### 11.1 新增文件

```text
backend/runtime/app_paths.py
backend/runtime/legacy_migration.py
backend/runtime/legacy_cleanup.py
launcher.py（拆出 first_run_migrator / update_agent / legacy_cleanup）
build/installer.iss（增加 legacy root 检测与保护逻辑）
test_scene/verify_v18_config_migration.py
test_scene/verify_v18_legacy_cleanup.py
test_scene/verify_v18_layout.py
docs/v18-legacy-config-migration.md
```

### 11.2 修改点

- `backend/services/config_service.py`：配置目录改为 `data/config`；
- `backend/core/config_model.py`：迁移模式、未知键归档；
- `backend/core/settings_store.py`：`data/setting.ini`；
- `backend/runtime/log_paths.py`：日志/截图根改为 `data/`；
- `backend/tools/resource_db.py`：`data/database.db`；
- `backend/api/utils/system.py`、`feedback_service.py`：新数据路径；
- `launcher.py`：启动前迁移、ready 后清理；
- `build/build_release.py`：新布局组装；
- `build/installer.iss`：旧根检测、卸载保留数据。

### 11.3 测试

- 旧 V3 配置逐字段保留；
- 多配置/副本配置；
- 损坏 JSON + `.bak` 恢复；
- `setting.ini` 未知键保留；
- 数据库备份；
- 迁移幂等；
- 迁移失败不清理；
- 路径穿越/符号链接拒绝；
- 安装目录外文件完全不受影响；
- 清理后 V18 正常启动；
- 旧日志/更新包被清理；
- 未知文件保留。

---

## 12. 验收标准

- [ ] 旧 `config/Config_*.json` 迁移后，V18 能列出相同配置 ID、用户名、任务状态、执行顺序；
- [ ] `setting.ini` 中模拟器路径、OCRO 设置、每日截图上限、连点间隔保留；
- [ ] 旧配置损坏时，`.bak` 可用；两者都坏时旧目录不被清理；
- [ ] 迁移全部成功前不删除旧 `config/`、`setting.ini`；
- [ ] 旧目录清理只发生在旧 Xuan 安装根内；
- [ ] 未知文件保留并记录；
- [ ] 安装目录外文件未被访问/删除；
- [ ] V18 新安装、卸载保留 data 的行为符合预期；
- [ ] 旧 `database.db` 有备份，不会被静默覆盖；
- [ ] 完整回归 PASS。

---

## 13. 需要你确认的产品决策

1. 旧用户截图是否默认保留？（建议：默认不保留，迁移向导可选保留）
2. 旧 `src/database.db` 是否尝试导入 V18，还是仅备份、默认使用 V18 新库？（建议：仅备份，默认新库）
3. V18 installer 是否默认安装到旧根目录，还是新目录并保留旧目录到迁移完成？（建议：同根安装 + 迁移后清理，旧目录以备份兜底）
