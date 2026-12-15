# V18 发布与更新体系重构方案

> 状态：产品决策已确认，按 V18 一次性重构实施  
> 范围：V18 全新版本；允许大范围重构。V17 旧版本只需要保证用户配置可迁移，其余旧文件不作为兼容目标。  
> 已确认：旧用户截图不保留；旧 database 不迁移，V18 database 永远覆盖；V18 同根目录升级。  
> 关联文档：[V18 第一版发布方案（GitHub Pages）](v18-first-release-plan.md)；[V18 旧配置迁移与旧文件清理](v18-legacy-config-migration.md)

---

## 1. 目标与结论

### 1.1 保留的既有优势

- 安装包携带 Python / Qt / 原生依赖，避免用户重复下载和现场装依赖；
- 业务代码可以热更新，补丁发布快；
- GitHub 可作为主要分发源，未来可增加自建静态源；
- 已有 `UpdateState`、更新包本地回滚思路可以复用。

### 1.2 需要改变的核心点

当前链路最大的问题不是“热更新”本身，而是：

> 把 GitHub/Gitee 分支上的源码 zipball 当成了生产更新制品（V17 旧链路），并由后端在运行中直接覆盖自己的代码。

V18 改为：

```text
安装包 = bootstrap + runtime + 基础 deps + 基础 assets + 初始 app
更新   = 签名 manifest 驱动的 app / deps / assets 分层制品
```

- 安装包负责完整环境兜底；
- app 包负责业务代码；
- deps 包负责已锁定的依赖；
- assets 包负责 OCR 模型/场景资源；
- runtime/Qt/原生库变化走 runtime pack 或安装包；
- 更新由 launcher 事务式应用，后端只下载、校验、暂存；
- GitHub / 自建服务器只是 manifest 与 artifact 的托管/镜像源；V18 不依赖 Gitee。

### 1.3 非目标

- 不在用户机器上执行 `pip install`；
- 不允许运行时更新 `PySide6` / Python / Qt / 原生 DLL 这类运行时本体；
- 不保证 V17 旧安装目录结构继续可用；
- 不把旧日志、旧截图、旧更新包迁移到 V18。

---

## 2. 当前链路盘点

### 2.1 当前安装包

`build/build_release.py` 当前分四步：

```text
runtime   → build/runtime（便携 Python + site-packages）
launcher  → build/dist/Xuan（PyInstaller）
assemble  → build/release（backend + ui + src + runtime + bin）
inno      → build/out/XuanInstaller_V*.exe
```

安装内容大致：

```text
Xuan.exe
_internal/venv/
backend/
ui/
src/
bin/ppocrv5/
```

### 2.2 当前热更新

```text
check_update()
  → GitHub/Gitee branches/{branch}（V17 旧链路）
  → codeload / archive zipball
  → 下载整个源码仓库
  → verify_update_integrity()
  → backup_for_hot_update() → .update_backup
  → 后端运行时直接覆盖 backend/、ui/、src/
  → verify_replaced_files()
  → version.json / _build_info.py
  → log/restart_request.json
  → launcher 重启
```

### 2.3 当前大更新

```text
check_full_update()
  → Release latest + installer asset
  → 下载到 log/pending_update/
  → log/restart_request.json(mode=full)
  → launcher 启动 Inno Setup 静默安装
```

### 2.4 当前状态文件

| 文件 | 现状问题 |
|---|---|
| `_version.py` | 客户端版本 |
| `version.json` | 代码 SHA/分支 |
| `_build_info.py` | 构建快照 |
| `MIN_RELEASE_TAG` | 依赖最低版本，只能粗粒度拦截 |
| `.update_tmp/` | 下载/解压临时目录 |
| `.update_backup/` | 热更新前备份 |
| `update_packages/` | 本地回滚包 |
| `log/restart_request.json` | 重启请求 |
| `log/pending_update/` | 大更新安装包暂存 |

没有统一的安装事实源，也没有事务 ID。

---

## 3. 目标架构

### 3.1 安装目录

```text
Xuan/
  Xuan.exe                       # bootstrap：启动、迁移、更新事务、回滚
  _internal/                     # bootstrap 自身的 PyInstaller 运行时

  runtime/                       # 安装包管理的运行时
    python/                      # 便携 Python + 标准库
    pyside6/                     # Qt 运行时
    native/                      # ABI 绑定的原生库

  app/
    versions/
      app-0.19.0/                # 一版应用代码：backend/ ui/ src/Default*.json
      app-0.19.1/
    # 不做 symlink；活跃版本记录在 state/install.json

  deps/
    versions/
      deps-cp312-win_amd64-<hash>/
    # 不做 symlink；活跃版本记录在 state/install.json

  assets/
    versions/
      assets-<hash>/
        ppocrv5/
    # 活跃 assets 同样由 state/install.json 指向

  data/
    config/
      Config_*.json
    setting.ini
    database.db
    log/
    screenshots/

  state/
    install.json                 # 当前安装唯一事实源
    update.json                  # 当前更新事务
    sources.json                 # 更新源缓存/优先级
    migration.json               # 旧版本迁移记录

  cache/
    manifests/
    packages/
    staging/
```

说明：

- 用户数据全部在 `data/`；
- app/deps/assets 通过 `state/install.json` 的 active 指针选择，不依赖 symlink；
- 启动时 launcher 按指针设置：
  - `XUAN_APP_DIR`
  - `XUAN_DEPS_DIR`
  - `XUAN_ASSETS_DIR`
  - `XUAN_DATA_DIR`
  - `XUAN_STATE_DIR`
  - `XUAN_CACHE_DIR`
- 后端/UI 只通过 `backend/runtime/app_paths.py` 读这些路径，不直接拼安装根。

### 3.2 一次性实施要求

本方案按**一次性 V18 重构**实施，不保留“先扁平结构、再版本化”的过渡形态：

- V18 安装包直接采用目标目录结构；
- V17 → V18 只做用户配置迁移 + 旧程序文件清理；
- V17 的更新 API、分支更新逻辑、`MIN_RELEASE_TAG`、`.update_*`、`restart_request` 等不在 V18 保留；
- V18 不再读取 V17 的 `version.json`，只读取旧 `config/` 与 `setting.ini`；
- 旧 `database.db` 不迁移，V18 安装包自带数据库永远覆盖；
- 旧用户截图、旧日志、旧更新包全部按清理规则删除。

### 3.3 UI / 前端范围

V18 是 **Qt-only**：

- `ui/`（PySide6 界面、图标资源）属于 **app 制品**；
- app 更新同时替换 `backend/` 和 `ui/`，保证前后端版本一致；
- 不再构建、不再携带旧 Vue `frontend/`；
- 不单独为前端发一个独立制品，避免 API/UI 版本错配；
- `data/`、`state/` 中的缓存不影响 UI 更新；
- UI 更新同样经过 `state/update.json` → launcher 事务应用。

如果以后要加 Web 前端，应作为新的显式 artifact 类型设计，不能偷偷混进 app pack。

---

## 4. 制品模型

### 4.1 制品类型

| 类型 | 内容 | 更新方式 | 是否重启 |
|---|---|---|---|
| `app` | `backend/`、`ui/`、`src/Default*.json` | 应用内更新 | 是 |
| `deps` | 锁定版本、目标 ABI 的已完成依赖树 | 应用内更新 | 是 |
| `assets` | OCR 模型、场景资源 | 应用内更新 | 是/视资源 |
| `runtime` | Python、Qt、原生 DLL | runtime pack 或安装包 | 是 |
| `installer` | 完整 Inno Setup 安装包 | 大版本/兜底 | 是 |

**app 包使用 allowlist，不用 exclude list。**

允许打包：

```text
backend/**
ui/**
src/DefaultConfig.json
src/DefaultSetting.ini
```

禁止打包：

```text
data/
config/
log/
setting.ini
database.db
cache/
state/
```

---

## 5. Release Manifest

### 5.1 静态 manifest

每个 channel 一份 `latest.json`：

```json
{
  "schema": 1,
  "channel": "stable",
  "release": {
    "version": "0.19.0",
    "commit": "a1b2c3d",
    "published_at": "2026-12-14T12:00:00+08:00",
    "min_launcher": "0.19.0",
    "min_runtime": "cp312-win-x64-2026.12",
    "requires_installer": false
  },
  "artifacts": {
    "app": {
      "id": "app-0.19.0-a1b2c3d",
      "sha256": "....",
      "size": 1234567,
      "urls": [
        "https://github.com/.../releases/download/v0.19.0/app-0.19.0-a1b2c3d.zip",
        "https://github.com/.../releases/download/v18.0.0/app-18.0.0-a1b2c3d.zip"
      ]
    },
    "deps": {
      "id": "deps-cp312-win_amd64-<lockhash>",
      "sha256": "....",
      "size": 23456789,
      "urls": ["..."]
    },
    "assets": {
      "id": "assets-<hash>",
      "sha256": "....",
      "size": 12345678,
      "urls": ["..."]
    }
  },
  "installer": {
    "version": "0.19.0",
    "sha256": "....",
    "urls": ["..."]
  },
  "rollout": {
    "percent": 100,
    "blocked_versions": []
  }
}
```

### 5.2 签名

manifest 使用 **Ed25519 分离签名**：

```json
{
  "payload": { ... },
  "signature": "base64...",
  "key_id": "release-2026"
}
```

- 公钥固化在 `launcher.py` / `Xuan.exe` bootstrap 中；
- 支持多个 `key_id`，便于轮换；
- launcher 在应用任何更新前必须验签；
- backend 可以辅助验签，但最终安全边界在 launcher；
- 安装包可选增加 Windows Authenticode 签名。

### 5.3 强制校验

1. manifest 签名不通过 → 完全拒绝；
2. artifact SHA256 不匹配 → 不暂存；
3. zip 解压前检查路径安全；
4. 禁止绝对路径 / `..` / 符号链接 / 设备文件；
5. 限制文件数量、单文件大小、总解压大小；
6. manifest 带 `expires_at` 或版本单调性，防重放旧版本；
7. 回滚只使用本地已验签的上一版 slot，不下载任意旧 manifest。

---

## 6. 更新事务

### 6.1 角色

| 角色 | 职责 |
|---|---|
| UI | 检查更新、显示进度、触发下载/应用 |
| backend `UpdateService` | 拉 manifest、验签、下载、校验、暂存、写事务状态 |
| launcher `UpdateAgent` | 关闭进程、应用暂存、切换 slot、回滚、启动 |
| `state/` | 唯一持久化事实源 |

**后端绝不直接覆盖运行中的安装文件。**

### 6.2 流程

```text
1. UI → POST /api/update/check
2. UpdateService 拉取签名 manifest
3. 生成计划：
   - 当前 launcher/runtime 是否满足要求？
   - 需要 app / deps / assets / installer 哪些制品？
4. 下载到 cache/staging/<txn>/
5. 校验签名、SHA256、路径安全
6. 写 state/update.json：phase=staged
7. launcher 监听到 staged：
   - 关闭 UI
   - 优雅停止 backend
   - 校验 staging
   - 创建事务 journal
   - 切换 app/deps/assets active 指针（或写入新 slot）
   - 更新 state/install.json
   - 启动新版本
8. 启动健康检查：
   - backend /api/ready
   - 配置可加载
   - UI 可打开
   失败 → 自动切回上一 slot
9. state/update.json：done / failed / rolled_back
```

### 6.3 状态文件

`state/install.json`：

```json
{
  "schema": 1,
  "install_id": "uuid",
  "installer": { "version": "0.19.0" },
  "runtime": { "id": "cp312-win-x64-2026.12", "abi": "cp312-win_amd64" },
  "app": {
    "version": "0.19.0",
    "commit": "a1b2c3d",
    "channel": "stable",
    "slot": "app-0.19.0"
  },
  "deps": {
    "id": "deps-cp312-win_amd64-<hash>",
    "slot": "deps-..."
  },
  "assets": {
    "id": "assets-<hash>",
    "slot": "assets-..."
  },
  "migrated_from_v17": true,
  "updated_at": "2026-12-14T12:00:00+08:00"
}
```

`state/update.json`：

```json
{
  "txn": "uuid",
  "phase": "idle|checking|downloading|staged|applying|verifying|done|failed|rolled_back",
  "target": {
    "version": "0.19.0",
    "channel": "stable",
    "app": "app-0.19.0-...",
    "deps": "deps-..."
  },
  "manifest_sha256": "...",
  "staged_dir": "cache/staging/<txn>",
  "error": "",
  "updated_at": "..."
}
```

### 6.4 更新状态机

```text
IDLE
  → CHECKING
  → DOWNLOADING
  → STAGED
  → APPLYING
  → VERIFYING
  → DONE

任一步失败：
  → ERROR → rollback → ROLLED_BACK
```

- 只有一个 updater 实例；
- `state/update.json` 原子写；
- launcher 启动时检查 `applying`，做崩溃恢复；
- 旧 `.update_tmp`、`.update_backup`、`log/restart_request.json` 全部淘汰。

---

## 7. 应用内依赖更新

### 7.1 原则

- 不在用户机器上 `pip install`；
- 依赖包必须在 CI 预构建；
- 只允许与 app/runtime 兼容的 deps 组合；
- 依赖和 app 成对更新、成对回滚；
- 原生运行时（Qt/Python/onnxruntime-directml 等）走 runtime/installer。

### 7.2 锁文件

当前 `backend/requirements.txt` 只有版本，没有哈希。V18 改为：

```text
backend/requirements.txt     # 人才可读的高层依赖
backend/requirements.lock    # 精确版本 + sha256 + python/platform
requirements-dev.txt         # 开发/构建依赖
```

或使用 `uv.lock`。

锁文件必须记录：

- 包名、版本；
- wheel 文件名；
- sha256；
- Python ABI（`cp312`）；
- 平台（`win_amd64`）；
- 依赖来源（PyPI / Git / 本地 wheel）。

### 7.3 deps pack 格式

```text
deps-cp312-win_amd64-<hash>/
  deps.json
  Lib/site-packages/...
```

`deps.json`：

```json
{
  "schema": 1,
  "id": "deps-cp312-win_amd64-<hash>",
  "python": "3.12",
  "abi": "cp312-win_amd64",
  "packages": [
    {"name": "fastapi", "version": "0.139.2", "sha256": "..."}
  ],
  "lock_hash": "..."
}
```

### 7.4 构建方式

CI 中执行：

```text
uv pip install --target staging/deps \
  --python-version 3.12 \
  --only-binary=:all: \
  --platform win_amd64
```

或：

```text
pip download --only-binary=:all: --platform win_amd64 \
  --python-version 3.12 -d wheelhouse
```

不使用 sdist 现场编译。

### 7.5 启用方式

```text
deps/versions/<id>/Lib/site-packages
```

launcher 启动 backend 时设置：

```text
PYTHONPATH = <app-dir>;<deps-dir>/Lib/site-packages;<runtime>/Lib/site-packages
```

或者通过 runtime `sitecustomize.py` 读取 `state/install.json` 的 active deps。  
必须保证 deps 覆盖优先于 runtime 自带的 base 依赖。

### 7.6 依赖验证

切换前在子进程做：

```text
python -c "import backend.main, ui.main, fastapi, cv2, numpy, onnxruntime ..."
```

并检查关键版本。

只有：

- 新 deps 可导入；
- app 可导入；
- 关键服务可初始化；

才把 `active.deps` 指针切过去。

### 7.7 依赖/app 成对更新

manifest 中声明：

```json
"compatible": {
  "app": "0.19.0",
  "deps": "deps-...",
  "runtime": "cp312-win-x64-2026.12"
}
```

用户不能任意单独升级依赖。  
app 更新若要求新 deps，则同时下载两者；任一失败都不切换。

### 7.8 依赖分层

| 类型 | 例子 | 处理 |
|---|---|---|
| 纯 Python | fastapi、pydantic、requests | deps pack |
| 小原生 wheel | pywin32、comtypes | deps pack（ABI 一致） |
| 大型原生库 | PySide6、onnxruntime-directml、OpenCV、numpy | runtime / installer |
| 模型资源 | OCR 模型、场景资源 | assets pack |

---

## 8. Manifest 托管与更新源

### 8.1 先明确：更新不需要依赖 branch API 或 releases/latest

V18 客户端只需要一个**固定的 HTTPS manifest 地址**：

```text
GET https://<manifest-host>/stable/win-x64/latest.json
→ 验签
→ 读取 artifact URLs / SHA256
→ 下载 artifact
→ launcher 应用
```

README 容易误解为“更新必须靠 Release 或 Branch”。准确说法是：

- Release / Branch 只是文件托管方式；
- V18 不使用 GitHub branches API 拉代码；
- V18 不依赖 `releases/latest` 发现更新；
- manifest 是普通静态 JSON 文件，放在任何 HTTPS 静态托管上都可以。

### 8.2 Manifest 放哪里

| 方式 | 优点 | 缺点 |
|---|---|---|
| **GitHub Pages（Actions 部署）** | 静态 HTTPS、无需 API、固定 URL，可直接由 Actions 产物发布，不必维护 gh-pages 分支 | 国内访问可能慢；需开启 Pages |
| **自建静态服务器 / 对象存储 / CDN** | 最可控、国内速度好、可灰度 | 需维护域名/证书/存储 |
| **GitHub Release 固定 tag 资产** | artifact 同平台 | manifest 更新要替换 Release asset，管理麻烦 |
| GitHub raw（`update-manifests` 分支） | 最简单 | raw 有缓存/限流/国内访问问题，仅临时 |

推荐：

1. **过渡期**：GitHub Pages 托管 manifest，artifact 放 GitHub Release；
2. **有自建服务器后**：自建静态源作为第一源，GitHub 作为镜像/兜底；
3. **不把 `releases/latest` 作为 V18 manifest 入口**，因为它和 V17 的 latest 语义会冲突。

示例 URL：

```text
manifest：
https://<owner>.github.io/<repo>/updates/stable/win-x64/latest.json
https://updates.example.com/stable/win-x64/latest.json   # 未来自建

artifact：
https://github.com/<owner>/<repo>/releases/download/v18.0.0/app-18.0.0.zip
https://github.com/<owner>/<repo>/releases/download/v18.0.0/deps-....zip
https://github.com/<owner>/<repo>/releases/download/v18.0.0/XuanInstaller_V18.0.0.exe
```

### 8.3 发布时 manifest 如何更新

1. release workflow 构建 app/deps/assets/installer；
2. 上传 artifact 到 GitHub Release；
3. 生成 `latest.json` 与签名；
4. 将 `latest.json` 部署到 GitHub Pages/自建源；
5. V18 客户端读取固定 URL，立即看到新 manifest。

这样：

- 不需要客户端调用 GitHub API；
- 不需要客户端读 `releases/latest`；
- 不需要把代码合并到某个“更新分支”；
- GitHub Pages 可由 Actions 直接部署静态产物，不要求服务端有 `gh-pages` 分支；
- 只要 manifest 地址稳定，托管方式可以随时从 Pages 换成自建源。

如果连 GitHub Pages 也不想用，那么必须有另一个静态 HTTPS 托管（自建服务器、对象存储或 CDN）。更新系统不可能在没有“某个地方存放 manifest/artifact”的情况下工作；区别只是用谁做存储，以及客户端是否依赖其 API 语义。

### 8.4 源适配器

```python
class ManifestSource:
    def fetch_manifest(self, channel: str) -> bytes: ...
class ArtifactSource:
    def fetch_artifact(self, artifact: dict) -> bytes: ...
```

实现：

```text
StaticManifestSource   # GitHub Pages / 自建静态源
GitHubReleaseSource    # artifact 下载
SelfHostedSource       # 未来自建服务器 / CDN
```

V18 不包含 Gitee 适配器。代码中旧的 `PLATFORM_GITEE`、Gitee API、Gitee archive 下载逻辑在重构时删除。

### 8.5 回退

```text
auto 顺序：
  自建 manifest/artifact（若配置）
  → GitHub Pages manifest + GitHub Release artifact
```

- 所有源共用 manifest 签名/哈希校验；
- 每个源独立超时；
- 自建源不可用时回退 GitHub；
- 旧 V17 客户端若设置为“仅 Gitee”，V18 不保证其自动升级，需在发布说明中提示下载安装包或切换更新源。

---

## 9. 发布与 CI

### 9.1 新增 workflow

新增 `.github/workflows/release.yml`（只产预发布）与
`.github/workflows/promote-release.yml`（正式发布唯一入口）：

`release.yml` 触发：

- `push tag v*`
- `workflow_dispatch`

步骤：

```text
1. 运行回归
2. 构建 runtime
3. 构建 launcher
4. 构建 app pack
5. 构建 deps pack
6. 构建 assets pack
7. 构建完整安装包
8. 生成 manifest + SHA256
9. 签名 manifest
10. 上传 GitHub Release（prerelease/draft，make_latest=false）
```

`promote-release.yml`（仅 workflow_dispatch）：

```text
1. 确认目标是 prerelease（拒绝 draft / 已正式 Release）
2. 下载 Release 资产
3. 用受信任公钥验签 manifest
4. 校验 tag 与所有 artifact 的 SHA256/大小
5. 部署 Pages stable（github-pages environment；本仓库单人维护，无人工审批）
6. 部署成功后把 Release 提升为正式；按 make_latest 决定是否设 latest
```

### 9.2 构建约束

- 确定性 zip：固定时间戳、排序；
- 每个 artifact 有独立 SHA256；
- manifest 单独签名；
- 安装包建议 Authenticode 签名；
- Gitee 不纳入 V18 发布链路；
- 自建源通过 rsync/S3 同步同一组文件；
- 保留上一版本 artifact 供回滚；
- manifest 与 artifact 可以是不同 host，但 SHA256 必须一致。

### 9.3 发布红线

`git push`、远端 tag、Release 上传仍由你执行或显式授权。  
CI 只负责构建和生成待发布产物；是否自动上传按你的发布流程决定。

### 9.4 V17 遗留客户端与 V18 Release 发布策略

V18 发布即允许 V17 升级；预发布作为测试隔离层（不 latest、不 Pages），
测试通过后由 `promote-release.yml` 提升为正式。  
但必须保证：**V17 查询到的 `releases/latest` 对应的 Release 必须带安装包 asset**。

V17 旧逻辑：

```text
check_update()
  → v17 分支（热更新）
  → releases/latest（大更新）
  → 从 latest Release 的 assets 中找 XuanInstaller_V*.exe
```

关键事实：

- 如果 latest Release 没有任何 `XuanInstaller_V*.exe`，V17 的 `check_full_update()` 返回 `has_update=False`；
- 它不是报错，而是**静默不提示 V18 升级**，用户也就找不到安装包入口；
- V17 不会去更早的 Release 里找安装包；
- 因此“latest 必须是带安装包的 Release”是 V17 升级成功的前提。

推荐发布策略：

1. V18 首个正式 Release（如 `v18.0.0`）必须包含：
   - `XuanInstaller_V18.0.0.exe`
   - V18 签名 manifest / latest.json
   并设为 `releases/latest`，让 V17 能直接升级。
2. 后续 V18 app/deps/assets 热更新发布时：
   - V18 客户端只读签名 manifest，不依赖 `releases/latest`；
   - 不要让一个**没有 installer asset** 的 V18 Release 成为 GitHub `releases/latest`；
   - GitHub 使用 `make_latest=false` 发布纯 app 更新，保留 installer-bearing Release 作为 latest；
   - V18 不发布到 Gitee，因此只需要管理好 GitHub Release 的 latest 语义；
   - 如果未来重新引入 Gitee，重新按上述 latest 规则验证（V18 当前不引入）。
3. V18 manifest 使用固定入口，不要依赖 `releases/latest`：
   - 独立 manifest 分支/小仓库；
   - GitHub Pages / 自建静态源；
   - 自建静态源；
   - 或固定 tag 下的 `latest.json`。
4. V18 发布流程不得把 V18 改动合并到 `v17` 分支；V17 热更新只看 `v17`。
5. 若未来某个 V18 Release 包含新安装包/运行时，则它可以成为 latest，V17 用户会看到一次预期的大更新。

结论：

- V17 不会因为“V18 app-only release”自动提示升级；
- 也不会出现“点了大更新却找不到安装包”的链路，因为旧逻辑在 asset 缺失时直接判定无大更新；
- 真正的风险是：**latest 被无安装包的 V18 Release 占用，导致 V17 用户静默失去升级入口**；
- 解决方式不是 Pre-release，而是让 latest 始终对应一个带 installer 的 Release，V18 客户端使用独立 manifest。

---

## 10. API / UI 设计

### 10.1 后端 API

建议：

```text
GET  /api/update/manifest?channel=stable
POST /api/update/check
POST /api/update/stage
GET  /api/update/status
POST /api/update/apply       # 写 state/update.json 请求，launcher 执行
POST /api/update/rollback
GET  /api/update/sources
PUT  /api/update/sources
```

旧 `/api/utils/check-update`、`apply-update`、`apply-release-update` 在 V18 可删除；  
如需与 V17 共用一段时间，只保留只读兼容 shim。

### 10.2 UI

`ui/dialogs/update.py` 重新设计：

- 显示当前 app/deps/runtime 版本；
- 支持的更新类型：应用更新 / 依赖更新 / 完整安装包；
- 显示下载大小、签名状态、来源；
- 更新失败显示可回滚版本；
- 通道选择：stable / beta / dev（开发者）。

---

## 11. 安全设计

必须做到：

1. manifest Ed25519 验签；
2. artifact SHA256 校验；
3. 安装包 Authenticode（推荐）；
4. zip 路径穿越/符号链接防护；
5. 解压大小限制与磁盘空间检查；
6. launcher 最终验签；
7. 禁止远程降级，除非用户明确回滚到本地包；
8. `GithubPAT` 永不进入日志/接口响应；
9. 更新日志中不记录 token、敏感配置；
10. 旧版本清理只允许在旧安装根目录内，使用 allowlist。

---

## 12. 代码重构映射

| 当前 | V18 目标 |
|---|---|
| `backend/services/update_service.py` | 拆分为 `update/sources.py`、`manifest.py`、`downloader.py`、`stager.py`、`apply.py`、`legacy.py` |
| `backend/services/update_packages.py` | `cache/packages` + 内容寻址存储 |
| `backend/services/rollback_service.py` | 切换 app/deps slot；保留独立灾难回滚能力 |
| `backend/core/update_state.py` | 保留为 UI 运行时状态 |
| `launcher.py` | 拆出 `UpdateAgent`、`FirstRunMigrator`、`LegacyCleanup` |
| `version.json` | 迁移到 `state/install.json`，短期兼容读 |
| `_build_info.py` | 由 `state/install.json` 生成 |
| `MIN_RELEASE_TAG` | 删除，由 manifest `requires` 替代 |
| `.update_tmp` / `.update_backup` | `cache/staging/` + `backups/<txn>` 或 slot |
| `log/restart_request.json` | 删除，统一走 `state/update.json` |
| `log/pending_update/` | 删除，安装包放 `cache/staging/<txn>/installer` |
| `update_packages/` | `cache/packages/` |
| `backend/runtime/paths.py` | 新增 `app_paths.py`，区分 app/data/state/cache/deps |
| `build/build_release.py` | 增加 app-pack / deps-pack / manifest / sign 步骤 |
| `.github/workflows/` | 增加 `release.yml` |
| `scripts/release_check.py` | 增加 manifest/lock/签名检查 |
| `ui/dialogs/update.py` | 分层更新 UI |

---

## 13. 一次性实施工作流

V18 只有一次正式重构，不再分多个兼容阶段。下列工作全部在 V18 发布前完成：

### 13.1 工作流 A：路径与配置迁移

- 新增 `backend/runtime/app_paths.py`；
- 新布局：`app/`、`runtime/`、`deps/`、`assets/`、`data/`、`state/`、`cache/`；
- V17 `config/Config_*.json`、`setting.ini` 迁移；
- 旧 database 直接丢弃，V18 database 覆盖；
- 旧程序文件 allowlist 清理；
- 迁移失败不清理旧文件。

### 13.2 工作流 B：更新引擎

- 签名 manifest；
- `state/install.json`、`state/update.json`；
- 后端只下载/校验/暂存；
- launcher 事务应用；
- app/deps/assets 分层；
- 启动健康检查与 slot 回滚。

### 13.3 工作流 C：发布工程

- `build/build_release.py` 生成新布局安装包；
- app pack / deps pack / assets pack / manifest / 签名；
- `.github/workflows/release.yml`；
- GitHub Pages/自建源 manifest 发布脚本；
- release checklist 更新。

### 13.4 工作流 D：清理

- 删除 V17 分支更新器；
- 删除 `.update_tmp`、`.update_backup`、`update_packages`、`restart_request`、`pending_update`；
- 删除 `MIN_RELEASE_TAG`、`version.json`、`_build_info.py` 旧状态；
- 删除 V17 更新 API 与 UI 入口；
- 更新文档和测试。

### 13.5 工作流 E：开发流程

- 分支只用于开发/CI，不再作为生产更新源；
- `dev` → PR → CI → `v18` → tag → release workflow → 签名 manifest；
- 详见 [V18 开发与发布流程](v18-development-release-workflow.md)。

## 14. 验收清单

- [ ] V18 能读取旧版 `config/Config_*.json` 与 `setting.ini`；
- [ ] 旧配置迁移后任务顺序、任务参数、下次执行时间、键位、二级密码保留；
- [ ] 旧配置迁移失败时不删除旧文件，并给出可恢复提示；
- [ ] 更新下载只写 `cache/`，不在 backend 运行中覆盖安装文件；
- [ ] launcher 能完成事务应用、健康检查和 slot 回滚；
- [ ] manifest 签名、artifact SHA256、路径穿越防护通过测试；
- [ ] deps pack 可更新、可回滚，且不会越权更新运行时；
- [ ] GitHub Pages / 自建源可互相回退；
- [ ] 所有清理操作限制在 Xuan 安装根目录内；
- [ ] `test_scene/_run_verify_batch.py` 全量 PASS；
- [ ] V18 安装包可完整离线安装并启动。

---

## 15. 风险与对策

| 风险 | 对策 |
|---|---|
| 旧配置迁移丢失任务状态 | 原始文件全量备份 + 迁移后逐项校验 + 失败不清理 |
| 更新中断导致半新半旧 | 下载/暂存/应用三阶段 + 事务 journal + slot 回滚 |
| GitHub 访问不稳定 | 静态 manifest + 自建源回退 |
| 依赖 ABI 不匹配 | deps lock 固定 cp312-win_amd64；启动前 import 冒烟 |
| 旧安装残留占用空间 | 迁移成功后按 allowlist 清理旧程序文件，保留迁移备份 |
| 清理误删用户文件 | 路径 resolve + `is_relative_to` + allowlist + 不递归扫描磁盘 |
| 签名密钥泄露 | 离线签名/CI secret + key_id 轮换机制 |
| 自建服务器不可靠 | GitHub Pages/Release 仍作为 fallback，不变成单点 |

---

## 16. 推荐落地顺序

1. **先做配置迁移 + 路径抽象 + state/cache 目录**；
2. **再做签名 manifest + staging + launcher 事务应用**；
3. **再做 app slot 和回滚**；
4. **最后做 deps pack 与自建源/灰度**。

不要第一步就改依赖更新；先把“更新过程中不碰运行中的安装文件”和“配置不丢失”做稳，收益最大、风险最低。
