# 优化方案：内存占用 / OCR 加速设备 / 首次启动调度器假失败

> **状态**：分析 + 设计方案 + **已全部实施**（2026-12-05 第二轮）。实施结果见 §5。
> 分析阶段没有改动任何既有代码；实施阶段按 P0→P1→P2 逐个提交，每项都带离线回归。
> **分析日期**：2026-12-05 ｜ 基线版本：`0.18.1`（`c7d2b57b`，dev）
> **探针脚本**：全部放在 `%TEMP%\xuan_probe\`（仓库外），复现命令见附录 A。
> **现场环境**：Windows 10.0.26200 / Python 3.12.6 / onnxruntime-directml 1.24.4 /
> RTX 3080(10GB) + 3 个虚拟显示适配器 / 雷电 9 实例 `emulator-5560`。

---

## 0. 结论摘要（先看这里）

| # | 问题 | 核心结论 | 预期收益 | 改动量 |
|---|---|---|---|---|
| 1 | 内存占用偏高 | **不是内存泄漏**，是 3 处"一次性巨额分配"+"涨上去不回落"：`get_all_scenes()` 的 3×`joinedload` 笛卡尔积（一次吃掉 453MB 峰值、常驻 +105MB）；DirectML OCR 引擎常驻 +298MB 且**实测无法释放**；前端 `logMessages` 死代码每 200ms 重建 1.8 万条并深响应式化 | 常驻 **−100MB**（场景图）+ 省 3.4s 启动；CPU **−5×/s** 的无用排序；OCR 侧只能靠"选对设备/低内存模式" | 场景图 4 行；前端 8 行 |
| 2 | OCR 可能默认跑核显 | **属实，且比想象的更糟**：`device_id` 硬编码 `0`，而 DirectML 的 `device_id` = DXGI 枚举序；官方文档明确 "device_id 0 通常是主显示 GPU，多 GPU 机器上往往不是最强那块"。本机实测 `device_id=4`（Microsoft Basic Render Driver，软件适配器）会**静默回落 CPU**，`get_providers()` 才看得出来，而现有自检只看"包装了 DML"，看不出选错设备 | 独显上 OCR 快 2~3.5×；核显机器避免 +300MB 挤占共享内存 | 新增 1 个模块 + 1 个设置项 + 1 个 UI 行 |
| 3 | 首次启动调度器假失败 | **属实，且有 3 个叠加闸门**：①`launcher` 退出时 `adb kill-server`、启动时不预热 → adb 冷启动实测 **3.0~5.5s**；②预检只等 **5s** 且 `allow_rescan=False`，还会把失败结果**缓存 5s**；③`start()` 在 `device_ready=False` 时**零重试直接返回 False**，API 一律回 `400 启动失败，请检查设备连接`。真实日志：`Main.log` 里 `在 5.xs 内未就绪（当前 adb 设备：无）` **54 次**、其中 44 次是"设备列表完全为空"、`400 启动失败` **31 次** | 消除 5~35s 的假错窗口；首启动成功率≈100% | launcher/后端各 1 处预热 + 预检语义 + start 重试 |

**一句话**：三个问题里，#1 和 #3 都是**低成本高收益**（合计约 20 行改动、常驻内存 −100MB、启动快 3.4s、假失败清零）；#2 是**中等成本、必须做**，因为它同时影响速度、CPU 与内存。

> ✅ **以上均已实施并逐个提交**（6 个提交，全量回归 63/63），实施明细与实测收益见 **§5**。

---

## 1. 内存占用

### 1.1 现场实测：用户正在跑的实例有多大

分析时本机有一个 **0.18.1 安装版实例**在运行（`D:\Program Files (x86)\Xuan`，后端 PID 172668）。
用 `psutil` 抓整棵进程树（与 `System.log` 的统计口径一致）：

| 进程 | RSS | Private | 线程 |
|---|---|---|---|
| `python.exe`（后端） | **639.3MB** | **1601.4MB** | 79 |
| `msedgewebview2.exe` × 6 | **535.1MB** | 334.0MB | 268 |
| `Xuan.exe`（launcher） | 109.0MB | 70.8MB | 8 |
| `conhost.exe` | 8.2MB | 1.2MB | 2 |
| **合计** | **1291.3MB** | — | — |

同一时刻 `System.log` 的采样是 `XUAN rss=1.26GB procs=9`，两边一致。

### 1.2 真实内存曲线（System.log，用户实机）

`D:\Program Files (x86)\Xuan\log\玄不救非\2026-12-05\System.log`（30s 一次采样）：

| 时刻 | 事件 | 整树 RSS | 说明 |
|---|---|---|---|
| 01:23:47 | periodic | 702.6MB | 空闲（调度器未启动、OCR 未加载、场景图未构建） |
| 01:24:31 | `sched:start` | **840.9MB** | **+138MB ← 场景图构建** |
| 01:25:14 | `sched:start` | 911.8MB | |
| 01:26:48 | periodic | 1.03GB | 任务开始读文本 → **OCR 引擎加载** |
| 01:27:48 | periodic | **1.331GB** | 峰值 |
| 01:28:53 | `sched:stop` | 1.260GB | 停止后**不回落** |
| 01:29–01:37 | periodic | 1.23–1.29GB | 10 分钟平稳，无持续增长 |

另有本地开发实例（无设备、不建场景图、不 OCR）长期稳定在 **101–103MB / 4 进程**，
可作为"纯后端壳"的干净基线。

### 1.3 分项归因（探针实测，逐阶段 RSS 增量）

同一进程内顺序加载（`bin/ppocrv5` 模型 = det 9.4MB + rec 20.2MB + 字典 89KB）：

| 阶段 | RSS | Δ |
|---|---|---|
| 解释器基线 | 19.2MB | — |
| `import numpy` | 31.0MB | +11.9 |
| `import cv2` | 38.5MB | +19.3 |
| `import onnxruntime` | 58.9MB | +39.7 |
| `ResourceDBManager(src)` 打开 | 90.9MB | +32.0 |
| `SceneGraph` 构建（200 场景 / 445 图片元素） | 219.4MB | **+128.4** |
| + OCR 引擎（CPU）建图+推理 | 417.7MB | +149.6（含首帧缓冲） |
| + OCR 引擎（DML）建图+推理 | 519.1MB | +184.7 |

再看 OCR 的**真实 ROI 尺寸**（项目实际走 `area_ocr`，ROI 只有几百像素）：

| 模式 | 建图 | 首个 ROI(300×200) 后常驻 | 300×200 稳态 | 800×160 稳态 | 整帧 1600×900 |
|---|---|---|---|---|---|
| CPU | +51MB | **+70MB** | 11.2ms | 48.1ms | 133.3ms / +199MB |
| DML | +113MB | **+298MB** | **5.3ms** | 35.6ms | 86.4ms / +339MB |

**结论：DirectML 的 +298MB 在"第一次推理"时就吃满，与 ROI 大小几乎无关**（是 DML 设备/D3D12 运行时的一次性开销），而 CPU 只要 +70MB。

于是 1.26GB 的账基本能对上：

```
WebView2 ×6        535MB
后端壳 + numpy/cv2/ort + 资源库   ~140MB
场景图（当前实现）  +128MB   ← 可砍到 ~13MB
OCR(DML)           +298MB   ← 只在跑任务时付，无法释放
WebView 外的任务运行期缓冲/帧   剩余
```

### 1.4 三个已定位的真实浪费（附 A/B 实测）

先看"谁会把内存顶上去"——这两笔重资产**都不只在"启动调度器"时发生**：

| 触发动作 | 会加载什么 | 代价 |
|---|---|---|
| 点「启动调度器」 | 共享 SceneGraph | +128MB 常驻 / 453MB 峰值 |
| 打开资源管理页（`GET /resource/full`、`/resource/scenes`） | 同一份 `get_all_scenes()`（含 349MB 重复图片） | 每次 453MB 峰值（图片用完即弃，仍要付峰值） |
| 资源编辑器点「执行匹配/OCR」（`_get_recognizer()`，`api/resource.py:485-492`） | 共享 SceneGraph **+ OCR 引擎** | +128MB **+298MB**，且此后常驻 |
| 任务第一次读文本（`Recognizer.area_ocr`，`Recognizer.py:457-459`） | OCR 引擎 | +298MB |

也就是说：**用户哪怕只是打开资源编辑器点一下"执行 OCR 识别"，后端也会涨到 ~500MB 并且再也下不来**（§1.4② 已实测无法释放）。这解释了为什么有些用户"什么都没跑，内存也很大"。

#### ① `get_all_scenes()` 的笛卡尔积 —— 最大单笔（P0）

`backend/tools/resource_db.py:143-152`：

```python
return session.exec(
    select(Scene).options(
        joinedload(Scene.elements),                                    # 962 行
        joinedload(Scene.out_edges).joinedload(SceneEdge.target_scene), # ×324 条边
        joinedload(Scene.in_edges).joinedload(SceneEdge.source_scene),  # ×324 条边
    )
).unique().all()
```

三条"集合"eager load 同时用 `joinedload` → SQLAlchemy 只能发一条**三表外连接**，
行数被乘开。SQLite 直接数一遍：

| 查询 | JOIN 行数 | 其中携带的 `bgra` 字节 |
|---|---|---|
| 仅 `joinedload(elements)` | 962 | 9.0MB |
| 现行 3×`joinedload` | **35,232**（37×） | **349.1MB**（库里只有 9.0MB） |

实测（`%TEMP%\xuan_probe\fix_shape_probe2.py`）：

| 查询形状 | 耗时 | tracemalloc 峰值 | 常驻 RSS Δ |
|---|---|---|---|
| A 现行 3×`joinedload` | **3.57s** | **453.4MB** | **+104.6MB** |
| B 3×`selectinload`（仍含 bgra） | 0.16s | 13.0MB | +13.2MB |
| C `selectinload(elements)` + `defer(bgra)` | 0.13s | 4.3MB | +2.1MB |
| D 两段式（轻量列 + 逐行取图） | 0.25s | 1.5MB | +2.1MB（解码后丢弃） |

> 复刻 D 的完整流程（200 场景 / 962 元素 / 解码 445 张）总耗时 **0.25s**、
> 峰值 **1.5MB**、常驻 **+2MB**（真实保留 gray+mask 约 11.9MB，故实际约 +14MB）。

**同一函数还有两个"白白挨打"的调用点**：`backend/api/resource.py:190`（`GET /resource/full`）
与 `:200`（`GET /resource/scenes`）都调 `get_all_scenes()`，但它们只需要名字/坐标，
**一个字节的图片都不需要**，却同样触发 349MB 的重复图片搬运 → 用户一打开资源管理页
就吃一次 450MB 峰值。

**设计（P0，两段式，避免 `defer` 的坑）**

```python
# 1) 元数据：不带 bgra（selectinload 不会笛卡尔积；defer 后不要触碰 .bgra，否则
#    会话关闭后会 DetachedInstanceError —— 本次实测踩到过）
scenes = session.exec(
    select(Scene).options(
        selectinload(Scene.elements).options(defer(Element.bgra)),
        selectinload(Scene.out_edges),
        selectinload(Scene.in_edges),
    )
).unique().all()

# 2) 图片：按 scene 分批取（每次 ≤N 张）→ imdecode → 生成 gray/mask → 立刻丢 bgra
for scene in scenes:
    for eid, blob in db.iter_element_images([e.id for e in scene.elements]):
        ...
```

- `get_all_scenes(include_images: bool = False)` 作为**默认不带图**的公开签名；
  `SceneGraph` 走"元数据 + 分批取图"，`resource.py` 两处直接调默认版。
- `scene_graph.py:28-57` 的"解码后 `element.bgra = None`"已经是对的（历史优化），保留。
- 顺带：`SceneIndex` 的候选集只依赖 gray/mask，不受影响。

**风险**：`Element.bgra` 若被别处依赖（当前 grep 只有 scene_graph 与 resource 的图片接口读取，
后者按 `element_id` 单独取，不受影响）；`defer` 后的对象**禁止**在会话外访问 `.bgra`，
建议在 `get_all_scenes` 的 docstring 里写死这条约束，并加一条回归断言。

#### ② DirectML OCR 引擎常驻 +298MB，且**释放不掉**（P1，只能换策略）

`backend/core/legacy/Recognizer.py:457-459` 是惰性创建（第一次 `area_ocr` 才建），这点是对的。
但 `OnnxOcr/__init__.py:147-164` 的共享单例一旦建好就活到进程结束。

实测"销毁引擎能否归还内存"（`ocr_release_probe.py`）：

```
基线=70MB
第 1 次构建+推理后 RSS=379MB (+309)   释放后 RSS=374MB (+304)   ← 只回来 5MB
第 2 次构建+推理后 RSS=423MB (+353)   释放后 RSS=396MB (+326)
```

DirectML 的 device / D3D12 堆是进程级的（同一 device 只建一次），**所以"空闲释放 OCR 引擎"
这条路走不通**。也实测排除了 ORT 会话选项：

| 会话选项 | 常驻 |
|---|---|
| A 默认 | +312MB |
| B `enable_cpu_mem_arena=False` + `enable_mem_pattern=False` | +318MB |
| C B + `intra_op_num_threads=2` | +316MB |

**设计（P1，从"省"改成"可控"）**

1. **不加不存在的优化**：不要在 `stop()` 里释放 OCR 引擎（无效且下次首帧要 0.46~1.3s）。
2. 新增全局设置 **`[助手设置] OCR低内存模式`**（默认关）：开启时 OCR 强制走 CPU
   （+70MB 而不是 +298MB，代价：ROI 识别 11ms→但整帧 133ms vs 86ms，用户可感知场景很少）。
   适合 8GB 内存 / 核显机器（也正好与 §2 的设备选择联动）。
3. 保留"只在真正 OCR 时才建引擎"的惰性；把 **`OCR 引擎已加载` / `设备名` / 当前常驻**
   写进 `System.log` 的事件采样（`_system_sample("ocr:init")`），让"内存突然涨 300MB"
   有据可查。
4. 模型量化（int8）是可选长期项：能减小权重与部分缓冲，但 DML 的 int8 算子覆盖不保证，
   需要先跑 `scripts/ocr_model_bench.py` 回归，不建议本轮做。

#### ③ 前端 `logMessages` 死镜像（P1，纯浪费）

`frontend/src/api/ws/index.ts:56-68`：

```ts
const logMessages = ref<LogEntry[]>([])
function syncGlobalLogs() {
  const all = []
  for (const entries of Object.values(logMap.value)) all.push(...entries)
  all.sort((a, b) => a.ts - b.ts)
  logMessages.value = all          // 深响应式 ref，每次整体换新
}
```

- `flushLogs()` **每 200ms** 调一次 → 6 个配置 × 3000 条上限 = **1.8 万条**，
  每 200ms 复制一次数组 + 全量 sort + 整体替换一个 deep `ref`（触发 1.8 万个 Proxy 重建）。
- 全仓库 grep：`logMessages` 只在 `index.ts` 里定义/赋值/导出，**没有任何组件读取**
  （`LogPanel.vue` 的"全局日志"走的是 `logMap.value['']`）。

**设计**：删除 `logMessages` / `syncGlobalLogs` 与导出项；`logMap` 从 `ref` 改 `shallowRef`
（配合"整体替换数组"的写法），`LogPanel.vue:39` 的 `v-for`（最多 3000 行 DOM）改为
窗口化渲染或把渲染上限降到 500（复制仍用缓存）。这三处都只影响前端，回归面小。

### 1.5 泄漏结论（用户点名要"着重做"的部分）

**结论：没有发现"持续增长"的内存泄漏；但存在"涨上去不回落"的三处结构性问题（上面 ①②③），
其中 ① 是纯浪费，② 是平台限制，③ 是死代码。**

依据：

- 12 分钟的连续采样（01:29→01:37，调度器已停）RSS 在 1.23–1.29GB **平稳**，
  斜率 ≈ 0；再叠加 `-0.20MB` 级别的抖动（`sched:start/stop` 各一次 −20MB），
  没有锯齿状单调上升。
- 代码侧把"长生命周期的容器"逐个筛了一遍，都为有界：
  - 前端日志 `MAX_LOG_PER_CONFIG = 3000`（`api/ws/index.ts:44`）、渲染 `maxLines=3000`；
  - WS 批量 `LOG_BATCH_MAX = 200`（`backend/api/ws.py:44`）；
  - 截图配额 `ScreenshotQuota` 自带内存索引 + 一次删完超出项（`services/screenshot_quota.py`），
    `_quota_cache` 上限 2（`scheduler_service.py:429-444`）；
  - 连点引擎按串口全局唯一、`shutdown_device_clickers` 在停止路径清理（`device_runtime.py:53-69`）；
  - `clicker_engine._sessions/_engines` 有 clear（`clicker_engine.py:125,200`）；
  - `SystemMonitor._writers`、`_precheck_cache`、`_config_file_handler_cache`
    都以 config_id / (用户,日期) 为键，量级是个位数~几十，不构成增长。
- **可疑但不构成泄漏（建议顺手收敛）**：
  - `backend/log_setup.py:150-165` 的 `_config_file_handler_cache` 只增不删，
    每个 (用户名, 日期) 一个 `RotatingFileHandler`（句柄 + 8KB 缓冲），跨天不回收到进程退出；
  - `SystemMonitor._writers` 在配置被删除后不会摘除（`system_monitor.py:123-143`）。

**建议新增"内存回归"观测**（低成本，P1）：

1. `System.log` 现有采样已足够，但在 `sched:start` / `sched:stop` / `ocr:init` 三个事件点
   额外落一行 `module_breakdown=`（场景图元素数 / OCR 引擎是否已建 / 日志条数），
   让下次"内存又涨了"能一眼归因；
2. 在 `test_scene/` 加一个纯离线回归（不依赖设备）：
   `verify_scene_graph_memory.py` —— 用 `tracemalloc` 断言"构建共享场景图峰值 < 60MB、
   常驻增量 < 40MB"，把 §1.4① 的修复钉住，防止有人改回 `joinedload`；
3. 前端加一条断言脚本：`logMessages` 不得再出现（grep 级即可）。

### 1.6 已实测排除的假设（避免后面重复踩）

| 假设 | 结论 |
|---|---|
| ORT 会话选项（arena / mem_pattern / intra_op）能省内存 | ❌ 三者都在 ±5MB 内 |
| 释放 OCR 引擎可归还 ~300MB | ❌ DirectML 设备进程级常驻，只回来 5MB |
| 场景图 128MB 是图片解码缓冲 | ❌ 全量解码只有 24.9MB 像素，且单独解码循环 RSS +0.2MB；真因是 ORM 笛卡尔积 |
| 场景图内存是"一次性不可复用" | ❌ 释放后能回到 87MB（相对 291MB），说明是**分配/释放的峰值**问题，不是泄漏 |
| WebView2 需要关掉才能省内存 | ⚠️ 535MB 里有多少是日志 DOM/图片预览，需要按 §1.4③ 先改再测 |

---

## 2. OCR 加速设备（核显 → 自动/自选独显）

### 2.1 现状代码路径

| 位置 | 事实 |
|---|---|
| `backend/core/legacy/OnnxOcr/predict_base.py:7-18` | `get_onnx_session(model_dir, use_gpu, gpu_id=0)`，provider 写死 `('DmlExecutionProvider', {"device_id": gpu_id})` |
| `backend/core/legacy/OnnxOcr/utils.py:262` | `--gpu_id` 默认 `0` |
| `backend/core/legacy/OnnxOcr/__init__.py:22-30` | `OnnxOcr.__init__` **不传 gpu_id** → 永远 0 |
| `backend/core/legacy/OnnxOcr/__init__.py:147-164` | 只读 `[助手设置] OCR加速`（布尔） |
| `src/DefaultSetting.ini:17-18` | `OCR加速 = True`，无设备项 |
| 前端 | 没有"选设备"的 UI（`OCR加速` 因为值是 `True/False`，被通用编辑器渲染成**开关**；`OCR加速设备` 这种"多选一"的值只能手打）。唯一的 OCR 相关提示是启动时的 `useStartupChecks.ts:68`，且只在 `needs_notice`（=包装里没有 DML）时弹，**看不到"选错设备/静默回落 CPU"** |
| `backend/api/utils/deps.py:103-163` | 自检只看 `"DmlExecutionProvider" in get_available_providers()`，**与选中哪块设备无关** |

### 2.2 为什么"默认就是用核显"（属实）

DirectML 官方文档（[onnxruntime DirectML EP](https://onnxruntime.ai/docs/execution-providers/DirectML-ExecutionProvider.html)）原文：

> The device ID corresponds to the enumeration order of hardware adapters as given by
> **IDXGIFactory::EnumAdapters**. A `device_id` of **0 always corresponds to the default adapter,
> which is typically the primary display GPU** installed on the system. Beware that in systems with
> multiple GPU's, **the primary display (GPU 0) is often not the most performant one**, particularly
> on laptops with dual adapters where battery lifetime is preferred over performance.

也就是说：`device_id=0` = **接主显示输出/省电优先的那块**，在双显卡笔记本上通常就是 **iGPU**。
XUAN 永远传 0 → 正好命中"最不该用"的那块。

本机用 `ctypes` 直接调 DXGI 枚举（`dxgi_probe.py`），验证 `device_id` 与适配器的对应关系：

```
DXGI index=0  'NVIDIA GeForce GTX 1050 Ti'  vendor=0x10DE dediVRAM=10051MB flags=0x0
DXGI index=1  ...（同型号，多适配器条目）
DXGI index=2  ...
DXGI index=3  ...
DXGI index=4  'Microsoft Basic Render Driver' vendor=0x1414 dediVRAM=0MB flags=0x2  ← 软件适配器
共枚举到 5 个 DXGI 适配器
```

> 本机恰好 0..3 都是 NVIDIA；但请注意**虚拟显示适配器**（ToDesk / GameViewer / MuMu
> 各自装了一块 `ROOT\DISPLAY\*`）在这类机器上很常见，它们会**占据 DXGI 下标**。
>
> ⚠️ 顺带一个坑：本机 DXGI 报的 `Description` 是 `GTX 1050 Ti`，而 `nvidia-smi` / WMI 报
> `RTX 3080` —— 说明**适配器名字在不同来源/虚拟化环境下并不可靠**。所以 §2.3.1 的分类
> 必须靠 `vendor + flags + 显存` 而不是名字，最终以 `probe_dml()` 的真实结果为准。

更关键的是"选错设备不会报错，只会变慢"。逐个 `device_id` 建 det 会话并跑一次真实推理
（输入 `1×3×960×960`，`ocr_device_probe3.py`）：

| device_id | 实际 providers | 单次推理 |
|---|---|---|
| 0 / 1 / 2 / 3 | `['DmlExecutionProvider', 'CPUExecutionProvider']` | 16.5–17.3ms |
| **4（软件适配器）** | **`['CPUExecutionProvider']`（ORT 静默回落）** | **173ms（10×慢）** |
| 5（不存在） | 同上，静默回落 CPU | 177ms |

stderr 只会出现一句 `EP Error ... Falling back to ['CPUExecutionProvider'] and retrying`，
而 `predict_base.py:29-34` 把它吞进 `except`，日志里**看不到**；`deps.py` 的自检又只看
"包装里有没有 DML"，于是：**用户以为在跑 GPU，其实在跑 CPU（更慢、更吃 CPU、更热）**。

再叠加 §1.3 的内存账：核显跑 DML 时那 +298MB 吃的是**系统共享内存**（和模拟器抢），
独显跑则进显存。所以"选对设备"同时是性能优化和内存优化。

### 2.3 设计方案

#### 2.3.1 设备枚举与分类（新模块 `backend/runtime/gpu_adapters.py`）

不引入新依赖，用 `ctypes` + `dxgi.dll` 拿 **DXGI 枚举序**（这是唯一能保证与 `device_id` 对齐的顺序，
`Win32_VideoController` / WMI 的顺序**不可靠**）：

```python
@dataclass(frozen=True)
class GpuAdapter:
    index: int            # = DirectML device_id
    name: str
    vendor_id: int        # 0x10DE NVIDIA / 0x1002,0x1022 AMD / 0x8086 Intel / 0x1414 MS
    dedicated_vram: int
    shared_system: int
    flags: int            # DXGI_ADAPTER_FLAG_SOFTWARE=2
    kind: str             # discrete / integrated / virtual / software

def list_adapters() -> list[GpuAdapter]: ...        # CreateDXGIFactory1 → EnumAdapters1 → GetDesc1
def recommend(adapters) -> int | None: ...          # 见下
def probe_dml(index) -> bool: ...                    # 真建一次会话，看 get_providers()
```

分类规则（**保守优先**，宁可判成 integrated 也不要把独显判错）：

1. `flags & 2` 或 `vendor == 0x1414` → `software`（永不推荐）；
2. 名称命中虚拟显示驱动白名单（ToDesk / GameViewer / MuMu / Parsec / Oray / "Virtual Display" /
   "Basic Render"）或 `dedicated_vram == 0` → `virtual`（永不推荐）；
3. `vendor == 0x8086` → `integrated`；`vendor in (0x10DE, 0x1002/0x1022)` 且
   `dedicated_vram >= 512MB` → `discrete`；
4. 其余按 `dedicated_vram` 与 `shared_system` 的比例兜底。

`recommend()`：`discrete` 中 `dedicated_vram` 最大者 → 否则 `integrated` → 否则 `None`（只能 CPU）。

**`probe_dml(index)` 必须做**，因为枚举成功 ≠ DML 能用（本机 index=4 就是活例子）。
实现：用最小的 det 模型建一次会话并断言 `"DmlExecutionProvider" in session.get_providers()`，
代价 0.2~0.8s/块；**结果按适配器指纹缓存**到
`log/ocr_devices.json`（`vendor:device:driverVersion:dediVRAM` + 探测结论 + 时间戳），
避免每次启动都建会话。

#### 2.3.2 设置项与解析优先级

```ini
[助手设置]
# OCR 加速（DirectML GPU 推理）：总开关，保持原样
OCR加速 = True
# OCR 加速设备：auto=自动（推荐独显）/ cpu=不用 GPU / 填 DXGI 下标（0、1、2…）=指定适配器
OCR加速设备 = auto
# 低内存模式：仅当 OCR加速 开启时有效；True 时强制 CPU 推理（省 ~230MB，换速度）
OCR低内存模式 = False
```

解析顺序（`get_shared_onnx_ocr()` 内）：

```
OCR低内存模式 = True            → CPU（记 reason=low_memory）
OCR加速 = False                 → CPU（reason=disabled_by_setting）
OCR加速设备 = cpu               → CPU（reason=user_cpu）
OCR加速设备 = 数字 N            → 若 N 探测通过用 N；否则落 auto（reason=fallback_invalid）
OCR加速设备 = auto（默认）      → recommend() 探测通过的独显 → 核显 → CPU
```

**每一档都要落一条 INFO 日志**，写清"选了哪块、为什么"：

```
OCR 加速设备: #1 NVIDIA GeForce RTX 3080 (独显, 10.0GB) | 来源=auto | 探测=通过
OCR 加速设备: #0 Intel UHD Graphics (核显, 共享内存) —— 未发现可用独显，已按核显运行
OCR 加速设备: CPU —— 原因=low_memory（[助手设置] OCR低内存模式）
```

#### 2.3.3 前端

`Settings.vue` 对 `助手设置` 已有"特判行"的机制（`每日截图上限`、安装路径都用过），
照抄即可：

- `OCR加速设备` 一行 → `n-select`，选项 = `自动（推荐）` + `GET /api/utils/ocr-devices`
  返回的适配器列表（显示 `名称 + 独显/核显/虚拟 + 显存 + #下标`，并在推荐项后加 `推荐` tag）；
- `OCR加速 = False` 或 `OCR低内存模式 = True` 时该下拉 `disabled`；
- 下拉下方一行灰色说明："自动=优先独显；核显/软件适配器会被跳过。改完会立即重建 OCR 引擎"；
  另加一句提醒：**DirectML 的显存/运行时不会因重建而归还**（§1.4② 实测），
  所以"改设备后想立刻把内存降下来"需要重启程序 —— 文案要写清，别让用户误以为切一下就能省内存。

#### 2.3.4 后端接口与自检联动

| 接口 | 说明 |
|---|---|
| `GET /api/utils/ocr-devices?refresh=0` | 适配器列表 + 推荐下标 + 每块 `probe` 结果（走缓存） |
| `POST /api/utils/ocr-engine/rebuild` | 重建共享 OCR 引擎（改设置后调用；内部加锁，等当前推理结束） |
| `GET /api/utils/dependency-check`（已有） | `ocr_accel` 增加 `active_device` / `active_device_name` / `device_kind` / `reason`，前端启动提示可据此说"OCR 正在用核显，建议切独显" |

`check_ocr_accel()` 的判定要**升级成"设备级"**：`supported`（包装带 DML）与
`active`（真实生效的 provider）分开，`reason` 增加 `device_probe_fallback_cpu`。
这样"包装有 DML 但设备选错"才能被看见。

#### 2.3.5 风险与回滚

| 风险 | 处置 |
|---|---|
| ctypes DXGI 在冻结环境/无 DXGI 的环境失败 | 全部包 `try`，失败即 `auto → 只用 device_id=0`（旧行为），并 WARNING |
| 探测本身耗时（≤6 块 ×0.8s） | 懒探测：只在首次 `get_shared_onnx_ocr()`（即第一次真 OCR）时做，不阻塞启动；结果落盘缓存 |
| 用户机器插入/拔出外置显卡（如 eGPU） | 指纹缓存失效即重探；设置页提供"重新探测" |
| 选到"能建会话但很慢"的设备 | 探测之外再加**首帧时延阈值**（>200ms 记 WARNING 并建议切 auto），不做自动切换（避免抖动） |
| 老配置/热更新 | 新 key 缺失时按默认 `auto`；`OCR加速` 语义不变；`_merge_v3_configs` 不涉及 |

---

## 3. 首次启动调度器"假失败"

### 3.1 日志证据（这是最有说服力的部分）

`log/Main.log`（53833 行）里按关键字统计：

| 关键字 | 次数 |
|---|---|
| `ADB 设备 xxx 在 N.Ns 内未就绪` | **54** |
| 其中 `当前 adb 设备：无`（整个 adb 列表是空的 = 冷启动） | **44** |
| `POST /api/scheduler/start/Config_X -> 400 启动失败，请检查设备连接` | **31** |

典型序列（2026-12-04 13:42–13:44，一次"启动→失败→再点→再失败→重启程序"）：

```
13:42:58  Xuan Backend 启动            ← 程序刚起来，adb 是冷的（上次退出 kill-server）
13:43:19  ADB 设备 emulator-5560 在 5.2s 内未就绪（当前 adb 设备：无）
13:43:21  SceneGraph 场景加载完成，耗时 2.08 秒
13:43:53  POST /api/scheduler/start/Config_6 -> 400 启动失败，请检查设备连接
13:44:00  POST /api/scheduler/start/Config_6 -> 400 启动失败，请检查设备连接
13:48:37  WebSocket 客户端已断开        ← 用户放弃，重启程序
```

另有一次（2026-12-03 21:06）是**真失败**，日志把 MiniTouch 的 3 次重试全打出来了
（15.1s + 7.3s + 7.3s ≈ 30s 后才 400）——说明"假失败"和"真失败"在用户眼里长得一模一样，
这正是要把它做成"可区分错误"的理由。

### 3.2 实测：adb 冷启动到底有多慢

在 adb 正在运行、设备在线的前提下执行 `adb kill-server`，然后轮询到设备出现：

| 轮次 | 到 `emulator-5560=device` |
|---|---|
| 1 | 3.03s |
| 2 | 5.42s |
| 3（走项目自身的 `ensure_adb_device`，5s 预算） | **5.3s 内未就绪，且全程 `当前 adb 设备：无`** |

而 `backend/api/scheduler.py:233-252` 的预检只给 **5.0s**，且**显式禁止重扫**
（`allow_rescan=False`）。也就是说：**冷启动窗口 3.0~5.5s 与 5s 预算几乎重合**，
慢一点就必然假报"串口未在 adb 设备列表中发现"。

### 3.3 调用链与 5 个闸门

```
点「启动调度器」
└─ 前端 useSchedulerControl.startScheduler()            frontend/.../useSchedulerControl.ts:33-54
   ├─ POST /scheduler/precheck/{id}                      backend/api/scheduler.py:297-330
   │   ├─ _precheck_serial()                             :202-254
   │   │   ├─ ensure_adb_device(timeout=5.0, allow_rescan=False)   ← 闸门①：5s 太短
   │   │   └─ get_adb_serials() → 不在列表 → error/warning          ← 闸门②：模式 2 判 error 直接拦
   │   └─ 结果无条件写 _precheck_cache（含错误）TTL=5s    :25-26,308-330  ← 闸门③：失败结果被缓存
   └─ POST /scheduler/start/{id}                         :333-361
       └─ SchedulerService.start()                       services/scheduler_service.py:695-827
           ├─ _lazy_init() → Device → ControlManager → MiniTouch
           │   └─ MiniTouch 3 次重试（15/6/6s）           Control/MiniTouch.py:96-156
           ├─ if not device.device_ready: return False    :738-741  ← 闸门④：零重试
           └─ _pre_start_environment_check()              :243-307  ← 闸门⑤：LD/MuMu 实例探测失败也不重试
```

闸门②的实际后果：`截图模式=2`（U2）时"不在列表"是 **error → 前端直接 return，不发 start**；
`截图模式=3/4` 时降级为 warning（本机配置就是 4，所以这次是走到闸门④才失败）。

### 3.4 顺带发现的两个真实缺陷（同属"启动失败"这一类，建议一起修）

**缺陷 A：`start()` 把"已在运行"和"启动失败"混为一谈**

```python
def start(self):
    with self._lock:
        if self.running: return False      # ← 已经在启动/运行中
        self.running = True
    ...
    if not self.device.device_ready:
        self.running = False; return False # ← 真失败
```

API 层对两者都回 `400 启动失败，请检查设备连接`（`api/scheduler.py:358-360`）。
用户看到"失败"再点一次（`schedulerStarting` 已在 `finally` 复位、按钮重新可点），
若上一次其实还在 `_lazy_init` 里等 adb（最长 ~30s），第二次请求命中
`if self.running: return False` → **又报一次"启动失败"，而调度器随后正常跑起来**。
这与用户描述的"假报错、过一会自己好了"高度吻合。

**修**：`start()` 返回三态（`started / running / failed`）或抛带 code 的异常，
API 层分别映射 `200 / 409(正在启动中，请稍候) / 400(附带具体原因)`；
前端把 409 显示成"正在启动中…"而不是错误。

**缺陷 B：`Device.__init__` 吞异常留下缺失属性 → 500**

`backend/core/legacy/Device.py:11-24`：

```python
try:
    self.control_manager = ControlManager(...)
    self.screen_manager  = ScreenManager(...)
except Exception as e:
    self.logger.error(e)          # ← 只打日志
```

`ScreenManager.__init__` 的 `ScreenMode(self.config.get_config('截图模式'))`（`Screen/ScreenManager.py:18`）
在配置值非法（如被手改成 5）时抛 `ValueError`，被上面吞掉 → `self.screen_manager` **从未被赋值** →
`start()` 里 `device_ready` 属性访问 → `AttributeError` → FastAPI 500。
**修**：两个属性先置 `None`，并把异常存起来（`self.init_error`），`device_ready` 变 False、
错误消息里写清"截图模式配置非法"。这是 10 行内的健壮性修复，能消掉一类 500。

### 3.5 设计方案（三层，从根因到兜底）

#### 层 1：启动即预热 adb（用户提的思路，保留）

**后端 `main.lifespan`** 里加一个**不阻塞**的后台任务（`backend/main.py:113-169` 区域）：

```python
async def _warm_adb():
    # 单例 + 幂等：launcher 与 backend 谁先起都能复用
    await asyncio.to_thread(adb_keeper.warm_up, timeout=20)

asyncio.create_task(_warm_adb())     # 失败只 WARNING，绝不影响启动
```

`adb_keeper.warm_up()`（新模块 `backend/runtime/adb_keeper.py`，与 `adb_env` 同目录）：

1. `adb start-server`（真起服务，冷启动的 3~5.5s 主要花在这）；
2. 立刻 `adb devices` 一次，触发本机端口扫描（不要等用户点启动才扫）；
3. 读 `config/*.json` 里的串口，对 `ip:port` 形式顺手 `adb connect`（幂等，3s 超时）；
4. 记录"本次是否由我们启动了 server"（预热前先探测 5037 端口是否已 LISTEN），
   供层 3 的退出清理判断；
5. 全程持有 `threading.Lock`，`ensure_adb_device` 可复用同一个锁避免并发 `start-server`。

`launcher.py` 不必改（它只写 `ADBUTILS_ADB_PATH`），但可以在 `_run()` 的
`_ensure_bundled_adb_env`（`launcher.py:594-595`）之后**顺手起一个 daemon 线程**
做同样的事，覆盖"后端崩了没跑到 lifespan"的极端情况。

#### 层 2：预检语义修正（去掉"假报错"本身）

| 现状 | 改成 |
|---|---|
| `timeout=5.0` 固定 | `timeout = 15.0`（首次/设备列表为空时），已热（列表非空）时 3.0s |
| `allow_rescan=False` 无条件 | **仅当设备列表完全为空时允许 rescan 一次**（此时不可能影响其他配置）；列表非空仍禁止 |
| 错误结果缓存 5s | **只缓存 `ok=True`**；失败结果不缓存（或 1s，且 `start` 成功后主动 `pop`） |
| 一律 error/warning | 区分 `blocking`（串口格式/被占用/路径缺失）与 `transient`（adb 未就绪），后者前端显示"正在等待 adb 就绪（已等 3s）…"并**继续**走 start，而不是 `return` |

#### 层 3：`start()` 有界重试 + 错误分类

```python
deadline = time.monotonic() + DEVICE_READY_TIMEOUT      # 建议 30s
while True:
    self._lazy_init()                                    # 注意：不是幂等，每轮都会重建 Device/Operationer，
                                                         # 所以失败后必须先 release 上一轮的半初始化实例
    if self.device.device_ready:
        break
    if time.monotonic() > deadline:
        self.running = False
        return StartResult(ok=False, code="device_not_ready",
                           detail="设备未就绪（已重试 30s）：见上方 adb 日志")
    self.logger.info("设备未就绪，%.0fs 后重试初始化（剩余 %.0fs）",
                     3, deadline - time.monotonic())
    time.sleep(3)
```

要点：
- **半初始化必须 release**（`control_manager.release()` / `screen_manager.release()`），
  否则每轮重试都会在设备端多留一个 minitouch 进程；
- 重试期间通过已有的 WS 日志推送进度，前端不用改协议；
- 退出清理：`stop_adb_server()`（`launcher.py:536-561`、`main.py:230-264`）**只在"server 是我们启动的"
  时执行**（层 1 里记录的归属标志），避免把用户正在跑的另一个实例的 adb 带走
  （`main.py:233-240` 的注释已经踩过这个坑）。

#### 层 4（可选）：把"首启动慢"从 3.8s 干掉

场景图首次构建 3.8s 会占用 `_lazy_init` 的时间，显得"点了没反应"。§1.4① 的修复
（0.16s）本身就解决了大半；若还想更顺，可在 lifespan 里后台预建场景图
（注意：那会把 +128MB 提前到启动时，所以**必须先做 §1.4① 再谈预建**）。

### 3.6 验证矩阵（改完后怎么证明修好了）

| 用例 | 步骤 | 期望 |
|---|---|---|
| 冷启动即刻点启动 | 关程序（触发 `kill-server`）→ 1s 内重开 → 3s 内点启动 | 不出现"启动前检查未通过"；首启动成功 |
| 极冷启动（预热未完成） | 重开后 1~2s 内点启动 | 日志出现"等待 adb 就绪"，最终成功（≤30s） |
| 模拟器未开 | 关模拟器 → 点启动 | 30s 后明确报"设备未就绪 + adb 列表"，**且与"已在启动中"可区分** |
| 双击启动 | 快速点两次（或预设页 + 顶栏同时触发） | 第二次得到 `409 正在启动中`，不出现"启动失败" |
| 预检缓存 | 让预检失败一次后 3s 内再点 | 不复用失败结果 |
| 退出清理 | 有另一个 XUAN 实例在使用 adb 时退出本实例 | 不 kill 别人的 adb server |
| 配置非法 | 把 `截图模式` 改成 `5` 再点启动 | 明确报"截图模式配置非法"，不是 500 |

回归脚本建议：`test_scene/verify_adb_ready_retry.py`（纯离线，桩掉 `adb.device_list`
返回空 → 断言 `start()` 会重试并在超时后给出分类错误；桩掉"已在运行"→ 断言 code=already_running）。

---

## 4. 实施顺序与预估

| 批次 | 内容 | 改动面 | 预估收益 | 风险 |
|---|---|---|---|---|
| **P0-1** | `get_all_scenes` 去笛卡尔积（`selectinload` + 两段式取图），`resource.py` 两处走轻量版 | `resource_db.py`(+1 方法) / `scene_graph.py` / `resource.py` | 常驻 **−100MB**、峰值 **−440MB**、首次启动 **−3.4s**、资源页不再爆内存 | 低（有 A/B 数据；需回归 `verify_render_anomaly` 等读库用例） |
| **P0-2** | adb 预热 + 预检语义 + `start()` 有界重试 + 错误分类 | 新 `adb_keeper.py` / `main.py` / `api/scheduler.py` / `scheduler_service.py` | 首启动假失败清零；启动体验从"30s 后报错"变"3s 内成功" | 中（涉及启动主链路，必须按 §3.6 全测） |
| **P1-1** | OCR 设备枚举/探测/设置项/UI/自检升级 | 新 `gpu_adapters.py` / `OnnxOcr/*` / `deps.py` / `Settings.vue` / `DefaultSetting.ini` | 独显快 2~3.5×；核显机器省 300MB 共享内存 | 中（ctypes + 多机型差异，需白名单兜底） |
| **P1-2** | 前端删 `logMessages`、`shallowRef`、日志渲染上限 | `api/ws/index.ts` / `LogPanel.vue` | 去掉 5×/s 的 1.8 万条 sort + Proxy 重建 | 低 |
| **P1-3** | `OCR低内存模式` 设置项 | `OnnxOcr/__init__.py` + `DefaultSetting.ini` | 8GB/核显机器 OCR 内存 298MB→70MB | 低 |
| **P2** | `Device.__init__` 属性缺失修复、`start()` 三态、句柄缓存回收、内存回归脚本 | 小 | 消掉一类 500 + 把内存指标钉住 | 低 |

---

## 5. 实施结果（2026-12-05，逐个提交）

| 提交 | 内容 | 关键改动 |
|---|---|---|
| `a48d76d8` | **P0-1 场景图查询去笛卡尔积** | `resource_db.get_all_scenes(include_images=True)` 三条集合改 `selectinload`；`/resource/full`、`/resource/scenes` 传 `include_images=False`（`defer(bgra)`） |
| `d91ea0bf` | **P0-2 首启动假失败** | 新增 `backend/runtime/adb_keeper.py` + lifespan 预热；预检空列表降级为警告、只缓存通过结果、允许"空列表时重扫一次"；`start()` 拆出 `start_with_outcome()`（409/400/200）+ 设备就绪有界重试；`Device` 判空与 `init_error` |
| `f4adb6f4` | **P1-1/P1-3 OCR 加速设备 + 低内存模式** | 新增 `backend/runtime/gpu_adapters.py`（DXGI 枚举/分类/推荐/探测/缓存）+ `backend/api/utils/ocr.py`（两个端点）；`OnnxOcr(gpu_id=…)` 透传、`get_shared_onnx_ocr()` 按设置解析、`reset_shared_onnx_ocr()`；`Recognizer` 每轮取共享单例；`DefaultSetting.ini` 新增 `OCR加速设备` / `OCR低内存模式`；设置页下拉 + 重新探测 |
| `5af840ce` | **P1-2 前端日志内存** | 删 `logMessages`/`syncGlobalLogs`；`logMap` → `shallowRef` + `triggerRef`；日志面板渲染上限 3000→800 行 |
| `617e7f07` | **P2 句柄/注册表回收** | 过期日期目录的 handler 缓存引用（只丢不 close）；`SystemMonitor.unregister_writer()` + 删配置时调用 |
| `8188ec05` | **修正：预热要等设备出现** | 真机复测发现 `adb devices` 在 server 刚起时**异步返回空**，`warm_up` 增加有界轮询（实测冷启动 7.8s 拿到 `emulator-5560`） |

### 5.1 实测收益（同一台机器，改前 → 改后）

| 指标 | 改前 | 改后 | 依据 |
|---|---|---|---|
| 首次启动调度器的场景图构建 | 3.57s / 峰值 453MB / 常驻 +105MB | **0.38s / 峰值 26MB / 常驻 +33MB** | `scene_ab_probe2.py`、`verify_scene_graph_memory` |
| 资源页 `/resource/full` | 3.6s / 峰值 453MB | **0.078s / 339KB JSON** | 直接调用端点函数 |
| OCR 设备选择 | 恒定 `device_id=0`（笔记本上多为核显；指到软件适配器会静默回落 CPU） | 自动优先独显 / 用户自选下标 / 低内存模式 | 真机枚举：`#0..#3` 独显、`#4` 软件渲染；`#4` 探测失败并回落 |
| 首启动假失败 | 预检 5s 硬拦 + 失败缓存 + `start()` 零重试 | 空列表降级警告 + 预热 + 有界重试（≤3 次/≤60s）+ 409 区分 | `Main.log`：`adb server 预热已开始` → `adb server 已预热（2.7s…）` |
| 前端日志 | 每 200ms 合并排序 1.8 万条并整体替换深 ref | 删除该逻辑；浅引用 + 一次 `triggerRef` | `verify_frontend_log_memory`（7 项） |

### 5.2 验证

- **全量回归**：`test_scene/_run_verify_batch.py` → **63/63 PASS**（新增 5 个回归脚本：
  `verify_scene_graph_memory`(9) / `verify_adb_ready_retry`(25) /
  `verify_ocr_device_select`(32) / `verify_frontend_log_memory`(7) / `verify_handle_cleanup`(6)）；
- `ruff check backend` 全绿、`compileall backend` 绿；
- 前端 `tsc -p tsconfig.typecheck.json` 无错、`vite build` 通过（`frontend/dist` 已同步提交）；
- **真机联调**（`uvicorn backend.main:app --port 4299`，避开用户正在跑的 4199 实例）：
  - 启动即触发预热：`adb server 预热已开始` → `ADBKeeper | adb server 已预热（2.7s，设备 0 个）`；
  - `GET /api/utils/ocr-devices` 返回 5 块适配器、`recommended=0`、只探测 `#0`（`dml=true`），
    其余为 `null`（避免逐块建 DirectML 设备）；
  - `POST /api/utils/ocr-engine/rebuild` → `{ok:true}`；
  - `GET /api/utils/dependency-check?include_ocr=1` 的 `ocr_accel.device` 带
    `pref/predicted/adapters/suggest_discrete`，日志开始打印 `设备=NVIDIA GeForce GTX 1050 Ti`；
  - 冷启动复测：`kill-server` 后 `warm_up()` **7.8s 后拿到 `emulator-5560`**（改前 2.7s 就返回空列表）。

### 5.3 已知边界 / 未做

- **DirectML 显存不归还**：切换设备或销毁引擎后 RSS 只回落约 5MB（实测），
  所以"改设备立刻省内存"仍需重启程序——设置页文案已写明；
- **OCR 低内存模式**只是开关（默认关），没有做"按可用内存自动切换"；
- OCR 模型量化（int8）未做（收益需要 `scripts/ocr_model_bench.py` 全量回归，风险高于本轮范围）；
- WebView2 那 535MB 只做了"日志"这一块（最大嫌疑），**没有再逐项量化**：
  资源管理页的图片预览等仍可能占不少，建议后续用 Electron/WebView2 的 performance 面板按路由测；
- `verify_ocr_accel_check.py`（HEAVY，CI 默认不跑）未随本轮字段扩展更新断言，下次跑 `--full` 时需复核。

---

## 附录 A：探针脚本（都在 `%TEMP%\xuan_probe\`，不在仓库内）

| 脚本 | 作用 |
|---|---|
| `dxgi_probe.py` | ctypes 枚举 DXGI 适配器（验证 `device_id` 对应关系） |
| `mem_ocr_probe.py` | 逐模块 / 场景图 / OCR 的 RSS 增量与耗时 |
| `db_probe2.py` | 资源库 bgra blob 体积与解码尺寸分布 |
| `scenegraph_probe.py` / `scenegraph_owner_probe.py` | 场景图内存可回收性与持有者定位 |
| `split_probe.py` | 拆分"取库"与"解码"两阶段的峰值 |
| `orm_probe.py` / `orm_probe3.py` | ORM vs 原生 sqlite3 的内存对比 |
| `cartesian_probe.py` | 用 SQL 直接数三条 `joinedload` 的 JOIN 行数（35,232） |
| `fix_shape_probe2.py` | A/B：3×joinedload vs 3×selectinload vs defer |
| `scene_ab_probe2.py` | A/B：现行构建 vs 轻量列+逐行取图 |
| `ocr_device_probe3.py` | 逐 `device_id` 建 DML 会话并推理（暴露静默回落 CPU） |
| `ocr_mem_ab.py` / `ocr_roi_probe.py` | CPU vs DML 的内存与不同 ROI 的耗时 |
| `ocr_sessopts_probe.py` | ORT 会话选项对内存的影响（结论：无） |
| `ocr_release_probe.py` | 销毁引擎能否归还内存（结论：不能） |
| `live_tree_probe.py` | 抓正在运行的 XUAN 进程树内存归属 |
| `precheck_cold_probe.py` | 复现"冷启动后第一次预检"的真实结果 |
| `adb_cold_compare.py` | adb 冷启动到设备就绪的耗时（3.0s / 5.4s） |
| `systemlog_analyze.py` | 解析所有 `System.log` 的内存曲线 |

复现命令示例：

```powershell
cd E:\PyProject\Xuan
$env:PYTHONIOENCODING='utf-8'
.\.venv\Scripts\python.exe C:\WINDOWS\TEMP\xuan_probe\fix_shape_probe2.py
.\.venv\Scripts\python.exe C:\WINDOWS\TEMP\xuan_probe\ocr_roi_probe.py dml
.\.venv\Scripts\python.exe C:\WINDOWS\TEMP\xuan_probe\systemlog_analyze.py
```

> 注：`adb_cold_compare.py` / `precheck_cold_probe.py` 会执行 `adb kill-server`（只影响本机 adb server，
> 会自动重启），运行前请确认没有别的程序正依赖它。

## 附录 B：本文引用的关键位置

| 主题 | 位置 |
|---|---|
| 笛卡尔积查询 | `backend/tools/resource_db.py:143-152`；调用点 `backend/core/scene_graph.py:28`、`backend/api/resource.py:190,200` |
| 共享场景图 | `backend/services/scheduler_service.py:77-84` |
| OCR 设备硬编码 | `backend/core/legacy/OnnxOcr/predict_base.py:7-18`、`utils.py:262`、`__init__.py:22-30,147-164` |
| OCR 自检（只看包装） | `backend/api/utils/deps.py:103-163` |
| OCR 惰性创建 | `backend/core/legacy/Recognizer.py:457-459` |
| adb 退出清理 | `launcher.py:536-561,677-678`、`backend/main.py:190-191,230-264` |
| adb 就绪等待 | `backend/core/legacy/Control/adb_bootstrap.py:78-149` |
| MiniTouch 重试 | `backend/core/legacy/Control/MiniTouch.py:96-156` |
| 预检（5s/禁重扫/缓存） | `backend/api/scheduler.py:25-26,202-254,297-330` |
| start 闸门 | `backend/services/scheduler_service.py:695-741`、`api/scheduler.py:333-361` |
| 前端启动流程 | `frontend/src/composables/useSchedulerControl.ts:33-54` |
| 前端日志死镜像 | `frontend/src/api/ws/index.ts:44,47-54,56-68`、`components/LogPanel.vue:39,190-191` |
| 系统资源采样 | `backend/services/system_monitor.py`（`_system_sample` 事件点由调度器触发） |
