# 参与贡献（CONTRIBUTING）

感谢你愿意为本项目提交代码。本文说明**分支模型、PR 目标分支、提交规范、本地验证要求**，
读完能省掉绝大部分来回沟通。

---

## 1. 分支模型（最重要，先看这一节）

| 分支 | 作用 | 说明 |
| :--- | :--- | :--- |
| `dev` | **集成分支**：功能、修复、重构、验证脚本都提交到这里 | 所有 PR 的目标分支 |
| `v17` | **默认分支**：只承载稳定发布版本 | 仅接受来自 `dev` 的**快进合并**（发版时由维护者执行） |
| `master` | 历史遗留 | 已废弃，不要作为目标分支 |

### 提交 PR 时，base 请选 `dev`，**不要选 `v17`**

`v17` 是用户端「热更新」的默认拉取分支（见 `backend/services/update_service.py` 的
`DEFAULT_BRANCH`），**它上面的每一次提交都会立刻分发给所有使用者**。所以：

- 功能、修复、重构、文档 → PR 提给 `dev`
- 只有经过 `dev` 验证并打包发版的改动，才会由维护者合入 `v17`

### 如果 PR 不小心提给了 `v17` 怎么办

不会作废，也不需要重开：

1. 维护者会在本地把改动合进 `dev` 并推送；
2. 该 PR **保持打开**，维护者会在 PR 里留言说明进度；
3. 等 `dev` 随下一个版本合入 `v17` 时，GitHub 检测到提交已进入 `v17`，
   会把这个 PR **自动标记为 Merged**。

所以「PR 一直开着」不等于「被拒绝」，只是还没到发版节点。

> 补充一个 GitHub 的硬限制：这种情况下 base **改不动**。
> 把 base 从 `v17` 改成 `dev` 会被拒绝（`422: There are no new commits between
> base branch 'dev' and head branch '...'`），正因为这些提交已经全部在 `dev` 里了。
> 这不是你的操作问题，是 GitHub 的校验规则。

---

## 2. 提交规范

- 使用 **Conventional Commits**：`<type>(<scope>): <subject>`
  - 常用 type：`feat` / `fix` / `refactor` / `perf` / `docs` / `test` / `chore` / `build`
  - 例：`fix(消耗体力): 一键添加模板未命中时用 OCR 兜底点击`
- subject 精简、首字母小写、不加句号；需要解释原因时写在 body 里
- **一个 PR 只做一件事**，避免把无关改动混在同一个提交里
- **不要**自己 bump 版本号、改 `_version`、打 tag 或推 tag——发版时维护者用
  commitizen（`.cz.toml`）统一处理

---

## 3. 本地验证（提交前自查）

CI（`.github/workflows/ci.yml`）会跑下面这些，本地先跑能省一轮往返：

```bash
# 后端：静态检查 + 编译 + 回归
.venv\Scripts\python.exe -m ruff check backend
.venv\Scripts\python.exe -m compileall -q backend
.venv\Scripts\python.exe -X utf8 test_scene\_run_verify_batch.py

# 前端：类型检查 + 构建（构建要用本地 vite，别用全局 npx）
cd frontend
npx tsc -p tsconfig.typecheck.json
pnpm build
```

说明：

- `ruff.toml` 只开**正确性**规则（`F` / `E722` / `B006`），风格类不强制
- `test_scene/_run_verify_batch.py` 会按 `verify_*.py` 自动发现并批量执行
- 涉及**任务/场景/操作**的改动，请附上回归脚本或实测说明；
  新增验证脚本请放在 `test_scene/` 并以 `verify_` 前缀命名

### 本地跑起来

```bash
# 后端（必须用 .venv 里的 Python，minidevice 等依赖只装在这里）
.venv\Scripts\python.exe backend\main.py

# 前端
cd frontend && pnpm dev
```

---

## 4. 不要提交的内容

以下都在 `.gitignore` 里，请不要用 `git add -f` 绕过：

- 构建产物与依赖：`.venv/`、`.venv-build/`、`node_modules/`、`frontend/dist/`
- 模型与二进制：`bin/ppocrv5/`、`bin/` 下的大文件
- 运行时数据：`log/`、`setting.ini`、`version.json`、`_version.py`、`src/database.db`
- 个人环境痕迹：`.vscode/`、`.clinerules/`、`.idea/`、本机绝对路径/端口

---

## 5. PR 描述里请写清楚

- **问题**：解决什么问题、如何复现（最好附日志片段/截图）
- **改动**：涉及哪些模块、关键决策是什么
- **验证**：跑了哪些脚本、实测结果如何
- **关联**：`Closes #123` 这类关键词**只有合入默认分支时才会自动关 Issue**；
  合入 `dev` 不会触发，需要维护者手动关

模板见 `.github/pull_request_template.md`，新建 PR 时会自动带出。

---

## 6. 反馈与安全

- 报 Bug 请带上日志与截图（如何抓日志见 README 的「反馈」相关说明）
- 发现**安全问题**（凭据泄漏、任意代码执行等）请私下联系维护者，不要开公开 Issue

---

## 7. 维护者备忘（发版）

供参考，贡献者无需执行：

1. `dev` 上完成开发与验证，推送 `origin dev`
2. 发版：`dev` **快进**合入 `v17`，推送 `origin v17`（`v17` 已开启分支保护，
   管理员可直接推送；非管理员请走 PR）
3. 打 tag / 打包安装包
4. `v17` 上的直接 hotfix 属于例外，事后必须回流 `dev`，
   否则下次快进合并会失败（见 `git log --oneline dev..v17` 必须为空的约定）
