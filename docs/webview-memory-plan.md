# WebView 侧内存优化方案（含"改用浏览器"对比）

> **状态**：分析 + 方案；**第 1 档（启动参数）与第 2 档（前端增量）已实施**，见 §7。
> 第 3~5 档（可见性降档 / 窗口解耦 / single-process）仍只是方案。
> **测量日期**：2026-12-05 ~ 12-06 ｜ 基线 `0.18.1`（`77b3ec19`，dev）
> **测量机**：Windows 10.0.26200 / pywebview **6.2.1** / WebView2 运行时 **159.0.4402.36**
> **探针**：`%TEMP%\xuan_probe\wv_measure.py`、`wv_dom_measure.py`、`wv_inject_rows.py`、
> `wv_api_levers*.py`、`wv_low_verify.py`、`wv_logpanel_func.py`、`edge_measure.py`、
> `edge_marginal.py`（仓库外，复现命令见附录 A）

---

## 0. 结论（先看这里）

| 问题 | 结论 | 依据 |
|---|---|---|
| WebView 能省多少？ | **实测可省 ≈ 50~130MB（占整树 380MB 的 13%~35%）**，其中"安全区"约 −56MB；再往下要么牺牲稳定性（`--single-process`），要么牺牲响应（冻结渲染进程） | §2 逐项实测 |
| 直接用浏览器会更省吗？ | **不会**。全新 Edge 打开同一页面 **618~802MB / 10~11 进程**，比 WebView2 的 **383MB / 6 进程** 高出一倍左右 | §3.1 + §3.2 |
| 为什么"看起来浏览器更省"？ | 因为浏览器那 300~500MB 的"地基"已经由用户日常使用付过了；新开一个 tab 只是**边际成本**（一个渲染进程）。实测这个边际在 Edge 里**甚至可能是负的**（-16MB，Edge 会换出/复用渲染进程），无法作为"更省"的证据 | §3.2 |
| 那该怎么做？ | **坚持 WebView2，按"低风险 → 中风险 → 架构级"三档推进**；前端只做增量治理（渲染进程从 96MB 长到 160MB 是唯一真实增长点） | §4 |
| 最大单笔风险收益 | **窗口最小化/隐藏时把 WebView2 降到 Low 档或挂起**：实测空闲降 **−95MB**，但页面会被"冻结"，恢复要等唤醒 → 必须与"窗口可见"绑定 | §2.4 |

**一句话**：WebView2 的 305MB 是 Chromium 的"地基"，换浏览器不会更便宜；能动的只有
①启动参数（−29~56MB，安全）②空闲时冻结/挂起（−95MB，需与可见性绑定）
③前端别让它越长越大（最多 −60MB）④极端情况 `--single-process`（−133MB，不建议默认开）。

---

## 1. 现状测量

### 1.1 三个基准场景（同一台机器、同一页面、profile 为空）

| 场景 | 进程数 | 合计 RSS | browser | renderer | gpu-process | utility×2 | crashpad |
|---|---|---|---|---|---|---|---|
| **WebView2 空页**（`about:blank`）＝地基 | 6 | **307.3MB** | 112.8 | 45.3 | 74.0 | 63.9 | 11.3 |
| **WebView2 + XUAN SPA**（14s 后） | 6 | **381~383MB** | 118 | 96~98 | 86 | 70 | 11 |
| **用户实机运行中**（约 30 分钟） | 6 | **482.4MB** | 132.8 | **160.2** | 105.5 | 69.6 | 14.2 |

由此得到两个关键读数：

- **地基 = 305MB**：即使什么都不显示，Chromium 的 browser / gpu / network / storage /
  crashpad 五个进程就要 300MB 左右。这部分与"页面写了什么"无关，**任何 Chromium 内核
  （WebView2 / Electron / 浏览器）都要付**。
- **应用增量 = 76MB（新开）→ 140MB（跑一段时间）**：渲染进程从 45MB（空页）涨到
  96MB（加载 SPA），再涨到 **160MB**（日志滚动 + 资源页 + 快照推送累积）。
  **这才是唯一有意义的优化目标**。

### 1.2 现场额外的两个事实

1. **profile 在临时目录**：实测 WebView2 的 `--user-data-dir=C:\WINDOWS\TEMP\tmpXXXX\EBWebView`
   （pywebview `private_mode=True` 的默认行为），退出即删。好处不留垃圾，代价是**每次启动
   缓存全冷**（JS 重新编译、ShaderCache 重建），启动 CPU/耗时略高；对 RSS 影响**未测出**
   （见 §4.3 的待测项）。
2. **进程数固定 6 个**，其中 `utility` 两个（网络/存储服务）各 40~48MB 与 22MB，
   `gpu-process` 74~105MB。注：GPU 进程的 `private` 提交量（120MB+）比 RSS 还大，
   说明它申请了不少显存/共享内存映射——这在"显存紧张的核显机器"上也是压力来源。

---

## 2. 实测：WebView2 内部的可省项（逐项）

命令统一为 `WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS=<args>`（WebView2 官方额外参数入口，
**不需要改应用代码**）；API 档需要拿到 `CoreWebView2`（见 §2.4 的实现约束）。

| # | 手段 | 实测合计 | 相对基线 | 进程数 | 评价 |
|---|---|---|---|---|---|
| 0 | 基线 | 383.1MB | — | 6 | — |
| 1 | `--disable-gpu` | 367.0MB | **−16MB** | 7 | ⚠️ 收益极小：GPU 进程仍在（软件栅格 49.8MB），还多一个 crashpad |
| 2 | `--in-process-gpu` | 353.9MB | **−29MB** | 5 | ✅ 风险低（GPU 线程并入 browser 进程：118→176MB） |
| 3 | `--disable-gpu --in-process-gpu --disable-features=AudioServiceOutOfProcess,CalculateNativeWinOcclusion,SpareRendererForSitePerProcess --disable-breakpad --disable-background-networking --disable-component-update --js-flags=--max-old-space-size=96` | **326.9MB** | **−56MB（−15%）** | 5 | ✅ 全部是官方 flag；建议作为默认档（需回归"滚动/动画/输入法"） |
| 4 | `--single-process` | **249.8MB** | **−133MB（−35%）** | 2 | ⚠️ Chromium 官方**不支持**；渲染/网络/GPU 全在一个进程，崩溃即整窗白屏 |
| 5 | `CoreWebView2.MemoryUsageTargetLevel = Low`（API） | **286~287MB** | **−94~95MB（−25%）** | 6 | ⚠️ 实测渲染进程被"冻结/丢弃"：一次 `evaluate_js` 正常返回，另一次**直接挂死 300s+** |
| 6 | `CoreWebView2.TrySuspendAsync()`（API，最小化时） | 未测（探针改用同步 `TrySuspend` 未找到，SDK 里是 `TrySuspendAsync`） | 预期接近 #5 | — | 📋 方案项，需实现后测 |

### 2.1 关于 #5 的两次实测（重要）

- 第一次（`wv_low_verify.py`）：设置 Low → 10s 后 `renderer` 进程**从列表消失**，合计
  381→287MB；此时 `evaluate_js("document.title")` 与 DOM 节点数都**正常返回**
  （说明页面没坏，只是被冻结/换出）；恢复 `Normal` 后合计 324MB（渲染进程重建 28MB，
  **相对基线仍有 −57MB**）。
- 第二次（`wv_low_detail.py`）：Low 之后**连续调用 `evaluate_js` 会把调用方挂死**
  （探针 300s 未返回，最后人工 kill）。

**结论**：`Low` 不是"轻量省内存"，而是"**空闲冻结**"。它对"用户正在看、日志在滚动"的场景
不适用；但非常适合"窗口最小化/隐藏"的场景（正文 §4.2 的第 3 档）。

### 2.2 为什么 `--disable-gpu` 几乎没用

GPU 进程从 86MB → 49.8MB，但**并没有消失**（Chromium 保留软件 GPU 进程做合成），
渲染进程还从 98 → 103MB。所以"关硬件加速省内存"是常见误解，本机实测只值 16MB。

### 2.3 为什么 `--single-process` 不建议默认开

- Chromium 明确标注不支持（"not intended for production"），WebView2 也未承诺；
- 实测能省 133MB（249.8MB / 2 进程），但任何一次渲染侧崩溃都会**连带窗口整个消失**；
- 对一个"挂着跑一整天"的自动化助手，稳定性优先。可做成**用户可选的低内存模式**，
  并在文案里写明风险（与 §4.4 的 `OCR低内存模式` 同一套交互）。

### 2.4 API 档的实现约束（给后续实现用，本次未改代码）

pywebview 6.2.1 的 `Window` 对象：
- `window.native` → `webview.platforms.winforms.BrowserView.BrowserForm`（WinForms 窗体）
- WebView2 控件是它的子控件：`for c in form.Controls: c.GetType().Name == "WebView2"`
- `ctrl.CoreWebView2` → COM API；但**只能在 UI 线程访问**（实测跨线程抛
  `CoreWebView2 can only be accessed from the UI thread`），必须
  `form.Invoke(System.Action(fn))`（`from System import Action` 需在 GUI 初始化后导入）
- 可用成员（实测 `dir(core)`）：`MemoryUsageTargetLevel`、`IsSuspended`、
  **`TrySuspendAsync`**（异步版）、`Resume` 在 `CoreWebView2Controller` 上

---

## 3. 「直接用浏览器」到底省不省

### 3.1 全新 Edge 打开同一页面（`--app` 窗口 + 临时 profile）

| 轮次 | 进程数 | 合计 RSS | 备注 |
|---|---|---|---|
| 第 1 次（SPA） | 11 | **637.5MB** | 渲染进程 **5 个**（95.6 + 46.4 + 43.9 + 41.2 + 34.2） |
| 第 2 次（空页 `about:blank`） | 10 | **802.1MB** | 波动极大（首启预渲染/辅助页） |
| 第 3 次（边际实验第 1 窗） | 11 | 635.1MB | browser 177 + gpu 86 + utils 93 + renderer 267 |

**结论：全新浏览器实例比 WebView2 多 250~420MB**，主要多在 browser 进程（177 vs 118）、
GPU（86 vs 86 相近）和**多出来的渲染进程**（Edge 会额外开 NTP/预渲染/辅助页）。

### 3.2 "我已经开着浏览器，再开一个 tab"（边际成本）

同一 profile 再开第二个 `--app` 窗口，实测合计 **635.1 → 618.7MB（−16.3MB，进程 −2）**：
Edge 把之前预渲染的渲染进程换出/复用了，**边际甚至为负**。

这说明"用浏览器更省"是个**错觉**：省下来的不是内存，而是"地基已经付过了"这个事实。
而且代价明确：失去单窗口应用形态、启动即连后端、单实例保护、更新后自动重启、
窗口层级/任务栏行为；后端仍在跑，浏览器 tab 关掉后用户看不到状态。

### 3.3 裁决

| 方案 | 相对现状 | 代价 | 结论 |
|---|---|---|---|
| 改用浏览器（用户自己开 tab） | 边际 50~150MB（且实测波动可正可负） | 丢应用形态/单实例/自动重启；需用户手动开；易误关 | ❌ 不推荐 |
| 全新浏览器窗口托管 | **+250~420MB** | 同上 | ❌ 明确更差 |
| 保留 WebView2 + 内部优化 | **−50~130MB** | 见 §4 各档 | ✅ 推荐 |
| 换原生 UI（Qt/Win32） | −305MB 地基 | 重写整个前端（Vue→Qt），UI/交互全部重做 | ❌ 成本远超收益 |

---

## 4. 方案（按风险从低到高，可分档独立上线）

### 4.1 第 1 档：启动参数优化（低风险，建议默认启用）—— **预期 −56MB**

- 在 `launcher.py` 起 WebView 前设置
  `WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS`（pywebview 会把环境变量透传给 WebView2，实测有效）：
  ```
  --in-process-gpu
  --disable-features=AudioServiceOutOfProcess,CalculateNativeWinOcclusion,SpareRendererForSitePerProcess
  --disable-background-networking --disable-component-update --disable-breakpad
  --js-flags=--max-old-space-size=96
  ```
- 预期：383 → **327MB**（−15%），进程 6 → 5。
- 代价/风险：GPU 并入 browser 进程后，**GPU 侧崩溃会带走窗口**（概率低）；
  `--disable-breakpad` 不影响 WebView2 自带的 crashpad 收集（实测 crashpad 仍在）；
  V8 堆上限 96MB 对当前前端（1.3MB bundle）足够，但**资源管理页大量元素列表**时要复测，
  否则可能触发频繁 GC（表现为卡顿）。
- 验证：①内存点：`System.log` 的 `XUAN rss` 对比；②功能点：日志滚动、资源页拖拽、
  输入法、右键菜单、窗口缩放。

### 4.2 第 2 档：可见性驱动的"空闲降档"—— **预期 −95MB（窗口隐藏/最小化时）**

- 实现：在 `launcher.py` 里通过 `window.native` 拿到 WinForms 窗体与 WebView2 控件
  （路径见 §2.4），做两件事：
  1. 窗口 `Resize`/`StateChanged` 变为**最小化**或"关闭到托盘"时：
     `core.MemoryUsageTargetLevel = Low` →（可选）`core.TrySuspendAsync()`
  2. 恢复显示时：`core.Resume()` + `MemoryUsageTargetLevel = Normal`
- 预期：最小化期间 383 → **287MB**（实测 −95MB）；挂起成功的话还可以再低（待测）。
- 代价/风险：
  - 冻结期间**前端不再消费 WS 日志**（后端照常在推）→ 恢复时日志会一次性涌入
    （现有 `MAX_LOG_PER_CONFIG=3000` + 800 行渲染上限能兜住，但要验证卡顿）；
  - `Low` 档下 `evaluate_js` 可能长时间不返回（实测挂死过一次）→
    **所有 `evaluate_js` 调用必须先切回 Normal**（pywebview 内部的 `dom`/`evaluate_js`
    接口在冻结时会阻塞，建议统一封装一层"确保清醒"）。
  - 实现必须走 UI 线程 `Invoke`，异常要吞掉（省内存失败不能影响窗口）。
- 前置条件：需要"关闭到托盘"这个交互（现在关窗 = 退程序，见 §4.5）。

### 4.3 第 3 档：前端增量治理（低风险，针对"运行越久渲染进程越大"）—— **预期 −40~60MB**

实测用户实机渲染进程 **160MB**（新开只有 96MB），多出来的 64MB 是前端状态累积。可做：

| 项 | 现状 | 建议 | 预期 |
|---|---|---|---|
| 日志面板渲染 | 800 行 DOM（上轮刚从 3000 降到 800） | 虚拟滚动（只渲染视口 ±20 行） | −20~40MB |
| Dashboard 轮询 | `Dashboard.vue:118` **每 5s** `loadTaskStatus()`（已有 WS 快照机制） | 改为仅首屏拉一次 + WS 快照驱动 | 少量（CPU + 数组抖动） |
| 任务列表响应式 | `scheduler_snapshot` 每次都整体替换深 ref | `shallowRef` + 局部更新（与日志同一套打法） | −5~10MB |
| 资源页图片 | `createObjectURL` 已 revoke（✅） | 增加"同时解码数"上限（如 6 张）+ 离开页面清空 | −5~10MB |
| 观测 | 无 | 调试模式里把 `performance.memory.usedJSHeapSize` 打进日志 | — |

- 代价：纯前端改动；虚拟滚动是唯一有交互回归风险的一项（滚动定位/选中复制）。

### 4.4 第 4 档（可选、需用户显式开启）：`--single-process` —— **预期 −133MB**

- 做成"**低内存模式**"开关（与 OCR 的 `OCR低内存模式` 同一套设置/文案风格）：
  开启后 `launcher` 追加 `--single-process` 重启窗口；默认关闭。
- 代价：Chromium 不支持组合，渲染/网络/GPU 同进程，**崩溃即窗口白屏**
  （后端仍在跑，日志/任务不受影响，但用户要重开窗口）。
- 必须先在目标机型实测三件事：中文输入法、`webview.evaluate_js`、崩溃后的恢复路径。
- **建议不要默认开启**。

### 4.5 架构级（如果要"最小化省最多"）：窗口生命周期解耦 —— 收益 −100%（窗口关闭后为 0）

- 现状：`webview.start()` 返回即 `proc.terminate()` 杀后端（`launcher.py:666-669`），
  也就是"关窗 = 退出程序"，所以没有"关掉 UI 但保持调度"的形态。
- 方案：把"窗口"与"后端"解耦——关窗时停止 WebView2（进程退出）而不杀后端，
  托盘图标保留；需要看界面时重新 `create_window`（约 1~2s）。
- 收益：不需要看界面时 **WebView2 的 380~480MB 直接归零**；这是唯一能"省到 400MB 级"的
  方案，但需要改 launcher 的生命周期与单实例逻辑，属于中等重构。
- 风险：更新重启、退出清理（adb kill-server）、托盘交互都要跟着改。

### 4.6 明确不做

| 想法 | 原因 |
|---|---|
| 改用浏览器/新浏览器窗口 | §3：多 250~420MB |
| `--disable-gpu` | 只省 16MB（§2.2） |
| 换 Electron | Electron 自带一份 Chromium（体积/内存都更大） |
| 换 Qt/原生 WebView | WebView2 已是系统组件，换别的 Chromium 壳只会更重 |
| 多开时共享 browser 进程 | WebView2 按 exe + 环境隔离，**不支持跨应用共享** |

---

## 5. 建议落地顺序

| 顺序 | 内容 | 预期 | 工作量 | 风险 |
|---|---|---|---|---|
| 1 | §4.1 启动参数（默认档） | −56MB（383→327） | 改 `launcher.py` 1 处环境变量 + 回归 | 低 |
| 2 | §4.3 前端增量（虚拟滚动 + 去掉 5s 轮询 + shallowRef） | −40~60MB（长跑后 160→100MB 量级） | 前端小改 | 低~中（滚动交互） |
| 3 | §4.2 空闲降档（需先有"最小化/托盘"语义） | −95MB（隐藏期间） | launcher 生命周期 + UI 线程钩子 | 中 |
| 4 | §4.5 窗口/后端解耦（托盘常驻） | −380~480MB（不看界面时） | 中等重构 | 中 |
| 5 | §4.4 `--single-process` 低内存模式（可选开关） | −133MB | 设置项 + 参数注入 | 中高（稳定性） |

**推荐先做 1 + 2**（合计约 −100MB，风险低、可分别回滚）；
**3 与 4 是同一件事的两半**（都要先有托盘/隐藏语义），建议一起设计；
**5 只作为用户可选项**。

---

## 6. 待测项（本次没测，实施前需要补）

1. **persistent profile** 对启动耗时/内存的影响：把 `private_mode=False` + 固定 `storage_path`
   跑两次（第二次吃缓存），对比启动时间与 14s 时 RSS（预期主要是 CPU/启动时间收益）；
2. `TrySuspendAsync()` 在真正最小化时的收益与恢复延迟（本次只测了 `Low` 档）；
3. `--js-flags=--max-old-space-size=96` 在**资源管理页（上千元素列表）**下是否触发频繁 GC；
4. 第 1 档参数组合在**核显机器 / 4K 屏 / 多显示器缩放**下的表现（GPU 并入 browser 进程，
   渲染路径变化，需实机验证 DPI 与画面撕裂）；
5. 各档叠加后的**边际收益递减**情况（4.1 + 4.2 是否还能拿满 −150MB，需组合实测）。

---

## 7. 第 1 / 2 档实施结果（2026-12-06）

### 7.1 第 1 档：WebView2 启动参数（`launcher.py`）

- 实现：新增 `WEBVIEW2_MEMORY_ARGS` 常量与 `_apply_webview_memory_flags()`，
  在 `webview.create_window()` **之前**写入 `WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS`；
  已存在自定义值时保留不覆盖（调试/高级用户可自行覆盖）。
- 参数：`--in-process-gpu` + 关 `AudioServiceOutOfProcess` / `CalculateNativeWinOcclusion` /
  `SpareRendererForSitePerProcess` + `--disable-background-networking` /
  `--disable-component-update` / `--disable-breakpad` + `--js-flags=--max-old-space-size=96`。
- **实测**（同一前端、同一页面、各 3 次）：

  | 组 | 三次测量 | 进程 | 结论 |
  |---|---|---|---|
  | 无参数 | 399.2 / 402.6 / 403.2MB | 6 | 基线 ~402MB |
  | 本组参数 | 367.9 / 359.6 / 369.5MB | **5** | **~366MB，−36MB（−9%）** |

  > 注意：本轮测到的 −36MB 比方案阶段在"几乎无日志"页面上测的 −56MB 小，原因是
  > 现在页面默认多了 200 行日志 DOM（renderer 更大），且 GPU 进程并入 browser 后
  > 两者之间的记账会出现 ±20MB 波动（`browser` 从 118→169~174、`gpu` 86→0）。
  > 结构性收益是确定的：**少一个进程、GPU 的 86MB 消失**。
- 参数确实到达 Chromium（实测 browser 进程命令行里同时有本组参数与 pywebview 自带的
  `--disable-features=ElasticOverscroll`，两者会合并而不是互相覆盖）。
- 回归：`test_scene/verify_webview_flags.py`（5 项）——参数清单、禁止 `--disable-gpu` /
  `--single-process`、环境变量写入与"自定义值保留"、调用点在 `create_window` 之前。

### 7.2 第 2 档：前端增量（日志面板 / 轮询）

| 改动 | 位置 | 效果 |
|---|---|---|
| 默认只渲染最近 **200** 行，"更早的 N 行未展开 · 显示更多"逐段扩展（上限仍 800） | `LogPanel.vue` | DOM 行数 800 → 200；**实测每 600 行 ≈ 12MB 渲染进程内存**，故约省 **10~13MB** |
| 自动跳底的 `watch` 去掉 `{ deep: true }` | `LogPanel.vue` | 每批日志不再深遍历上千条 |
| 兜底轮询改为**仅 WS 断线时**才拉（5s 周期保留） | `Dashboard.vue` | WS 健康时不再每 5s 重复 JSON 解析/数组重建 |
| （顺带修）全局日志历史永远不显示 | `LogPanel.vue` | 后端返回 574 条却写进 `__global__` 桶、面板读 `''` → 现在正确合并到同一键 |

**功能验证**（`wv_logpanel_func.py`，真实页面）：

```
初始:        lines=200  hint="更早的 184 行未展开 显示更多"  dom=1156
点显示更多:  clicked
展开后:      lines=384  hint=""  dom=2060      ← 全量展开，提示条消失
再点一次:    no-bar                            ← 已无更多，按钮不重复出现
```

**A/B（同机、同页、新前端）**：无参数 ~402MB → 有参数 ~366MB；
老版本"几乎不显示历史日志"时是 384MB。也就是说：**在功能更多（历史日志可看、
可展开）的前提下，整树反而少了约 18MB**；若与"同样显示 800 行"对比，约省 30MB。

回归：`test_scene/verify_frontend_log_memory.py` 扩到 **14 项**（新增渲染窗口 200/200、
模板用 `renderedLogs`、`expandMore` 补偿 scrollTop、提示条与 CSS、watch 非 deep、
全局历史同键、Dashboard 轮询受 `connected` 门控）。

### 7.3 仍未做（按方案顺序）

- 第 3 档"可见性降档"（`MemoryUsageTargetLevel=Low` / `TrySuspendAsync`）：等**关闭到托盘**
  这一交互确定后再做，否则用户一直看着窗口时反而会踩到冻结；
- 第 4 档"窗口/后端解耦"（不看界面时省掉整块 380~480MB）：属于 launcher 生命周期重构；
- 第 5 档 `--single-process` 低内存模式：需要真实机型验证输入法/崩溃恢复后再决定。

---

## 附录 A：探针与复现

| 脚本（`%TEMP%\xuan_probe\`） | 作用 |
|---|---|
| `wv_measure.py <url> [browser_args] [--seconds N]` | 用 pywebview 打开页面，按 profile 归属统计 WebView2 各进程 RSS |
| `wv_dom_measure.py <url> [browser_args] [--seconds N]` | 同上 + 打印日志行数 / DOM 节点数 / JS 堆（A/B 用） |
| `wv_inject_rows.py` | 注入 N 个日志行 DOM，量化"每行多少 MB"（= 12MB/600 行） |
| `wv_logpanel_func.py` | 功能验证：200 行上限、点"显示更多"逐段展开、提示条文案 |
| `wv_api_levers*.py` | 通过 `window.native.Controls → CoreWebView2` 试 `MemoryUsageTargetLevel` / 挂起（含 UI 线程 `Invoke` 写法） |
| `wv_low_verify.py` / `wv_low_detail.py` | 复核 Low 档收益与"页面是否还活着"（后者暴露 `evaluate_js` 挂死） |
| `edge_measure.py <url> [秒]` | 全新 Edge `--app` 窗口对比；只杀自己 profile 的进程 |
| `edge_marginal.py` | 同一 Edge 实例再开一个窗口的边际内存 |
| `live_tree_probe.py` | 抓 XUAN 进程树（launcher + backend + WebView2）归属 |

```powershell
cd E:\PyProject\Xuan
# 先起一个不与用户实例冲突的后端
.\.venv\Scripts\python.exe -m uvicorn backend.main:app --host 127.0.0.1 --port 4299
# 另开窗口测量
$env:PYTHONIOENCODING='utf-8'
.\.venv\Scripts\python.exe -X utf8 C:\WINDOWS\TEMP\xuan_probe\wv_measure.py http://127.0.0.1:4299 "" --seconds 14
.\.venv\Scripts\python.exe -X utf8 C:\WINDOWS\TEMP\xuan_probe\wv_measure.py http://127.0.0.1:4299 "--in-process-gpu" --seconds 14
.\.venv\Scripts\python.exe -X utf8 C:\WINDOWS\TEMP\xuan_probe\edge_measure.py http://127.0.0.1:4299 16
```

> 注意：`wv_api_levers*.py` 会临时弹出一个窗口（几秒），`edge_measure.py` 会起一个 Edge
> 窗口并在结束时按 profile 杀掉它（**不会动你正在用的 Edge**）。`wv_low_detail.py`
> 已知会在 Low 档下挂死，需要手动结束进程（本次就是人工 kill 的）。

## 附录 B：本次测量原始记录（摘要）

```
[WebView2 空页]    6 procs 307.3MB  browser=112.8 renderer=45.3 gpu=74.0 utility=41.8+22.1 crashpad=11.3
[WebView2 SPA]     6 procs 381~383MB browser=118 renderer=96~98 gpu=86 utility=48+23 crashpad=11
[用户实机 30min]   6 procs 482.4MB  browser=132.8 renderer=160.2 gpu=105.5 utility=47.3+22.3 crashpad=14.2
[--disable-gpu]    7 procs 367.0MB  (-16)
[--in-process-gpu] 5 procs 353.9MB  (-29)
[kitchen sink]     5 procs 326.9MB  (-56)
[--single-process] 2 procs 249.8MB  (-133)
[Low 档]           6 procs 286~287MB (-94~-95，renderer 被冻结/丢弃；一次 evaluate_js 挂死)
[恢复 Normal]      6 procs 324.1MB  (相对基线 -57)
[Edge --app 全新]  11 procs 637.5MB / 空页 10 procs 802.1MB
[Edge 边际第二窗]  635.1 → 618.7MB (-16.3)
```
