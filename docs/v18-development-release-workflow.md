# V18 开发、分支与发布流程

> 关联：[V18 发布与更新体系重构方案](v18-update-and-release-refactor-plan.md)；[V18 第一版发布方案（GitHub Pages）](v18-first-release-plan.md)  
> 原则：**分支只用于开发与 CI，不作为生产更新源。生产更新只读取签名 release manifest。**

---

## 1. 结论：不保留“通过分支更新”的生产策略

> 实现状态（2026-12）：V18 Qt 更新弹窗已切换到 `ui/dialogs/update_v18.py`，
> 只走 stable 签名 manifest（`/api/update/check|stage|status|apply`）；
> 旧分支选择弹窗已删除。旧 `/api/utils/check-update`、`apply-update`、
> `apply-release-update` 在 V18 布局下仍保留 410 兼容壳，但 UI 不再调用。

现有策略：

```text
客户端 → GitHub/Gitee 分支 API → 分支 zipball → 直接替换代码（V17 旧链路）
```

本质上是把 Git 分支当成了更新通道。它适合小团队临时热修，不适合作为正式分发机制。

### 1.1 缺陷

| 问题 | 说明 |
|---|---|
| 内容可变 | 分支 HEAD 每天变化，同一个 URL 不是稳定制品 |
| 无制品签名 | 只有 TLS；Gitee 等源归档目录名不保证带 SHA |
| 无发布门禁 | 分支上任何合并都会立即触达用户，测试/构建结果不可绑定 |
| 包内容过宽 | 下载整个仓库，容易混入测试、文档、构建文件 |
| 体积大 | 每次全量下载；没有 delta |
| 回滚困难 | 回滚依赖本地快照，不是版本化 slot |
| 版本语义弱 | commit SHA 不等于 app 版本，安装包版本和代码版本容易错位 |
| 灰度不可控 | 无法按 channel/百分比/blocked versions 控制 |

### 1.2 更好的方式

```text
开发分支：
  dev / feature-* → PR → CI → v18 发布分支

发布（两段式）：
  tag vX.Y.Z → CI 构建 artifact + manifest → 签名
             → 上传 GitHub Release（prerelease，不 latest、不 Pages）
             → 验证/测试
             → promote-release.yml：验签 + 校验 SHA256 → 部署 Pages stable
             → 最后把 Release 提升为正式 / latest

客户端：
  manifest → 下载 app/deps/assets → launcher 事务应用
```

> 任何构建产物都不会在构建时直接进入 `releases/latest` 或 Pages stable；
> 只有 `promote-release.yml` 能改这两个正式入口。

分支仍然保留，但只用于**开发协作和 CI**；客户端只认**不可变的、签名的 release artifacts**。

---

## 2. 推荐分支模型

V18 可以简化 V17 的双线维护：

| 分支 | 角色 | 规则 |
|---|---|---|
| `dev` | 集成分支 | 所有功能/修复 PR 的目标分支 |
| `v18` | V18 发布分支 | 只接受来自 `dev` 的发布合并；只用于打 tag |
| `feature/*` | 功能分支 | 从 `dev` 切出，PR 回 `dev` |
| `hotfix/*` | 紧急修复 | 从最新 release tag 切出，PR 回 `dev` 和 `v18` |

V18 发布后不再维护 V17 分支上的用户更新通道；V17 用户通过一次完整安装包升级到 V18。

### 2.1 发布 tag

- 正式版：`v18.0.0`、`v18.0.1`
- 预发布：`v18.1.0-beta.1`
- tag 只由维护者创建/推送（AI 不执行远端操作）；
- tag 触发 release workflow 构建签名制品。

---

## 3. 开发流程

### 3.1 功能开发

```text
git switch dev
git pull --ff-only
git switch -c feature/xxx
# 开发、测试
git commit -F .commit-msg-xxx.tmp
git push origin feature/xxx   # 用户执行
# 开 PR → CI → 评审 → 合并到 dev
```

CI 必须通过：

- `ruff check`
- `compileall`
- `test_scene/_run_verify_batch.py`
- Qt offscreen smoke
- 关键模块导入
- V18 新增的 manifest/迁移/清理测试

### 3.2 发布准备

```text
1. dev 回归全绿
2. 更新 _version.py / manifest version（按项目版本策略）
3. 从 dev 合并到 v18
4. 创建 tag vX.Y.Z
5. 触发 release workflow
6. 用户审核并上传/发布 artifacts
7. 发布 manifest（latest.json）
```

### 3.3 热修复

```text
从最新 tag 切 hotfix/xxx
修复 + 回归
PR 回 dev（以及 v18）
打 patch tag → release workflow → 新 manifest
```

不要直接改 v18 分支上的文件；所有改动从 dev/hotfix 合并。

---

## 4. 发布 workflow

### 4.0 两段式发布（强制）

```text
release.yml（构建/测试阶段）
  push tag v* 或 workflow_dispatch
  → 构建/签名/上传 GitHub Release
  → 只创建 prerelease（或显式 draft）
  → make_latest=false
  → 不部署 Pages

promote-release.yml（正式发布阶段，仅 workflow_dispatch）
  → 只接受 prerelease
  → 下载 Release 资产
  → Ed25519 验签 + 每个 artifact 的 SHA256/大小校验
  → 部署 Pages stable（github-pages environment；本仓库单人维护，无人工审批）
  → 部署成功后，才把 Release 从 prerelease 提升为正式
  → 视 make_latest 决定是否设置 latest
```

`release.yml`：

```text
触发：
  push tag v*
  workflow_dispatch（可显式 draft；默认 prerelease）

步骤：
  1. checkout + 生成版本文件
  2. 安装构建依赖
  3. 运行回归
  4. build_release.py runtime
  5. build_release.py launcher
  6. build_release.py assemble（新布局）
  7. build app pack
  8. build deps pack（锁文件）
  9. build assets pack
  10. build installer
  11. 生成 manifest + sha256
  12. 签名 manifest
  13. 上传 artifact 到 GitHub Release（prerelease/draft，make_latest=false）
```

`promote-release.yml`：

```text
触发：workflow_dispatch（release_tag + make_latest）

verify:
  1. 确认目标是 prerelease（draft 拒绝，正式 Release 拒绝）
  2. gh release download 下载 latest.json + installer + 全部 zip
  3. 用受信任公钥验签 latest.json
  4. 校验 tag == v<manifest.version>
  5. 校验 app/deps/assets/installer 的大小与 SHA256
  6. 纯 app 更新（无 installer）时强制 make_latest=false
  7. 写入 build/pages/updates/stable/win-x64/latest.json + public_key.txt

deploy-pages:
  8. github-pages environment（本仓库单人维护，无人工审批）
  9. actions/deploy-pages 部署 stable

finalize:
  10. 部署成功后 PATCH Release：draft=false / prerelease=false / make_latest=...
```

> `release.yml` 的 tag push 不再自动抢 `latest` 或部署 Pages；首次发布也必须
> 先走 pre-release 测试，再手动 promote。
>
> tag push 没有 `min_launcher` 输入，workflow 默认回退到 `V18_MIN_LAUNCHER`。
> **0.18.5 起改为 `0.18.5`**：该版 launcher 新增 `--scheduled-wake`（预约启动唤醒 +
> 托盘），旧 launcher 不认识该参数，所以 0.18.4 → 0.18.5 必须走完整安装包换 launcher；
> 后续若不再改 launcher，再评估是否把默认值保持/下调，不要无条件默认成当前版本。
> 构建环境还必须安装非 PyPI 的 `minidevice`（与 `ci.yml` 同源）。

### 4.1 产物命名

```text
XuanInstaller_V18.0.0.exe
app-18.0.0-a1b2c3d.zip
deps-cp312-win_amd64-<lockhash>.zip
assets-<hash>.zip
latest.json
latest.json.sig
```

### 4.2 推送与发布红线

- **AI 不执行 `git push`、远端 tag、Release 上传**；
- 用户手动 push/tag/上传，或显式授权 CI 发布；
- CI 构建只产生预发布/草稿，不直接改 `latest` 或 Pages stable；
- 正式发布由维护者手动运行 `promote-release.yml`；Pages 部署使用
  `github-pages` environment（本仓库单人维护，关闭 required reviewers；未来多人协作再开启）；
- 不在测试 branch 上推 `v*` tag；远程测试用 `workflow_dispatch`；
- V18 不使用 Gitee。

### 4.3 签名

- manifest 用 Ed25519 签名；
- 私钥只存在维护者离线环境或 GitHub Actions Secret；
- 公钥固化在 launcher；
- 支持 `key_id` 轮换；
- 安装包建议 Authenticode 签名。

---

## 5. 更新发布策略

### 5.1 Channel

```text
stable  正式用户
beta    可选试用
dev     开发者/内部，不默认对普通用户开放
```

- 每个 channel 一份 `latest.json`；
- stable 只由正式 tag 生成；
- beta 由预发布 tag 生成；
- dev 可由 CI 生成，客户端需显式选择。

### 5.2 灰度与强制更新

manifest 支持：

```json
"rollout": {
  "percent": 10,
  "blocked_versions": ["0.18.2"]
}
```

后续可扩展：

```json
"min_supported": "18.0.0",
"force": false
```

### 5.3 不使用 Gitee 时的发布结构

V18 不依赖 Gitee：

```text
manifest：GitHub Pages / 自建静态源
artifact：GitHub Release / 自建对象存储
```

- GitHub 负责托管 artifact 与作为 manifest 的过渡托管；
- 自建服务器未来作为国内第一源；
- 不要求两源提供相同文件，但 manifest 中的 SHA256 必须与 artifact 一致；
- 旧 V17 客户端如果被用户设置为“仅 Gitee”，不会被 V18 自动升级；发布说明提示用户切换 GitHub 或下载安装包。

### 5.4 为什么 manifest 不需要依赖 Release 或 Branch

Manifest 只是一个普通 JSON 文件，放在固定 HTTPS 地址即可：

```text
GET https://<owner>.github.io/<repo>/updates/stable/win-x64/latest.json
```

- 不使用 GitHub branches API；
- 不读取 `releases/latest`；
- artifact 可以是 GitHub Release 下载链接，也可以是自建 URL；
- 更新 manifest 文件 = 发布新版本指针；
- 自建服务器只需静态文件服务，不需要写后端 API；
- GitHub Pages 可以用 Actions 直接部署静态产物，不必维护 `gh-pages` 分支。

注意：客户端总要从某个 HTTPS 地址获取 manifest/artifact。Release 和 Branch 只是两种存储方式；V18 可以不用它们的“更新语义”，但不能没有托管。若不用 GitHub Pages，就应使用自建静态服务器/对象存储/CDN，或退化为 GitHub Release 固定资产 URL。

---

### 5.5 V17 遗留客户端：Release 会不会误判？

V18 发布即允许 V17 升级，不需要 Pre-release。  
需要保证的是：**V17 查询到的 `releases/latest` 对应的 Release 必须带安装包 asset**。

### 5.5.1 V17 的旧逻辑

```text
check_update()
  → GET branches/v17
  → GET releases/latest
  → 从 latest Release 的 assets 中找 XuanInstaller_V*.exe
  → 找不到 asset：has_update=False（不会提示大更新）
  → 找到 asset 且版本 major/minor 更高：update_type=full
```

### 5.5.2 用户担心的场景

```text
V18 发布了只有 app/deps 的 Release
并且它成为 releases/latest
```

结果不是“用户点更新后找不到安装包”，而是：

```text
V17 check_full_update()
  → latest 是 V18，但没有 installer asset
  → asset=None
  → has_update=False
  → V17 静默不提示升级
```

也就是说，真正的风险是：

> **V17 失去 V18 安装包入口，而不是看到一个损坏的下载按钮。**

V17 不会回退去更早 Release 找安装包，因为旧代码只检查 `releases/latest`。

### 5.5.3 发布策略

1. **V18 首个正式 Release 必须带 installer asset**：
   ```text
   XuanInstaller_V18.0.0.exe
   ```
   并设置为 GitHub latest，让 V17 能正常升级。
2. **后续纯 app/deps 更新不要让无安装包的 Release 成为 latest**：
   - GitHub：构建上传时 `make_latest=false`；promote 时纯 app 更新也必须 `false`；
   - 2026-12-19 起 V18 `v0.18.7` 已接任 latest；后续带 installer 的 V18 正式版 promote
     可设 `make_latest=true`，保持 latest 为最新 V18 版本；
   - V18 不使用 Gitee；
   - V18 客户端使用独立签名 manifest，不依赖 `releases/latest`。
3. **V18 manifest 固定入口**：
   - 独立 manifest 分支/小仓库；
   - GitHub Pages / 自建静态源；
   - 自建静态源；
   - 固定 tag 下的 `latest.json`。
4. **不要把 V18 改动合入 v17 分支**，否则 V17 热更新会误判。
5. 当 V18 发布新安装包/新运行时，可以更新 latest 的 installer Release；V17 用户会看到一次预期的大更新。

### 5.5.4 结论

| 场景 | V17 行为 |
|---|---|
| latest 是带 installer 的 V18 Release | 正常提示大更新，可下载安装包 |
| latest 是只有 app/deps 的 V18 Release | 不提示 V18 大更新，用户无法从旧客户端升级 |
| latest 仍是 V17 Release | V17 保持原状态/旧更新 |
| v17 分支有 V18 合并 | V17 可能误判热更新，必须避免 |

所以：**预发布是必须的隔离层；latest 必须始终是一个带安装包的 Release。纯 app 更新不能抢 latest。**

---

## 6. 发布检查单

- [ ] `dev` 全量回归通过；
- [ ] V18 manifest 签名验证通过；
- [ ] app/deps/assets artifact SHA256 校验通过；
- [ ] 安装包在干净机器/目录安装、启动通过；
- [ ] V17 配置迁移验证通过；
- [ ] 旧文件清理只发生在旧安装根内；
- [ ] 更新失败回滚通过；
- [ ] GitHub Release 与自建源至少两源可下载；
- [ ] 预发布 Release 已用测试机/测试环境验证；
- [ ] 已手动运行 `promote-release.yml`，`latest.json` 已发布到 Pages stable；
- [ ] V17 使用的 `releases/latest` 是带 `XuanInstaller_V*.exe` 的 V18 Release；
- [ ] 纯 app/deps Release 没有抢占 `releases/latest`（GitHub `make_latest=false`）；
- [ ] V18 manifest 使用固定入口，不依赖 `releases/latest`；
- [ ] 未把 V18 改动合并到 `v17` 分支；
- [ ] 未使用 Gitee 作为 V18 依赖源；
- [ ] 回滚版本保留；
- [ ] 发布说明/更新日志写好。

---

## 7. 开发命令备忘

```bat
:: 回归
.venv\Scripts\python.exe -X utf8 test_scene\_run_verify_batch.py

:: Ruff
.venv\Scripts\ruff.exe check backend ui scripts

:: 构建 V18 安装包
.venv-build\Scripts\python.exe build\build_release.py all

:: 生成/签名 manifest（实现后）
.venv\Scripts\python.exe build\make_manifest.py --channel stable
```

发布相关命令以实际实现为准；`git push` / 远端 tag / Release 上传由用户执行。
