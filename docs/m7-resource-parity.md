# M7 资源子系统 · 原前端功能对照表（Qt 重写基线）

> 目的：v18 的 Qt 资源系统**必须与旧 Vue 前端功能对齐**（用户 2026-12-08 约束：
> 「不要设计成半成品，一定要参照原前端的实现」）。本文件把旧前端三个页面 +
> Ratio 弹窗的全部功能、交互、接口逐条拆出来，作为 Qt 实现与验收的唯一基线。
>
> 旧前端源码（v18 起不再打包、不再参与发布，仅作移植参照，目录保留在本地）：
> * `frontend/src/views/ResourceGraph.vue`（834 行）—— 场景资源图（力导向）
> * `frontend/src/views/ResourceSceneEditor.vue`（1544 行）—— 场景编辑器（画布）
> * `frontend/src/views/ResourceManager.vue`（637 行）—— 资源管理器（表单）
> * `frontend/src/components/RatioDialog.vue`（204 行）—— Ratio 点选弹窗
> * `frontend/src/api/endpoints/resource.ts`（123 行）—— 资源接口清单
>
> Qt 现状（详见 §7）：S2.1a/b/c 只完成了「资源管理器」的一部分（场景列表/元素表/
> 基本编辑/新增元素/换底图），**缺**：元素编辑弹窗全字段、跳转边管理、场景编辑器
> （画布/框选/点选/Ratio/匹配/OCR）、力导向场景图。本文件 §7 给出对齐后的切片。

---

## 1. 入口与导航（旧前端）

| 入口 | 行为 |
| :--- | :--- |
| 顶栏 `HubOutlined`「场景资源」 | 新标签页打开 `/resource-graph`（**场景资源图**，不是管理器） |
| 场景图节点**双击** | 跳到 `/resource-scene/:sceneId` 场景编辑器 |
| 场景编辑器「← 返回场景图」 | 回场景图 |
| `/resourcemanager` 路由 | 资源管理器（无侧栏入口，直接 URL 访问；内容=表单式增删改查） |

> Qt 版入口等价：顶栏「场景资源」→ 场景资源图页；图里双击节点 → 场景编辑器；
> 编辑器「返回场景图」；资源管理器可作为图页工具栏的次级入口（保持可达）。

---

## 2. 场景资源图（ResourceGraph.vue）

### 2.1 布局与工具栏

* 顶部：标题「场景资源图」+「新建场景节点」（主按钮）+「刷新场景」。

> **Qt 追加（2026-12-08 第三轮）**：顶部右侧新增**筛选**——分类下拉
> （全部 / 有底图 / 无底图 / 有标志元素 / 无标志元素 / 孤立节点）+ 场景名搜索；
> 筛选只隐藏节点（布局不重排，fit 适配可见节点）。
* 画布占满剩余空间，右上角提示文案：
  「单击节点高亮关联 · 双击进入编辑器 · 右键节点菜单 · 拖拽节点移动 · 滚轮缩放」。
* 新建场景弹窗：输入名称 + 创建（Enter 提交）。

### 2.2 数据加载

1. 并行拉取 `GET /resource/full`、`GET /resource/edges`、`GET /resource/transitions`（失败可空）。
2. 节点：`{id,name,x,y,vx,vy,width,height,hasSymbol,hasBaseImage,edges}`；
   * 宽度 = `min(240, max(60, 名称字符数×14 + 12))`，高度 22；
   * `hasSymbol` = 场景内任一元素 `symbol=true`。
3. 边：`implemented` = TransitionManager 中存在 `源场景名->目标场景名` 跳转；
   未实现的边**红色**；节点/边都存 edges 反向引用。
4. 力导向布局（近似 d3-force 参数）：
   * 初始**环形分布**：半径 `max(250, min(900, 节点数×80))`，种子随机 `mulberry32(42)`；
   * charge `-800`、link distance `280` strength `0.4`、center `(0,0)`、
     collide 半径 `max(w,h)/2 + 12`；
   * `alpha=1`、`alphaMin=0.02`、约 **70 tick** 收敛；
   * 每 tick `fitView()` 适配视口（保证全局可见），结束后再 fit。
5. 底图探测：`GET /scenes/{id}/base_image`，**并发 12**，只更新 `hasBaseImage`，不阻塞布局。

> **Qt 实现差异（2026-12-08 第二轮）**：Qt 版已改为单请求 `GET /api/resource/graph`
> （场景 id/name/hasSymbol/hasBaseImage + 边 + 已实现跳转，不含元素字段、不读图片），
> 前端布局缓存 + 新建/删除/连线本地增量，不再逐个探测底图。详见 §8/§9。

### 2.3 渲染

* 背景 `#f7f9fc`；视图变换 `translate(tx,ty) scale(scale)`。
* 先画边再画节点；节点圆角矩形 r=2。
* 节点填充：
  * 选中节点 / **出边目标** = 橙色 `#f0a020`；
  * 拖动中 = 青色 `#39C5BB`；否则蓝色 `#4682B4`。
* 节点描边：选中 `#d03050` 宽 2.5，否则 `#222` 宽 1.2。
* 节点文字：高亮（选中/关联）= 蓝 `#2080f0`；无底图 = 黄 `#f5c518`；否则白。
* 边：默认 `#696969`；未实现跳转 `#e53935`；选中节点出边 `#f5c518` 宽 3；
  箭头 size=14；边线裁剪到节点矩形边界（intersectRect）。

> **Qt 追加（第三轮）**：总览（文字隐藏）时节点条屏幕宽度上限 **30px**、
> 碰撞间距加大，视觉间隙更大；拖拽/平移走快速绘制（跳过文字/非焦点边/抗锯齿，
> 实测 49ms→7ms/帧），松手恢复完整渲染。

> **Qt 实现差异（2026-12-08 第二轮）**：背景/文字/描边走主题 token（支持暗色）；
> 总览边线大幅淡显（alpha≈55），悬停/选中节点时只点亮其关联边（230）、其余压到 30，
> 箭头仅在缩放≥0.5 或聚焦时绘制；一屏 200 节点不再"毛线团"。

### 2.4 交互

| 操作 | 行为 |
| :--- | :--- |
| 单击节点 | 选中并高亮**出边**及目标节点；开始拖拽 |
| 拖拽节点 | 更新 x/y 并重绘 |
| 单击空白 | 取消选中；进入平移模式（拖动平移） |
| 滚轮 | 以鼠标为锚点缩放，`×1.15 / ÷1.15`，范围 **0.2~3** |
| 双击节点 | 进入场景编辑器 |
| 悬停节点 | 高亮该节点 + 只点亮其连线（其余进一步淡显）；**不再弹名称 tooltip**（名称画在节点上，2026-12-08 用户反馈） |
| 右键节点 | 菜单：复制场景名称 / 连接到场景 ▸ 未连接场景列表 / 断开连接 ▸ 已连接出边列表 / 分隔线 / 删除场景（红） |
| 右键「复制场景名称」 | 写剪贴板（Qt 用 QClipboard，成功/失败提示） |
| 右键「连接到场景」→ 目标 | `POST /resource/edges {source_scene_id,target_scene_id}` 后重载 |
| 右键「断开连接」→ 目标 | `DELETE /resource/edges`（body 带 source/target）后重载 |
| 右键「删除场景」 | 确认「同时删除所有元素、连接边，不可恢复」→ `DELETE /resource/scenes/{id}`；有边则全量重载，无边则本地移除 |

* 右键菜单「连接/断开」子项按当前出边动态构建，无候选时显示禁用项。
* 窗口 resize 时重新 fit。

### 2.5 新建场景节点

* 弹窗输入名称（非空校验）→ `POST /resource/scenes {name}`；
* **不触发全量刷新**：直接用返回的 `scene` 在画布中心（带偏移 `节点数%8×24`）加节点；
* 名称过长时按同一宽度公式截断显示。

---

## 3. 场景编辑器（ResourceSceneEditor.vue）

### 3.1 布局

* 顶部工具栏：`← 返回场景图`｜标题「场景编辑器：场景名」｜底图状态标签
  （`底图 1600×900` / `无底图(白色占位)`）｜模式提示标签
  （`框选 ROI 模式：拖拽鼠标绘制区域` / `坐标点选模式：点击底图设置坐标`）｜
  右侧按钮：`设置底图`、`刷新底图`、`刷新场景`、`新建元素`（主按钮）。
* 主体左 3/4：画布（底图 + 选中元素标注 + 实时框选预览）；
  底部提示：`滚轮缩放 · 拖拽平移 · 拖入 PNG 图片可设为底图`（模式时替换为对应提示）。
* 右侧 1/4：上「元素列表」树（根=场景节点，叶=元素，带类型角标）+ 下「属性」面板
  （场景属性 / 元素属性 / 空态提示）。

### 3.2 元素树

* 根节点=场景名，展开；叶=元素名 + 角标：
  `★标志`(#d03050) / `IMG`(#2080f0) / `坐标`(#4a4a4a) / `OCR`(#e8820c)；
* 点击叶节点选中元素并同步属性面板 + 画布标注；点击根节点进入「场景属性」模式；
* 选中元素时画布**只绘制该元素**（取消选中/切换自动清除）。

### 3.3 画布（核心交互）

* 底图：`GET /scenes/{id}/base_image`；`fit` 变换把底图像素映射到画布
  （等比缩放 + 居中），叠加 `view{scale,tx,ty}`。
* 缩放/平移与场景图同理（滚轮以鼠标为锚点，范围 0.2~3）。
* **ROI 框选模式**（仅 IMG/OCR 元素可进入）：
  进入后提示「拖拽鼠标框选 ROI 区域」；mousedown 记录起点（底图像素坐标），
  mousemove 实时画红色虚线框 + 8% 填充，mouseup 写回 `roi_x/roi_y/roi_width/roi_height`（取整）；
  退出模式。
* **坐标点选模式**（仅 COORDINATE 元素可进入）：
  提示「点击底图设置坐标」；点击把**底图像素坐标**写回 `coordinate_x/coordinate_y`。
* **Ratio 点选**：属性面板「设置Ratio」打开 `RatioDialog`：
  * 弹窗标题「设置 Ratio（点击元素图片选择位置）」；
  * 显示**元素图片**（不是底图），鼠标移动画红色十字，实时显示 `Ratio: (x,y)`；
  * 点击取 `x/显示宽, y/显示高`，**允许 <0 或 >1**（相对元素图片，超边界有效）；
  * 确定后写回 `ratio_x/ratio_y` 并**立即保存**（保留 3 位小数）。
* 底图上传：`设置底图`选择文件 / **拖入画布** → 仅接受 PNG →
  `POST /scenes/{id}/base_image`（multipart）→ 成功刷新底图与状态标签。
* 元素标注绘制规则（选中红色 `#ff4d4f`，非选中不画；`drawElement`）：
  * IMG：ROI 矩形 + 半透明填充 + 左上角 `IMG[·点击] 名称` + **附着点圆点**
    （`roi_x + roi_w×ratio_x, roi_y + roi_h×ratio_y`）；
  * COORDINATE：十字 + 中心点 + `坐标 名称`；
  * OCR：ROI 矩形（橙色）+ 识别框信息（选中时）。

### 3.4 属性面板

**场景属性模式**（点树根）：
* 场景名称输入（Enter 保存）、底图文件路径提示、元素数量、「执行匹配」说明；
* 按钮：`识别当前场景`（`POST /scenes/{id}/match`）、`保存场景名`（`PUT /scenes/{id} {name}`）。
* 识别结果（2026-12-08 第二轮）：不再打印 JSON，改为人类可读：
  * 成功：状态标签「识别成功」+「当前底图 = 「场景名」（识别结果：…）」；
  * 失败：状态标签「识别失败」+ 原因 + 每个标志元素「最高相似度 X < 阈值 Y；ROI …；建议阈值 ≤X」，
    对 IMG/TEMPLATE 标志元素提供「查看热力图」按钮（`GET /scenes/{id}/match-heatmap/{element_id}`，
    非 modal 弹窗显示 JET 响应叠加图 + 最高响应框），供定位/调阈值；
  * 无标志元素/SIFT/OCR 标志元素给出文字原因，不伪造热力图。

**元素属性模式**（点树叶）：
* 名称（Enter 保存）
* 类型下拉（IMG/COORDINATE/OCR_AREA；**切换类型会重置该类型默认值**，见 §3.5）
* IMG 专属：标志开关（勾选自动把名字改为「标志」）、匹配方式下拉、阈值、
  **ROI 显示标签 `[x, y, w, h]` + 「框选ROI」按钮**、**「设置Ratio」按钮**
* OCR 专属：OCR 阈值、`执行 OCR 识别` 按钮（`POST /elements/{id}/ocr`，
  结果弹窗列出 `{text, box}`，按钮文案变 `识别到 N 条文本`）
* 坐标专属：点选按钮（进入坐标点选模式）
* IMG 底部操作：`查看图片`（弹窗预览元素图）、`选择图片`（上传替换，仅 IMG）、
  `执行匹配`（`POST /elements/{id}/match`，结果弹窗：matched/score/位置/耗时等）
* 底部：`删除`（确认）＋`保存修改`（`PUT /elements/{id}`，成功刷新并保持选中）

### 3.5 新建元素弹窗（编辑器内，2026-12-08 精简）

用户要求：新建时只填必要字段，其余用默认值，创建后在编辑器右侧修改。

* 场景固定为当前场景（不显示所属场景下拉）；**只保留**：元素名称、元素类型、**标志元素**（绿色拨杆）；
* **标志元素**语义：`symbol=true` 表示该元素是当前场景的匹配标志（不是"点击坐标"）；
  勾选后名称自动改为「标志」，取消且名称仍为「标志」时清空；
* 默认值（`DEFAULT_ELEMENT`）：match_type=0（模板匹配）、threshold=0.8、ratio 0.5/0.5、
  ROI = 当前底图全宽高（无底图回退 1600×900）、ocr_min_score=0.6、coordinate 0/0；
* 确定 → `POST /elements`（完整 payload）→ 刷新元素列表/选中新元素，再在右侧属性面板改其余参数。

### 3.6 数据加载/刷新

* `listScenes` 找当前场景名（底部标签用）；`刷新场景` = `GET /scenes/{id}/elements`；
* 元素数组刷新后重绘画布，保持选中 id。

---

## 4. Ratio 弹窗（RatioDialog.vue，见 §3.3）

* 640px 宽；图片展示元素图（`GET /elements/{id}/image`），最大高 480、可滚动；
* 鼠标移动即实时预览 Ratio 与十字位置；点击确定后 emit `confirm({x,y})`；
* 「确定」在未移动过鼠标前禁用（`picked=false`）；
* 允许 ratio 超出 [0,1]（元素图边缘外的附着点，运行期有意义）。

---

## 5. 资源管理器（ResourceManager.vue）

> 与编辑器并行存在的"表单式"管理页；Qt 版当前页面即来源于此，但只实现了一部分。

### 5.1 布局

* 顶部：标题「场景资源管理」+ 状态标签（`加载中…` / `已加载 N 个场景 / M 个元素`）+
  `批量刷新` + `新增场景`。
* 左栏 260px：搜索框 + 场景列表（名称 + 元素数标签，选中高亮）。
* 右区：未选场景空态「请选择左侧场景，或新建场景」；选中后：
  * 场景标题（名称 + 元素数）+ `重命名场景` + `删除场景`（确认：同时删除全部元素与跳转边）；
  * 「元素列表」卡片：右上 `新增元素`；数据表（**分页 10 条/页**）：
    名称 / 类型 / 匹配 / 阈值 / 比例 / ROI / 点击坐标 / 操作（`编辑`、`删除`确认）。
* 底部折叠区「场景跳转边管理」：源场景下拉 → 目标场景下拉 + `添加跳转`；
  边表格：源场景 / 目标场景 / 操作（删除确认）。
* 场景弹窗（新增/重命名）：场景名称输入。
* 元素弹窗（560px，新增/编辑共用）：名称、所属场景（**编辑时禁用**）、元素类型、
  匹配方式、阈值、比例 X/Y、ROI X/Y/宽/高、OCR 阈值、坐标 X/Y、点击坐标开关
  （`symbol`）。保存后刷新该场景元素（`GET /scenes/{id}/elements`）。

> **已删除（2026-12-08 用户确认）**：资源管理器整页删除；其"全字段元素弹窗"被编辑器
> 新建弹窗取代，`symbol` 文案统一为「**标志元素**」，不再出现"点击坐标（symbol）"。

### 5.2 接口

`GET /resource/full`、`GET /resource/scenes`、`POST /resource/scenes`、
`PUT /resource/scenes/{id}`、`DELETE /resource/scenes/{id}`、
`GET /resource/scenes/{id}/elements`、`GET/POST/DELETE /resource/edges`、
`POST /resource/elements`、`PUT/DELETE /resource/elements/{id}`。

---

## 6. 后端接口清单（resource.ts 对照）

| 接口 | Qt 调用方式 |
| :--- | :--- |
| `GET /api/resource/full` | `http.get` |
| `GET /api/resource/scenes` | `http.get` |
| `POST /api/resource/scenes` | `http.post` |
| `PUT /api/resource/scenes/{id}` | `http.put` |
| `DELETE /api/resource/scenes/{id}` | `http.delete` |
| `GET /api/resource/scenes/{id}/elements` | `http.get` |
| `GET /api/resource/edges` | `http.get` |
| `POST /api/resource/edges` | `http.post` |
| `DELETE /api/resource/edges`（body 传 source/target） | 需 `HttpClient.request_json(method,path,payload)` 支持 DELETE body |
| `GET /api/resource/transitions` | `http.get` |
| `POST /api/resource/elements` | `http.post` |
| `PUT /api/resource/elements/{id}` | `http.put` |
| `DELETE /api/resource/elements/{id}` | `http.delete` |
| `GET /api/resource/elements/{id}/image` | `http.get_bytes` |
| `POST /api/resource/elements/{id}/image` | `http.post_file` |
| `POST /api/resource/scenes/{id}/match` | `http.post` |
| `POST /api/resource/elements/{id}/match` | `http.post` |
| `POST /api/resource/elements/{id}/ocr` | `http.post` |
| `GET /api/resource/scenes/{id}/base_image` | `http.get_bytes` |
| `POST /api/resource/scenes/{id}/base_image` | `http.post_file` |

---

## 7. Qt 实现切片与状态（对齐后）

| 切片 | 内容 | 状态 |
| :--- | :--- | :--- |
| **S2.1a 只读浏览** | 场景列表/搜索、底图、元素表、元素图与属性 | ⛔ 随 S2.1d 管理器删除而移除（能力并入场景图/编辑器，保留为历史记录） |
| **S2.1b 基础编辑** | 场景增删改名、元素字段编辑（内联表单）、换图、删元素 | ⛔ 随 S2.1d 管理器删除而移除（场景增删/改名在场景图与编辑器仍有覆盖） |
| **S2.1c 新增元素/换底图** | 新增元素对话框（简化版）、场景底图更换 | ✅ 已由场景编辑器覆盖（新建元素/设置底图），管理器随 S2.1d 删除 |
| **S2.1d 管理器对齐** | 按 §5 重构：状态栏/批量刷新/分页表格（比例/ROI/坐标/操作列）/场景弹窗/元素全字段弹窗/**跳转边管理** | ⛔ **已删除**（2026-12-08 用户确认：能力被场景图 + 单场景编辑器覆盖，保留 `ElementDialog` 与 7 项回归；`ui/views/resource_page.py` 已移除） |
| **S2.2a 场景编辑器骨架** | 三栏布局、底图 fit/缩放/平移、元素树+属性面板、底图上传/拖拽、场景名保存、场景识别、选中标注绘制 | ✅ 已完成（2026-12-08，`ui/views/scene_editor.py` + `ui/widgets/scene_canvas.py`） |
| **S2.2b 画布交互** | ROI 框选、坐标点选、RatioDialog 点选（标注/图片/匹配/OCR/新建元素已在 S2.2a 完成） | ✅ 已完成（2026-12-08，`ui/widgets/scene_canvas.py` + `ui/dialogs/ratio_dialog.py`） |
| **S2.2b 力导向场景图** | §2 全部：力导向、节点/边渲染、拖拽/平移/缩放、右键菜单（复制/连接/断开/删除）、双击进编辑器、新建场景节点、未实现边标红 | ✅ 已完成并优化（2026-12-08；`scene_graph.py` + `force_layout.py` + `scene_graph_canvas.py`；真实后端 200 场景/324 边验证；见下方 S2.2c） |
| **S2.2d 去中心拥挤（第二轮）** | 连线弹簧度归一化（`1/sqrt(max(deg))`）+ hub 碰撞留白 + 连线分级淡显（总览 55/聚焦 230）+ 悬停点亮关联边 + 暗色 token | ✅ 已完成（2026-12-08，见 §9） |
| **S2.2c 性能/视觉/交互优化** | 单请求 `GET /api/resource/graph`（无底图探测、无元素字段）+ 布局向量化/缓存 + 新建/删除/连线本地增量；紧凑工具栏（28px/22px）；语义缩放 + 抗锯齿 + 边降低噪声；编辑器跨场景响应过滤 + 非 modal 结果 + 右栏 360px/紧凑按钮/左对齐 | ✅ 已完成（2026-12-08，详见 §8 性能基线） |
| **S2.3 导航接线** | 顶栏 → 场景图；图双击 → 编辑器；编辑器返回场景图；`--page` 截图支持 home/graph/editor | ✅ 已完成（2026-12-08；管理器入口与 `--page resource` 已随 S2.1d 删除） |

> 一致性要求（验收时逐条打勾）：
> 1. 所有**坐标类**数据（ROI、坐标、Ratio）必须能在底图/元素图上**点选/框选**得到，
>    数字输入框保留但只是辅助（与原前端一致，不能只有填数字）；
> 2. 场景图右键连接/断开、双击进编辑器、未实现边标红、无底图节点黄字；
> 3. 编辑器元素树角标、标志自动改名「标志」、类型切换重置默认值、ROI 默认全屏；
> 4. Ratio 允许越界、十字实时预览、确定前需点过图；
> 5. 所有删除操作二次确认；所有写操作成功刷新并保持选中；
> 6. 文字与配色沿用旧前端语义（类型角标色、节点/边配色）。

### 7.1 当前缺口（对照 §2/§3）

* 资源管理器：⛔ 已删除（2026-12-08，用户确认；能力被场景图 + 编辑器覆盖，`ElementDialog` 保留）。
* 场景图性能/视觉：✅ S2.2c 已完成（单请求图数据 + 布局缓存 + 本地增量 + 抗锯齿/语义缩放）。
* 场景编辑器：S2.2a ✅ 骨架 + S2.2b ✅ 画布交互（ROI 框选 / 坐标点选 / Ratio 点选）已落地。
* 场景图：✅ 已对齐（S2.2b）。
* 导航：✅ 已对齐（S2.3：顶栏→场景图→编辑器→返回；资源管理器入口已删除）。

## 8. 场景图性能/视觉基线（2026-12-08 实测）

| 项 | 旧实现 | 新实现 |
|---|---|---|
| 数据请求 | full(962 元素全字段) + edges + transitions，再对 200 场景逐个探测底图 | 单请求 `GET /api/resource/graph`（83KB；200 场景/324 边/349 跳转） |
| 底图判断 | 199 张图共 **608MB** 下载，`get_scene_by_id` **295ms/次** | 服务端 `scandir` 文件名集合 + `_safe_scene_filename`，**<1ms/请求** |
| 接口耗时 | /full ORM 76ms + 边/跳转 + 探测 | 首请求 ~120ms（含固定开销）、稳态 **~30ms** |
| 布局 | 全量力导向约 **4.0s**（本机负载下 9.5s） | 碰撞向量化 **~436ms/200 节点 70 tick**；页面级布局缓存命中 **<5ms** |
| 新建/删除/连线 | 新建全量重排；删除（有边）全量 reload + 重排 | 新建本地插入 + 一次布局；删除/连线/断开**本地增删、不重排不 reload** |
| 渲染 | 无抗锯齿（箭头/线条有锯齿） | Antialiasing/TextAntialiasing、圆角线帽、边半透明、缩小不画箭头；缩放过小时不画文字（悬停 tooltip 显示名称） |

> 视觉参数说明：旧 Vue 的 d3-force 参数（charge -800/link 280/collide +12）在 200 节点一屏全图时
> 中心过密；Qt 版按节点数放大（200 节点 charge≈-2000、link≈392、collide pad≈28），仍保持
> "一屏全图"，并用布局缓存保证刷新/增删 <1s。

* 剩余：本地 `frontend/` 目录是否删除由用户决定（Q3）；仓库已停止跟踪、安装包不携带。

## 9. 第二轮（2026-12-08）：识别热力图 / 控件 / 主题 / 去拥挤

### 9.1 场景识别失败热力图
* `POST /scenes/{id}/match` 失败时附带 `failure`（逐标志元素 max_score/threshold/roi/best_box/heatmap_available）；
* `GET /scenes/{id}/match-heatmap/{element_id}` 返回 PNG（JET 响应图叠加 ROI 原图 + 最高响应框）；
* 编辑器人类可读展示成功/失败，失败可按标志元素打开非 modal 热力图；SIFT/OCR 标志只给文字原因。

### 9.2 参数控件统一
* 场景编辑器/配置设置/设置页/任务参数/预约弹窗/新建元素：输入/下拉/数字统一 26px、13px、
  QSS `dense` 留白；compact 按钮同高；
* 下拉框全部 `NoWheelComboBox`（滚轮不改选项）；匹配阈值/OCR 阈值 `ThresholdSpinBox` 支持滚轮；
  其他数字框仍无滚轮；
* 标志元素改绿色 `LineSwitch`（46×26）。

### 9.3 日/夜主题
* `theme.PALETTES`（light/dark）+ 可变 `COLORS`；`theme_manager` 负责应用 QSS/QPalette/自绘刷新；
* 默认 `auto` 跟随 Windows（Qt `colorScheme` + 注册表轮询兜底），手动模式持久化到
  `AppConfigLocation/ui_theme.json`；顶栏日/月按钮左键切换、右键选择跟随系统/浅色/深色；
* 暗色覆盖顶栏/页面/卡片/场景图/画布/日志/表格/弹窗（自绘颜色全部 token 化）。

### 9.4 场景图去拥挤（实测 201 场景/324 边）
* 连线弹簧按两端度数归一化 `1/sqrt(max(1,deg))`；高度数节点碰撞半径 `+min(16, deg*0.6)`；
* 同数据布局：中心集中度 **0.40→0.279**、重叠对 **723→535**、布局 **~227ms**（201 节点/70 tick）；
* 总览边 alpha 55，悬停/选中关联边 230、其余 30；箭头缩放≥0.5 才画；节点文字仍语义隐藏；
* 截图 `log/r19_graph_light.png`、`log/r19_graph_dark.png`（中间仍有密度，但不再黑团/毛线团）。

## 10. 第三轮修复（2026-12-08 用户反馈 1–6）

* **拨杆**：`LineSwitch` 默认 30×14（约字体高度、稍矮），场景编辑器/新建元素/任务树同步；
* **任务参数页**：参数名改左对齐；
* **场景图**：顶部筛选 + 场景名搜索；节点条总览屏幕宽度上限 30px、碰撞间距加大；
  拖拽/平移快速绘制（实测 ~49ms→7ms/帧）；悬停不再 tooltip；
* **现场崩溃修复**：`Test` 场景「3」勾为标志但无图片 → `gray/mask` 缺失；
  识别/匹配对缺图元素安全跳过（返回未命中，不再 AttributeError 拖垮调度器）；
* **停止生命周期**：框架级错误在扫描线程直接 `stop()` 时，`stop()` 末尾统一
  `_finish_lifecycle("stop")`，最终快照 `stopping=False`，卡片退出"停止中"。
