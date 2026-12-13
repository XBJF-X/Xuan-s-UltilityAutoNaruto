# V18 开发、分支与发布流程

> 关联：[V18 发布与更新体系重构方案](v18-update-and-release-refactor-plan.md)  
> 原则：**分支只用于开发与 CI，不作为生产更新源。生产更新只读取签名 release manifest。**

---

## 1. 结论：不保留“通过分支更新”的生产策略

现有策略：

```text
客户端 → GitHub/Gitee 分支 API → 分支 zipball → 直接替换代码
```

本质上是把 Git 分支当成了更新通道。它适合小团队临时热修，不适合作为正式分发机制。

### 1.1 缺陷

| 问题 | 说明 |
|---|---|
| 内容可变 | 分支 HEAD 每天变化，同一个 URL 不是稳定制品 |
| 无制品签名 | 只有 TLS；GitHub 目录名 SHA 在 Gitee 上不一定存在 |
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

发布：
  tag vX.Y.Z → CI 构建 artifact + manifest → 签名 → 上传 GitHub/Gitee

客户端：
  manifest → 下载 app/deps/assets → launcher 事务应用
```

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

新增 `.github/workflows/release.yml`：

```text
触发：
  push tag v*
  workflow_dispatch（beta/dev 构建）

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
  13. 上传 GitHub Release
  14. 同步 Gitee / 自建源（可人工确认）
```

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
- CI 只构建和生成待发布产物；
- Gitee/自建源同步由用户执行或授权。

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

### 5.3 Gitee 镜像

- GitHub Release 为主；
- Gitee Release 作为中国大陆镜像；
- 两个源必须提供同一组 artifact 的相同 SHA256；
- 自建服务器使用同一 manifest schema，只是 URL 不同。

---

### 5.4 V17 遗留客户端：Release 会不会误判？

会有一个真实边界，必须显式处理。

### 5.4.1 V17 的旧逻辑

V17 客户端仍然执行：

```text
check_update()
  → GET branches/v17
  → GET releases/latest
  → 若 latest Release 版本 major/minor 高于本地，且有安装包 asset
    → update_type=full
```

它不认识 V18 的签名 manifest。

### 5.4.2 什么时候会误判

满足以下条件时，V17 会看到 V18 大更新：

```text
V18 Release 不是 draft/pre-release
+ 有 XuanInstaller_V*.exe asset
+ V18 版本 major/minor > V17 本地版本
```

此时 V17 的提示不是热更新，而是“下载并安装（大更新）”。

如果 V18 本来就希望 V17 用户迁移，这是**预期升级**；  
如果 V18 还在预览/不准备让 V17 用户收到，就是误判。

### 5.4.3 推荐隔离策略

1. **V17 维护期内，V18 Release 标记为 Pre-release**，不进入 `releases/latest`；
2. V18 客户端不依赖 `releases/latest`，固定读取 V18 manifest：
   - 独立 `update-manifests` 分支或小型 manifest 仓库；
   - GitHub Pages / Gitee Pages；
   - 自建静态服务器；
   - 或 V18 固定 tag 下的 `latest.json`；
3. V17 的最后一个正式 Release 保持为 `releases/latest`；
4. 决定 V17 EOL 后，再把 V18 正式发布为 latest，让 V17 走一次预期的完整安装包升级；
5. V18 发布 workflow **不得把 V18 改动合并到 v17 分支**，否则 V17 热更新会误判；
6. Gitee 的 pre-release/latest 行为发布前实测；若不能隔离，使用独立 manifest 源或独立仓库。

### 5.4.4 结论

- V18 客户端：使用签名 manifest，不会误判；
- V17 客户端：如果 V18 以普通 Release 发布，会看到大更新提示；
- 只要采用 Pre-release + 独立 manifest 入口，V17 可以保持“无功能更新”状态，直到我们主动切换。

---

## 6. 发布检查单

- [ ] `dev` 全量回归通过；
- [ ] V18 manifest 签名验证通过；
- [ ] app/deps/assets artifact SHA256 校验通过；
- [ ] 安装包在干净机器/目录安装、启动通过；
- [ ] V17 配置迁移验证通过；
- [ ] 旧文件清理只发生在旧安装根内；
- [ ] 更新失败回滚通过；
- [ ] GitHub/Gitee/自建源至少两源可下载；
- [ ] `latest.json` 已发布；
- [ ] 若 V17 仍在维护：V18 Release 已标记 Pre-release，未进入 `releases/latest`；
- [ ] V18 manifest 使用独立入口，不依赖 `releases/latest`；
- [ ] 未把 V18 改动合并到 `v17` 分支；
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
