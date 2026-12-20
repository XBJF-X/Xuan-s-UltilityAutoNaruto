# v0.18 发布检查单（Release Checklist）

> 适用范围：v0.18.x 安装包 / 热更新发布。
> 自动检查：`.venv\Scripts\python.exe scripts\release_check.py`（`--strict` 用于发版前最终确认）。
> **红线：AI 助手不执行任何 `git push` / 远端 tag；推送与 Release 上传只能由用户完成。**

---

## 0. 一键自检（发版前必须全 PASS）

```bat
:: 人读
.venv\Scripts\python.exe scripts\release_check.py --strict

:: 机器读（CI / 记录用）
.venv\Scripts\python.exe scripts\release_check.py --json
```

覆盖：版本号（`_version.py` / `MIN_RELEASE_TAG`）、依赖 pin（PySide6-Essentials、
psutil）、Qt 源码与图标、构建脚本的 M8 关键动作、OCR 模型、文档、git 状态与 tag、
构建环境（`.venv-build` 内的 PySide6 / PyInstaller）。

---

## 1. 账目与分支

| 项 | 要求 |
|---|---|
| `_version.py` | 与本次发布的版本一致（`commitizen bump --increment patch` 生成） |
| `MIN_RELEASE_TAG` | 不低于当前安装包资源要求；改代码依赖新资源时同步提升 |
| 分支 | 从 `dev` 发布；`v18` 分支只做安装包/热更新释放 |
| 工作区 | `git status` 干净；提交信息走 `git commit -F <file>` |
| tag | 本地 `git tag vX.Y.Z`；**推送由用户执行**（`git push origin vX.Y.Z`） |

## 2. 构建环境（`.venv-build`）

首次/换机：

```bat
:: 1) 用主 .venv 创建构建环境（Python 3.12）
.venv\Scripts\python.exe -m venv .venv-build

:: 2) 装运行期依赖（以 backend/requirements.txt 为准）
.venv-build\Scripts\pip install -r backend\requirements.txt

:: 3) 装 Qt（正式 UI，别装 PySide6 全家桶；Essentials 就够）
.venv-build\Scripts\pip install PySide6-Essentials==6.12.1 shiboken6==6.12.1

:: 3b) 装 minidevice（非 PyPI；MiniTouch 与 runtime 自检必需）
.venv-build\Scripts\pip install "minidevice @ git+https://github.com/NakanoSanku/minidevice.git"

:: 4) 装打包工具
.venv-build\Scripts\pip install pyinstaller

:: 5) 自检（必须全 PASS）
.venv\Scripts\python.exe scripts\release_check.py
```

> `requirements.txt`（根目录）是**开发全量**清单；`backend/requirements.txt` 是
> **随包运行期**清单。PySide6 只在发版运行时才需要，但必须装在 `.venv-build`
> （安装包运行时是整份拷贝它的 site-packages）。
>
> V18 更新验签还依赖 `cryptography`（已在 `backend/requirements.txt` 固定）。
> 构建脚本的 runtime 导入自检包含它；本地构建前必须安装 backend 运行期依赖，
> 否则安装包能启动但检查更新会报“缺少 cryptography，无法验签”。
>
> `minidevice` 不在 PyPI，必须单独安装；`release.yml` 的构建环境也会在回归前
> 从 GitHub 安装它。v0.18 已移除 pywebview，runtime 自检不再要求 `webview`。

## 3. 构建

```bat
:: 全流程（runtime → launcher → assemble → inno；v18 起不再构建/携带 frontend）
.venv-build\Scripts\python.exe build\build_release.py all

:: 或分步
.venv-build\Scripts\python.exe build\build_release.py runtime launcher assemble inno

:: Inno Setup 6 本机路径（已确认安装）：
::   D:\Program Files (x86)\Inno Setup 6\ISCC.exe
:: 若 ISCC 不在 PATH，可设环境变量 ISCC 指向它（脚本会自动探测常见路径）。
```

构建脚本内自带硬自检（失败即中止，不会打出"能用但缺东西"的包）：

1. `_check_runtime_psutil`：运行时 psutil 版本 = `backend/requirements.txt`；
2. `_check_runtime_pyside`：运行时 PySide6/shiboken6 可导入且版本 = `requirements.txt`；
3. `_prune_runtime` + `_prune_pyside6`：瘦身（Qt 只留 Core/Gui/Widgets/Network/Svg +
   平台/样式/图片/图标插件，实测 Qt 从 207MB → 95MB）；
4. `_verify_runtime`：36 个运行期模块导入（含 cryptography）+ DirectML 提供器；
5. `_verify_runtime_source_paths`：**隔离解释器**（`python312._pth`）能 `import backend / ui`
   —— `_pth` 必须含 `..\..`（发行根），否则安装包启动即 `ModuleNotFoundError: backend`；
6. `_verify_qt_runtime`：offscreen 起 `QApplication` + 用 `QtSvg` 渲染图标（防"裁过头"）；
7. `_check_release_ui`：组装产物里必须有 `ui/main.py`、图标资源、`_internal/venv/PySide6`，
   并用释放包运行时实际 `import ui.main`；
8. `_check_release_no_frontend`：v0.18 Qt-only，组装产物**不允许**携带 `frontend/`。

产物：`build\dist\Xuan\`（引导器）、`build\release\`（安装内容）、
`build\out\XuanInstaller_<version>.exe`（Inno Setup 安装包）。

### 3.1 V17 原地升级路径（2026-12 增补）

- 安装器读取 `HKCU\Software\Xuan\Xuan\InstallLocation` 继承旧 V17 安装目录；
- 若旧目录当前用户不可写，`InitializeSetup` 会提示并可用管理员身份原地重启；
- 安装前确认 `%TEMP%` 指向可写目录（例如 `%LOCALAPPDATA%\Temp`），
  不要指向受限的 `C:\WINDOWS\TEMP`；若安装器报 `is-*.tmp 错误 5`，
  先用 `/LOG` 定位并检查安全软件/临时目录策略；
- 本地构建未做 Authenticode 签名时，SmartScreen 的“未签名”提示属于预期；
  正式发布必须另行签名。

## 4. 构建后验收（本地）

```bat
:: 引导器自检：起后端 → 等端口 → 退出（v0.18 Qt-only，Qt 不可用会直接失败，无 Vue 回退）
build\release\Xuan.exe --selftest
type build\release\log\launcher.log
```

再手动跑一次 `build\release\Xuan.exe`：

- [ ] 主界面是 **Qt 界面**（不是 WebView2/Vue；标题栏与旧版不同、内存约 90MB）
- [ ] `launcher.log` 中 `UI 后端: qt` 且无 `Qt UI 自检失败`
- [ ] 卡片墙、二级页、设置页、任务参数页可打开
- [ ] 截图/控制正常（串口、模拟器类型与截图模式匹配）
- [ ] 退出后 `adb`/后端无残留进程

### 4.1 本机验证记录（2026-12-08，本仓库）

| 项 | 结果 |
|---|---|
| `.venv-build` 装 PySide6 6.12.1 + shiboken6 6.12.1 | ✅ 可导入 |
| `build_release.py runtime` | ✅ psutil/PySide6/源码路径/Qt 四项自检全过；Qt 瘦身 112MB |
| `build_release.py launcher` | ✅ PyInstaller 产出 `build/dist/Xuan` |
| `build_release.py assemble` | ✅ `_check_release_ui` 通过（release 内 `import ui.main` OK） |
| release 运行时（隔离模式）`import backend.main, ui.main` | ✅ |
| release 运行时 `ui.main --demo --offscreen --screenshot` | ✅ 渲染出界面（离屏无字体，方块属正常） |
| release 运行时起后端 `GET /openapi.json` | ✅ HTTP 200 |
| `inno` 步骤 | ⏳ Inno Setup 6 已装（`D:\Program Files (x86)\Inno Setup 6\ISCC.exe`）；U4b 收口后由 AI 预演、用户最终执行发布（R2 暂缓） |
| release 体积 | 517MB（U4a 时含 frontend/dist；U4b 起不再携带，待重建后重测） |

### 4.2 v0.18.2 本地预演打包记录（2026-12-08）

用户 Q1 已确认"本地预演打包（不上传、不推送）"。

| 步骤 | 结果 |
|---|---|
| 版本 bump | `0.18.1 → 0.18.2`（`.cz.toml`、`_version.py`、本地 tag `v0.18.2`；commitizen CLI 在本机安全软件负载下挂起，手动等价更新） |
| `build_release.py assemble` | ✅ 组装 516MB；`_check_release_no_frontend` 通过（**不含 frontend/**）；`_check_release_ui` 通过（ui 源码 + PySide6 + release 内真实 `import ui.main`）；OCR 模型 29.7MB |
| `build_release.py inno` | ✅ `build/out/XuanInstaller_V0.18.2.exe` **149.1MB**（旧无 Qt 版 117.4MB；Qt 瘦身后增量约 32MB） |
| 安装包内容 | Xuan.exe + `_internal/venv` + backend + ui + src + bin/ppocrv5；**无 frontend** |
| 引导器重建 | ✅ 第二轮已成功重建（`build/dist/Xuan` 13:21 新产物；构建 venv 加了本地 WMI 兜底 `sitecustomize.py` 后 PyInstaller 正常） |
| 第二轮 `inno` | ⚠️ 压缩阶段被安全软件拖到约 2% CPU（15 分钟仅 85 CPU 秒），为避免阻塞已中止；release 目录（v0.18.2、新引导器、WMI 修复、无 frontend）已就绪，环境恢复后重跑 `build_release.py inno` 即可出包 |
| ⚠️ 已知限制 | 本机 VaultPlugin/LiteMonitor 等安全软件会拖死 WMI/文件扫描（`wmic`、PyInstaller、Inno 压缩均可能挂起）。代码侧已加 `wmi_compat` 兜底；根治需管理员重启 winmgmt 或重启电脑 |
| 教训 | **改了 `launcher.py` 必须重跑 `launcher` 步骤**；`assemble` 只复用 `build/dist`，增量组装会沿用旧引导器 |

## 4.3 排障：本机 WMI 卡死会导致"后端 60s 起不来"（2026-12-08）

**现象**：`python launcher.py` 依赖检查/Qt 自检都通过，但日志停在后端启动，
60 秒后报 `启动失败：后端在 60 秒内未就绪（端口 4199）`；`log/backend.log` 为 **0 字节**。

**根因**：Windows WMI 查询被安全软件拖到无限阻塞（`wmic` 也会挂起）。Python 3.12
`platform._win32_ver()` 优先走 `_wmi.exec_query`，SQLAlchemy 在
`sqlalchemy/util/compat.py` 里调 `platform.machine()`，于是 `import sqlalchemy`
直接卡死；后端连"开始写日志"都到不了。

**代码侧兜底（已内置，v0.18.2）**：`backend/core/wmi_compat.py`
把 `platform._wmi_query` 换成抛 `OSError`，platform 自动回退到
`sys.getwindowsversion()` + `ver` 命令；在 `backend/main.py`、
`backend/tools/resource_db.py`、`backend/tools/models.py` 的 SQLAlchemy 导入前安装
（`XUAN_WMI_FALLBACK=0` 可关闭）。回归：`test_scene/verify_wmi_compat.py` 7 项。

**本机根治（可选，需管理员/重启）**：
```bat
:: 管理员 PowerShell / cmd
net stop winmgmt /y
net start winmgmt
:: 或直接重启电脑
```
若安全软件（VaultPlugin/LiteMonitor 等）仍拖住 WMI，建议在安全软件里加白
`E:\PyProject\Xuan` 与其 Python/构建目录。

## 5. 回归批次与 `frontend/` 的关系（v18）

> v18 起 `frontend/` **未跟踪**（`.gitignore` 忽略）、安装包不携带。回归批中仍有一批
> "旧前端源码接线"脚本（如 `verify_api_endpoints_split.py`、`verify_feedback_system_log.py`）
> 读取本地 `frontend/` 做历史对照；这些脚本已加守卫：目录不存在时**只跳过 frontend
> 相关测试类**，后端用例照常执行。本地保留该目录的机器上，它们仍全量运行。

## 6. 发布（两段式：预发布 → promote）

> `release.yml` 只负责构建/签名/上传 **prerelease 或 draft**，不再自动部署
> Pages stable，也不再自动设置 `latest`。正式入口只能由 `promote-release.yml`
> 手动提升。

1. 用户执行：`git push origin dev` / `v18` / `git push origin vX.Y.Z`；
2. `release.yml` 运行成功后，确认 GitHub Release 为 **pre-release**（或显式
   `draft`），且 `make_latest=false`；Release 包含
   `XuanInstaller_<version>.exe`、`latest.json` 与全部 zip；
3. 远程测试：测试机设置
   `XUAN_MANIFEST_URL=https://github.com/<owner>/<repo>/releases/download/vX.Y.Z/latest.json`，
   验证检查更新 → 下载 → 应用 → 重启 → 回滚；draft 不能直接用于公网测试，
   需要先在 Release 页面改为 pre-release；
4. 用户（维护者）运行 `promote-release.yml`：
   - `release_tag`：本次预发布 tag；
   - `make_latest`：带 installer 的 V18 正式版填 `true`（2026-12-19 起 V18 已接任 latest，
     当前为 `v0.18.8`）；无 installer 的纯 app 更新必须 `false`；
   - `verify` job 会重新验签、校验 tag 与全部资产 SHA256；
   - 部署 Pages stable（本仓库由单人维护，`github-pages` 已关闭 required reviewers，promote 自动部署）；
   - `finalize` 在 Pages 部署成功后才把 Release 改为正式并设置 `make_latest`；
5. 若 `promote` 失败（验签/资产/Pages 失败），Release 保持 pre-release；修复后
   重新运行，不要手改 Pages 或 latest；
6. 发版后把 `docs/v18开发计划.md` §13.2 里 R1/R2 改 ✅ 并记录版本号。

### 6.1 GitHub 侧一次性配置

- 默认分支：`v18`（`promote-release.yml` 的 workflow_dispatch 只在默认分支可见）；
- Pages Source：GitHub Actions；
- Secret：`MANIFEST_ED25519_PRIVATE_KEY`（签名私钥，仅 `release.yml` 使用）；
- 可选 Variable：`MANIFEST_PUBLIC_KEY`（promote 验签公钥；未配置时使用 workflow
  内置的当前生产公钥；轮换密钥时同步更新）；
- `github-pages` environment：**Deployment branch policy 必须包含 `v18`**
  （否则 deploy-pages 报 `Branch "v18" is not allowed to deploy to github-pages`）；
  本仓库由单人维护，required reviewers 已关闭，promote 自动部署；未来多人协作
  时再考虑开启 Required reviewers；
- `release` environment：可按需开启审批，控制构建 job。

### 6.2 promote 前必须确认

- [ ] `release.yml` 运行成功，Release 为 pre-release，不是 draft；
- [ ] Release 里有 installer（若 `make_latest=true` 则必须有）、全部 zip 与 latest.json；
- [ ] 远程测试/本地测试已通过更新、回滚和配置保留；
- [ ] `make_latest` 选择正确：带 installer 的 V18 正式版为 `true`；无 installer 的纯 app 更新为 `false`；
- [ ] `verify_update_release.py` 校验通过（promote 会再次校验）。

## 6. 已知可选项（需产品决策）

| 项 | 说明 |
|---|---|
| `frontend/` 处置（U4b-2 已停止跟踪） | **2026-12-08 用户约定**：v18 不需要 Vue 回退 → 安装包**不携带** `frontend/`，仓库**停止跟踪**该目录（本地保留作 M7 parity 参照）；同时去掉 `launcher.py` 的 vue 回退与后端 SPA 中间件。删除本地目录需用户最后确认（见 v18 计划 Q3） |
| `v0.18.2` 版本号 | 当前 `_version.py = 0.18.1`，dev 已领先 80+ 提交；打安装包前先 `commitizen bump --increment patch` |
| 安装包体积 | Qt 运行时约 +110MB（已瘦身 ~112MB），预期安装包 ~240MB；如需再降可评估 `PySide6` 二次裁剪（风险高，需真机回归） |
