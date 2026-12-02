<!-- 感谢贡献！请先读 CONTRIBUTING.md，重点是：base 分支选 dev。 -->

## 这个 PR 做了什么

<!-- 一句话说明；解决什么问题 / 新增什么能力 -->

## 关联 Issue

<!-- 例：Closes #123（注意：合入 dev 不会自动关 Issue，需要维护者手动关） -->

## 改动范围

- [ ] 后端（`backend/`）
- [ ] 前端（`frontend/`）
- [ ] 任务 / 场景 / 操作逻辑（`backend/core/legacy/`、`src/database.db`）
- [ ] 验证脚本（`test_scene/`）
- [ ] 构建 / 文档 / 其它

## 验证情况

<!-- 跑了哪些脚本、实测结果如何；涉及界面改动的请附截图 -->

```text
（粘贴关键输出，例如 test_scene 批量结果 / ruff / tsc 摘要）
```

## 自查清单

- [ ] **base 分支是 `dev`**（不是 `v17`，`v17` 只接受发版合并）
- [ ] 提交信息符合 Conventional Commits，未自行 bump 版本号 / 打 tag
- [ ] 本地已跑 `ruff check backend` + `compileall` + `test_scene\_run_verify_batch.py`
- [ ] 前端改动已跑 `npx tsc -p tsconfig.typecheck.json` 与 `pnpm build`
- [ ] 没有提交构建产物、模型、日志、`setting.ini` 等被 `.gitignore` 忽略的文件
- [ ] 一个 PR 只做一件事
