# 三个用户问题的审查、修复方案与可行性分析报告

- 日期：2026-12-21
- 审查对象：当前 `dev`（`51a78ab4`，基于 `v0.18.8` / `ca59aa6d`）
- 性质：审查报告（原始基线为只读审查；用户 2026-12-21 已确认实施，实施记录与测试结果见
  `docs/implementation-three-issues-2026-12-21.md`）
- 说明：问题 1 用户安装目录为 `D:\Games\Xuan`（`0.18.6`），本机不可访问，故无法直接读取该机器
  的 `certifi` 版本、系统证书/代理现场；问题 2 只有用户贴出的日志片段；问题 3 为 UI 需求评审。

---

## 0. 结论摘要

| 问题 | 结论 | 严重度 | 建议优先级 | 预估工作量（AI 协作） | 风险 |
|---|---|---|---|---|---|
| 1. 更新下载 SSL 校验失败 | 不是 URL/manifest 写错；`0.18.6` 与 `0.18.8` 的 `update_v18` 代码完全相同。manifest（github.io）已成功拉取，只有 github.com artifact 下载 TLS 失败，最可能是用户端网络/代理 HTTPS 拦截或本机 CA 信任集与 GitHub 链不匹配；`update_v18` 只有 certifi 单信任源、无系统信任兜底/镜像，也没有针对性诊断 | 高（阻断更新，影响留存旧版用户） | **P0**（先给用户手动安装包 + 诊断；代码做信任兜底与多源） | 0.5–1 人日（信任兜底+诊断+测试）；镜像另计 0.5–1 人日+托管 | 中（信任策略不能退化为 `verify=False`；需真机验证） |
| 2. Android 14 `monkey` 不可用 | 用户日志明确 `/system/bin/sh: monkey: inaccessible or not found`。**受影响的不止 `/game/start`**：另有 2 处启动实现（`ADB.app_start`、`MiniTouch.app_start`→`adbutils.app_start`）也依赖 `monkey`；其中控制层路径**不检查返回值会静默失败**，会连带影响调度器启动门禁、恢复 L2「重启游戏」及分享类任务 | 高（Android 14 上游戏启动/恢复/部分任务不可用，且部分场景无报错） | **P0**（改动小、收益直接） | 0.5–1 人日 + Android 14 真机验证 | 低–中（行为变化集中，需覆盖所有启动入口） |
| 3. UI 过大 / 卡片过大 / 卡片三档 + 日志折叠 | 均在 `ui/` 内可实现，无后端/依赖/打包改动。当前窗口固定 1380×860 + `SCALE=1.25` 额外放大，小屏/高 DPI 下必然溢出；卡片为 delegate 自绘，可在不破坏内存优势的前提下做三档；日志区是 QSplitter 子面板，可做折叠+高度动画 | 中（体验问题，不影响功能） | P1（建议分两阶段） | 总计约 4–6.5 人日：窗口+日志折叠约 1.5–2 人日；卡片三档约 2–3 人日；自动 UI 缩放/打磨约 0.5–1 人日；回归/截图约 0.5–1 人日 | 中（UI 回归与视觉验收；不能退回每卡 QWidget） |

**建议实施顺序**：先 2（游戏启动，小而急）→ 1（更新通道，含给受影响用户的临时方案）→ 3（UI 分阶段）。  
**本轮未改代码**；以下方案需你审阅并在“§5 待拍板事项”中确认后实施。

---

## 1. 问题 1：V18 更新下载 SSL 证书校验失败

### 1.1 现场

```
backend.services.update_v18.manifest.ManifestError: 所有 artifact 下载失败:
HTTPSConnectionPool(host='github.com', port=443): Max retries exceeded with url:
/XBJF-X/Xuan-s-UltilityAutoNaruto/releases/download/v0.18.8/
app-0.18.8-ca59aa6d470502bd8fdc41c8a635f802fa8f1ef4.zip
(Caused by SSLError(SSLCertVerificationError(1,
'[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed:
unable to get local issuer certificate (_ssl.c:1010)')))
```

- 用户安装：`D:\Games\Xuan`，当前 `0.18.6`，尝试更新到 `0.18.8`。
- 失败发生在 `stager.stage_artifact`（当前仓库 `backend/services/update_v18/stager.py:108-122`；
  用户 0.18.6 堆栈 `stager.py:150/122` 与当前行号/逻辑一致）。
- `git diff v0.18.6 v0.18.8 -- backend/services/update_v18` 为空：**不是 0.18.6 到 0.18.8 的更新代码回归**。

### 1.2 代码审查事实

1. **调用顺序决定了“manifest 成功、artifact 失败”**：
   - `backend/services/update_v18/service.py:49` `stage_update()` 先调用
     `src.load_manifest(channel)`（`sources.py:43-50`，默认 `https://xbjf-x.github.io/.../latest.json`），
     验签通过后才进入 `stager.stage_update`（`service.py:64` 附近）。
   - 因此同一套 `requests` + 当前 Python 运行时的 certifi **至少对 github.io 的 TLS 已通过**；
     报错只发生在 `github.com` 的 artifact 下载（`stager.py:46`）。
2. **V18 更新链路使用 requests 默认证书校验（certifi），没有系统信任兜底**：
   - `sources.py:46`：`requests.get(url, timeout=timeout)`
   - `stager.py:46`：`requests.get(url, stream=True, timeout=timeout)`
   - 两处都没显式传 `verify=`，requests 默认 `verify=True` → 用 `certifi` 的 `cacert.pem`；
     不走 Windows 系统证书库，也没有自定义 CA / 系统证书重试。
3. **旧的 `update_service.py` 已有独立 TLS 策略，但 `update_v18` 没有复用**：
   - `backend/services/update_service.py:110-114` 明确写了“更新链路必须校验 TLS 证书”、
     `UPDATE_VERIFY_TLS = True`，所有旧更新调用都传 `verify=UPDATE_VERIFY_TLS`；
   - `update_v18` 两处 requests 调用没有引用该策略，形成两套行为（当前都默认校验，但信任源/诊断/
     配置入口不统一）。
4. **安全测试存在覆盖缺口**：
   - `test_scene/verify_security_hardening.py:119-140` 的 `test_tls_verification_enabled` 只扫
     `backend/api/utils/*.py` 与 `backend/services/update_service.py`，**不扫 `update_v18`**；
     `update_v18` 当前虽然默认校验，但没有测试钉住“绝不 verify=False”。
5. **manifest schema 本身支持多个 artifact URL**：
   - `manifest.py::_validate_artifact` 要求 `urls` 为非空 HTTPS 列表；
   - `stager.py::stage_artifact`（113-120）会依次尝试每个 URL，全部失败才抛当前错误；
   - 但当前签名 manifest 生成器 `build/make_manifest.py:100-118` 只接受一个 `--base-url`，
     因此 0.18.8 manifest 里每个 artifact 只有 github.com 一个 URL（已读取当前线上 manifest 确认）。
6. **已有设计文档已预见该风险但尚未实现**：
   - `docs/v18-update-and-release-refactor-plan.md` §8 明确列出“GitHub 访问不稳定 | 静态 manifest +
     自建源回退”，当前仍处“GitHub Pages manifest + GitHub Release artifact”阶段。
7. **本机只读探测（开发环境，2026-12-21）**：
   - 当前 `.venv`：`certifi 2025.07.14`、`requests 2.32.4`、`urllib3 2.5.0`、Python 3.12.6 / OpenSSL 3.0.15；
   - 用同一 requests/certifi 访问 `https://xbjf-x.github.io/.../latest.json` → HTTP 200；
     访问 `https://github.com/.../releases/download/...` → HTTP 302（成功，后续会跳
     `release-assets.githubusercontent.com`）；
   - 说明 URL、manifest、GitHub 当前证书链在正常网络下没有普遍性错误；**故障环境相关**。

### 1.3 根因判断

从现有证据看：

- **可以排除**：URL 写错、manifest 结构/签名问题、0.18.6→0.18.8 更新代码差异、GitHub 服务整体不可用
  （manifest 源成功；开发环境探测成功）。
- **最可能（按可能性排序）**：
  1. **用户本机网络路径存在 HTTPS 拦截**：VPN/加速器/代理/安全软件（HTTPS 扫描）或公司网关替换了
     github.com 证书链，签发根不在 requests 自带的 certifi 中；而 github.io 未走同一代理/拦截，
     所以 manifest 成功。`unable to get local issuer certificate` 是典型的“本地找不到签发者根/中间证书”
     错误，不是过期或主机名不匹配。
  2. **0.18.6 运行时内的 certifi 版本较旧 / GitHub 边缘节点证书链使用的根不在该 bundle 中**
     （或边缘节点下发了不完整中间链）。需要在用户机器上确认 `certifi` 版本与故障时的证书链。
  3. GitHub CDN/代理侧的瞬时链路异常（当前错误是 `MaxRetryError` 包裹的 SSL 错误；requests 对证书
     校验错误通常不自动重试，文案里的“Max retries exceeded”不能理解为已经重试多次）。
- **不能仅凭这段堆栈最终定案**：需要用户机器上的最小诊断（见 1.4），区分“系统证书库可过、certifi 不可过”
  还是“系统库同样不可过（拦截/断链）”。

> 安全边界：`update_v18` 已有 manifest Ed25519 签名 + artifact SHA256 校验；但**不能因此把 TLS 改成
> `verify=False`**。TLS 仍负责传输机密性/可用性与元数据完整性，且项目已有 `UPDATE_VERIFY_TLS` 明确红线。

### 1.4 建议方案

#### A. 立即处理（不改代码，针对该用户）

1. 让用户直接从浏览器打开 Release 页面下载 `XuanInstaller_V0.18.8.exe`（或更新的 0.18.9 完整安装包）
   覆盖安装；或让用户暂时关闭会做 HTTPS 扫描的代理/安全软件/加速器后重试更新。
2. 请用户在 `D:\Games\Xuan` 机器上运行只读诊断（把输出发回即可定位，不涉及账号数据）：

```powershell
& "D:\Games\Xuan\runtime\python.exe" -X utf8 -c @"
import ssl, certifi, requests, os
print('certifi', certifi.__version__, certifi.where())
print('system_ctx', ssl.create_default_context().cert_store_stats())
for host in ('https://xbjf-x.github.io/Xuan-s-UltilityAutoNaruto/updates/stable/win-x64/latest.json',
             'https://github.com/XBJF-X/Xuan-s-UltilityAutoNaruto/releases/download/v0.18.8/app-0.18.8-ca59aa6d470502bd8fdc41c8a635f802fa8f1ef4.zip'):
    for label, verify in (('certifi', True), ('system', ssl.create_default_context())):
        try:
            r = requests.head(host, verify=verify, timeout=10, allow_redirects=False)
            print(label, r.status_code, host.split('/')[2])
        except Exception as e:
            print(label, type(e).__name__, str(e)[:180], host.split('/')[2])
print('proxy_env', {k: ('set' if os.environ.get(k) else '') for k in
      ('HTTP_PROXY','HTTPS_PROXY','ALL_PROXY','REQUESTS_CA_BUNDLE','CURL_CA_BUNDLE')})
"@
```

> 若 `certifi` 失败、`system` 成功 → 支持“加系统信任兜底”；两者都失败 → 优先检查代理/VPN/安全软件/系统时钟/网络；
> 两者都成功 → 说明是当时瞬时链路/网络问题，重试或稍后再试。  
> 另外确认 Windows 系统时间是否正确（虽然本错误不是典型过期错误，仍应排除）。

#### B. 代码方案（推荐；复用/收敛现有 TLS 策略，不新增第二套规则）

1. **统一已验证 HTTPS 策略**：
   - 抽一个共享 helper（建议放在 `backend/runtime/`，或由 `update_service.UPDATE_VERIFY_TLS` 作为唯一
     策略来源并让 `update_v18` 复用；具体落点按项目分层评审确认），统一提供：
     - 默认：requests + certifi（保持现状）；
     - 仅在出现 `SSLError` 且为证书校验类错误时，**再试一次系统信任库**
       （`ssl.create_default_context()`；Windows 上会加载系统 ROOT/CA，开发机实测 `cert_store_stats`
       为 137 个 x509 / 134 个 CA，与 certifi 146 个不同源）；仍保持主机名校验、证书有效期校验；
     - 支持显式自定义 CA（环境变量/设置项，如 `XUAN_CA_BUNDLE`；优先级：显式配置 > 默认；不打印任何路径/凭据敏感信息）；
     - **永不**出现 `verify=False`；不因普通网络错误无限重试，只对证书校验失败做一次系统库降级；
     - 统一被 `update_service.py` 与 `update_v18/sources.py`、`update_v18/stager.py` 使用，
       消除两套 TLS 行为。
   - `update_v18` 的 manifest 请求与 artifact/installer 下载都走同一 helper。
2. **诊断与错误提示**：
   - 捕获 SSL 失败时记录：阶段（manifest/artifact/installer）、主机名、certifi 版本/路径、
     是否已尝试系统信任、系统证书库数量、是否检测到代理环境变量（只记布尔，不记含凭据的 URL）、
     以及原始 OpenSSL 错误摘要；
   - 对外提示改成可操作文案：区分“网络/证书校验失败（可能是代理、VPN、安全软件 HTTPS 扫描或系统根证书缺失）”
     与“HTTP/磁盘/哈希错误”，并保留“可从 Release 手动下载完整安装包”的提示；
   - 不泄露完整本地路径之外的敏感信息；日志脱敏沿用现有约定。
3. **测试补齐**：
   - 扩展 `verify_security_hardening.py` 的 TLS 扫描到 `update_v18`（并允许白名单内共享 helper/常量），
     钉住“不允许 `verify=False`、不允许裸 `requests` 绕过 helper”；
   - `verify_v18_update_engine.py` 增加：默认 certifi 失败→系统信任成功、两者都失败时保留原始错误
     与诊断字段、显式 CA bundle 生效、非证书类异常不触发系统重试、manifest 与 artifact 都走 helper；
   - 用 fake requests/SSL，不访问真实网络。

#### C. 多源/镜像（复用既有 manifest `urls` 机制）

- 现有 `manifest.py`/`stager.py` **已支持同一 artifact 多个 URL 顺序尝试**；需要做的是让
  `build/make_manifest.py` 接受主源 + 可选镜像 base URL（`--base-url` 可重复，或 `--mirror-base-url`），
  在签名 manifest 的 `urls` 中写入 `[GitHub, 镜像]`；release/promote workflow 同步部署镜像。
- 发布镜像后，**仍在 0.18.6 的旧客户端无需升级更新器**：它读取新 manifest → 拿到多个 URL →
  `stage_artifact` 会依次尝试；如果镜像可访问且证书通过，就能直接更新到新版本。这是让受影响旧版用户
  不手动安装的可选路径。
- 若短期没有自建源：可先只做 B（信任兜底+诊断+错误提示）；镜像作为独立决策。
- 风险/成本：镜像托管需域名/证书/存储/带宽；必须继续由签名 manifest 固定 SHA256，镜像只做传输，
  不能削弱验签/哈希校验。

### 1.5 可行性、工作量与风险

| 子项 | 工作量 | 风险/依赖 |
|---|---|---|
| 立即支持用户（手动安装包 + 诊断脚本） | 0.1 人日 | 需用户配合运行诊断；不涉及代码 |
| 共享 verified HTTPS + 系统信任兜底 + 诊断 | 0.5–1 人日（含测试） | 中：信任语义必须严格，不能退化成 `verify=False`；需 Windows 真机验证系统库可用；`update_service` 兼容别名需保持 |
| 多源 manifest/镜像 | 0.5–1 人日代码 + 托管运维 | 中：需镜像 host/证书/发布流水线；不解决所有网络拦截，仅增加可达路径 |
| 受影响旧版用户的最终触达 | 手动安装包（100% 可控）；或新 manifest 加镜像（依赖镜像可达） | 0.18.6 无法自动获得新代码，除非重发带镜像的签名 manifest |

### 1.6 待拍板事项（问题 1）

- **D1-A**：是否先给用户“手动安装包 + 诊断脚本”，还是等新版本？建议先手动恢复，同时做代码修复。
- **D1-B**：系统信任兜底是否默认开启？（建议开启：仅证书校验失败时一次重试，始终保持校验；支持 `XUAN_CA_BUNDLE` 显式 CA）。
- **D1-C**：是否同时建设 artifact 镜像/多源？若暂无自建源，先只做信任兜底+诊断。
- **D1-D**：是否在 `0.18.9` 发布前重签/补充 `0.18.8` 或 `0.18.9` 的 manifest 多源 URL，以覆盖仍卡在 0.18.6 的用户？（需要私钥签名流程/镜像就绪）

---

## 2. 问题 2：Android 14 `monkey` 不可用

### 2.1 现场

用户日志片段：

```
16:09 W /api/device/Config_2/game/start:
/system/bin/sh: monkey: inaccessible or not found
16:09 E API: POST /api/device/Config_2/game/start -> 500
```

用户判断使用 Android 14，`monkey` 命令不再受支持/不存在。

### 2.2 代码审查事实（影响范围比 `/game/start` 大）

**所有启动游戏的实现目前都依赖 `monkey`：**

| 位置 | 调用 | 影响 |
|---|---|---|
| `backend/api/device.py:666-698`（`_launch_game`，第 684 行） | `adb shell monkey -p com.tencent.KiHan -c android.intent.category.LAUNCHER 1` | `/api/device/{id}/game/start` 直接 500；`/launch-chain` 一键启动链失败 |
| `backend/core/legacy/Control/MiniTouch.py:1283-1284` → `self.adb.app_start(package_name)` | adbutils `AdbDevice.app_start` 当无 `activity` 时执行 `shell monkey -p ...`（已核对 adbutils 源码） | **调度器启动门禁** `game_ready_gate.py:156-162`（`hooks.app_start` → `Operationer.app_start` → `Device.app_start` → `ControlManager.app_start` → `MiniTouch.app_start`）；**恢复 L2「重启游戏」** `recovery_state.py:285-294` → `Operationer.app_restart`；`MeiRiFenXiang.py:64` / `RenFaTieDianZanFenXiang.py:48` 等 `app_start()` 任务 |
| `backend/core/legacy/Control/ADB.py:125-129` | `shell monkey ...` | 旧 `ADB` 控制类（当前未见运行期引用，属于遗留第三套实现；仍应一并收敛或明确废弃） |

**特别严重的第二层问题：控制层启动失败是“静默”的。**

- `MiniTouch.app_start()` 调用的 `self.adb.app_start()` 最终走 adbutils `AdbDevice.shell()`；已核对
  adbutils 源码：`shell()` **只返回输出，不检查 shell 退出码**；`ControlManager.app_start()` 在
  `MiniTouch.app_start()` 没有抛异常时直接 `return True`（`ControlManager.py:267-272`）。
- 因此 Android 14 缺少 `monkey` 时：
  - `Config_x` 的 `/game/start` 会明确 500（用户看到的现象）；
  - 但**启动门禁**仍会认为“已经发过启动请求”（`game_ready_gate.py:157-160` 只记一次警告/无异常），
    随后一直等前台画面直到门禁超时（典型 90s，具体以门禁常量为准）；
  - **恢复 L2 重启游戏**：`app_stop` 的 `am force-stop` 能成功，但 `app_start` 静默无效，恢复会失败；
  - 部分分享类任务调用 `app_start` 返回游戏时静默无效。
- 这解释了为什么“用户只看到 `/game/start` 500”，但实际 Android 14 上**自动启动/恢复也会有问题**，
  必须在本次一起修。
- `_serial_has_game()`（`device.py:647-663`）已用 `pm list packages` 验证安装，可复用；`app_stop` 使用
  `am force-stop`（`ADB`/adbutils 均如此），不受 `monkey` 缺失影响。

### 2.3 修复建议

**不要继续把 `monkey` 当主路径**：`monkey` 是调试/测试工具，并非稳定公开的启动 API；Android 14 某些
模拟器镜像/ROM 已无此命令（用户日志已直接证明）。改用 `cmd package resolve-activity` +
`am start` 的明确组件启动，保留 `monkey` 仅作为旧设备兜底。

#### 2.3.1 收敛为唯一的“启动应用”实现

当前有 3 套重复逻辑；建议抽出**一个共享 helper**（不新增平行机制，属于收敛）：

- 位置候选：`backend/runtime/app_launcher.py`（新共享纯逻辑模块，API 层与控制层都可用）或
  `backend/core/legacy/Control/` 下独立 helper；具体按分层测试规则选定；
- 输入：`serial`、`package`、可选 adb 命令构造器/执行器（便于测试）；
- 输出：`(ok: bool, message: str)`，并在内部记录实际使用的启动方式（`am start` / `monkey` 兜底）。

#### 2.3.2 启动算法（按顺序尝试，记录每次失败原因）

1. 复用 `_serial_has_game` 的包校验（也可把 `pm list packages com.tencent.KiHan` 移到共享 helper）：
   未安装/未检测到包时直接给出原有可操作提示。
2. **解析 launcher 组件**（关键，避免硬编码 Activity）：
   ```
   adb -s <serial> shell cmd package resolve-activity --brief \
       -a android.intent.action.MAIN -c android.intent.category.LAUNCHER -p com.tencent.KiHan
   ```
   - 解析输出中最后一行 `包名/Activity`（如 `com.tencent.KiHan/.MainActivity` 或全限定名）；
   - 不同 Android 版本可能先输出 `priority=...` 等行，只取包含 `/` 的组件行；
   - 若该命令不可用/解析失败，继续尝试 3（隐式 `am start`）和 4（`monkey`）。
   - 需要在 Android 12 与 Android 14 实机/镜像上验证输出格式（本机无设备，不能只靠推测）。
3. **显式组件启动**（首选）：
   ```
   adb -s <serial> shell am start -n <component>
   ```
   - 检查退出码，并检查 stdout/stderr 是否包含 `Error:`/`Exception`/`unable to resolve`；
   - 成功即返回；不要仅看退出码（部分 `am` 错误退出码仍为 0）。
4. **隐式启动兜底**：
   ```
   adb -s <serial> shell am start -a android.intent.action.MAIN \
       -c android.intent.category.LAUNCHER -p com.tencent.KiHan
   ```
   适合 resolver 不可用但系统能解析 launcher intent 的情况。
5. **旧设备兜底**：
   ```
   adb -s <serial> shell monkey -p com.tencent.KiHan \
       -c android.intent.category.LAUNCHER 1
   ```
   仅在前面 `am start` 均失败时尝试，并记录 WARNING（“已回退 monkey”）；
   Android 14 无 `monkey` 时这一步自然快速失败（返回 127/`not found`），不再作为主报错。
6. **错误信息**：汇总各步骤失败原因，至少能区分：
   - 包未安装/无 launcher（`am start` 输出无匹配 activity）；
   - `am start` 权限/组件问题；
   - 仅旧回退 `monkey` 缺失（不再只显示 `/system/bin/sh: monkey: ...` 让用户误以为只是命令问题）；
   - 可加可选验证：`am start` 成功后短轮询 `pidof com.tencent.KiHan`（1–3 秒内出现即可），
     用于 `/game/start` / 一键启动链返回更确定的成功；热路径（任务内 `app_start`）可不做长等待。
7. 所有入口统一改用 helper：
   - `backend/api/device.py::_launch_game`（`game/start` + `launch-chain`）；
   - `MiniTouch.app_start`（让 `ControlManager.app_start` 能感知失败；同时考虑 `Operationer.app_start` /
     `Device.app_start` 返回值语义，避免静默成功）；
   - `ADB.py::app_start`（若确认无运行期引用，可标注弃用并委托 helper，避免第三套行为）；
   - 检查 `BaseTask`/`game_ready_gate`/`recovery_state` 对 `app_start` 返回值的处理：失败时应有明确
     日志/门禁失败，不能“发过就算启动”。
8. 保留 `am force-stop` 的 `app_stop` 逻辑不变。

#### 2.3.3 为什么不用其它方式

- 不硬编码 `com.tencent.KiHan/.xxxActivity`：游戏更新可能换 Activity，动态 resolver 更稳；
- 不引入 `uiautomator2`/ADB 以外的启动依赖：不必要，`am start` 是系统自带 shell 命令；
- 不直接 `input tap` 桌面图标：受分辨率/布局/锁屏影响，不可靠。

### 2.4 测试与验证计划

- 更新 `test_scene/verify_thumbnail_api.py`（当前第 304 行断言 `self.assertIn("monkey", cmd)`）：
  - 正常路径断言先走 resolver + `am start -n`，不出现 `monkey`；
  - Android 14 场景（resolver 有结果、`monkey` not found）成功；
  - resolver 失败 → 隐式 `am start` 成功/失败；
  - `am start` 全失败 → `monkey` 兜底成功；`monkey` 也不可用时返回明确错误；
  - `am start` 退出码 0 但输出含 `Error:` 时按失败处理；
  - 假 subprocess，不碰真实设备。
- 新增/补充：
  - 共享 helper 单元测试（输出解析、退出码/`Error:` 判断、兜底顺序、错误信息）；
  - `MiniTouch.app_start` 调用共享 helper（可用注入 fake runner，避免真实 adb）；
  - `game_ready_gate` 在 `app_start` 失败时不会误以为“已拉起”（至少日志/状态断言）；
  - 既有 `verify_recovery_state_machine.py`、`verify_share_app_close.py`、`verify_game_ready_gate.py` 保持通过。
- **必须用 Android 14 真机/模拟器验证**（用户环境）：`/game/start`、一键启动、调度器启动门禁
  （游戏未在前台时）、恢复 L2 重启游戏；并回归 Android 12 设备。本机没有真实 Android 14 设备，
  这是实施前需要你确认可提供的验证条件。

### 2.5 可行性与工作量

| 子项 | 工作量 | 风险 |
|---|---|---|
| 共享启动 helper（resolver + am start + 兜底 + 错误汇总） | 0.5 人日 | 低；需 Android 12/14 输出验证 |
| 接入 API、MiniTouch/ControlManager、ADB 遗留、门禁/恢复返回值 | 0.2–0.3 人日 | 中低；不改变点击热路径 |
| 测试更新/新增 | 0.2–0.3 人日 | 低（fake 为主） |
| Android 14 真机验证 | 0.2–0.5 人日 | 依赖设备/用户配合 |

**总计约 0.8–1.2 人日**；无新依赖、无打包变更（app 层代码，可 app-only 更新），风险低–中。

### 2.6 待拍板事项（问题 2）

- **D2-A**：是否采用“`resolve-activity` → `am start -n` → 隐式 `am start` → `monkey` 兜底”的顺序？（推荐）
- **D2-B**：切换主路径后是否允许 `monkey` 兜底保留？（推荐保留并打 WARNING 日志，便于旧设备兼容）
- **D2-C**：`MiniTouch.app_start` / `ControlManager.app_start` 失败改为返回 False/抛异常（让门禁与恢复
  明确失败），还是仅记录日志并保持原签名？建议至少让上层能感知失败（返回 bool/异常按现有调用方约束统一）。
- **D2-D**：是否能提供 Android 14 测试环境（用户同款镜像最好）做最终验证？

---

## 3. 问题 3：UI 过大 / 卡片大小选择 / 日志折叠

### 3.1 现状与问题定位

| 事实 | 代码位置 |
|---|---|
| 全局 UI 额外缩放固定 1.25（环境变量可覆盖 1.0–2.0），所有尺寸走 `px()` | `ui/resources/theme.py:26-36` |
| 窗口默认由 `ui.main --size` 决定为 **1380×860**，之后直接 `window.resize(width,height)`，没有按屏幕可用区域夹取 | `ui/main.py:33,146-152` |
| `MainWindow` 构造时先 `resize(px(1120), px(560))`，最小尺寸 `px(800)×px(520)`；无保存/恢复窗口几何 | `ui/app.py:292-294` |
| Qt 已开启高 DPI PassThrough（系统缩放 125%/150% 会缩小逻辑分辨率），但 `SCALE=1.25` 又额外放大一层 | `ui/main.py:126-128`、`theme.py:30` |
| 卡片 `CARD_W=px(240)`、`COVER_H=px(135)`、`CARD_H=COVER_H+px(34)`（1.25 下约 300×212）；delegate/尺寸/网格全部依赖模块级常量 | `ui/widgets/cards.py:26-29,207-338`、`card_view.py:101-113,157-182` |
| 日志面板放在垂直 QSplitter 中，`setChildrenCollapsible(False)`，`log_panel.setMinimumHeight(px(150))`，初始 `[px(560), px(270)]` | `ui/app.py:419-427` |
| 日志头已包含标题/级别/搜索/自动滚动/清空，但**没有折叠入口**；详情页日志也复用 `LogView` | `ui/widgets/log_view.py:450-515` |
| 卡片墙运行中卡片会拉实时缩略图（HTTP 轮询 + WS 视频订阅）；如果增加“小（无预览）”，必须同步停掉这些请求 | `ui/app.py:1957-1997`、`ui/api/thumbs.py` |

**为什么用户觉得大/溢出**：

1. 在 1366×768 或 1920×1080@125%/150% 的 Windows 缩放下，逻辑可用区域可能只有约 1280×680 或 1536×824；
   默认 1380×860 逻辑窗口会超出屏幕/被裁切；最小尺寸 1000×650 也接近甚至超过小屏高度。
2. `SCALE=1.25` 是在系统 DPI 之上再放大，卡片约 300×211；在逻辑 1280 宽屏幕上只能放 2 列左右，
   显得“卡片很大、界面很挤”。
3. 日志面板固定最小 150px 且不能折叠；占用卡片区高度。

### 3.2 方案 3.1：启动时按屏幕尺寸 + 缩放自适应窗口

#### 设计原则

- 用 Qt 的**逻辑像素**做布局：`QScreen.availableGeometry()` 已经体现 Windows 缩放（DPR 越高，逻辑可用尺寸越小）；
  `devicePixelRatio()` 用于诊断/物理像素换算与清晰度，不再重复乘一次，否则会双重缩放。
- 首次启动/未保存几何时：自动计算目标窗口大小并居中，保证完整可见；用户手动调整/最大化后记住，下次恢复时
  再按当前屏幕夹取（防止换显示器后窗口跑出屏幕）。
- `--size`、`--screenshot`、`--demo` 等显式参数与测试保持确定性，不受自动几何/保存状态影响。
- 多显示器：优先当前光标所在屏（`QGuiApplication.screenAt(QCursor.pos())`）或主屏，回退 `primaryScreen()`；
  恢复位置时验证与任一屏幕可用区域有足够交集，否则回到自动居中。

#### 建议公式（首版）

```text
avail = screen.availableGeometry()          # 逻辑像素，已含系统缩放
target_w = min(1380, max(900, int(avail.width() * 0.90)))
target_h = min(860,  max(560, int(avail.height() * 0.86)))
# 小屏下限不能超过可用区域；必要时降低 min size 到 avail 的 90%
min_w = min(px(800), max(640, avail.width() - 40))
min_h = min(px(520), max(420, avail.height() - 60))
```

示例（均为大致值，`availableGeometry` 会扣除任务栏）：

| 物理屏幕 / Windows 缩放 | 逻辑可用区域（约） | 采用窗口（约） | 备注 |
|---|---|---|---|
| 1920×1080 @100% | 1920×1040 | 1380×860（原默认） | 不缩 |
| 1920×1080 @125% | 1536×824 | 1382×708 | 高度不再溢出 |
| 1920×1080 @150% | 1280×680 | 1152×585 | 需配合中/小卡片或自动 UI 缩放 |
| 1366×768 @100% | 1366×728 | 1229×626 | 完整显示 |
| 2560×1440 @100% | 2560×1400 | 1380×860 | 仍用默认上限，不盲目拉满 |

同时把初始 `split` 日志高度按窗口高度上限夹取（例如 `min(px(270), 32% * 可用内容高度)`），避免小窗口下日志占掉
过多卡片区；日志可折叠后，用户可自行调整。

#### 可选增强：动态 UI 缩放（解决“UI 界面过大”的关键）

仅夹窗口大小不能改变字体/控件本身仍按 1.25 放大的问题。建议增加启动时自动选择 `SCALE`（可覆盖）：

```text
逻辑可用 min(w,h) 对应档位（示例，可按视觉调参）：
>= 1600×900  → 1.25（保持现状）
>= 1440×810  → 1.10
>= 1280×720  → 1.00
<  1280×720  → 0.90
```

- **环境变量 `XUAN_UI_SCALE` > 自动档位**：用户可强制覆盖；
- 实施注意：`theme.SCALE` 和 `cards.CARD_W/H` 等在模块导入时求值，当前 `ui.main` 先 import `ui.app`
  再取屏幕；需要调整启动顺序（先创建 `QApplication`/读屏幕 → 配置 `theme` → 再导入 `ui.app`/widgets），
  或把关键尺寸改为运行时按当前 `SCALE` 计算。此改动会影响所有 `px()` 常量和部分测试（测试不传环境时
  仍应保持默认 1.25，或通过测试环境固定档位），风险中等，建议作为独立阶段。
- **可选折中**：先只做窗口夹取 + 卡片三档 + 日志折叠，把“UI 自动缩放”作为后续增强；若用户主要抱怨是
  “卡片/窗口太大”，三档卡片 + 窗口自适应通常已明显缓解。

#### 持久化

- 建议复用现有 UI 偏好机制：`theme_manager` 已使用 `QStandardPaths.AppConfigLocation/ui_theme.json`
  + `XUAN_UI_PREFS_FILE` 测试覆盖（`ui/resources/theme_manager.py:47-88`）；扩展为通用偏好读写
  （读-改-写保留已有字段）或使用同目录新 JSON，不加数据库/后端配置。
- 保存：窗口 `x/y/w/h` 或 `saveGeometry()`、`maximized`、卡片档位、日志折叠状态与上次展开高度；
  读取失败/版本变化回退默认；窗口不可见时使用自动居中。
- 注意：测试、`--screenshot`、`--size` 不读写持久化，避免污染。

### 3.3 方案 3.2：卡片大/中/小三档

#### 3.3.1 档位定义（建议）

| 档位 | 预览 | 内容 | 建议尺寸（基准 px，1.25 下约） | 设计说明 |
|---|---|---|---|---|
| **大** | 有封面 | 当前内容：封面 + 状态角标 + 任务名（封面下沿）+ 失败标签 + 用户名/预设进度 | 基准 `240×169`（1.25 下约 `300×212`，现状） | 保持现有默认，老用户无变化 |
| **中** | 有封面 | 与大档相同，整体等比缩放 | 推荐线性 **0.75**：基准 `180×127`（1.25 下约 `225×159`）；若按字面“缩小 1/2”线性 0.5 则基准 `120×85`（1.25 下约 `150×106`） | 缩放字体/角标/内边距/圆角，保持 16:9 封面 |
| **小** | **无封面** | 状态角标/色点 + 用户名 + 正在执行任务（或空闲/未启动/错误）+ 失败标签 + 预设进度/任务数（可选） | 建议紧凑卡片约 `200×60`（1.25 下 `250×75`） | 不放封面/任务名条；用两行紧凑排版；双击/右键/悬浮提示不变 |

> **“中=等比例缩小 1/2”需要明确**：字面上若把宽高都缩为 0.5 线性，1.25 倍率下卡片仅约 150×106，
> 用户名 15px×1.25×0.5≈9.4px、角标约 7.5px，可读性会明显下降。建议二选一：
> - **推荐**：中档 = 线性 ×0.75（面积约 56%，可读性与密度平衡）；
> - 或按“面积缩小一半”理解为 ×0.707（正方形面积一半）；
> - 若坚持 ×0.5 线性，建议中档同时隐藏次要信息（如只留用户名+角标），并接受更小字号。
> 这是本报告最需要你拍板的 UI 细节（D3-A）。

#### 3.3.2 内容与交互

- 三档都保留：点击选中、双击进详情、右键菜单、多选、悬浮 tooltip；`CardModel`/`CardData` 不变。
- 小档内容建议：
  - 左侧状态色点/紧凑角标（保留现有 `badge_for` 语义：未启动/执行中/空闲/错误/启动中/停止中）；
  - 第一行用户名（粗体、省略号）；右侧失败标签（如有）；
  - 第二行：正在执行任务名；无任务时显示 `空闲`/`未启动`/预设 `共 N 个任务` 或进度 `a/b`；
  - 不绘制封面/首字渐变/任务名 overlay；保留状态颜色边框/背景；
  - 预设进度细条可选保留（小档空间紧张，可只显示文本进度）。
- 大中档继续沿用现有 `draw_card` 的视觉和 `badge_for`/失败标签/预设进度逻辑，避免功能回退。

#### 3.3.3 选择器位置与状态

- **推荐位置**：首页 `body` 顶部现有 `head` 行（`ModeTabs` 在左、`新建账号配置` 在右，`ui/app.py:386-398`）
  的右侧、`新建` 按钮左边，放一个三段式选择器「大 | 中 | 小」；它就在卡片墙上方右角，不新增纵向高度，
  也不会像在 `QListView` 内叠加子控件那样影响滚动/命中/内存（当前卡片墙是纯 delegate 自绘）。
- 若你坚持“严格贴在卡片容器右上角内部”：可把卡片墙包一层 `home_panel`，在其顶部叠加/布局选择器；
  代价是多一行或 overlay 管理，收益有限，且会改变现有 `split` 直接子控件的测试假设。
- 使用 `QButtonGroup`（exclusive，checkable）+ 现有 `chip`/紧凑按钮样式；不需要新图标，不引入 Unicode 符号。
- 记忆：全局记住上次档位（账号/预设共用或按 tab 分开，建议共用），默认 **大**；如希望小屏默认中档，可另议
  （见 D3-C）。

#### 3.3.4 实现结构（保持 delegate 与内存优势）

不要退回每卡 QWidget（历史实测每卡 QWidget 会增加约 100MB 工作集，`cards.py` 文件头说明）。
建议：

1. 在 `cards.py` 定义 `CardMetrics`/`CardSizeSpec`（width, height, cover_h, pad, factor 等）与
   `card_metrics(mode)`；保留模块级 `CARD_W/CARD_H/COVER_H` 作为“大档”兼容常量，现有测试
   （`verify_home_cards.py`、`verify_preset_ui.py`、`verify_qt_widgets_smoke.py`）继续成立。
2. `draw_card(painter, rect, data, mode="large")`（默认参数保持旧调用兼容）：
   - 大/中：使用 metrics 计算所有尺寸/字体/圆角（不建议简单对整个 painter 做 `scale` 后仍用硬编码字体，
     否则边框/文字清晰度与对齐难控；中档可先用“按比例缩放 metrics + 字体”并在截图评审）；
   - 小：独立紧凑布局分支（不画 cover，不加载 cover）。
3. `CardDelegate` 持有/读取当前 mode（由 `CardView` 注入），`sizeHint`/`paint` 用当前 metrics。
4. `CardView` 增加 `set_size_mode(mode)`：
   - 更新 mode、`_update_grid()`（用当前 card W/H + gap 重新算列数）、`doItemsLayout()`/刷新 delegate；
     `setUniformItemSizes(True)` 仍可用；
   - 保持选中 id 与滚动位置合理（至少不丢选中）；
   - 切换档位时触发 `size_mode_changed` 信号/回调，供 MainWindow 持久化与刷新预览订阅。
5. `MainWindow` 接选择器、保存/加载偏好；`_refresh_thumbs()` 与 `_video_wanted()` 增加“小档不拉卡片预览”：
   - 小档时卡片墙既不 HTTP 轮询缩略图，也不订阅 WS 视频帧；详情页仍按 15fps 正常看实时画面；
   - 切回大/中档时立即调用 `_refresh_thumbs()` / `_sync_video_subs()` 恢复。
6. 工具栏/测试：`verify_qt_widgets_smoke.test_columns_follow_viewport_width` 等在大档默认下保持；新增
   三档尺寸、切换后列数/选中保留/点击命中、小档不发缩略图请求、偏好持久化测试。

#### 3.3.5 动画

- **日志折叠**：高度动画自然、收益高，推荐实现（见 3.4）。
- **卡片档位切换**：`QListView` 没有内建布局过渡动画；不建议为每张卡做自定义几何动画（实现复杂、重排时
  开销/闪烁风险高）。推荐方案：
  - 首选：直接切换（最稳、最快）；
  - 若需要动画：切换瞬间对卡片视图做约 120–160ms 的淡入/淡出（`QGraphicsOpacityEffect` +
    `QPropertyAnimation`，结束后移除 effect，避免长期离屏渲染开销），或仅对“小↔中↔大”切换做一次短淡出；
    需在低配机/6+ 卡片下测试内存与帧率，不达标就回退为无动画。
- 窗口启动自适应不需要动画（避免启动闪烁）。

### 3.4 方案 3.3：主程序日志折叠/恢复 + 动画

#### 现状约束

- `log_panel` 在 `self.split`（垂直 QSplitter）中，`setChildrenCollapsible(False)`，`log_panel` 最小高度
  `px(150)`，默认 `setSizes([px(560), px(270)])`（`ui/app.py:411-427`）。
- 日志头由 `LogView` 绘制（标题 + 级别 + 搜索 + 自动滚动 + 清空；`log_view.py:460-515`）；
  新增按钮放在这一行最右侧（“右上角”），不需要另外加整行标题。
- 详情页也复用 `LogView`，但用户要求的是“主程序日志容器”；建议 `LogView(..., collapsible=False)` 默认关闭，
  仅首页 `main_logs` 传 `collapsible=True`（后续如需可给详情页日志也打开，一处开关复用）。

#### 交互设计

- 展开态：头部最右侧新增一个图标按钮（复用现有 SVG `ExpandMoreOutlined` / `ExpandLessOutlined`，
  避免 Unicode 字形回退问题），tooltip「折叠日志」；过滤/搜索/自动滚动/清空保持现状可用。
- 点击折叠：
  - 保存当前展开高度（供恢复）；
  - 隐藏日志列表/空态，并隐藏过滤/搜索/自动滚动/清空/额外开关（可选：只保留左侧标题“主程序日志”+右侧展开按钮，
    让条更干净；也可以保留全部控件只隐藏列表——建议保留标题+按钮，隐藏其它控件，节省宽度/视觉更简洁）；
  - `split` 中日志面板收缩到头部高度（约 30–44px），卡片区自动获得剩余高度；
  - 动画：约 180–220ms 高度过渡（`QVariantAnimation` 驱动 `split.setSizes`，或对面板
    `maximumHeight` 做 `QPropertyAnimation`；推荐前者，避免 QSplitter 最小高度/布局细节问题）。
- 点击恢复：
  - 还原折叠前高度（必要时按当前窗口高度限制上限）；若折叠期间窗口被缩小，恢复高度自动 clamp；
  - 展开后若“自动滚动”开启，滚动到底部；
  - 动画期间允许快速连点：停止上一个动画、从当前高度继续，目标状态以最后一次点击为准。
- 折叠期间仍正常接收日志到 `LogModel`（只是不显示，不丢日志）；展开时可见最新末尾；
- 不改变 `split` 直接子项结构（仍 `[home, log_panel]`），保留 `window.split`/`window.main_logs`
  属性以兼容既有测试；新增 `window.log_panel` 引用方便调用。
- 持久化：记住 `log_collapsed` 与 `last_log_height`；下次启动若为折叠态，直接以折叠态创建（不播放动画），
  否则恢复上次高度；默认展开（当前行为）。

#### 技术要点

- 折叠时需临时降低 `log_panel` 的 `minimumHeight`（当前 px(150) 阻止收缩）并设置最大高度为头部高度，
  阻止用户通过拖 splitter 手柄把折叠态拉大；展开时恢复最小高度 `px(150)`、清除最大高度。
- 如果使用 `split.setSizes` 动画，需确保 `childrenCollapsible(False)` 下目标尺寸 ≥ 面板最小高度；
  可动态设置最小高度，或使用 `setChildrenCollapsible(True)` + 自定义高度限制（更推荐显式 min/max 控制）。
- 动画只在显式点击时播放；启动恢复/窗口 resize 不播；`--screenshot` 测试可控。
- 鼠标事件：按钮放入现有 `bar` 末尾，点击不传播到折叠区域；图标复用 `icons.icon("ExpandMoreOutlined", ...)` /
  `ExpandLessOutlined`；切换 tooltip。

#### 测试

- 新增：展开↔折叠切换后 `split.sizes()` 高度、列表隐藏、标题/折叠按钮可见、再次展开恢复高度、
  折叠时追加日志后展开仍在、快速连点、窗口缩小后恢复 clamp、偏好持久化（临时 `XUAN_UI_PREFS_FILE`）。
- 既有：`verify_qt_widgets_smoke.test_main_splitter_and_detail_height_resize_keep_log_bottom`
  （依赖 `split.sizes()` 和 `main_logs.follow_btn` 展开态，应保持通过）；`verify_log_fold_and_debug_confirm.py`
  （默认 `LogView` 无折叠参数，行为不变）；截图评审折叠/展开两态。
- 动画在 offscreen 测试可用 `QTest.qWait` 等待完成；或把动画时长参数化/在测试设 0，避免脆弱。

### 3.5 UI 改动可行性与工作量

| 子项 | 改动文件 | 工作量（AI 协作） | 风险/依赖 |
|---|---|---|---|
| 启动窗口自适应（屏幕/DPI/多屏/夹取/居中） | `ui/main.py`、`ui/app.py`、偏好存储 | 0.5–1 人日 | 低–中；需处理 `--size`/测试既定尺寸、启动导入顺序 |
| 动态 UI 缩放（可选） | `ui/main.py`/启动引导、`theme.py`、偏好、测试 | 0.5–1 人日 | 中；`SCALE`/`CARD_*` 导入期常量与测试需改造；建议独立阶段 |
| 卡片三档（大/中/小 + 选择器 + 网格 + 预览停用 + 持久化） | `ui/widgets/cards.py`、`card_view.py`、`ui/app.py`、偏好、测试 | 2–3 人日 | 中；delegate 布局/字号缩放、小档信息取舍、视觉评审、性能（保持 delegate） |
| 日志折叠 + 动画 + 状态保存 | `ui/widgets/log_view.py`、`ui/app.py`、偏好、测试 | 0.5–1 人日 | 低–中；QSplitter 最小/最大高度与动画状态机 |
| 回归与截图评审 | `verify_qt_widgets_smoke`、`verify_home_cards`、`verify_preset_ui`、新增 UI 测试 | 0.5–1 人日 | 低；需补大/中/小、折叠/展开、不同窗口尺寸截图 |

**建议分阶段**：

- **阶段 U1（1.5–2 人日）**：窗口自适应 + 日志折叠/动画 + 偏好扩展。低风险，立即缓解“窗口超出屏幕、日志占满”；
- **阶段 U2（2–3 人日）**：卡片三档 + 选择器 + 缩略图/视频停用 + 持久化；含三档视觉截图评审；
- **阶段 U3（可选 0.5–1 人日）**：自动 UI 缩放与卡片切换淡入动画（先验证效果，不达标不做动画）。

### 3.6 待拍板事项（问题 3）

- **D3-A 中档比例**：线性 ×0.75（推荐）/ 面积一半 ×0.707 / 字面 ×0.5？  
- **D3-B 小档形态**：紧凑卡片（推荐，约 `200×60` 基准，2 行信息）还是全宽紧凑列表行？小档是否保留预设进度文本？
- **D3-C 默认档位**：默认大（推荐，兼容现状）；是否在小屏/首次启动自动默认中档？
- **D3-D 选择器位置**：首页顶部现有行右侧（推荐，不改布局高度）还是卡片容器内 overlay/独立行？
- **D3-E 窗口与 UI 缩放**：只做窗口自适应，还是同时做启动自动 UI 缩放（1.0–1.25 档位，可用 `XUAN_UI_SCALE` 覆盖）？
- **D3-F 日志折叠形态**：折叠为“标题 + 展开按钮”细条（推荐）还是保留全部过滤控件只隐藏列表？是否默认展开、是否记住折叠状态？
- **D3-G 卡片切换动画**：可接受“短淡入淡出”或不做重排动画（推荐不做复杂重排动画）？

---

## 4. 实施/发布路线建议（待你决定）

1. **先修问题 2（Android 14 启动）**：影响功能可用性且改动集中；先补测试与 helper，Android 14 真机验证后提交；
2. **并行处理问题 1**：
   - 立刻给受影响用户可执行的手动安装/诊断路径；
   - 代码补共享 TLS 校验+系统信任兜底+诊断+测试；是否做镜像/重签 manifest 按 §5 决定；
3. **再做问题 3**：按 U1/U2/U3 分阶段提交与截图评审；
4. **版本/发布**：三个修复都属于 app 层代码，可在下一补丁版本（如 `0.18.9`）统一发布；
   - 注意仍在 `0.18.6` 且下载失败的旧用户：新版本代码无法自行修好“下载不到”的问题，
     需要手动安装包；若做镜像并更新签名 manifest，可帮助旧版自动更新；
   - 发布时继续遵循 `release.yml` → 真实验收 → `promote-release.yml` 流程，不能跳过整包/验收要求。

**本轮仅审查与文档，未修改代码/测试/配置；未提交 git，未触发构建或发布。**
