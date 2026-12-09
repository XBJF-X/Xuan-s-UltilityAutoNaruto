# XUAN UI 全量 Qt 化方案（v2）：多实例卡片首页 + 资源编辑器 + Todo UI 项

> **状态**：方案（2026-12-06），**未改代码**。取代 `docs/ui-qt-rewrite-plan.md`（v1 混合方案，资源页留 WebView2）。
> **基线**：`0.18.2` / `dev` ｜ Windows 11 ｜ Python 3.12.6 ｜ PySide6-Essentials 6.12.1（探针实测）
> **用户三条硬要求**：
> ① 资源编辑页**也用 PySide6 重写**（不再保留 WebView2）；② 一并做 Todo 里的 `[UI]` 多实例卡片条目；
> ③ **视觉风格尽量接近现在**（用户接受度）+ **纯 Python 写 UI，不用 Qt Designer、不加载 .ui 文件**。

---

## 0. 结论摘要

### 0.1 范围（三块）

| 块 | 内容 | 来源 |
|---|---|---|
| A 全量 Qt | 主壳 + 四页 + 弹窗 + **资源管理/场景图/场景编辑器** | 用户要求 ① |
| B 多实例卡片首页 | 双模式（账号配置/任务预设）+ 实时画面封面 + 右键菜单 + 详情页 | Todo `[UI]` 条目 |
| C 配套后端能力 | 缩略图接口、最新帧缓存、模拟器启停 API、一键启动链、（后续）自动关闭、预约启动 | 上述两项的隐性成本 |

### 0.2 关键数字

| 项 | 现在 | 目标 |
|---|---|---|
| 常驻内存（日常） | **670MB** | **≤300MB** |
| 战斗峰值 | **1802MB** | **≤900MB** |
| 安装包 | 123.1MB | **~143MB**（PySide6 裁剪后 −0，去掉 pywebview/pythonnet/dist −5，净 +20） |
| 运行时依赖 | WebView2 + .NET CLR + Node/Vite | **只要 Python + Qt** |
| 构建链 | `vite build` + 提交 `dist`（26 文件） | **无构建步骤**（`ui/*.py` 直接进 zipball 热更新） |

### 0.3 工期（诚实版）

| 阶段 | 内容 | 人日 |
|---|---|---|
| **M1** 探针 | 缩略图接口原型、模拟器启停、Qt 内存基线 | 2 |
| **M2** 基座 | `ui/` 目录、`theme.py`（token→QSS）、`widgets/`、`api/client.py`、FlowLayout | 8 |
| **M3** 主壳 + 卡片首页 | 双模式、实时封面、角标、右键菜单、详情页跳转 | 12~16 |
| **M4** 四页 | 日志 / 总览 / 配置详情（参数面板动态渲染）/ 设置 | 15~20 |
| **M5** 弹窗 | 更新（提交列表/分支/回滚/进度）、启动引导、截图超限、确认框 | 5~6 |
| **M6** 后端能力 | B1~B4：缩略图+帧缓存、模拟器启停 API、启动火影、一键启动链 | 6~9 |
| **M7** 资源子系统 | 资源管理器 + 场景编辑器 + **场景图力导向（D1=A）** + 与 Vue 版逐项回归 | 37~55 |
| **M8** 收尾 | 删 `frontend/`/node/SPA 中间件、launcher 解冻、打包与体积自检 | 8~12 |
| **M9** Todo 项 | 自动关闭模拟器+程序、预约启动、CPU/内存监控日志（B5~B7） | 8~11 |
| **合计** | | **101~138 人日**（AI 协作用下日历约 **13~17 周 / 3~4 个月**） |

> **单版本交付（按 D3 的决定）**：不新起 v0.19，全部内容并在 **v0.18 系列的下一个版本**里发，
> 旧版本已稳定，所以可以等 3~4 个月。代价是**中间没有可发布版本**，因此约定一条铁律：
> **M1~M9 每个里程碑结束时应用都必须能本地跑起来**（可运行中间态），你随时可以中途试跑、叫停或改方向。
> 若某天想缩短工期，可削减项见 §9.3。

### 0.4 决策已定（2026-12-06）

| # | 决策 | 你的选择 | 影响 |
|---|---|---|---|
| D1 | 场景图 | **完整移植力导向（d3-force → Python）** | +8~12 人日，视觉与现在一致 |
| D2 | 实时封面 | **按窗口焦点/可见性分级**（细则 §2.3） | 几乎不增加 CPU |
| D3 | 交付 | **一次性，全部并在 v0.18 里**（不新起 v0.19） | 首个可发布版本约 3~4 个月后，内部按 M1~M9 推进 |
| D4 | 视觉保真 | **QSS 近似**（token 对齐现有风格） | 无额外人日 |

---

## 1. 三条硬要求的落地方式

### 1.1 全量 Qt：能删掉什么

| 依赖 | 现状 | 全 Qt 后 |
|---|---|---|
| WebView2 运行时 | 必需（缺了白屏，已有"依赖检查"提示） | **不再需要**（少一类支持问题） |
| pywebview + pythonnet + CLR | launcher 宿主 / 子窗口 | **删除**（−116MB 进程，−3~5MB 包体） |
| Node + Vite + `frontend/` | 构建 + 提交 dist | **删除**（S2 之后） |
| `WEBVIEW2_MEMORY_ARGS` / `verify_webview_flags.py` | 内存调参 + 回归 | 删除（清理时同步移除） |
| `backend/main.py` 的 SPA 中间件 + `JsSafeStaticFiles` | 托管前端 | **保留一个版本**（S1 期间资源页还要用），S2 后删 |

### 1.2 Todo `[UI]` 卡片首页：交互规格

状态机（每张卡片）：

```
未启动 ──启动──> 启动中 ──成功──> 运行中 ──暂停──> 已暂停
  ▲                                  │                  │
  └────────── 关闭/异常 ─────────────┴──────────────────┘
```

- **封面**：16:9（300×169）；未启动 = 生成的默认图（品牌渐变 + 配置名首字 + 类型角标，**QPainter 画，零图片资源**）；
  运行中 = 模拟器实时缩略图（1 fps，320×180 JPEG，约 20KB/帧）；已暂停 = 最后一帧 + 灰度蒙层。
- **角标**：左上 状态点（绿=运行中 / 灰=已暂停 / 红=错误，来自 snapshot 的 `alerts` / 蓝=启动中）；
  右上 `Config_N`；底部一行"任务进度 6/14 · 下次 05:01"。
- **单击** → 进入详情页；**右键**菜单（账号配置模式）：

| 菜单项 | 后端 |
|---|---|
| 打开详情 | — |
| 启动 / 暂停调度器 | `POST /api/scheduler/start|stop`（已有） |
| 启动 / 关闭模拟器 | **新增** `POST /api/device/{id}/emulator/start|stop` |
| 启动火影 | **新增**（`adb shell monkey -p com.tencent.KiHan 1`） |
| **一键启动**（模拟器→等 adb→开火影→起调度器） | **新增** `POST /api/device/{id}/launch-chain`，WS 回报每步进度 |
| 复制配置 / 重命名 / 删除 | 已有 config CRUD |
| 打开日志目录 / 打开配置目录 | `/api/utils/open-log-dir` + 新增配置目录 |

- **任务预设模式**的卡片：封面 = 预设图标 + 任务数；右键 = 打开详情 / 执行一次 / 复制 / 重命名 / 删除 / 调整任务顺序（跳 PresetEditor）。
- 顶部模式切换沿用现在的 `账号配置 | 任务预设` 两个 tab（`Layout.vue` 的 `.config-type-tabs` 原样搬过来）。

### 1.3 风格保持 + 纯 py（不用 Designer）

**纯 py 的硬约束（写进方案，不再讨论）**：

- ❌ 不用 `.ui` 文件、不用 `pyuic`/`QUiLoader`、不在方案里出现 Qt Designer 工程；
- ✅ 布局全部代码化：`QVBoxLayout/QHBoxLayout/QGridLayout/QSplitter/QStackedWidget`；
- ✅ 样式由 `ui/resources/theme.py` 的 Python dict → **f-string 生成 QSS 字符串**（不落地 `.qss` 文件）；
- ✅ 图标用 **SVG 数据文件**（`ui/resources/icons/*.svg`，从现有 `@vicons/ant` 系列里取同一套线性图标），`QIcon` 加载（依赖 `QtSvg` 插件，已在裁剪白名单里）。

**设计 token（从现有前端源码实测提取，不是凭感觉）**：

| token | 值 | 现有出处 |
|---|---|---|
| 主色 | `#1677ff`（出现 11 次） | Naive UI info，选中态/主按钮 |
| 页面底 | `#fafafa` / `#f7f9fc` | 页面背景 |
| 卡片底 | `#ffffff`，边框 `#e8e8e8` / `#e0e0e0` | `.custom-card` |
| 次级底 | `#f0f1f3` / `#f0f2f5` | 侧栏、表头 |
| 危险 | `#e53935` / `#d03050` / `#ff4d4f` | 删除、错误 |
| 警告 | `#f0a020` / `#faad14` / `#fa8c16` | 告警条幅 |
| 成功 | `#52c41a` / `#43a047` | 已连接、任务完成 |
| 浅蓝 | `#e6f4ff` | 选中行背景 |
| 圆角 | 4px（按钮/输入）/ 6~8px（卡片） | Naive UI 默认 |
| 字号 | 基准 **15px**（`App.vue` 的 themeOverrides） | 全局 |
| 字体 | `Microsoft YaHei UI` + fallback | Windows 中文 |

**已知的差异（要提前接受）**：
1. QSS **没有 box-shadow** → 卡片用 1px #eee 边框；需要真阴影的少量卡片用 `QGraphicsDropShadowEffect`（多了掉帧，最多 10 个）。
2. QSS **没有 CSS 变量/嵌套** → 用 Python 生成，等价能力。
3. 顶部标题是 `n-gradient-text`（蓝色渐变）→ 用 `QPainter` 画 `QLinearGradient` 文字（1 小时）。
4. 动画：Naive UI 的过渡（弹窗淡入/tab 切换）→ Qt 用 `QPropertyAnimation`，只保留 2~3 处必要的。
5. **无法 100% 逐像素一致**；D4 若要求高保真则需要自绘控件（+10~15 人日）。

---

## 2. 交互设计

### 2.1 首页：双模式卡片网格

```
┌────────────────────────────────────────────────────────────────────────────┐
│ [logo] Xuan-s-UltilityAutoNaruto   ● 已连接   ⟳  📷  📁  ⚙  ↻  GitHub  ?  │
├────────────────────────────────────────────────────────────────────────────┤
│  ┌账号配置┐ 任务预设                                    [ + 新建账号配置 ] │
│                                                                            │
│  ┌────────────────┐ ┌────────────────┐ ┌────────────────┐                 │
│  │ ███ 实时画面 ██ │ │  ░░ 默认封面 ░░ │ │ ███ 实时画面 ██ │  ← 16:9 封面     │
│  │ █  ● 运行中   █ │ │  ░ [ 雷 ] ░░░ │ │ █  ⏸ 已暂停   █ │                 │
│  ├────────────────┤ ├────────────────┤ ├────────────────┤                 │
│  │ 玄不救非        │ │ 雷电2号         │ │ 小号A           │                 │
│  │ Config_1        │ │ Config_2        │ │ Config_3        │                 │
│  │ 6/14 · 下次05:01│ │ 未启动          │ │ 下次 05:01  ▶   │                 │
│  └────────────────┘ └────────────────┘ └────────────────┘                 │
└────────────────────────────────────────────────────────────────────────────┘
```

实现：`QScrollArea` + `QGridLayout`（按可用宽度算列数后重排；**不要用 FlowLayout**，原因见 §10 踩坑 1）。

### 2.2 详情页（继承现有三栏，降低学习成本）

```
┌ ← 返回   玄不救非 · Config_1        ▶ 启动   ⏸ 暂停   📷 截图   ⚙        │
├──────────┬─────────────────────────────────────────┬────────────────────┤
│ 任务配置  │ [任务详情] [总览] [日志] [预设]          │ 实时日志            │
│ ▸每日(12)│                                         │ 20:04:12 INFO ...  │
│ ▸每周(6)  │        （当前 tab 的内容）              │ 20:04:13 DEBUG ... │
│ ▸活动(4)  │                                         │ （可折叠为窄条）    │
└──────────┴─────────────────────────────────────────┴────────────────────┘
```

- `QSplitter` 三栏（可拖拽、记住宽度）；右栏日志可折叠（对应现在日志面板的展开/收起）。
- 任务树：`QTreeWidget`（分组 + 启用/禁用 + 右键"立即执行/查看日志"）。

### 2.3 实时封面的技术方案（这是后端最大的新增点）

**问题**：现有 `GET /api/device/{config_id}/screenshot` 返回 **base64 PNG**（1600×900 PNG ≈ 1~3MB），
一轮 6 张卡就是 10MB+ JSON，且 `_capture_frame` 每次要新建 Device（几百 ms~数秒）——**不能拿来当实时封面**。

**方案（三层）**：

1. **最新帧缓存**（`scheduler_service._last_frame[config_id] = (ts, jpeg_bytes)`）：
   任务循环本来每帧就会截图做识别，顺手把帧压成 320×180 JPEG（≈20KB）存进缓存，**额外成本 ≈ 0**；
2. **缩略图接口** `GET /api/device/{config_id}/thumbnail`：
   缓存新鲜（<3s）直接返回 JPEG；过期才主动截一帧（每配置加锁 + 2s 超时 + 最短 2s 间隔），返回 `image/jpeg`；
3. **UI 策略（D2：按焦点/可见性分级）**：

   | 窗口状态 | 运行中卡片 | 未启动卡片 | 已暂停卡片 |
   |---|---|---|---|
   | 可见 + 有焦点 | **1 fps** | 默认图（不发请求） | 最后一帧 + 灰度蒙层（不刷新） |
   | 可见 + 无焦点 | **0.5 fps**（2s 一帧，细则待定，见 §9.2） | 默认图 | 最后一帧 |
   | 最小化 / 隐藏 | **停止**（计时器 `stop()`；恢复可见时立刻补一帧） | — | — |

   并发上限 3（`QThreadPool`）；同一卡片同时只有 1 个请求在飞；单次超时 2s 静默跳过（下一拍再试）。

> 这套设计让"实时画面"在正常使用下**几乎不增加 CPU**（复用识别帧），代价是 20KB/配置的内存。

---

## 3. 后端新增能力（隐性成本都在这）

| # | 能力 | 改动 | 人日 | 风险 |
|---|---|---|---|---|
| B1 | 缩略图接口 + 最新帧缓存 | `backend/api/device.py` 新路由；`scheduler_service` 截图路径写缓存；`resources` 出 JPEG | 2~3 | 低（复用现成帧） |
| B2 | 模拟器启停 API | `Screen/*.py` 的 `start_emulator/stop_emulator` **已存在**（LD/MuMu 各有 console 命令），只缺 API 暴露与"未初始化时的临时实例"路径（照抄 `_capture_frame` 的写法） | 1~2 | 中（需处理"模拟器未安装/未运行/端口占用"） |
| B3 | 启动火影 | `adb shell monkey -p com.tencent.KiHan 1` + 等待可识别场景（复用 `Recognizer`） | 1 | 低 |
| B4 | 一键启动链 | 编排 B2+B3+调度器启动，WS 事件推每步进度（`launch.progress`），失败可中断、可重试 | 2~3 | 中（时序/重复启动） |
| B5 | 运行结束自动关闭模拟器+XUAN | `setting.ini` 两个新键（`任务结束关闭模拟器` / `任务结束退出程序`），调度器收尾钩子；判据复用现有"任务运行结束通知" | 2 | 中（误关风险，需二次确认+仅手动开启） |
| B6 | 预约启动 | 按配置存"每天 HH:MM 启动三件套"，复用调度器 `TimerThread` 扫描 | 4~5 | 中（与手动启动互斥） |
| B7 | CPU/内存监控日志（Todo 待测试项） | 复用 `backend/services/system_monitor.py`（已存在），把快照写进日志 | 2~3 | 低 |

> B1~B4 是 S1 必需（卡片右键菜单直接依赖）；B5/B6/B7 归 S3。

---

## 4. 资源编辑器 Qt 化（Tier A/B/C）

### 4.1 子功能与工作量

| 子功能 | Qt 实现 | 人日 |
|---|---|---|
| 场景树 + 元素表格 | `QTreeView` + `QTableView` + `QAbstractTableModel`（天然虚拟化） | 4~6 |
| 底图显示 + 元素染色框 | `QGraphicsView` + `QGraphicsPixmapItem` + 自定义 item | 3~4 |
| 框选新建元素（拖拽建框/坐标换算/模板裁剪保存） | `QGraphicsScene` 事件 + `QImage.copy` | 4~6 |
| OCR 区域绘制/编辑 | 复用上一项 | 2~3 |
| 元素属性面板（动态表单/类型切换/校验） | `QFormLayout` + 复用主壳的表单生成器 | 3~4 |
| 元素迁移（多选/跨场景拖拽） | `QAbstractItemModel` 拖放 | 3~5 |
| 边管理（增删/方向/批量） | `QTableView` + 图形交互 | 3~4 |
| 图片上传/预览/缓存（替代 objectURL） | `QPixmapCache` + `requests` | 2~3 |
| 回归对照（与 Vue 版逐项） | `pytest-qt` + 手工核对 | 5~8 |

### 4.2 场景图的三种做法（D1）

| 档 | 做法 | 人日 | 代价 |
|---|---|---|---|
| **A 完整** | 移植 d3-force（约 200 行 Python，力导向 + 缩放/拖拽 + 双击进入） | +8~12 | 唯一"算法级"移植，回归风险最高 |
| **B 简化（推荐）** | 先用"左侧场景列表 + 右侧邻接表/矩阵"，把"看图"的需求降级；力导向作为 S2.5 追加 | +0（含在边管理里） | 可视化体验下降，但编辑能力不打折 |
| C 保留 WebView2 只跑场景图 | 不推荐——为了一个页面保留 516MB 的运行时 | +0 | 违背 ① |

- **Tier A（含完整力导向）**：37~55 人日
- **Tier B（简化场景图，D1=B）**：**29~43 人日** ← 建议
- Tier C（只读资源视图）：不推荐（编辑能力丢失）

---

## 5. 内部里程碑（单版本交付，不切发布）

> 按 D3：全部内容并在 v0.18 系列的下一个版本里发。下表只是内部顺序；
> **铁律：每个里程碑结束时应用都必须能本地跑起来。**

#### M1~M6「全 Qt 主壳 + 卡片首页」（52~66 人日）

| 步骤 | 内容 | 人日 | 验收 |
|---|---|---|---|
| S1.1 | P0 探针：缩略图接口原型、模拟器启停、Qt 内存基线 | 2 | 缩略图 ≤30KB/帧、Qt 空载 ≤140MB |
| S1.2 | 基座：`ui/` 目录、`theme.py`（token→QSS）、`widgets/`、`api/client.py`（HTTP+WS v1）、FlowLayout | 8 | 主题样张过目；WS 日志能落到控制台 |
| S1.3 | 主壳 + 卡片网格（双模式、封面、角标、右键菜单、详情页跳转） | 12~16 | 6 个配置的卡片正确显示状态；右键菜单全部可用 |
| S1.4 | 四页：日志面板 / 总览 / 配置详情（含参数面板动态渲染）/ 设置 | 15~20 | 与 Vue 版逐项对照（`docs/ui-parity-checklist.md`） |
| S1.5 | 弹窗：更新（提交列表/分支/回滚/进度）、启动引导、截图超限、确认框 | 5~6 | 更新全路径回归通过 |
| S1.6 | 后端 B1~B4 | 6~9 | 一键启动链从"点菜单"到"调度器运行"全通 |
| S1.7 | 打包过渡 + launcher 改造（不再 import webview，起 Qt 子进程；资源页仍起 WebView2 子进程） | 4~5 | 安装包 ≤150MB；冷启动 ≤5s |

**M6 结束时**：应用已全 Qt（资源页仍走 WebView2 子窗口），可本地试跑并量内存（预期日常 ≤300MB）。

#### M7~M8「资源子系统 + 删掉整套 Web 栈」（45~67 人日）

| 步骤 | 内容 | 人日 |
|---|---|---|
| S2.1a ✅ | **资源库只读浏览**（已落地）：场景列表+搜索 / 场景底图 / 元素表（类型/匹配/阈值）/ 元素图与属性；顶栏「场景资源」接线（`ui/views/resource_page.py`，`--page resource` 可截图） | 2~3 |
| S2.1b ✅ | **资源编辑（写接口接线）**：场景新增/改名/删除；元素改名/符号/阈值/OCR最低分/点击比例/ROI/绝对坐标编辑、「换图…」multipart 上传、删除元素；写成功后刷新并保持选中（`HttpClient.post_file`） | 2~3 |
| S2.1c ✅ | **新增元素 + 场景底图更换**：新增元素对话框（名称/类型/匹配/点击比例/可选图片）→ 建元素后两步上传图片；场景底图更换（multipart → 自动重新加载） | 1~2 |
| S2.1d ⛔ | **管理器对齐原前端**（2026-12-08 已删除：能力被场景图+编辑器覆盖，ElementDialog 保留）：状态栏/批量刷新/分页元素表 8 列含操作/场景弹窗/元素全字段弹窗（`ui/dialogs/element_edit.py`）/跳转边管理；真实后端 200 场景·962 元素·324 边验证 | 4~6 |
| S2.2a ✅ | **场景编辑器骨架**（已完成）：三栏布局/画布 fit·缩放·平移·拖入 PNG/元素树角标/场景名与识别/元素属性编辑/图片·匹配·OCR/选中标注绘制（S2.2b 交互按钮占位禁用） | 5~7 |
| S2.2b ✅ | **画布交互**（已完成）：ROI 拖拽框选（实时预览虚线）、坐标点选、Ratio 点选弹窗（允许越界、确定后立即保存）、模式提示/取消/切换元素退出（标注/图片/匹配/OCR/新建元素在 S2.2a） | 6~8 |
| S2.2b ✅ | **场景图力导向**（已完成并优化）：度归一化力导向（去中心拥挤）、单请求 `/resource/graph`、布局缓存/本地增删改、连线分级淡显+悬停点亮、抗锯齿/语义缩放、出边高亮、未实现边标红、无底图黄字、拖拽·平移·缩放、右键菜单、双击进编辑器；真实后端 200 场景/324 边验证 | 8~12 |
| S2.3 ✅ | 导航接线完成（顶栏→场景图→双击编辑器；编辑器返回场景图；资源管理器入口已删除）；`frontend/` 停止跟踪归 U4b-2（安装包不携带/SPA 中间件/webview flags 已在 U4b-1 完成） | 2~4 |

> **2026-12-08 用户约束**：资源系统必须与旧 Vue 前端功能一致，不允许半成品；
> 坐标/ROI/Ratio 必须支持**在底图/元素图上点选**（不能只让用户填数字）。
> 逐条功能与交互见 `docs/m7-resource-parity.md`（验收基线）。

**M8 结束时**：`frontend/`、node、WebView2、pywebview 全部删除，运行时只依赖 Python + Qt。

#### M9「Todo UI 项收尾」（8~11 人日）

B5 自动关闭（2）→ B6 预约启动（4~5）→ B7 监控日志（2~3）。**M9 结束时即可整包发布**（发布方式见 §8 的 `MIN_RELEASE_TAG` 一条）。

---

## 6. 打包与依赖收敛

1. `.venv-build` 安装 `PySide6-Essentials==6.12.1`（`requirements-dev.txt` 固定版本）。
2. `build/build_release.py` 增 `_prune_pyside6()`（白名单见 v1 方案 §5.1，实测 **62.9MB / deflate 26.4MB**），
   `_verify_runtime()` 增 `QT_QPA_PLATFORM=offscreen` + `QApplication([])` 自检（删过头构建期就失败）。
3. 解冻 launcher：去掉 `pywebview/pythonnet/clr_loader`；`webview.create_window/start` → `Popen(venv python -m ui.main --port N)`。
4. S2 后：删 `frontend/`（git 历史保留）、CI 去掉 node/vite/tsc 步骤、加 PySide6 + Qt smoke test。
5. `test_scene/verify_installer_size_trim.py` 增 PySide6 预算（≤65MB）与 `resources/icudtl.dat` 存在性断言。
6. 热更新：`ui/*.py` 与 `ui/resources/*` 全部 git 跟踪 → 与 backend 同一通道；**不需要再提交 dist**。

---

## 7. 回归与测试

| 脚本 | 断言 |
|---|---|
| `verify_qt_layering.py` | `ui/` 不 import `backend.*`；`127.0.0.1` 只在 `api/client.py`；`backend/` 不 import `ui.*` |
| `verify_qt_widgets_smoke.py` | offscreen 构造主窗/四页/三弹窗/卡片网格不抛异常 |
| `verify_qt_theme_tokens.py` | `theme.py` 的 token 与本文档附录 A 一致（防风格漂移） |
| `verify_qt_log_model.py` | 日志模型追加/上限/折叠/去重键/`beginInsertRows` 配对 |
| `verify_qt_card_home.py` | 双模式过滤/角标状态映射/右键菜单项与 API 的对应关系（纯逻辑，不真起窗） |
| `verify_thumbnail_api.py` | 缓存命中不触发截图 / 过期触发一次 / 并发只截一次 / JS 尺寸与质量 |
| `verify_launch_chain.py` | 一键启动的步骤顺序、失败中断、重复点击幂等（mock adb/模拟器） |
| `verify_ui_memory_budget.py` | 空载整树 ≤300MB（防回退） |

---

## 8. 风险与回滚

| 风险 | 概率 | 影响 | 对策 |
|---|---|---|---|
| 风格差异引起用户不满 | **高** | 高 | **M2 先出"主题样张"**（同页面 Vue/Qt 截图对比）让你拍板；token 全部集中在 `theme.py`，可随时调 |
| 一次性发版，3~4 个月没有可发布版本 | 高（已接受） | 中 | 铁律：每个里程碑都能本地跑；M2/M3 最先交付"能跑的壳 + 卡片首页"，便于及早纠偏 |
| **老用户热更新后白屏** | **高** | **高** | **发布时必须把根目录 `MIN_RELEASE_TAG` 提到新版本号** → `/check-update` 返回 `update_type=full`，强制走整包安装器。否则 0.18.2 的旧 launcher（冻结的 pywebview 包）热更新后没有 `dist` 可加载，直接白窗 |
| 一键启动/模拟器启停的兼容性（MuMu/LD 版本差异） | 中 | 中 | 复用现有 `_console_cmd/_manager_cmd`（已经在跑）；失败给明确原因，不静默 |
| 缩略图拖慢识别 | 中 | 中 | 复用识别帧；未运行不截图；1 fps + 单配置锁 |
| 裁剪 PySide6 过头 | 中 | 高 | 构建期 offscreen 自检（同现有 `_verify_runtime`） |
| 删 Vue 后老用户热更新白屏 | 中 | 高 | S1 期间保留 SPA 中间件与 dist；S2 用一个版本过渡后再删 |
| 资源编辑器重写引入识别配置错误 | 中 | 高 | 资源页的所有写操作先做 API 层单测；编辑后与旧库做 diff 比对 |

**回滚**：S1 期间 `setting.ini [助手设置] UI后端 = qt|vue` 可一键切回；S2 之后回滚 = 重装上一版安装包（`update_packages` 已有）。

---

## 9. 决策与剩余细节

### 9.1 已定（见 §0.4）

D1 完整力导向 ｜ D2 焦点/可见性分级 ｜ D3 一次性并在 v0.18 ｜ D4 QSS 近似。

### 9.2 只剩一个细节要你确认

**窗口可见但失去焦点时**（例如你切到火影窗口看战斗），运行中的卡片：

| 选项 | 行为 | 取舍 |
|---|---|---|
| **A（默认）** | 降到 **0.5 fps**（2s 一帧） | 画面仍有更新，截图负载减半 |
| B | **暂停刷新**（恢复焦点时立刻补一帧） | 最省，但你切回来会看到"冻住"的旧画面 |
| C | 保持 1 fps | 最简单，但你在玩游戏时它还在每秒截图 |

### 9.3 若想缩短工期，可削减项（按性价比排序）

| 削减 | 省 | 代价 |
|---|---|---|
| 场景图力导向改简化视图 | −8~12 人日 | 资源图可视化降级（编辑能力不变） |
| 预约启动（B6）延后 | −4~5 人日 | Todo 那条推迟 |
| 边管理降为只读（增删改用 API 脚本） | −3~4 人日 | 资源编辑少一项操作 |
| 监控日志（B7）延后 | −2~3 人日 | 排查死机少一路数据 |

### 9.4 版本号与发布方式

- 按你的要求不新起 `v0.19`：发布号走 **`0.18.x`**（当前 `0.18.2`，由 `commitizen bump --increment patch` 决定具体号）。
- **发布动作里必须包含**：把根目录 `MIN_RELEASE_TAG` 改成该版本号，并随 commit 提交（否则老用户会被热更新到"没有 dist 的新版本"→ 白屏）。
- 用户侧走「大更新」通道：下载 143MB 安装包 → 静默安装 → 自动启动（现有 `apply-release-update` 链路已支持）。

---

## 9.x 2026-12-08 第二轮补充（主题 / 控件规范 / 场景识别）

* **主题**：`theme.PALETTES`（light/dark）+ `theme_manager`；默认跟随 Windows，手动偏好持久化；
  所有自绘控件颜色走 token；顶栏日/月按钮（左键切换/右键跟随系统/浅色/深色）。
* **控件规范**：参数页输入/下拉/数字统一 26px、13px、dense 留白；compact 按钮同高；
  下拉框无滚轮；阈值数字框可用滚轮；标志元素绿色拨杆。
* **场景识别**：失败返回逐标志元素相似度/阈值/ROI + 热力图接口；编辑器人类可读展示，
  非 modal 热力图弹窗。
* **场景图**：度归一化弹簧 + hub 碰撞留白 + 连线分级淡显/悬停聚焦；实测中心集中度
  0.40→0.279、重叠对 723→535。

### 9.ai 2026-12-10 v0.19 状态一致性重构

* 调度器：`SchedulerStatus` 枚举（idle/starting/running/stopping/error）成为唯一源，
  `running` 只读派生；`report_loop_death`、`_stop_watchdog`、`_run_stop` 全部走状态机，
  循环死亡同时释放 OCR 活跃登记。
* 任务：`TaskStatus/TaskRuntimeState` 取代散落的 `current_status: int` 事实源；
  `current_status` 仅保留整数协议，失败任务由 `status==FAILED` 驱动 scan 跳过。
* UI：9 个每配置 dict/set 合并为 `ConfigUiState`，MainWindow 旧下标访问由
  `ConfigFieldView` 兼容；卡片状态优先读后端 `status` 枚举。
* 更新/回滚：`UpdateState` 单一对象，`UPDATE_STATUS` 是兼容视图；回滚不再维护 `_STATUS`。
* OCR/预览/设备：`OcrWorkerState`、`OcrRuntimeStatus`+`scheduler_lease`、
  `PreviewSession`、`DeviceHealth`、`ClickerState`。
* 回归：`verify_scheduler_state_machine.py`、`verify_task_state_enum.py`、
  `verify_update_state.py`、`verify_state_enums.py`、`verify_config_store.py`；
  全量 **126/126 PASS**（新增测试后预计 127+），pytest **123 passed / 3 xfailed / 3 xpassed**。

### 9.ah 2026-12-10 启动门禁失败状态收敛

* 根因：门禁失败只改 `self.running`，没有同步 `TaskStateStore` 的 running 快照，
  卡片显示“空闲”；暂停后旧快照又覆盖回来。
* 修复：`SchedulerService._mark_start_failed()` 同时清 running 快照/任务表；
  `_finish_lifecycle` 失败路径显式写 kind，直接 `start()` 也能保留 start_error；
  UI `_apply_snapshot` 中 start_error 优先于 running（任务级 alerts 不覆盖运行态）。
* 回归：`test_scene/verify_start_failure_state.py`。

### 9.ag 2026-12 架构审阅批 3 部分（pyproject / 文档 / ADR）

* 新增 `pyproject.toml`（dev extras：ruff/pytest/commitizen），发行包仍以
  requirements.txt / backend/requirements.txt 为真源；
* `memory-bank/techContext.md` 更新为 PySide6 Qt-only，删除 pywebview/Vue 开发命令；
* 新增 `docs/adr/0001-qt-only.md`、`0002-hot-update.md`、`0003-config-keys.md`、
  `0004-ocr-isolation.md`；
* 新增 `verify_docs_guard.py`：ADR 引用的 `verify_*.py` 必须存在、techContext 保持 Qt-only；
* CI 增加 `pytest -q --junitxml=log/pytest.xml` 与 artifact 上传。

### 9.af 2026-12 架构审阅批 2D/2E（ConfigStore / pytest）

* 新增 `ui/state/config_store.py`（纯 Python）：MainWindow 的 cards/snapshots/
  config_tasks/config_detail 四个缓存统一由 store 持有，属性 setter 兼容旧代码；
* 新增 `test_scene/verify_config_store.py`；
* 新增 pytest 收集入口 `test_scene/test_verify_runner.py`：HEAVY 默认排除、
  KNOWN_STALE 用 xfail(strict=False)，旧 `_run_verify_batch.py` 保留；
* `requirements-dev.txt` 增加 pytest，根目录新增 `pytest.ini`。

### 9.ae 2026-12 架构审阅批 2A/2B/2C（并发 / 关闭 / 契约 / 配置）

* 调度器：`RunToken` per-run 取消令牌（不改任务子类 `run()` 签名）、`PriorityQueue`
  内建 RLock、`ScanLoop` 非阻塞扫描锁。
* launcher：`/api/admin/shutdown` + 临时 token 优雅关闭；`/api/ready` 就绪轮询。
* 热更新：失败时用 `.update_backup` 自动还原本次覆盖文件，失败才提示手动回滚。
* 契约：OpenAPI 快照 `docs/openapi.snapshot.json`；`api→api` 6 对依赖显式允许列表。
* 配置：`ConfigService` 惰性单例、SQLite `user_version` 迁移、配置只读校验接口、
  Task 元数据一致性测试。

### 9.ad 2026-12 架构审阅批 1（CI / DB / UI 回执 / 分层）

* CI 删除 v18 已不存在的 `frontend` job 与 npm 安装；扩 ruff 到 ui/scripts，增加
  Qt offscreen 冒烟与每周定时任务。
* `ResourceDBManager.dispose_engine()` 统一 main / update / rollback 三处释放。
* `HttpClient.json_tagged` 请求票据（旧 `json_ready` 保留）；`MainWindow._on_parsed`
  改为 handler 注册表并接通 `screenshot_limit`；场景图删除回执必须由
  `_deleting_scene` 标记，改名/换底图不再误删节点。
* 补 `test_scene/verify_qt_layering.py`，把“ui 不得 import backend / 网络出口只在
  client.py”变成 AST 断言；用户提示文案显式允许。
* 删 `TASK_NAME_CN2EN_MAP` 死代码与 `pywebview` / `pythonnet` 死依赖。

### 9.ac 2026-12-09 第九轮现场（启动首条 WARNING / 预览不更新）

* `SettingsService.get` 增加 `default` 参数，`FinishActions.behavior` 不再在启动首条
  日志报 `takes 3 positional arguments but 4 were given`。
* `PreviewStream._give_up` 不再删客户端订阅：启动阶段取不到帧时保留订阅并按 1/2/4/5s
  退避重试，调度器进入 running 后自动恢复推帧；成功时清退避状态并重置 `_last_seq`。
* 日志由“实时画面停止”改为“暂不可用，保持订阅并退避重试”。

### 9.ab 2026-12-09 第八轮现场（拿饭_QQ 预约启动 / minitouch）

* 调度器启动/预约启动期间，缩略图/预览不得创建临时 Device（会 release 掉调度器的
  设备端 minitouch）；active 时只复用调度器 device，无帧返回 None。
* MiniTouch 重建内部最多 3 次握手重试 + 短等 adb；补回缺失的 `_wait_adb_device`。
* 启动就绪门禁在输入通道未就绪时主动 `ControlManager.recover_control()`，不再干等。
* 二级页启动中可点「取消启动」；`stop_async` 在 running 尚未置位时也能取消并收敛。

### 9.aa 2026-12-09 第七轮（用户反馈 1–9）

* 未知场景恢复前探测截图/控制/前台：游戏不在前台直接重启游戏，模拟器异常先重连再重启模拟器；
* 二级密码/GithubPAT 显示/隐藏双向切换，隐藏后空值保存不覆盖；
* 预约启动类型前置，一次模式支持 `MM-dd HH:mm` 且禁止过去，时间控件加宽；
* 卡片菜单按调度器状态只显示启动/暂停，菜单项压缩；日志打包仅单选，窗口可浏览日志文件；
* 普通按钮/输入框/下拉框/Tooltip 统一紧凑；配置页点击闪烁修复；
* 全部 QCheckBox 替换为方形初音色对勾 `CheckMark`；
* 运行结束后行为改为无/关闭模拟器/关闭程序/关机，旧布尔迁移，关机二次确认；
* 助手设置改为手写固定分区/字段，setting.ini 缺失回退 DefaultSetting。

### 9.z 2026-12-08 第六轮（用户反馈 1–8）

* 任务失败关闭后，用户手动执行会先清除本次运行失败标记并重试（自动激活仍尊重关闭）；
* 任务参数页返回/切任务/隐藏时自动保存；配置缺参数时从 DefaultConfig 补 schema 并返回真实 bool；
* MiniTouch 释放：10054 按连接断开降级；释放/残留清理前等 adb 重新发现设备，失败挂起重试；
* 日志面板取消省略号与 `×N` 折叠，正文自动换行完整显示；`LogRow.clock` 固定创建时时间；
  历史日志按 ts 归并与实时日志合并去重；主程序日志只留非配置级操作，配置级只进配置日志；
* 任务队列中栏 292→252px（预览同步），预约启动改为"一次 / 每天"两种模式。

### 9.y 2026-12-08 第三轮（用户反馈 1–6）

* 拨杆默认缩小到 30×14（约字体高度）；任务参数页参数名左对齐。
* 场景图顶部筛选（分类 + 场景名搜索）；节点条总览宽度上限 34px、间距加大；
  拖拽/平移快速绘制（49→7ms/帧）；悬停不再 tooltip。
* 缺图片标志元素识别安全跳过；调度器 `stop()` 直接调用路径也收敛 `stopping` 生命周期，
  修复"调度器已停止但卡片停在停止中"。
* 用户确认不再要求一屏全图：场景图首屏 `fit×1.8`（上限 1.2），拖拽平移查看全图；
  名称按字体可读性（≥10px）显示，边透明度分档 55/85/120。
* 参考旧 Vue3 `ResourceGraph.vue` 的 d3-force：所有边统一目标长度（不再按度数
  放大连线），斥力回到 -800~-1000 量级；任务队列去掉行内「执行」按钮，
  只留右键菜单，菜单项 padding 2px 更紧凑。

## 10. M1 / M2 实施记录（2026-12-06）

### 10.1 交付物

| 文件 | 作用 |
|---|---|
| `ui/__init__.py`、`ui/api/__init__.py`、`ui/widgets/__init__.py`、`ui/resources/__init__.py` | 包骨架 + 分层说明 |
| `ui/resources/theme.py` | 设计 token（实测色值）+ **QSS 字符串生成**（纯 py，无 `.qss`/`.ui`） |
| `ui/resources/icons.py` | SVG → 按颜色染色 `QIcon`（`SourceIn` 合成，一套图任意色） |
| `ui/resources/icons/*.svg` | 24 个 Material 图标（从前端现用的 `@vicons/material` 抽出） |
| `ui/resources/logo.ico` | 程序 logo（从 `frontend/dist/assets/ASDS-*.ico` 复制，避免 M8 删前端后丢图） |
| `scripts/extract_ui_icons.py` | 图标导出器（可增量补图标） |
| `ui/api/client.py` | HTTP（`QThreadPool`）+ WS（`QThread` 内 asyncio）+ **v1 信封协议解析** |
| `ui/widgets/cards.py` | 卡片（16:9 封面 / 状态角标 / 右键菜单 / 默认封面绘制） |
| `ui/widgets/table.py` | 通用表格模型（`SimpleTableModel` + 日志级别配色） |
| `ui/widgets/common.py` | QSS 属性刷新、图标按钮 |
| `ui/app.py` | 主窗：顶栏 + 双模式 tab + 卡片网格 + 控件样张 |
| `ui/main.py` | 入口：`--port / --demo / --screenshot / --offscreen / --size` |
| `test_scene/verify_qt_widgets_smoke.py` | **14 项**：token 一致性 / 主窗与双模式 / 卡片角标 / 图标 / 协议解析 / 去重键 |
| `docs/ui-m2-theme-sample.png` | 主题样张（1300×980） |

> 删除：`ui/widgets/flow_layout.py`（写完即被实测否决，见 10.3）。

### 10.2 实测数字（本机，2026-12-06）

| 项 | 数值 | 说明 |
|---|---|---|
| 简化探针（侧栏 + 2 表） | **107.6MB** WS | 首版探针，无卡片/无中文大字 |
| **真实主窗（卡片页 + 样张）** | **194.5MB WS / 95.2MB Private** | 构造后 72.2 / 37.2 → show 后 194.5 / 95.2 |
| 纯 `QApplication` | 43MB WS | Qt 地基（相对 Chromium 的 305MB） |
| 空窗 `show()` | +26.5MB | 与本机 QSS/透明背景无关（4 组对照一致） |
| 卡片区（6 张卡，修正后） | **+2.0MB** | 修正前是 **+107MB** |
| 控件样张（2 个表格） | +2.1MB | 表格是虚拟化的 |

**推算日总内存**：Qt UI 195 + backend 122 + other 37 ≈ **354MB WS**（现 670，−47%）；
若按 private 口径比，Qt 侧只有 95MB，落差更大。

> WS 里约 100MB 是 Qt DLL 的**共享页**（同一份 DLL 在多个 Qt 进程间共享），
> 与 Chromium 那套一样，任务管理器里看得见但系统只付一次。

### 10.3 踩坑记录（都写进了代码注释，防止回退）

1. **FlowLayout + QScrollArea = +107MB**：`heightForWidth` 与滚动条出现/消失互相触发，
   布局反复重排。改成「按宽度算列数 + `QGridLayout` 重排 + 列数没变就 return」后回到 +2MB。
   **不要**因为"优雅"换回 FlowLayout。
2. **`QScrollArea` 不会自动按 `heightForWidth` 给高度**：第二排卡片会被裁掉。
   现在由列数决定行列位置，网格自己算尺寸。
3. **`QLabel.setScaledContents(True)`** 会让 QLabel 每次重绘都重新缩放一次 → 去掉
   （封面本来就按 label 尺寸精确缩放过）。
4. **列数计算要预留滚动条宽度（14px）**：否则"内容变高→出滚动条→变窄→列数少→更高"
   会震荡。
5. **`GetProcessMemoryInfo` 要用 `wt.HANDLE` 作 restype**：`GetCurrentProcess()` 伪句柄
   被截断成 32 位会让结果恒为 0（探针第一版就踩了）。

### 10.4 顺带修的依赖问题

`requirements.txt` 里还留着 V1 的 **PySide6 6.9.1 + PySide6_Addons** 三行，而
`.venv-build` 里**从来没装过 PySide6**（所以安装包一直是 123MB、也确实没带 Qt）。
若直接 `pip install -r requirements.txt` 会装进 Addons（+150MB，含 QML/WebEngine，用不到）。

已改为：

```
PySide6-Essentials==6.12.1
shiboken6==6.12.1
```

并清理了 `.venv` 里 6.9.1 与 6.12.1 混装的残留（单版本 6.12.1 验证通过）。
**M8 还要做**：把这两个包装进 `.venv-build` + `_prune_pyside6()` + `_verify_runtime` 自检。

### 10.5 验证

- `test_scene/verify_qt_widgets_smoke.py`：**14 项 PASS**（CI 未装 PySide6 时整文件 SKIP）
- `ruff check ui scripts`：绿 ｜ `compileall ui`：绿
- `python -m ui.main --demo`：窗口正常，`--screenshot` 可复现产出样张
- 无后端时 `--port 4199`：能正常起窗、显示"未连接"、退出不挂死（WS 重连 3s）

---

### 10.6 二级页 + "现代化"控件选型（2026-12-06 追加）

按反馈：**首页只放卡片**（已在 §10.5 之后拆掉样张面板），任务队列与日志移到**点击卡片进入的二级页**。

**控件选型（用户要求"列出来我来决定"，最终选 A）**

| 方案 | 内存增量 | 安装包 | 工作量 | 结论 |
|---|---|---|---|---|
| **A. QListView + 自绘 delegate** | **≈0**（只有模型行对象） | 0 | 2~3 天 | ✅ **已选** |
| B. QAbstractScrollArea 全自绘 | ≈0 | 0 | 4~6 天 | 更强观感，暂不需要 |
| C. QTextBrowser 富文本 | 每 1000 行 +8~20MB（估） | 0 | 1~2 天 | ❌ 随文档线性增长 |
| D. QML/Qt Quick | +30~60MB 进程（估） | +25~30MB | 5~8 天 | ❌ 要恢复 Qt6Qml/Quick |
| E. 每行一个 QWidget | 50~200KB/行 | 0 | — | ❌ 禁止 |

**已实现**

| 文件 | 内容 |
|---|---|
| `ui/widgets/log_view.py` | `LogModel`（环形缓冲 800 行）+ `LogFilterProxy`（级别/关键字在**模型层**过滤）+ `LogDelegate`（时间戳灰 / 级别圆角色块 / 省略号）+ `LogView`（chips、搜索、跟随最新、平滑滚轮、右键复制、空态） |
| `ui/widgets/task_list.py` | `TaskModel` + `TaskDelegate`（卡片式行：任务名 + "优先级 00N · 下次执行" + 状态 pill + **悬停浮现的"立即执行"是画出来的，不是控件**）+ `TaskList`（点击命中判定、右键启用/禁用） |
| `ui/views/detail.py` | `DetailPage`：返回 + 标题/状态 + 启动/暂停/截图/参数 + `QSplitter`（任务分类树 / 任务队列 / 实时日志） |
| `ui/app.py` | `QStackedWidget` 承载首页 ↔ 二级页；点卡片进详情，返回回首页 |

**实测**：二级页（卡片网格未显示时）**92.2MB WS**；首页（卡片网格显示）**189.1MB WS / 89.3MB Private**。
两个页面都不随日志行数增长（模型 + 虚拟渲染）。

### 10.7 新发现：卡片网格本身是内存大头（M3.0 要改）

**现象（实测，逐项排除）**：

| 场景 | WS |
|---|---|
| 1 张卡 | 84.6MB |
| 3 张卡（2 行） | 188.0MB |
| 6 张卡（2 行） | 190.6MB |
| 6 个空 QFrame | 66.8MB |
| 6 个 QFrame + 1 个 QLabel | 76.0MB |
| 6 张完整 ConfigCard | **180.2MB** |

**≥2 行才触发**，且与 QSS 无关（去掉 `QLabel#CardCover` 规则 / `QFrame#Card:hover` / 全局
`border-radius` 四个变体实测都是 194~196MB，没有改善）。

**原型验证（同一个窗口、6 张卡、同样的视觉）**：

| 实现 | 构造 | show 后 WS / Private |
|---|---|---|
| 现在的"一行一个 QWidget 卡片" | 69.1MB | **187~195MB / 89~95MB** |
| **`QListView` IconMode + 卡片 delegate** | 47.5MB | **74.4MB / 36.0MB** |

**结论**：把卡片网格也改成"虚拟化列表 + 自绘 delegate"（和日志/任务同一套打法），
预期整窗 **−115MB WS / −53MB Private**，并且**配置数量再多也不涨**（100 个配置同样只画可见的几个）。
→ 列为 **M3.0**（优先于接后端数据）。

### 10.8 真正的元凶：字体回退（比卡片网格还贵）

M3.0 期间逐项归因发现：把 6 张卡片用 `QListView` + delegate 画出来之后，**窗口 show 仍然 +133MB**。
二分到 delegate 的角标绘制时：

| 阶段 | show 增量 | 内容 |
|---|---|---|
| stage1 | +27.1MB | 卡片底 + 封面（渐变/圆角/首字） |
| stage2 | +26.1MB | + 任务名（elide） |
| **stage3** | **+130.4MB** | **+ 状态角标（"● 运行中"）** |
| stage5 | +132.3MB | + 第二/三行 |

原因：**`● ○ ◐ ⏸` 这些符号在 `Microsoft YaHei UI` 里没有字形**，Qt 会去找
fallback 字体（Segoe UI Symbol / emoji 字体），一次就把字体回退链的引擎与缓存全建起来，
约 **100MB**。旁证：用 `Segoe UI` 画中文同样 +129MB（同一机制）。

**修法**：界面文案里**禁止**出现这类符号；状态圆点用 `QPainter.drawEllipse` 画。
改完后 stage3 = **+27.3MB**，整窗 196.9 → **90.4MB**。已加回归断言
`test_no_fallback_glyphs_in_ui_strings`（检查角标文案与顶栏连接状态）。

> 推论：以后新增任何图标/符号，要么用 SVG（`ui/resources/icons`），要么用 QPainter 画，
> **不要**往文字里塞特殊 Unicode 字符。

## 11. M3 实施记录（2026-12-06）

### 11.1 交付物

| 层 | 文件 | 内容 |
|---|---|---|
| 前端 | `ui/widgets/card_view.py` | `QListView(IconMode)` + `CardDelegate` + `cards_from_configs`（配置→卡片） |
| 前端 | `ui/widgets/cards.py` | 纯绘制：`CardData` / `draw_card` / `draw_cover`（delegate 与截图共用） |
| 前端 | `ui/api/thumbs.py` | `ThumbnailPoller`：只为**运行中**卡片拉缩略图，焦点 1fps / 失焦 2s / 最小化停表，失败释放 inflight |
| 前端 | `ui/app.py` | 配置列表→卡片、`scheduler.snapshot`→卡片+任务队列、WS 日志→二级页、右键动作接后端、焦点/最小化节流 |
| 后端 | `backend/services/frame_cache.py` | 最新帧缓存：**demand + 节流 + 复用识别帧**（无人看时零编码开销） |
| 后端 | `backend/core/legacy/Device.py` | `screen_cap` 增加 `frame_sink` 回调（缩略图数据源） |
| 后端 | `backend/services/scheduler_service.py` | 调度器把 `frame_sink` 挂到 `frame_cache.publish` |
| 后端 | `backend/api/device.py` | `thumbnail`（JPEG）、`emulator/start|stop`、`game/start`、`launch-chain`(+status) |
| 测试 | `test_scene/verify_thumbnail_api.py` | **15 项**：缓存/demand/节流/编码/路由/接线/启动链状态机 |
| 测试 | `test_scene/verify_qt_widgets_smoke.py` | 18 → **23 项**：新增 M3 接线（配置→卡片、snapshot→状态与任务、缩略图轮询器） |

### 11.2 实测（真机后端 + 真实配置）

| 项 | 结果 |
|---|---|
| 首页整窗内存 | **90.4MB WS / 46.8MB Private**（改造前 196.9 / 96.4） |
| 二级页内存 | ~92MB WS（纯绘制，无图片） |
| 配置加载 | `/api/configs/` → 6 个配置，卡片显示真实用户名 |
| 任务进度 | 调度器未启动时用配置详情算："任务 32/39"、"0/39"、"3/39" |
| 任务队列 | 39 个任务按类型分 5 组（每日 20 / 每周 11 / 每月 3 / 活动 3 / 周期 2） |
| 缩略图接口 | `200` + `image/jpeg` + `X-Xuan-Thumb: 1`（JPEG `FF D8` 开头，<60KB） |
| 关键回归 | `verify_layering_rules` / `verify_undefined_names` / `verify_api_contracts` / `verify_qt_widgets_smoke` / `verify_thumbnail_api` 全绿 |

### 11.3 踩坑（已修，写进注释）

1. **status 快照会清空任务列表**：`/api/scheduler/status/{id}` 的快照里没有 `tasks`，
   而 `_apply_snapshot` 无条件 `load_tasks()` → 把"配置详情兜底"渲染出来的 39 行冲掉了
   （表现为：刚打开是满的，一秒后变空）。修法：只有 `snap["tasks"]` 非空时才覆盖。
2. **一键启动链的调度器启动放到前端**：后端 `launch-chain` 只做"模拟器→等 adb→火影"，
   调度器由前端在 `phase=done` 时再调 `/api/scheduler/start`——后端保持单一职责，
   也避免 api 层互相调用。

### 11.4 真机验证暴露的两个 bug（2026-12-06 已修）

真机验证（`POST /api/device/Config_1/game/start` + 一键启动链）暴露两个问题，都不是"设计错"而是实现错：

1. **`启动火影失败: expected str, bytes or os.PathLike object, not list`**
   根因：`adb_env.build_adb_command(*args)` 是**变参**，而 `_launch_game` 传了一个 list →
   拼出 `[adb, ["shell", "monkey", ...]]`，`subprocess.run` 直接报这个错。
   修法：改为 `build_adb_command("shell", "monkey", ...)`，并加回归
   `LaunchGameArgvTest`（断言 argv 是**扁平字符串列表**、含 `-s <串口>` 与 `monkey`）。

2. **一键启动卡在"正在启动模拟器…"直到超时**
   根因：旧实现 `_with_device(cid, lambda d: d.start_emulator())` —— 为了发一条
   `ldconsole launch` 先构造了整个 `Device`（ControlManager 初始化 MiniTouch、
   ScreenManager 加载 `ldopengl64.dll` / MuMu DLL 并尝试连接）。**模拟器没开时这一步会阻塞很久**。
   修法（按用户建议）：新增 **`backend/services/emulator_control.py`**
   （`EmulatorController` 类方法 + `EmulatorTarget` 数据类），只做
   「读安装路径/实例索引 → 拼命令 → `subprocess.run(timeout=)`」，
   **完全不碰 Device/DLL**；`/emulator/start|stop` 与一键启动链都改用它。
   顺带修掉一个我自己标注过的简化：链路的"是否已在运行"改为按**配置里的串口**判断
   （`is_running()`），不再"有任何 adb 设备就当作已连接"。

**本机实测（探测脚本，不执行启动）**：

| 配置 | 截图模式 | 类型 | 控制器 | start argv |
|---|---|---|---|---|
| Config_1/2/3/5/6 | 4（雷电） | ld | ✅ `ldconsole.exe`（D:\...\LDPlayer9） | `launch --index <N>` |
| Config_4 | 3（MuMu） | mumu | ❌ **MuMu安装路径未配置** | `[]` |

→ 雷电可以一键启动；**MuMu 需要在设置里填「MuMu安装路径」**，否则报
"未找到模拟器控制台程序（mumu安装路径=未配置）"。

### 11.6 M4 第一批（2026-12-06）：正式入口 + 设置页 + 日志补齐

| 项 | 内容 | 文件 |
|---|---|---|
| **M4.0 正式入口** | `launcher.py` 现在默认拉起 **Qt UI 子进程**（`python -m ui.main --port N`）；`setting.ini [助手设置] UI后端 = qt/vue` 与 `XUAN_UI` 环境变量可切回 pywebview（回滚通道）；更新重启/`--autoclose` 同时支持 `window.destroy()` 与 `proc.terminate()` | `launcher.py` |
| **M4.1 设置页** | `GET /api/settings` 返回什么就渲染什么（**零硬编码**）：bool→复选框、含「路径」→文本框+浏览、含 PAT/Token→密码框、纯数字→数字框、「每日截图上限」最小 100、已知枚举→**可编辑**下拉；保存只提交改动项（一个键一次 PUT），失败不静默 | `ui/views/settings.py` |
| **M4.3 日志/目录** | 进入详情页拉 `/api/utils/log-history?config_id=..&limit=200` 补齐历史（毫秒/秒自适应）；卡片右键「打开日志目录」接 `/api/utils/open-log-dir`；顶栏刷新 = 配置+状态一起刷新 | `ui/app.py` |

顺带：详情页的启动/暂停/截图按钮、顶栏刷新/截图都接上了真实接口（不再是"未接"提示）。

**实测**：设置页在真机后端上渲染出 **14 项**（见 `docs/ui-m4-settings.png`，Token 已脱敏显示）；
`launcher.py --autoclose 15` 实测：后端就绪 → `UI 后端: qt` → `Qt UI 已启动 (pid=…, port=4199)`
→ 15s 后 `已结束 Qt UI 子进程` → 停 adb → 正常退出（exit=0）。

**新增回归**：`verify_launcher_ui_mode.py`（8 项：选择优先级/非法值回落/两种关闭句柄）；
`verify_qt_widgets_smoke.py` 扩到 **27 项**（设置页表单映射、只提交改动、空值校验）。

### 11.8 任务队列样式对齐原前端 + 全局 1.5× 缩放（2026-12-06）

**1) 修掉一键启动后的 409 刷屏**

现象：点"一键启动"后日志里连续几十条
`API 错误: POST /api/scheduler/start/Config_1 -> 409 调度器正在启动或已在运行中`。

根因：`_launch_poll` 每 800ms 拉一次状态，而 `_on_launch_status` 在 `phase == "done"` 时
**每次都再发一次** `/scheduler/start`；后端 `start_with_outcome` 对"已在运行"返回 409（设计如此），
于是每 800ms 一条 409。

修法（前端三层防重）：

* `_launch_phase[config_id]` 记住阶段，**到了 `done`/`error` 就停止轮询**；
* `done` 分支先看 `self._snapshots[cid]["running"]`，已在跑就**不再发** start；
* 新一轮"一键启动"开始时清掉上一轮的终态（`pop`）。

**2) 任务队列按原前端（`Dashboard.vue`）重做**

| 反馈 | 做法 |
|---|---|
| 优先级要写成 `[优先级] 任务名` | 主行 = `[001] 每日分享`（优先级灰色方括号 + 任务名加粗） |
| 下次执行要带日期 | 副行 = `下次执行 2026-12-06 05:01:00`（`_next_execute` 返回完整日期；卡片上仍只显示 `HH:MM`） |
| 不要悬停"立即执行" | 删掉画出来的按钮与点击命中，**只留右键菜单**（原前端也是右键） |
| 等待/就绪/执行要配色 | 实心 pill + 整行淡底 + 左侧色条：执行中 `#52c41a`/`#f6ffee`、就绪 `#faad14`/`#fffbe6`、等待 `#bbb`、失败 `#e53935`/`#fff1f0`、已禁用 `#d9d9d9`（与 Vue 版一致） |
| 任务队列固定宽度 | 中栏 `setMinimumWidth(px(360)) ~ setMaximumWidth(px(540))`，窗口变宽不会把行拉变形 |

**3) 全局 1.5× 缩放**

* `theme.SCALE`（默认 **1.5**，可用 `XUAN_UI_SCALE` 覆盖，限 1.0~2.0）；
* 所有代码里的像素尺寸走 `theme.px()`（卡片 450×369、日志行 42px、任务行 87px…）；
* QSS 模板仍按**基准像素**书写，最后由 `_scale_px_css()` 统一放大
  （`1px` 边框保持 1px，放大后更干净）；
* 窗口默认尺寸随之从 1300×860 提到 **1560×960**（`ui/main.py --size` 仍可覆盖）。

> 教训：delegate 里的 `setPixelSize(15)` / `QRect(..., 26)` 这类硬编码是缩放最容易漏的地方，
> 现在全部改成 `px()`；新增绘制代码也必须走 `px()`。

### 11.10 二轮反馈：缩放 1.25、设置页下拉、任务树/队列重排、日志滚轮（2026-12-06）

| 反馈 | 做法 |
|---|---|
| 缩放改成 1.25 | `theme.SCALE` 默认 1.25（`XUAN_UI_SCALE` 可覆盖）；窗口默认 1380×860 |
| "全局设置" ≠ "助手设置" | 页标题**跟 section 走**：只有一个 section 时直接用它的名字（`助手设置`），多 section 才叫"全局设置" |
| 更新源/OCR 设备/子进程要下拉框 | `CHOICES` 里的枚举项改为**不可编辑** `QComboBox`；**QSS 必须自己给箭头**（给 `::drop-down` 设了样式后 Qt 不再画默认箭头），新增 `icons/chevron-down.svg` + `QComboBox::down-arrow { image: url(...) }`（绝对路径，避免受工作目录影响） |
| 任务树太窄 / 子树缩进太大 | 左栏 170~300px；`setIndentation(px(10))`（默认 20）；`TextElideMode.ElideNone` + 允许横向滚动看全名 |
| 任务队列应默认展示全部（不按树选择） | 删掉"全部任务"节点；队列默认 = 全部**启用**任务；右上角新增「显示禁用」勾选；点分组才过滤 |
| 日志滚轮太慢（只能拖滚动块） | 新增 `_LogListView(QListView)` 重写 `wheelEvent`：**3 行/格**直接推进滚动条（触控板用像素增量）；删掉旧的 `view.wheelEvent = ...` 猴补丁 + `QPropertyAnimation` 缓动（那套实测几乎不动） |

顺带：布尔项保存时**保留原有大小写**（`setting.ini` 里既有 `True` 也有 `true`，不做无意义改写）。

### 11.12 A+B：参数面板 + 四个弹窗（2026-12-06）

**A. 任务参数面板（详情页 ⚙）** — `ui/dialogs/task_params.py`

* schema 来自 `GET /api/configs/default-tasks` → `任务.<名>.执行参数`，
  支持三类控件：`INT`→数字框（`最小值/最大值`）、`BOOL`→复选框、`COMBOX`→下拉
  （**`当前值` 是枚举下标**，所以提交的是 index 不是文本）；
* 当前值来自 `GET /api/configs/{id}` → `tasks.<名>.执行参数`，缺省回落 schema 默认值；
* 每个参数下面直接显示 `描述`（原前端也这么放，比 tooltip 好读）；
* **只提交改动项** → `PUT /api/configs/{id}/task/{名}/param/{参数}`，保存后回读配置；
* 没选中任务时点 ⚙ → 状态栏提示"请先在任务队列里选中一个任务"。

**B. 三个弹窗**

| 弹窗 | 文件 | 要点 |
|---|---|---|
| 更新 | `ui/dialogs/update.py` | 分支**按版本线推导**（`0.18.x → v18`，后端只放行同线 + dev，默认给 v17 必然被拒）；提交列表用 `SimpleTableModel`；热更新 `apply-update`、大更新 `update_type=full` 时**换按钮**为"下载并安装（大更新）"（热更新做不到）；进度 800ms 轮询 `update-status`；回滚走 `update-packages` + `rollback` |
| 启动引导 | `ui/dialogs/startup_notice.py` | `启动提示=True` 时弹一次；**15 秒倒计时**内按钮禁用、Esc 无效；勾「不再提示」写回 `启动提示=False`；Vue 版的"跳转反馈界面"改成「打开日志目录」（反馈弹窗还没迁移） |
| 截图超限 | `ui/dialogs/limit_notice.py` | WS `screenshot_limit` 事件驱动；**只能手动关闭**（无关闭叉、Esc 无效）；每配置每次运行只弹一次、多条排队（"另有 N 条待查看"）；一键关闭 = `PUT /api/configs/{id}/setting {key:"保存截图", value:0}` |

**顺手修的两处**

* `MainWindow.http` 属性：让 `--dialog` 样张脚本能复用真实 HTTP 客户端
  （之前硬编码 `None`，实机截图里一直显示"未连接后端"）；
* 更新弹窗 `http=None`（演示/截图）时不再连信号，也不会派发请求。

**新增回归**：`test_scene/verify_qt_dialogs.py` **11 项**（schema→控件映射、只提交改动、
COMBOX 提交下标、空 schema 占位、无后端可用、提交列表渲染、大更新换按钮、进度条、
截图超限幂等、启动引导倒计时、分支跟随版本线）。

截图：`docs/ui-m4-task-params.png`、`docs/ui-m4-update.png`（真机，GitHub 不可达时的真实报错）、
`docs/ui-m4-startup-notice.png`、`docs/ui-m4-limit-notice.png`。

### 11.14 三轮反馈：修两个真 bug + 界面职责重排（2026-12-06）

**Bug 1（严重）：`加载用户配置失败，将使用默认配置: maximum recursion depth exceeded`**

根因在 **WebSocket 日志 handler 的自我递归**：

```
Config.load_and_merge_config → logger.debug("成功加载用户配置文件")
  → WebSocketLogHandler.emit → 抛异常
    → except 里 logger.debug("WebSocket 日志入队失败")   ← 同一个 handler
      → 再进 emit → …… 直到 RecursionError
```

修法（`backend/api/ws.py`）：

* `emit` 加**重入保护** `_in_emit`（emit 内的日志直接丢弃）；
* except 里**不再用 logging**（会二次进入本 handler），改写 `sys.stderr`
  （launcher/uvicorn 已把 stderr 落盘，痕迹不丢），且只留前 5 条；
* 顺带修 `config_model.py`：except 分支原来**只打日志不赋值**（注释写着"将使用默认配置"
  但没真的回落），现在 `self.setting_dics = copy.deepcopy(default_config)`，并打 traceback。

**Bug 2：任务参数窗口一片空白**

`GET /api/configs/default-tasks` 返回的是 `{任务名: 任务字典}`（**外面没有 "任务" 包一层**），
而 UI 取的是 `schema["任务"][任务名]` → 永远取空。修法：直接用顶层字典，并保留
"如果有 `任务` 键就下钻"的兼容分支。

**界面职责重排（用户反馈 4/5/6）**

| 反馈 | 做法 |
|---|---|
| 任务树管启用/配置，队列只管状态 | 左栏树：右上「显示禁用」筛选 + 每个任务右侧**启用开关**（小圆点，QSS `[role="switch"]`）+ **点任务名直接打开任务配置**；中栏队列：只列已启用任务 |
| 队列行：`{优先级}{任务名}{任务状态}` / `下次执行:{日期}` / 右侧只有立即执行 | 状态 pill **紧跟任务名同一行**（不占右侧列）；副行 `下次执行: 2026-12-06 05:01:00`；右侧一个常驻「立即执行」（delegate 自绘 + `run_button_rect()` 命中测试，仍是零 widget/行） |
| 已连接/状态标志太高 | `setSizePolicy(Fixed, Fixed)`（之前是被布局纵向拉伸），顶栏高度 58→50、品牌字 23→19；tag QSS 也压到 12px/1px 内边距 |
| 截图/日志反馈依赖配置，应进二级页 | 从顶栏移除，移到二级页功能栏（📷 截图、📁 打开该配置日志目录） |
| 二级页 ⚙ 应打开"配置设置"而非任务参数 | 新增 `ui/dialogs/config_settings.py`：按 `GET /api/configs/{id}` 的顶层键自动生成表单（布尔/数字/文本），保存走 `PUT /configs/{id}/setting`，只提交改动项 |
| 二级页不该有主功能栏 | 顶栏只挂在**首页**（`home_page` 里），二级页/设置页各自带头部 |
| 卡片太大 | `CARD_W 300→240`、`CARD_H 246→212`、`COVER_H 169→135` |
| 首页要有"主程序日志" | 首页底部 `QSplitter` + `LogView`：WS 里 **config_id 为空**的日志进这里，连上时拉 `/api/utils/log-history?config_id=__global__`；二级页日志只收本配置 |

**顺带**：任务优先级改用快照的 `base_priority`（`priority` 是运行时动态值，可能为负且会变），
格式从 `[001]` 改成 `[1]`（基础优先级本来就有负数，三位补零会显示成 `[-05]`）。

截图：`docs/ui-m3-home-live.png`（含主程序日志）、`docs/ui-m3-detail-live.png`（树开关 + 行内状态）、
`docs/ui-m4-task-params.png`（真实 DefaultConfig schema，含任务介绍）。

### 11.16 四轮反馈：二级页头部/任务树/队列/日志面板细节（2026-12-06）

| 反馈 | 做法 |
|---|---|
| 二级页"未启动"标签把头部撑满；返回文字多余 | `setSizePolicy(Fixed, Fixed)`（同顶栏那次的根因：QLabel 被布局纵向拉伸）；返回只留图标，新增更粗的 `ArrowBackBold.svg` |
| 任务树标题太小 / 开关不直观 / 节点字小 / 子项太挤 / 宽度浮动 / 有滚动条 | 新增 QSS role `panel_title`（16px 粗体）；开关换成自绘 `LineSwitch`（绿色拨杆，`ui/widgets/switch.py`）；分组字 15px 粗、子项 14px、行高 34px；`setFixedWidth(px(210))`；横竖滚动条都关掉 |
| 队列标题小 / 宽度浮动 / pill 离按钮远 / 有滚动条 | 同样用 `panel_title`；`setFixedWidth(px(430))`；状态 pill **右对齐、距按钮 6px**；关掉竖滚动条 |
| 启动/暂停应合并成一个按钮 | `btn_toggle`：未启动=绿色 `PlayArrowOutlined`，运行中=红色 `PauseOutlined`，放在状态标签右侧 |
| 配置设置被解析成 JSON | 重写 `ui/dialogs/config_settings.py`，**逐字段**照 `AssistantSettingsPanel.vue`：调试模式(拨杆)/控制模式(下拉)/串口(文本+校验+获取设备列表)/截图模式(下拉 LD·MuMu…)/实例索引(数字)/扫描间隔(数字)/二级密码(六位校验)/保存截图·错误自动截图·自动更新(拨杆)/键位(只读数量)，另加「重启 ADB」「清理残留触点」 |
| 日志面板一堆细节 | 「跟随最新」→**自动滚动**；清空按钮 `variant="square"`（padding 0 → 图标居中）；日志字号 14→13、行高 26；级别色块加宽到 62px（容下 WARNING）、字 10px；**点被省略的行就地展开 3 行**（`LogDelegate.expanded` + `_LogListView.mouseReleaseEvent`）；右键新增**复制选中（多选）**；标题移到过滤项同一行（`LogView(title=...)`），删掉"与各配置的独立日志分开…"与"实时/最多保留800条" |
| 卡片重复显示 `Config_1 · 账号配置` | 删掉该行（顶栏 tab 已经区分），`CARD_H 212→186` |

**顺带**：`ui/widgets/switch.py`（`LineSwitch`）是新组件，后续任何"开关"都用它；
`ui/main.py --dialog config_settings` 可单独出图评审。

### 11.18 五轮反馈：API 契约 bug + 队列/卡片/日志细节（2026-12-06）

**Bug（用户报 422）：改名失败**

```
PUT /api/configs/Config_3/rename  → 422 Unprocessable Entity
```

后端签名是 `rename_config(config_id, req: UpdateConfigRequest)`，要 `{key, value}`；
UI 发的是 `{"username": ...}` → 缺 `key`/`value` 两个必填字段。

顺着这条线**把所有 UI→后端调用都核了一遍**，又发现：

* 「新建账号配置 / 任务配置」按钮**根本没接线**（`clicked.connect` 缺失），点了没反应；
* 其余调用（duplicate / delete / setting / task param / activation / execute /
  emulator / launch-chain / log-history / settings）路径与方法都对。

修法：改名改发 `{key:"用户名", value:...}`；新增 `_on_new_config`
（`POST /api/configs/` + `{username, config_type}`，按当前 tab 决定 持久/临时）。

**新增回归 `test_scene/verify_ui_api_contract.py`（6 项）** —— 这类问题以后不用手查：

1. 用 `ast` 扫 `ui/**.py` 里所有 `self._http.get/post/put/delete(...)` 的路径（支持 f-string），
   与 `backend.main:app` 的 OpenAPI 逐条比对**路径 + 方法**；
2. 若调用里给了 dict 字面量 body，检查它覆盖该接口 requestBody 的 **required 字段**
   （rename 那次就是漏了 `key`/`value`）；
3. 点名断言：改名必须带 `key`/`value`、新建按钮必须接线且发 `username`/`config_type`、
   配置设置必须从 `setting_dics` 读字段。

**其它反馈**

| 反馈 | 做法 |
|---|---|
| 队列行太宽、状态跑到右边 | 状态 pill 改回**紧跟任务名**（上一轮为了"靠近按钮"右对齐过头了）；队列固定宽度 430→390，窗口最小宽度回到 1380 |
| 配置设置点开空白 | `GET /configs/{id}` 返回 `{id, username, config_type, setting_dics, tasks}`，字段在 **`setting_dics`** 里；之前读顶层 → 一个字段都没有（只剩设备按钮） |
| 右键时选中被清空；Ctrl 点击也展开 | 右键现在只移动"当前项"、**不清多选**；展开只在"左键 + 无 Ctrl/Shift + 无拖动"时触发 |
| 卡片任务数另起一行且加粗 | 移到**名字同行右侧**、正常字重、灰色小字；副行没有内容就不画（不再显示"—"） |
| 级别 chip 缩成 D/I/W/E | 新增 `variant="chipmini"`（横向 padding **必须为 0**，否则字被 padding 挤没——第一次只改 minimumWidth，结果 4 个 chip 变成空圈）；单字母 + tooltip 全名 |

### 11.20 六轮反馈：队列收紧、日志级别列、配置设置改独立页面（2026-12-06）

**小改动**

| 反馈 | 做法 |
|---|---|
| 队列太宽、按钮要贴近状态 | 新增 `layout_row()`（delegate 画 / view 命中测试**共用同一份排版**）：`[优先级] 名字…… [状态] 一个字 [立即执行]`；队列固定宽度 390→**340**；按钮 84→76 |
| 行内 level 列也要省宽度 | 行内徽标从"整词色块 62px"改成 **20px 实心圆 + 单字母**（D/I/W/E，白字）；时间列 58→54，时间→徽标 4→2px，徽标→正文 8→4px，行左内边距 8→6px，正文多出约 55px |
| 任务参数弹窗的勾选 → 绿色拨杆 | BOOL 一律用 `LineSwitch`（去掉"开启/关闭"文字，只留描述） |
| 删除/确认框按钮太胖 | QSS 增加 `QMessageBox QPushButton, QInputDialog QPushButton { min-height: 26px; padding: 2px 14px; }`（全局 38px 是被主界面按钮撑出来的） |

**配置设置：从"弹窗 + 批量解析字段"改成"独立页面 + 手写分区"**

用户明确否掉了上一版（`ConfigSettingsDialog` 遍历 `setting_dics` 自动生成表单）：

* 位置：**叠加在"任务队列 + 实时日志"区域上**（`DetailPage.right_stack`），左侧任务树保持可见 —— 与旧版体验一致，不是新开顶层页面；
* 分区：连接（串口 + 串口列表弹窗、控制模式只读）/ 截图（截图模式、**实例索引按模式显隐**）/ 运行（扫描间隔）/ 账号（二级密码）/ 键位（打开键位配置）/ 诊断（清理残留触点）；
* **不再展示**：用户名、配置文件版本、配置类型、调试模式、保存截图；
* 串口从文本框改成下拉 + 「串口列表」按钮；**「重启 ADB」移进串口列表弹窗**；
* 「调试模式 / 保存截图」两个开关放到**日志面板顶部右侧**（`LogView.set_extra_widgets`，标签「调试」「存图」），切换即保存 `PUT /configs/{id}/setting`；
* 键位：`ui/dialogs/keymap.py` —— 先 `POST /scheduler/precheck`、再取截图当背景、10 个可拖拽圆钮、坐标存 1600×900 参考系；**拿不到设备/截图时直接拒绝**（提示"请启动模拟器并进入训练场的键位编辑页"），不做盲摆。

**任务树 Bug 修复**

* 点根节点只切换展开/收起，**不再筛选任务队列**；
* 树改成 `SelectionMode.NoSelection`，去掉那条灰色选中背景（只保留展开箭头）。

**新增/更新回归**

* `test_scene/verify_config_page.py`（8 项）：只显示手写字段、实例索引随模式显隐、只提交改动、串口/密码校验、键位坐标往返、无设备时不许保存；
* `verify_qt_widgets_smoke.py` 扩到 **31 项**（根节点点击不筛选 + 树不可选中 + 配置页叠加/返回）；
* `verify_ui_api_contract.py` 的配置页断言改指 `ui/views/config_page.py`；
* `ui/dialogs/config_settings.py` 删除；`--page config` 可单独出图评审。

### 11.22 七轮反馈：行布局反转、任务参数页、控件伸缩、滚轮防误触（2026-12-06）

| 反馈 | 做法 |
|---|---|
| 队列行改成 `[状态] [优先级] 名字  立即执行` | `layout_row()` 重排：pill 在最左，`[优先级] 名字` 紧随，按钮**跟名字走**（名字短就靠左，不再靠右对齐）；名字按剩余宽度 elide，按钮与**标题行**对齐（之前垂直居中会压住"下次执行"那行） |
| 任务参数窗口改成配置设置那种版式 | 新增 `ui/views/task_page.py::TaskParamsPage`：同样是"叠加在队列+日志区域"的页面（`DetailPage.show_task_page`），带 `返回任务队列` + 任务介绍 + 执行参数面板；`TaskParamsDialog` 删除 |
| 勾选框改绿色拨杆 | 任务参数页 `BOOL` → `LineSwitch`（配置页早就是） |
| 下拉框/文本框要伸缩 | 新增 `common.expanding()`（`SizePolicy.Expanding` + minWidth）+ `common.stretch_form()`（`AllNonFixedFieldsGrow`），配置页/任务参数页/设置页统一应用 |
| 数字框不允许滚轮 | 新增 `ui/widgets/spin.py::NoWheelSpinBox`：`wheelEvent` 直接 `ignore()`（交给页面滚动），按钮用 `NoButtons` |
| 日志面板「存图」→「保存截图」；最小宽度加大 | 标签改回 `调试模式 / 保存截图`，并给 label 设 `SizePolicy.Fixed`（否则被压缩成"保存"）；日志面板 `setMinimumWidth(px(640))` |
| 键位窗口一直卡在"检查串口/截图参数" | **路由匹配 bug**：`POST /precheck/{config_id}` 的响应路径以 `/precheck/Config_1` 结尾，`endswith("/precheck")` 永远不成立 → 改成 `"/precheck" in route`（失败回调同理） |

**回归**：新增 `TaskParamsPageTest`（4 项：schema→控件映射含拨杆/无滚轮数字框、只提交改动且 COMBOX 交下标、无改动提示、空 schema 禁用保存）；`verify_qt_dialogs` 删除已废弃的 TaskParamsDialog 用例；`--page task` 可单独出图评审。

### 11.24 八轮反馈：异步启停（202 + 阶段回报）+ 布局/控件/单实例（2026-12-06）

**A. 调度器启停全部改成异步（后端核心变更）**

旧实现：`POST /scheduler/start|stop` 是同步路由，内部要建 MiniTouch、跑
`subprocess.run(timeout=15)` 环境预检、等连点线程、join 任务线程（≤5s）——客户端 15s
超时必然 `Read timeout`。

新实现：

```
UI ──POST /start|stop──▶ async 路由：快速校验（404/版本拦截/409）后立刻返回 202
                         └─ daemon 线程跑真正的 start_with_outcome()/stop()
                              每阶段 _set_phase() → SchedulerState → WS snapshot + /status
```

* `backend/core/scheduler/state.py`：新增 `set_lifecycle(kind, phase, message, error)`，
  `get_status()`/`get_snapshot()` 都带 8 个扁平字段
  （`starting/start_phase/start_message/start_error` + `stopping/...`）。
  **`kind=""` 表示收尾**：`starting/stopping` 立刻为 False，但保留 `last_kind` 与
  phase/error —— 失败原因不会随收尾丢掉。
* `backend/services/scheduler/scheduler_service.py`（实为 `services/scheduler_service.py`）：
  `start_async()` / `stop_async()`（幂等：已在跑/正在停 → `already_running`；
  未运行 stop → `not_running`）、`_set_phase()`（锁外推快照）、`_finish_lifecycle()`。
  阶段：`start:version→device→stale_contacts→env→tasks→ready/failed`、
  `stop:begin→tasks→clicker→threads→release→stale→done/failed`。
* 路由：`start/stop` 都改 `async def`，受理返回 **202** `{ok,accepted,state}` +
  `Location`；`stop` 用 `peek_scheduler` 避免给未启动的配置建实例；未运行 stop 返回
  200 `{"state":"stopped"}`（幂等）。
* `destroy_scheduler`（删配置）**保持同步**：先 `join(_stop_thread, 5.0)` 再 `stop()`，
  否则设备/串口没释放就删文件。
* `SchedulerStatus` 是 `PassthroughModel(extra="allow")` → 加字段**不用改 pydantic 模型**。

**B. 前端配合**

* `_start_scheduler/_stop_scheduler`：POST 超时 10s（受理即可），本地立刻进
  `starting/stopping`（按钮置灰、状态栏显示阶段），200/202/409 都当"已受理"，409 走
  info 而不是报错；2s 兜底轮询 `/status` 直到收敛（最长 120s）。
* `_apply_snapshot`：按 `starting/stopping/start_error/stop_error` 派生卡片状态；
  **停止后 `card.cover=None`**（回默认封面）；失败 toast + 状态栏保留原因（方案 A）。
* `STATE_BADGE` 增 `stopping: ("停止中", "warning")`。

**C. 其余 11 条**

| 需求 | 做法 |
|---|---|
| 队列行 `[状态] [优先级] 名字` / 换行`下次执行` / 右侧「执行」 | `layout_row()` 改为左列两行 + 右列固定按钮（`RUN_W=px(60)`，文案「执行」），队列固定宽 `px(300)` |
| 配置/任务参数页**只覆盖日志面板** | 详情页三栏改 `QHBoxLayout`（树 202｜队列 292｜`right_stack` stretch），`right_stack` 只装日志/配置/任务页 → 顺带**去掉中间可拖拽灰条** |
| 返回按钮改纯箭头 | 两页的 `text_button("返回任务队列")` → `icon_button("ArrowBackBold","返回日志面板")` |
| 输入/数字/下拉**按内容收缩** | `common.fit_content(min_w)`（`Preferred`）+ `fit_combo`（`AdjustToContents`）+ `content_form`（`FieldsStayAtSizeHint`） |
| 数字框禁滚轮 | `NoWheelSpinBox.wheelEvent → ignore()`（滚动页面不再误改数值） |
| 日志默认自动滚动 | 取消勾选只由 `user_scrolled`（滚轮）与 `sliderMoved`（拖条）触发；程序 `scrollToBottom` 不再误关；进二级页 `reset_follow()` |
| 主窗最小/默认尺寸 | `minimumSize px(800)×px(520)`、默认 `px(1120)×px(560)`；队列/树/日志最小宽调优后 1380 宽即可完整显示 |
| 键位截图解码失败 | `GET /device/{id}/screenshot` 返回的是 **JSON `{"image": base64}`**，旧代码 `get_bytes` 直接喂 `QPixmap` 必失败 → 改 `get()` + `base64.b64decode` |
| 启动幂等 | `ui/main.py` 用 `QLocalServer("Xuan-UI")`：二次启动发 `raise` 后退出 0，已有窗口 `showNormal/raise_/activateWindow`；`launcher.py` 发现存活实例**直接退出**（不再弹窗杀进程），`--force-restart` 才走 kill |
| 截图成功/失败提示 | 新增 `ui/widgets/toast.py`（右下角、3s 自动消失、不拦鼠标、最多 3 条）；`save-screenshot` 的 `{ok,path}` / 500 `detail` 分别 success/error |
| 任务参数页/配置页的开关信号 | `field_changed = Signal(str, object)`（**值随信号走**，修掉两个开关串线）、`set_toggles` 用 `blockSignals` |

**回归**：新增 `verify_scheduler_async_lifecycle.py`（12 项）、`verify_toast.py`（6 项）、
`verify_keymap_screenshot.py`（5 项）；更新 `verify_api_event_loop_safety.py`（start/stop
改为"受理型 async"断言）、`verify_adb_ready_retry.py`（202）、`verify_task_state_store.py`
（生命周期字段）、`verify_qt_widgets_smoke.py`（+`Round8LayoutTest` 7 项）、
`verify_launcher_ui_mode.py`（+幂等/force-restart 3 项）。全量 **81 脚本**通过。

### 11.25 九轮反馈：6 个 bug + 卡片"正在执行" + 15fps 实时画面（2026-12-07）

**A. 六个 bug（都有明确根因，不是"再试一次"）**

| # | 现象 | 根因 | 修法 |
|---|---|---|---|
| 1 | 键位配置"截图解码失败（base64 非法）" | `GET /device/{id}/screenshot` 返回 **data URL**（`data:image/png;base64,...`），整串 `b64decode` 必炸 | 新增 `ui/api/image.py::decode_base64_image/to_pixmap`：剥 `data:` 前缀、去空白、补 padding |
| 2 | 截图已保存的提示跑到主界面、日志也进主程序面板 | ①提示是窗口级 `toast`，不分页面；②后端用模块 logger `DeviceAPI`，`extract_config_id` 取不到 id → 归到主日志 | ①新增 `_notify_config()`：只在**该配置的二级界面**开着时弹 toast，主界面只更新状态栏；②`save_screenshot` 改用 `cfg.logger`（→ `ConfigService.Config_x` 频道） |
| 3 | 模拟器已启动时点一键启动，报"调度器正在启动或已在运行中" | `start_async()` **先置 `running=True`**，而后台线程调用的 `start_with_outcome()` 入口第一句就是 `if self.running: return already_running` → 每次启动都自我否决 | `start_async` 不再预置 `running`（防重复靠 `_start_thread` 存活）；`_run_start` 遇到 `already_running` 视为"别人已启动成功"，不报失败 |
| 6 | 启动提示"正在检查版本…"很吵 | 版本检查阶段被当成用户可见的阶段文案 | 改成 `start:prepare`「正在准备启动…」，紧接着就是「正在连接模拟器（MiniTouch）…」 |
| 7 | 设置页 GithubPAT / MuMu / 雷电路径显示不全 | 表单 `FieldsStayAtSizeHint` + QLineEdit 默认 sizeHint ≈200px | `_widen()`：长字段 `setMinimumWidth(px(460))`（实测渲染 575px） |
| 8 | 任务参数改完保存、再点回去又变回原值 | `tasks[任务]["执行参数"][参数]` 是 **`{"当前值": …}` 字典**，页面当成标量：INT `int(dict)` 抛错→一律 0；BOOL `str(dict)`→永远关；COMBOX 找不到索引→永远第一项 | `TaskParamsPage._pick_current()` 统一拆 `当前值`（兼容扁平旧数据） |

> 第 3 条经真机日志确认：`Config_1` 在 14:26/14:28/14:29 反复出现「正在检查版本…」且**没有**后续阶段
> ——正是"受理 → 线程立刻判定已在运行 → 假失败 → `running` 复位 → 再点又受理"的循环。

**B. 卡片显示"正在执行 xxx"（替代运行时的"下次执行"）**

* `CardData.current_task`；快照里 `status == 0` 的任务名即当前任务；
* 运行中第二行显示「正在执行 追击晓组织」（主题蓝），非运行态仍显示「下次 05:01」；
* 文本走 `elidedText`，长任务名不会溢出版心。

**C. 15fps 实时画面（WS 推帧，取代 1fps HTTP 轮询）**

```
UI ──video.subscribe{config_id,fps}──▶ WS ──登记到 ConnState.video
                                          │
backend/api/preview.py 后台线程 30Hz 打拍 ─┘
   └─ 只对**运行中**的配置 screen_cap() → JPEG(卡片 320 / 二级页 640) → video.frame
```

* 为什么不用 HTTP：每帧一次请求要过 ASGI + 线程池 + single-flight 闸门，且
  `frame_cache.min_interval=0.7s` 天生到不了 15fps；
* **只推运行中的配置**：此时 device 已存在，`screen_cap()` 是 LD/MuMu DLL 的内存拷贝
  （2~6ms），不需要新建任何连接；未运行仍走原 1fps 缩略图；
* fps 策略：二级页 15fps（更清晰 640 宽）、卡片墙 10fps；窗口不可见/最小化时**不订阅**；
* 订阅挂在连接上，断线自动失效；重连后 `WsClient` 自动补发；
* 每配置一把**非阻塞**取帧锁：上一帧没取完就跳过（绝不排队堆积）；
* 连续 6 次取帧失败自动退订（不会无限刷日志）；
* 跨线程广播必须 `asyncio.run_coroutine_threadsafe` —— 用 `call_soon_threadsafe` 会造出
  没人 await 的协程，帧被静默丢弃（回归测试专门钉住这条）；
* 已经在推帧的卡片会从 HTTP 轮询集合里剔除，同一帧不会抓两遍。

**D. 回归**

新增 `verify_preview_stream.py`（9 项：编码宽度 / 订阅与上限 / 只推订阅者 /
运行中才抓帧 / 失败退订 / **0.7s @15fps 真的出 3~16 帧**）；
`verify_keymap_screenshot.py` +data URL 用例；
`verify_qt_widgets_smoke.py` +`Round9FeedbackTest`（6 项：参数拆 `当前值`、卡片当前任务、
订阅随页面变化、画面帧换封面、配置级 toast、设置页长字段宽度）。
分层规则要求"services 不得 import api"，推帧模块因此落在 `backend/api/preview.py`。
全量 **82 脚本**通过。

### 11.26 十轮反馈：画面一致性、卡片/二级页重排、6 个 UI 缺陷（2026-12-07）

**A. 画面"闪回一帧"的两个真因**

1. **两条取帧流时序错开**：识别线程与推送线程各调一次 `screen_cap()`，先到的推送帧
   可能比后到的识别帧旧；
2. **UI 侧混流**：卡片既收 WS 推帧（15fps）又收 HTTP 缩略图（1fps）。`_refresh_thumbs()`
   只是"以后不再请求"，**已在飞行中的响应**返回后 `_on_thumb` 无条件覆盖 `card.cover`
   → 旧帧盖新帧。

修法（按用户方案）：
* 新增 `backend/core/frame_hub.py`（core 层，`api/` 与 `core.legacy/` 都能用）：
  `publish()` 写最新帧并自增 `seq`，`take()` 在 **30ms** 内复用同一次截图；
* `Device.screen_cap()` 先 `take()`，命中直接返回；未命中才截图并 `publish()`。
  推送侧要"一定是新画面"时传 `allow_reuse=False`；
* `preview.py`：先查 hub，没有再截；payload 带 `seq`，**per-config 单调保护**——
  `seq <= last_sent_seq` 直接丢；
* UI：`video_frame(config_id, data, seq)` 带序号，`_frame_seq` 丢弃旧帧；
  `_on_thumb` 在"该配置正在推帧"时直接返回；订阅变化立刻重算轮询集合。

**B. 二级页实时画面（队列上方）**

* 新增 `ui/widgets/video_panel.py::VideoPanel`：**固定宽 + 16:9**（高 = 宽×9/16），
  等比居中不裁切，无帧时显示占位文案；
* 中间列结构改为 `[画面 272×153] → [任务队列 标题+计数] → [TaskList]`，
  宽度仍是原来的 292。

**C. 六个 UI 缺陷的根因**

| # | 现象 | 根因 | 修法 |
|---|---|---|---|
| 3 | 任务参数/配置设置的说明只显示两行半 | `form.addRow(QLabel(""), hint)` 把换行文本塞进**窄字段列**，Qt 的 `heightForWidth` 不参与行高计算 | 新增 `hint_label()/add_hint_row()`：说明**单独占一整行**（横跨两列），宽度够了行高才对 |
| 4 | 任务树只剩「任务(39)」 | `TaskStateStore.sync_task_state()` 只写 status/priority/activated/next_execute，**没有 group**；UI 用 `task.get("group") or "任务"` → 全塌进"任务" | 分组优先取配置里的「类型」→ 快照 group → "任务"；且配置到位后用"快照+配置分组"重建一次 |
| 5 | 暂停后一片纯灰、还显示下次执行时间 | `_default_cover_gradient(paused)` 是 `#bfbfbf→#8c8c8c`；"一个字+渐变"只在 `idle` 分支画 | 删除 `paused` 态（暂停=未运行=未启动），无画面时**一律**画"首字+渐变"；卡片按新布局重排 |
| 6 | 键位配置画面一片空白（不报错） | `canvas.setParent(None)` 会顺手把 canvas 从布局摘掉，随后 `layout().replaceWidget()` **落空** → board 从未被 `show()` | 画布放进 `QScrollArea`，由 `setWidget()` 负责显示；画布按视口等比缩放到 ≤1100px，整张截图可见 |
| 9 | 调开关反应慢、提示被裁切 | ①每次 PUT 后额外 `GET /configs/{id}`（1~2MB）；②toast 只设 `maximumWidth` 就 `adjustSize()`，宽度未定时换行行数算少 → 高度不足被父控件裁掉 | ①去掉回读，本地改缓存，失败才回滚；②先定标签宽度再算高度，`ToastManager` 用 `layout.sizeHint()` 定尺寸并夹紧在窗口内 |
| 10 | 截图只有日志没有提示 | 响应走 `_notify_config()`，只在对应二级页弹；叠加 #9 的裁切 | 请求时记录来源 `_pending_shots[cid]`；**顶栏截图是全局动作，一律弹 toast**；二级页 📷 仍只在本页弹；顶栏新增相机按钮（`_screenshot_current` 此前是死代码） |

**D. 其它**

* 主程序日志默认高度 `190px → 270px`（`log_panel` 最小 150px）；
* 任务队列的"下次执行"从 `YYYY-MM-DD HH:MM:SS` 缩短为 `MM-DD HH:MM`——252px 列宽下
  完整日期必然被省略成 "…"，而年份对该列表没有信息量；
* 卡片三态：`执行中`（黄，有当前任务）/`空闲`（绿，运行中但没任务）/`未启动`（红）；
  瞬态 `启动中`/`停止中` 与 `错误` 保留（启动要 10~30s，全显示未启动会让人以为没点上）。

**E. 回归**

新增 `verify_frame_hub.py`（9 项：30ms 窗口、seq 单调、跨配置隔离、
`screen_cap` 不重复截图、`allow_reuse=False` 必截）、`verify_video_panel.py`（4 项：
16:9、占位/换帧、二级页位置、状态切换）；
`verify_qt_widgets_smoke.py` +`Round10FeedbackTest`（10 项：分组来自配置类型、三态角标、
无灰度封面、旧帧丢弃、推帧时忽略 HTTP 旧图、说明整行铺开且高度足够、toast 不被裁切、
顶栏截图弹提示、调试开关不回读配置）。全量 **84 脚本**通过。

### 11.27 十一轮反馈：启动门禁、停止收敛、滚动/toast/列数（2026-12-07）

**A. 逐条根因**

| # | 现象 | 根因 | 修法 |
|---|---|---|---|
| 1 | 键位配置进去才发现拿不到截图 | 配置页直接创建对话框，预检在**对话框内**才跑 | 配置页先 `POST /scheduler/precheck`：有错误就不打开对话框（提示写在本页 + toast）；对话框补「重新获取画面」重试按钮 |
| 2 | 启动调度器前不检查模拟器/火影；一键启动进行中还能点别的启动 | 右键菜单无条件放行；`_on_launch_status` 在 `done` 上**每次轮询响应都重发** `/scheduler/start`（日志里那串"设置 控制模式"就是它） | 新增 `GET /device/{id}/runtime-state`（adb devices + `pidof com.KiHan`）；`_card_action_gate()` 给菜单置灰并附原因；启动前查状态，不满足就 toast 指路；`LAUNCH_ACTIONS` 互斥；`done/error` 只在**状态跃迁**时处理一次 |
| 3 | 一进二级页自动滚动就没了 | `_LogListView.wheelEvent` **只要收到滚轮就** `user_scrolled`：鼠标扫过日志区、或已在底部还往下滚，都会取消 | 只有"滚动条数值变小"（真的往上翻）才发信号；拖滚动条时"拖离底部才取消、拖回底部恢复" |
| 4 | 停止卡在"停止中"，卡片空闲但二级页执行中 | ①卡片用 `badge_for()`（运行+无任务=空闲），二级页用 `STATE_BADGE[state]`（=执行中）→ 两套口径；②停止线程若卡在 adb/设备释放，生命周期永不收敛 | 二级页改用**同一个** `badge_for()`；后端加 `_stop_watchdog()`（30s 未完成强制收敛成 `stop_error`）；UI 兜底轮询超时（120s）后本地强制退出瞬态 |
| 5 | 最小宽度只能放 2 张卡片 | `_update_grid` 用 `viewport().width()`：算 3 列时滚动条还没出现，真实可用宽度少 12px，最后一列被压到滚动条下 | 列数按 `viewport - 滚动条宽 - 4px` 计算；`rangeChanged` 时重算（带"尺寸未变就不设"防死循环） |
| 6 | 截图没提示、toast 重叠且臃肿 | toast 容器 `setFixedSize(layout.sizeHint())` 得到 **1×1**，气泡被父控件裁掉；`adjustSize` 在宽度未定前算高度也算少 | ①`Toast` 先定宽再 `heightForWidth`，气泡背景自绘；②`ToastManager` 手工从下往上排并让容器**覆盖全部气泡**（1×1 是"看不见"的真因）；③最多 3 条、超出顶掉最旧；④内边距/字号收紧（单行 35px 高） |

**B. 其它**

* `_on_launch_status` 的 `done` 分支现在会顺手 `_begin_lifecycle("start")`，让"一键启动→起调度器"这段也有阶段文案；
* `stopping` 的 UI 文案与卡片角标共用一份状态映射，杜绝"卡片说空闲、页面说执行中"。

**C. 回归**

`verify_qt_widgets_smoke.py` 新增 `Round11FeedbackTest`（6 项：底部滚轮不取消/上翻才取消、
toast 最多 3 条且不重叠不越界、1000px 下 ≥3 列、启动门禁（一键启动中/模拟器未开/火影未开）、
状态不满足时不发启动请求、键位预检失败不打开对话框）；
`verify_scheduler_async_lifecycle.py` 新增停止看门狗用例（13 项）。
全量 **84 脚本**通过。

### 11.28 十二轮反馈：输入通道纳入 watchdog、启动就绪门禁、键位截图门禁（2026-12-07）

**A. 用户提出的设计问题：minitouch 挂了，任务还在空转**

`MiniTouch.click()` 在"控制实例未就绪"时**直接 return**，连接断开（10053）也只是重建——
**没有任何人告诉调度器"点击器已经不能工作"**。用户要求把这件事纳入超时监视器，
让 watchdog 成为"调度器还能不能推进"的唯一判断者。

评估结论：**合理**，但必须做成一条**独立事故通道**，不能塞进 L1→L2→L3 画面升级链。
理由：watchdog 的定位就是"还能不能推进"；`attach_task/suspend/on_freeze/recovery_in_progress`
全部可复用，且能避免在几十个 `BaseTask` 子类里各自判断。

| 边界 | 处理 |
|---|---|
| watchdog 是画面驱动（自己截图），输入通道是事件驱动 | core 层加**健康总线**：MiniTouch 每次点击/重建写时间戳，watchdog 每轮读快照；不碰 `_recognize` 路径 |
| 空闲时不该打扰 | 复用 `_check_once` 的 `_current_task is None` 早退 |
| 不能用点 X / 重启游戏修输入通道 | `FreezeLevel.CONTROL_LOST` 独立分支：只等 minitouch 自愈，**不点屏幕、不重启游戏/模拟器** |
| 计划内重启会短暂断连 | 遵守 `is_suspended()` |
| 多配置并行 | 健康总线**按串口分桶**（A 挂了不影响 B） |

**B. 实现**

| 组件 | 内容 |
|---|---|
| `backend/core/control_health.py`（新） | `ControlHealthBus`：`report_ok/report_fail/report_rebuild/reset/snapshot(serial)`，存 ok/reason/since/streak/rebuilds |
| `MiniTouch` | ①`click/tap_command_batch/swipe` 的"未就绪/10053/异常"全部上报；②`_reconnect()` 成功/失败上报；③`release()` 复位；④**重连退避** 3/6/12/24→30s（以前没有冷却：游戏加载期每点一次就 kill 一次设备端 minitouch，形成"点一次重连一次"风暴）；⑤重建后用 `core.send("c\n")` 做**存活校验**（握手通过不等于活着）；⑥连续 4 次打一条 ERROR、8 次放弃 |
| `watchdog_service` | `FreezeLevel.CONTROL_LOST=5`；`_check_once` 在截图前先查健康总线，失效超过 `超时检测-控制失效宽限秒`（默认 5s）→ `_raise(CONTROL_LOST)` |
| `RecoveryController` | `_recover_control()`：等总线转 ok（≤30s）→ 恢复；超时 → `_fail()`（记录 + 桌面通知 + 快照 + `request_stop`） |
| `Device` | 新增 `self.serial`（健康总线分桶键） |

**C. 一键启动 → 立刻起调度器**

日志证据：`18:34:17` 起调度（`18:34:21` 画面还是「未知场景」），`18:35:08` 才到「登录界面-开始游戏」
并当场点击 → `18:35:18` 等待画面稳定超时 → `18:35:21` 起 minitouch 10053 风暴。
**根因**：设备一就绪就起任务，完全不看游戏是否到了能操作的画面。

`_ensure_game_ready()`（在 `watchdog.start()` **之前**执行）：
* 1.5s 节拍取帧识别（与看门狗同一套 `recognizer.scene`）；
* `登录界面*` → **自动点**「开始游戏」（≤3 次，防点不动时无限点）；
* 已知场景 + 连续 2 帧相同 + 非登录页 → 就绪；
* 预算 90s（配置项 `启动就绪等待秒`）用尽 → `game_not_ready` 失败 + 释放设备
  —— **不重启火影**（用户明确：一键启动本来就在重启它，再重启只会打转）。

**D. 键位配置：截图成功才进 + 过程可见**

`/scheduler/precheck` 为 adb 冷启动容错把"设备列表为空/查不到串口"降级成**警告**，
而配置页只看 `errors` → 模拟器关了也"预检通过"。结论：**预检通过 ≠ 能截图**。

* 配置页门禁改为 `GET /device/{id}/screenshot`（截不到 500 + 原因），成功才创建对话框；
* 拿到的图通过 `KeymapDialog(prefetched=...)` **直接使用**，不再截第二次；
* 过程可见：按钮置灰 + 4px 不确定态进度条 + 提示「正在检查模拟器并获取画面…（约 3~10 秒）」；
* 失败：进度条收尾、按钮恢复、提示写原因并 toast。

**E. 菜单**

`ACCOUNT_ACTIONS`/`PRESET_ACTIONS` 删掉「打开详情」（点卡片本身就进二级页）。

**F. 回归**

新增 `verify_control_health_watchdog.py`（18 项：总线状态/串口隔离、watchdog 宽限与守卫、
恢复分支自愈与超时停调度器、退避与存活校验）、`verify_game_ready_gate.py`（8 项）；
`verify_qt_widgets_smoke.py` 新增 `Round12FeedbackTest`（4 项）。
全量 **86 脚本**通过。

### 11.29 十三轮反馈：门禁太被动、控制失效刷屏（2026-12-07 现场复现）

**A. 现场日志（19:38 那一轮）**

```
19:38:20 等待火影进入可识别画面…
19:38:27 等待火影进入可识别画面（当前：未知场景）
19:39:32 检测到登录页，点击「开始游戏」(1/3)      ← 干等了 72 秒才等到登录页
19:39:34 点击「开始游戏」(2/3)  + MiniTouch 10053 → 重建
19:39:37 点击「开始游戏」(3/3)                    ← 这两次点击都撞在通道重建上，丢了
19:39:51 门禁未通过（等待 90s，画面：未知场景）
-------- 用户"暂停 → 再启动"之后 --------
19:40:11 检测到登录页，点击 (1/5)
19:40:33 火影画面已就绪：主场景
19:40:33~19:42:07  控制实例未就绪 × 12736 行（≈45 次/秒）
```

**B. 根因**

| 现象 | 根因 |
|---|---|
| 卡在登录页 70s、说"识别不到" | 一键启动后游戏停在**启动动画/公告页**（识别为「未知场景」），门禁只会干等。人在那儿会随手点一下屏幕 |
| 暂停+启动一次就好了 | 那 70 秒里游戏自己加载完了，第二次启动时已经到登录页 |
| 「开始游戏」点了 3 次都没进 | ①点击次数上限只有 3；②两次点击间隔 <2s，正撞上 minitouch 重建（10053）；③`click()` 在通道未就绪时**直接 return**，调用方当成"点过了"，次数被白白消耗 |
| 1.2 万行 WARNING | 控制实例失效后，元素搜索循环（`_search_loop` + "画面已稳定"立即返回）以 ≈45 次/秒重试；`ControlManager.click` 与 `Device.screen_size` **每次都打一条 WARNING** |

**C. 修复**

1. **门禁主动推进**：画面持续未识别 ≥10s 就点一次屏幕中央（最多 3 次），打发启动动画/公告；
2. **点击计次更真实**：`「开始游戏」`上限 3→5、间隔 ≥4s；通道未就绪时**不计次**、等它恢复（`_control_ready()`）；
3. **失败原因更具体**：超时提示带上"最后画面 + 已点开始游戏 N 次 + 点中央 N 次"；
4. **告警降噪（边沿触发）**：`ControlManager` 的"未就绪"每个状态变化只报一次（附原因：`已释放=… 核心=空/在`），恢复时打一条 INFO；`Device.screen_size` 的回退分辨率告警同样只报一次；
5. **失败即降速**：`Device.click` 失败时 sleep 0.4s，把上层空转从 45 次/秒压到 ~2.5 次/秒；真正的"输入通道失效"仍交给 watchdog 的 `CONTROL_LOST` 停任务。

**D. 回归**

`verify_game_ready_gate.py` 11 项（新增：未识别时点中央推进、通道未就绪不消耗点击、点击间隔生效）；
`verify_control_health_watchdog.py` 20 项（新增"刷屏护栏"：50 次失败只 1 条 WARNING、恢复后再失效再报 1 条、
失败降速、分辨率告警边沿触发）。全量 **86 脚本**通过。

### 11.30 十三轮补：minitouch「重建→几秒后再断」的死循环（实测定位）

**A. 复现与现象**

用户复测一键启动，日志呈现稳定节律：

```
20:09:40 点中央 (1/3)     ← 没事
20:09:51 点中央 (2/3)     ← 10053 断线 → 重建成功
20:10:08 点「开始游戏」    ← 10053 断线 → 重建成功
20:10:13 点「开始游戏」    ← 没事
20:10:17 点「开始游戏」    ← 又断 → 重建
…
```

即 **每次重建后"第一下能点、4~8 秒后再点必断"**。设备端 `pidof minitouch` 在正常阶段
是稳定的单个 pid（实测 2786 长时间不变）。

**B. 根因**

`MiniTouch._reconnect()` 里在"停旧核心"时调了 `core.stop()`，它会 `pkill minitouch`；
而紧接着新建的 `MiniTouchCore.__init__` **自己也会** `kill → start`。我们这条 `pkill`
在 adb 忙（截图/推送/连点并发）时会晚几秒才落地，正好打断刚建好的新进程 →
下一次点击 10053 → 又重建 → 再发一条迟到的 `pkill`…… 自我维持的死循环。
v0.17.49 的"先停后建"只解决了"立即生效"的版本，没覆盖"延迟生效"的版本。

**C. 修法**

1. 新增 `_detach_core()`：**只关本地 socket**，设备端进程交给新核心的 `kill → start`
   （同一次连续 adb 调用，顺序可靠）；`_reconnect()` 改用它；
2. 新增 `MiniTouch.detach()`：连点器 `MINITOUCH_MAX_LIFETIME`（180s）定期刷新也改走它
   （原来 `release()` 会 kill，刷新时同样有这个竞态）；
3. 重建后**延迟二次校验**（`_REBUILD_SETTLE_CHECK = 1.2s`）：握手成功后再发一次
   `c`，若已断则按失败处理（让退避接手，而不是"假成功"后等下一次点击才发现）；
4. 重建后 `_check_single_minitouch()`：设备端存在多份 minitouch 时告警——多实例会互相
   顶掉同一条 adb forward，这是同一个"点两下断一次"现象的另一成因。

**D. 我的实测（用接口跑的，不是看你的日志）**

| 场景 | 结果 |
|---|---|
| `POST /device/Config_1/launch-chain`（模拟器从关到开）→ `POST /scheduler/start` | 门禁 3 次点中央 → 登录页 → 点开始游戏 → 主场景，全程 **0** 次重连 |
| 之后连续跑满一个任务周期（任务集会所 32.8s，7 次点击） | **0** 次重连 |
| 运行中用 `adb shell pkill minitouch` 模拟外部打断 | 恰好 **1** 次重连，随后 7 次点击全部正常，任务 25s 完成 |
| 停调度器 → 重启游戏 → 再起调度器 | 门禁 40s 内通过（点中央×2 + 点开始游戏×1），**0** 次重连 |

回归：`verify_control_health_watchdog.py` 22 项（新增"重建不许 kill 设备端进程"、
"detach 不 kill"）；全量 **86 脚本** PASS。

### 11.31 十四轮反馈：首页顶部"状态横条"并入日志（2026-12-07）

**问题**：首页标签栏下方、卡片墙上方有一条 `QLabel` 状态横条（`self.status`），
它只显示**最后一条**消息，生命周期结束后没人清空 → "程序已经启动了，它还在等待…"；
而且挤占卡片区的高度。

**改法**（用户要求：状态只由卡片左上角角标表达，文案拆到日志里）：

* 删除该 `QLabel`（`ui/app.py` 首页布局）；
* `_status()` 改为"写日志"：
  - 一律写进**主程序日志**（带时间戳，追加流水，天然没有"残留过期状态"）；
  - 形如 `Config_1：…` 的配置级消息，若二级页正停在该配置，**同时**写进它自己的日志
    （带 `config_id`，日志面板可按配置过滤）；
  - 含"失败/异常/错误/断开/超时/无法/未就绪/取消"的文案记 **WARNING**，其余 INFO，
    便于用日志面板的 W 过滤；
  - 构造早期日志面板还没建好时退化为 `logging.getLogger("Xuan.UI")`，不丢消息。
* 顺带：`--screenshot` 一次性离屏渲染不再受单实例锁限制（否则主程序开着时自动化截图
  会被"已有实例"挡掉，本次验证就踩到了）。

**回归**：`verify_qt_widgets_smoke.py` 新增 `Round14FeedbackTest`（5 项：没有 status 横条、
文案进主日志、失败文案记 WARNING、配置级消息同时进该配置日志且不串页、开局提示不再挂在页面上）
+ 旧用例 `test_snapshot_marks_stopping_state` 改为断言日志内容。全量 **86 脚本** PASS。

### 11.32 尚未做（待办状态以 `docs/v18开发计划.md` §13.2 为准）

> 2026-12-07 收敛：本文件只保留设计细节，**统一待办清单**见 `docs/v18开发计划.md` §13.2。
> 仍开着的：**U3** M7 资源子系统、**U4b** M8 收尾（打正式安装包 + 删 `frontend/`，需用户决策）；
> `--screenshot` 已可绕过单实例锁（自动化出图）。

- **反馈弹窗**（生成反馈包）→ U1 ✅ 已实现（`ui/dialogs/feedback.py`：选项/打包/进度/打开目录）
- 设置页其它 section（`setting.ini` 目前只有 `[助手设置]`，多 section 会自动出现）→ U2 ✅ 已用回归确认
- 资源管理/场景图/场景编辑器 Qt 化（M7，37~55 人日）→ **U3 ✅ 完成（2026-12-08）**：
  * **S2.1d 资源管理器**对齐原前端（状态栏/批量刷新/分页元素表 8 列含操作/场景与元素全字段弹窗/跳转边管理；真实后端 200 场景/962 元素/324 边验证）；
  * **S2.2a 场景编辑器骨架**（三栏/画布 fit·缩放·平移·拖入底图/元素树角标/场景名与识别/元素属性/图片·匹配·OCR/选中标注）；
  * **S2.2b 画布交互**（ROI 框选/坐标点选/`RatioDialog` 点选弹窗·点后立即保存）；
  * **S2.2b 力导向场景图**（`force_layout.py` d3-force 参数移植 + `scene_graph_canvas.py` 节点/边/拖拽/缩放/右键连接·断开·删除/双击进编辑器/未实现边标红/底图探测；真实后端 200 场景/324 边验证）；
  * **S2.3 导航**：顶栏「场景资源」→ 场景资源图 → 双击进编辑器 / 工具栏进管理器；编辑器·管理器返回场景图。
  * 验收基线 `docs/m7-resource-parity.md`（全部切片 ✅）。

- **打包链路（M8）→ U4a ✅ 已修好并本机验证**：
  * `.venv-build` 装好 `PySide6-Essentials==6.12.1` + `shiboken6==6.12.1`（`requirements.txt` 同步去掉旧的 6.9.1/Addons 行）；
  * `build_release.py`：`_check_runtime_pyside` / `_prune_pyside6`（Qt 只留 Core/Gui/Widgets/Network/Svg + 平台/样式/图片/图标插件，省 112MB）/ `_verify_qt_runtime`（offscreen QApplication + SVG 图标）/ `_verify_runtime_source_paths`；
  * **关键修复**：`python312._pth` 增加 `..\..` —— 隔离解释器不认 `PYTHONPATH`/cwd，没有这行安装包会 `ModuleNotFoundError: backend`；
  * assemble 复制 `ui/` 源码 + `_check_release_ui`（release 内真实 `import ui.main`）；
  * 新增 `scripts/release_check.py`（36+ 项静态自检）与 `docs/release-checklist.md`。
  * 本机实测（2026-12-08）：runtime → launcher → assemble 全链 PASS；release 运行时 `import backend.main, ui.main` OK、`ui.main --demo` 能渲染界面、打包后端 `GET /openapi.json` 200。
- **U4b（v18 Qt-only 收口）→ U4b-1/U4b-2 ✅**：Launcher 去 Vue/pywebview 回退、后端删 SPA 中间件/静态托管、构建/安装包不携带 frontend（`_check_release_no_frontend` 硬闸）、`frontend/` 停止跟踪（本地目录保留，删除方式待用户 Q3）；只剩"打正式安装包"随 R2（用户确认后执行，本机 Inno Setup 6 已装）
- Todo 里 B5~B7：自动关闭模拟器+程序（T1 ✅）、预约启动（T2 ✅）、CPU/内存监控日志（System.log 已覆盖大半）

## 附录 A：设计 token（实测，来自现有前端源码统计）

```
主色 #1677ff(11)  页面底 #fafafa(10)  边框 #e8e8e8(10)  浅蓝 #e6f4ff(8)
危险 #e53935(8)   边框2 #e0e0e0(7)   危险2 #d03050(5)  次级底 #f7f9fc(4)
警告 #f0a020(4)   错误 #ff4d4f(3)    主色2 #2080f0(3)  成功 #52c41a(3)
警告2 #faad14(2)  成功2 #43a047(2)   次级底2 #f0f1f3(2)
字号基准 15px（App.vue themeOverrides：mini 12/tiny 13/small 14/medium 15/large 17/huge 20）
圆角 4px（按钮/输入）、6~8px（卡片）
```

## 附录 B：Vue → Qt 控件映射（全量）

| 现有 | Qt |
|---|---|
| `.topbar` + tooltip 图标按钮 | `QWidget` + `QHBoxLayout` + `QToolButton`（`QToolTip`） |
| `.config-type-tabs` | 自绘 `QTabBar`（或两个 `QToolButton` + 选中样式） |
| 配置卡片（新） | `QFrame` + 封面 `QLabel` + `QMenu`（右键） |
| 任务树 | `QTreeWidget`（分组/禁用/右键） |
| `n-data-table` | `QTableView` + `QAbstractTableModel` + `QSortFilterProxyModel` |
| 日志面板 | `QTableView` + 自定义 `QStyledItemDelegate`（级别染色/折叠） |
| 表单（设置/参数） | `QFormLayout` + 由 `DefaultConfig.json` schema 生成的控件 |
| `n-dialog`/`n-message` | 统一 `confirm()/notice()` 封装（`QDialog` 基类） |
| 更新弹窗 | `QDialog` + `QTableView`（提交列表）+ `QComboBox`（分支）+ 倒计时 |
| 场景图 | `QGraphicsView`（力导向或简化视图） |
| 场景编辑器 | `QGraphicsView` + 右侧属性 `QFormLayout` |

## 附录 C：图标清单（复用现有 ant 线性图标）

`Refresh / Camera / FolderOpen / Help / Hub / Settings / SystemUpdate / Play / Pause / Plus / Delete / Copy / Edit / MenuFold` + `GitHub`（SVG）+ 程序 logo（`frontend/dist/assets/ASDS-*.ico` 已在仓库）。
