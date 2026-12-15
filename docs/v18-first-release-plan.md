# V18 第一版发布方案（一次性重构 + GitHub Pages Manifest）

> 状态：V18 第一版发布执行方案  
> 决策：不使用 Gitee；manifest 托管在 GitHub Pages；V18 发布即允许 V17 升级；同根目录升级；旧截图/database 不保留；V18 第一版一次性完成重构。  
> 关联：
> - [V18 发布与更新体系重构方案](v18-update-and-release-refactor-plan.md)
> - [V18 旧配置迁移与旧文件清理方案](v18-legacy-config-migration.md)
> - [V18 开发、分支与发布流程](v18-development-release-workflow.md)

---

## 1. 发布总览

V18 第一版不是“再迭代一版 V17”，而是一次性完成以下重构：

```text
1. 新安装布局：app / runtime / deps / assets / data / state / cache
2. V17 配置迁移：config + setting.ini
3. 旧程序文件清理：只允许旧 Xuan 安装根内部
4. 签名 manifest：GitHub Pages 托管
5. 分层制品：app / deps / assets / installer
6. launcher 事务应用：后端只暂存，launcher 应用/回滚
7. GitHub-only 发布链路：artifact 在 GitHub Release，manifest 在 Pages
8. V17 升级入口：latest 上保留 installer-bearing Release
```

第一版发布目标：

```text
V18 全新安装可正常启动
V17 安装可原地升级，配置不丢
V18 客户端可通过 GitHub Pages manifest 更新
后续 V18 app-only 更新不抢占 V17 的 latest 升级入口
```

本文用 `v18.0.0` 作为 V18 第一版示例 tag；如果项目决定继续用 `0.x` 语义，可替换为 `0.19.0`，但 manifest/tag/asset 名称必须保持全局一致。

---

## 2. 发布前必须完成的重构

以下工作全部属于 V18 第一版范围，不做“先发布、以后再补”。

### 2.1 路径与数据迁移

已落地：

```text
backend/runtime/app_paths.py        安装/数据/state/cache/assets 路径
backend/runtime/legacy_migration.py  V17 config + setting.ini 迁移
backend/runtime/legacy_cleanup.py    旧文件 allowlist 清理
launcher.py                         首次迁移 + 后端就绪后清理接线
```

目标布局：

```text
Xuan/
  Xuan.exe
  _internal/
  runtime/
  app/versions/app-18.0.0/
  deps/versions/deps-cp312-win_amd64-<hash>/
  assets/versions/assets-<hash>/
  data/
    config/Config_*.json
    setting.ini
    database.db
    log/
    screenshots/
  state/install.json
  cache/
```

关键行为：

- V17 `config/Config_*.json` 迁移到 `data/config/`；
- V17 `setting.ini` 合并到 `data/setting.ini`；
- V17 用户截图、日志、旧 database 不迁移；
- 旧 `src/database.db` 直接丢弃，V18 database 永远覆盖；
- 迁移备份放 `data/migration/v17/`；
- 迁移失败不清理旧文件；
- 旧文件清理只允许发生旧 Xuan 安装根内，使用 allowlist。

### 2.2 更新引擎

已落地：

```text
backend/services/update_v18/manifest.py   schema / 验签 / 更新计划
backend/services/update_v18/sources.py    GitHub Pages / 自建静态源
backend/services/update_v18/stager.py     下载 / SHA256 / 安全解压
backend/services/update_v18/state.py      state/update.json 事务状态
backend/services/update_v18/service.py    检查 / 暂存 / 应用请求
backend/api/update_v18.py                 /api/update/*
launcher.py                               轮询 state/update.json 应用/回滚
ui/dialogs/update_v18.py                  V18 更新弹窗
```

核心：

- backend 只下载、验签、校验、暂存到 `cache/staging/<txn>/`；
- 不覆盖运行中的安装文件；
- launcher 停止进程后应用；
- 使用 `app/versions/...` 与 `deps/...` 指针；
- 启动健康检查失败自动回退；
- 更新状态只存在 `state/update.json`。

### 2.3 Manifest

manifest 固定托管在 GitHub Pages，不依赖 Release API 或 Branch API。

建议最终 URL：

```text
https://xbjf-x.github.io/Xuan-s-UltilityAutoNaruto/updates/stable/win-x64/latest.json
```

manifest 内容示例：

```json
{
  "payload": {
    "schema": 1,
    "channel": "stable",
    "release": {
      "version": "18.0.0",
      "commit": "a1b2c3d",
      "published_at": "2026-12-14T12:00:00+08:00",
      "min_launcher": "18.0.0",
      "min_runtime": "cp312-win-x64-2026.12"
    },
    "artifacts": {
      "app": {
        "id": "app-18.0.0-a1b2c3d",
        "sha256": "...",
        "size": 1234567,
        "urls": [
          "https://github.com/XBJF-X/Xuan-s-UltilityAutoNaruto/releases/download/v18.0.0/app-18.0.0-a1b2c3d.zip"
        ]
      },
      "deps": {
        "id": "deps-cp312-win_amd64-<lockhash>",
        "sha256": "...",
        "urls": ["..."]
      },
      "assets": {
        "id": "assets-<hash>",
        "sha256": "...",
        "urls": ["..."]
      }
    },
    "installer": {
      "version": "18.0.0",
      "sha256": "...",
      "urls": [
        "https://github.com/XBJF-X/Xuan-s-UltilityAutoNaruto/releases/download/v18.0.0/XuanInstaller_V18.0.0.exe"
      ]
    },
    "rollout": {
      "percent": 100,
      "blocked_versions": []
    }
  },
  "signature": "base64...",
  "key_id": "release-2026"
}
```

要求：

- manifest 固定 URL；
- Ed25519 验签；
- artifact SHA256 校验；
- 客户端不调用 GitHub branches API；
- 客户端不读 `releases/latest`。

### 2.4 依赖更新

- `backend/requirements.lock` 记录精确版本 + sha256 + ABI；
- CI 构建 `deps-cp312-win_amd64-<hash>`；
- V18 客户端只切换 deps 指针，不在用户机器 pip install；
- PySide6 / Python / Qt / 原生库不通过 deps pack 更新，走 runtime/installer；
- app 与 deps 成对更新、成对回滚。

### 2.5 发布工程

已落地/修改：

```text
build/build_release.py       V18 runtime/app/deps/assets/data/state 布局
build/installer.iss          V18 安装/升级/卸载与 data/state 保护
build/make_manifest.py       分层 zip + Ed25519 manifest 签名
build/launcher.spec          bootstrap 不再内嵌完整 runtime
.github/workflows/release.yml    构建 → 签名 → GitHub Release（prerelease/draft）
.github/workflows/promote-release.yml 验签校验 → Pages stable → 正式/latest
```

本地构建顺序：

```text
1. build_release.py runtime launcher assemble
2. 用私钥导出公钥，写入 build/release/data/manifest_public_key.txt
3. build_release.py inno
4. make_manifest.py --installer ... --private-key ... --key-id ... --min-launcher ...
```

签名公钥由安装包携带到 `data/manifest_public_key.txt`，后端验签时读取；
私钥只存在离线环境或 GitHub Actions Secret。

构建产物：

```text
XuanInstaller_V18.0.0.exe
app-18.0.0-<sha>.zip
deps-cp312-win_amd64-<lockhash>.zip
assets-<hash>.zip
latest.json
latest.json.sig（如果用分离签名）
```

### 2.6 删除 V17 旧链路

V18 第一版发布前删除/停用：

```text
MIN_RELEASE_TAG
version.json
_build_info.py
.update_tmp/
.update_backup/
update_packages/
log/restart_request.json
log/pending_update/
旧 branch zip 更新器
旧 Gitee 更新适配器
旧更新 API / UI 分支选择
```

---

## 3. GitHub Pages 方案

### 3.1 为什么 Pages 合适

- 静态 HTTPS，不需要 GitHub API；
- 固定 URL；
- 可以直接用 GitHub Actions 部署静态产物，不需要维护 `gh-pages` 分支；
- manifest 只是普通 JSON，交给 Pages 托管即可；
- artifact 仍可放在 GitHub Release，不需要把几十 MB 文件塞进 Pages。

### 3.2 Pages 配置

在 GitHub 仓库：

```text
Settings → Pages → Build and deployment
Source: GitHub Actions
```

工作流需要：

```yaml
permissions:
  contents: read
  pages: write
  id-token: write

environment:
  name: github-pages
  url: ${{ steps.deployment.outputs.page_url }}
```

部署步骤：

```text
actions/upload-pages-artifact
actions/deploy-pages
```

Pages 产物目录只放 manifest/元数据，例如：

```text
pages-artifact/
  updates/
    stable/
      win-x64/
        latest.json
    beta/
      win-x64/
        latest.json
```

不要放 app/deps/installer 大文件；那些放 Release 或自建对象存储。

### 3.3 GitHub Pages 的前置条件

- 仓库需要允许 Pages；
- 公共仓库可直接使用；私有仓库取决于 GitHub 计划；
- 如果 Pages 不可用，V18 第一版暂时使用固定 Release asset 作为 manifest 兜底，后续再切自建静态源；
- Pages 国内访问可能较慢，后续自建服务器作为第一源、GitHub Pages 作为镜像。

### 3.4 Pages 缓存

GitHub Pages 是 CDN，静态文件可能有缓存。客户端请求可用：

```text
latest.json?ts=<unix>
```

并设置合理的请求超时/重试；manifest 签名和版本号仍保证正确性。  
如果发现 Pages 缓存影响更新检测，切换自建源/对象存储，或在下一版本改为带版本号的 manifest 路径。

---

## 4. 签名与密钥

### 4.1 密钥

生成 Ed25519 密钥：

```text
公钥：写入 launcher.py / Xuan.exe 启动器
私钥：离线保存，绝不提交、绝不打进安装包
```

如果使用 GitHub Actions 签名：

- 私钥放 GitHub Actions Secret，例如 `MANIFEST_ED25519_PRIVATE_KEY`；
- 可选：使用受保护的 `release` environment 做构建审批（本仓库当前未开启）；
- Actions 日志绝不打印私钥；
- 支持 `key_id`，便于轮换。

如果不想把私钥放 CI：

- CI 只构建 artifact；
- 在本地用离线私钥执行 `build/make_manifest.py` 的签名流程；
- 再把签名后的 manifest 交给 Pages 部署/提交。

推荐第一版采用“CI 构建 + 本地离线签名 + Pages 部署”，减少私钥暴露面。

### 4.2 验签

V18 launcher：

1. 请求 Pages manifest；
2. 用内置公钥验证签名；
3. 校验 schema、版本、URL、SHA256；
4. 不通过就完全停止更新。

---

## 5. Release 资产命名

固定格式：

```text
XuanInstaller_V18.0.0.exe
app-18.0.0-a1b2c3d.zip
deps-cp312-win_amd64-<lockhash>.zip
assets-<hash>.zip
```

要求：

- `XuanInstaller_V*.exe` 是 V17 旧客户端识别大更新的关键；
- V18 第一版 Release 必须包含 installer asset；
- V18 第一版 Release 必须设为 GitHub latest，供 V17 检测；
- 后续纯 app/deps Release 必须 `make_latest=false`，避免抢占 V17 升级入口；
- manifest 中的 artifact URL 指向 Release 资产或自建 URL。

---

## 6. 第一版发布步骤

### 6.1 阶段 0：本地准备

```text
1. 确认 dev 分支所有 V18 重构提交完成
2. 确认 test_scene/_run_verify_batch.py 全绿
3. 确认 build/build_release.py 能本地产出新布局
4. 确认 V17 配置迁移用例通过
5. 确认旧文件清理用例通过
6. 确认 Pages 配置可用
7. 确认签名密钥/公钥已配置
```

### 6.2 阶段 1：版本号与构建

```text
1. 确定 V18 版本号（示例：18.0.0）
2. 更新 _version.py / manifest version
3. 清理旧状态文件
4. 运行：
   .venv-build\Scripts\python.exe build\build_release.py all
5. 检查产物：
   build/out/XuanInstaller_V18.0.0.exe
   app/deps/assets pack
```

### 6.3 阶段 2：本地验收

必须验证：

- [ ] 干净目录全新安装 V18，能启动；
- [ ] 从 V17 安装目录同根升级；
- [ ] 旧 `config/Config_*.json` 全部迁移；
- [ ] 配置 ID、用户名、任务状态、任务顺序、键位、二级密码保留；
- [ ] `setting.ini` 关键项保留；
- [ ] 旧 database 被 V18 database 覆盖；
- [ ] 旧截图/日志/旧程序文件清理；
- [ ] 清理没有触碰 Xuan 安装根之外的文件；
- [ ] 迁移失败时不清理旧文件；
- [ ] V18 能从 Pages manifest 检查更新；
- [ ] V18 能下载并应用 app 更新；
- [ ] 更新失败可回滚；
- [ ] 卸载默认保留 data（可选彻底删除）。

### 6.4 阶段 3：本地构建与签名

```text
1. .venv-build\Scripts\python.exe build\build_release.py runtime launcher assemble
2. .venv-build\Scripts\python.exe build\make_manifest.py `
     --version <VERSION> --base-url <RELEASE_DOWNLOAD_BASE> `
     --private-key <KEY> --key-id release-2026 `
     --public-key-out build\release\data\manifest_public_key.txt
3. .venv-build\Scripts\python.exe build\build_release.py inno
4. .venv-build\Scripts\python.exe build\make_manifest.py `
     --version <VERSION> --base-url <RELEASE_DOWNLOAD_BASE> `
     --installer build\out\XuanInstaller_V<VERSION>.exe `
     --private-key <KEY> --key-id release-2026 `
     --min-launcher <MIN_LAUNCHER>
5. 检查 build/pages/updates/stable/win-x64/latest.json
6. 用公钥验证签名 + 核对每个 zip 的 SHA256
```

`--min-launcher` 规则：首发/大版本更新填本次版本；后续纯 app 更新沿用
min_launcher（否则 V18 客户端会误判为必须走完整安装包）。

### 6.5 阶段 4：提交与打 tag（用户执行）

> AI 不执行 git push、远端 tag、Release 上传。

```text
git switch v18
git merge dev
git tag v18.0.0
git push origin v18
git push origin v18.0.0
```

### 6.6 阶段 5：触发 release workflow（只产预发布）

```text
1. tag v18.0.0（或 workflow_dispatch）触发 .github/workflows/release.yml
2. 安装 .venv-build + 构建 runtime/launcher/app
3. 从 Actions Secret 导出公钥 -> build/release/data/manifest_public_key.txt
4. 构建 installer（公钥随包分发）
5. 生成并签名 latest.json（Ed25519；私钥来自 Secret）
6. 上传 app/deps/assets/installer/latest.json 到 GitHub Release v18.0.0
7. Release 固定为 prerelease（或显式 draft），make_latest=false
8. 不部署 Pages、不设置 latest
9. 确认 Release 包含 XuanInstaller_V18.0.0.exe 与 latest.json
```

> 此时 `releases/latest` 与 Pages stable 都保持原状；远程测试可用
> `releases/download/v18.0.0/latest.json` 作为 `XUAN_MANIFEST_URL`。

manifest 固定 URL：

```text
https://xbjf-x.github.io/Xuan-s-UltilityAutoNaruto/updates/stable/win-x64/latest.json
```

V18 客户端只认这个 URL；`releases/latest` 仅用于 V17 旧客户端发现 installer。

### 6.7 阶段 6：测试并 promote

```text
1. 在测试机用预发布 Release 的 latest.json 验证：
   - 校验签名
   - manifest 中 artifact URL 可下载且 SHA256 一致
   - 更新/回滚/配置保留
2. 运行 .github/workflows/promote-release.yml：
   - release_tag 填 v18.0.0
   - make_latest 填 true（首次必须带 installer）
3. verify job 重新验签、校验 tag 与所有 SHA256
4. 部署 Pages stable（本仓库单人维护，github-pages 无人工审批）
5. finalize job 把 Release 改为正式并设置 latest
6. 打开 Pages URL，确认 latest.json 可访问且签名正确
7. 用 V17 安装测试“检查更新 → 大更新 → 安装 V18”
8. 用 V18 安装测试“检查更新 → app 更新 → 重启”
9. 确认 V18 更新后用户配置仍在
10. 保留 V17 最后一个 Release 作为旧客户端 fallback
```

### 6.8 阶段 7：发布说明

发布说明至少包含：

- V18 是全新架构；
- V17 用户可直接通过安装包升级，配置自动迁移；
- 旧截图/日志/旧 database 不保留；
- GitHub 是唯一更新源，Gitee 已移除；
- V17 如果设置为 Gitee-only，需手动下载安装包或切换 GitHub；
- 首次启动可能需要完成迁移；
- 更新失败/回滚说明。

---

## 7. 发布后第一次 app-only 更新怎么做

这是 V18 第一版之后最重要的运营规则。

### 7.1 V18 第一版

```text
Release v18.0.0:
  - XuanInstaller_V18.0.0.exe
  - app/deps/assets
  - 标记 latest
  - Pages 发布 stable/latest.json
```

### 7.2 V18.0.1 纯 app 更新

使用两段式发布：

```text
1. 在 v18 分支（或已合并的发布提交）触发 .github/workflows/release.yml
2. release_tag 填 v18.0.1（workflow_dispatch）；生成 prerelease
3. min_launcher 继续填首次 V18 版本（例如 18.0.0），不要填 v18.0.1
4. workflow 构建 app/deps/assets/installer、上传 Release v18.0.1（prerelease）
5. 测试预发布 Release 的 latest.json
6. 运行 .github/workflows/promote-release.yml：
   - release_tag = v18.0.1
   - make_latest = false（不要抢占 v18.0.0 latest）
7. promote 校验通过后部署 Pages stable/latest.json；V18 客户端从 Pages 获取 18.0.1
8. V17 仍然看到 latest v18.0.0 installer，能正常升级
```

纯 app 更新即使包含 installer，也必须以 `make_latest=false` promote；否则会抢走 V17 的升级入口。

### 7.3 什么时候更新 latest

只有以下情况才把新 Release 设为 latest：

- 有新的完整安装包；
- 需要让 V17 旧客户端升级到该版本；
- 确认安装包可正常迁移配置。

否则保持 installer-bearing 的 V18.0.0 为 latest。

---

## 8. 开发与推送流程

### 8.1 分支

```text
feature/* → dev → 评审/CI → v18 → tag → release workflow
```

- V18 功能/修复都先到 `dev`；
- 发布合并到 `v18`；
- tag 只从 `v18` 打；
- 不要把 V18 改动合并到 `v17`，否则 V17 热更新误判。

### 8.2 推送

- AI 不执行任何远端操作；
- 用户执行：

```text
git push origin dev
git push origin v18
git push origin v18.0.0
```

- Release 上传、Pages 发布、Gitee 不涉及；GitHub Actions 由 tag 触发或手动 dispatch。

### 8.3 CI 必须通过

```text
ruff
compileall
test_scene/_run_verify_batch.py
Qt offscreen smoke
V18 配置迁移测试
V18 旧文件清理安全测试
manifest 签名/哈希/路径穿越测试
```

---

## 9. 第一版发布检查单

- [ ] V18 重构 A-E 全部完成；
- [ ] 旧配置迁移通过；
- [ ] 旧文件清理安全测试通过；
- [ ] 新安装布局可启动；
- [ ] app/deps/assets/installer 构建成功；
- [ ] Pages 可用，Actions 部署成功；
- [ ] 签名 manifest 可访问且验签通过；
- [ ] V18 第一版 Release 含 installer asset；
- [ ] V18 第一版 Release 为 latest；
- [ ] V17 升级测试通过；
- [ ] V18 自身更新测试通过；
- [ ] 回滚测试通过；
- [ ] 发布说明完成；
- [ ] 未使用 Gitee；
- [ ] 未把 V18 合入 v17 分支；
- [ ] 未在 AI 侧执行 push/tag/Release 上传。

---

## 10. 失败处理

| 失败点 | 处理 |
|---|---|
| Pages 不可用 | 暂用固定 Release asset 的 manifest;后续切自建源 |
| manifest 验签失败 | 重新签名/重新部署，不回退校验 |
| Release 无 installer | 补传 `XuanInstaller_V*.exe` 并确认 latest |
| V17 检测不到升级 | 检查 latest 是否为 installer-bearing Release |
| 配置迁移失败 | 保留旧文件，停止清理，显示错误 |
| 更新中途失败 | launcher 回滚 slot，恢复旧 app/deps |
| 新版本启动失败 | launcher 健康检查失败自动回滚 |
| Pages 缓存 | 加 cache-busting/切换自建源 |

---

## 11. 最终判定标准

V18 第一版只有在以下条件同时满足时才算发布成功：

```text
1. V18 能全新安装并启动
2. V17 能同根升级且 config/setting 完整迁移
3. 旧文件清理只发生在旧 Xuan 安装根内
4. V18 能从 GitHub Pages manifest 检查并应用更新
5. V18 第一版 latest 带 installer，V17 可发现
6. 后续 app-only 更新不抢 latest，V17 仍可升级
7. 全程不使用 Gitee
```

---

## 12. 当前落地状态与本地验证

### 12.1 已落地

```text
V18 路径/迁移/清理      backend/runtime/app_paths.py
                        backend/runtime/legacy_migration.py
                        backend/runtime/legacy_cleanup.py
签名 manifest 引擎      backend/services/update_v18/
V18 更新 API            backend/api/update_v18.py
launcher 应用/回滚      launcher.py
V18 更新弹窗            ui/dialogs/update_v18.py
V18 构建布局            build/build_release.py, build/installer.iss
manifest/制品生成       build/make_manifest.py
GitHub Pages 发布       .github/workflows/promote-release.yml
```

### 12.2 本地已验证

```text
test_scene/_run_verify_batch.py                 160/160 PASS
build_release.py runtime launcher assemble inno 成功
build/release/Xuan.exe --selftest               exit 0（后端/Qt/迁移链路）
V17 同根升级模拟                                 config 迁移成功、setting 保留、
                                               未知文件保留、旧 config/setting 清理
Ed25519 签名 manifest                           签名生成 + 验签 + 篡改拒绝通过
```

### 12.3 需要用户在 GitHub 侧完成

```text
1. Settings → Pages → Source: GitHub Actions
2. 配置 secrets.MANIFEST_ED25519_PRIVATE_KEY（离线生成的私钥）
3. 可选：配置 Variables → MANIFEST_PUBLIC_KEY（未配置时 promote 使用当前生产公钥）
4. 确认仓库有 bin/ppocrv5 模型（Release 构建机需要）
5. 合并 dev → v18，打 tag（例如 v18.0.0）并 push
6. tag 触发 release workflow，生成 prerelease（不 latest、不 Pages）
7. 测试预发布后运行 promote-release.yml，make_latest=true
8. 发布后验证 Pages latest.json 与 V17 升级
```

> `release.yml` 不再自动设置 latest 或部署 Pages；`promote-release.yml` 的
> 本仓库由单人维护，`github-pages` environment 已关闭 required reviewers，promote 自动部署。草稿 Release 不能
> 直接 promote，需先标记为 pre-release。

> 说明：本地 `.venv-build` 未安装 cryptography 时无法在本地生成签名
> manifest；release workflow 会按 requirements 安装后签名。阿里/清华等
> PyPI 镜像可用于本地安装，但不要把私钥放进仓库。
