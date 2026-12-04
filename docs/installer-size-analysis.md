# 安装包体积分析与瘦身（V0.18.1）

> 目标：在不改变「发布 / 安装 / 升级 / 热更新」流程的前提下压缩安装包体积。
> 全部数字为本机实测（同一份 `build/release` 用 Inno Setup 6 编译）。

## 结论

| | 安装包 |
| :--- | ---: |
| 瘦身前（V0.18.0 原始） | **285.4 MB** |
| 0.18.0（v5 mobile + 运行时瘦身 + lzma2/ultra64） | 115.8 MB |
| 0.18.1（v6 small 换回更大一档的 rec，换取数字对稳定性） | **123.1 MB**（123,105,000 B） |
| 相对最初 | **−162.3 MB（−56.9%）** |

措施与各自贡献（实测）：

| 措施 | 收益 | 风险 |
| :--- | ---: | :--- |
| OCR 模型换 PP-OCRv5 **mobile**（172.5 MB → 21.4 MB） | **−130 MB** | 0.18.0 采用；数字对稳定性偏弱，0.18.1 起改用 v6 small |
| 可移植 Python 运行时瘦身（删构建工具/测试套件/无用数据） | **−30 MB** | 无（构建时做导入自检兜底） |
| 安装包压缩档位 `lzma2` → `lzma2/ultra64` | **−10 MB** | 无（只影响压缩/解压耗时） |
| OCR 模型换 PP-OCR**v6 small**（21.4 MB → 31.1 MB） | **+7.3 MB** | 精度更好（数字对一致 28/39→36/39、ROI 丢数字 8→3），见 [ocr-models.md](ocr-models.md) |

安装、升级、卸载、热更新链路**一行未改**：热更新只替换 `backend / frontend/dist / src`
等源码目录（`update_service.UPDATE_EXCLUDE_DIRS`），从不触碰 `_internal/venv` 与 `bin/`。

## 一、瘦身前体积构成

安装包 285.4 MB；解压后安装内容 661.3 MB / 13,163 文件。用 `scripts/analyze_installer_size.py`
按类目逐文件做 LZMA 压缩估算（合计 294.6 MB，比真实安装包高约 3%，因为 Inno 是整包 solid 压缩）：

| 类目 | 原始 MB | 压缩后 MB | 占安装包 |
| :--- | ---: | ---: | ---: |
| `bin/ppocrv5/det.onnx`（OCR 检测，PP-OCRv5 server） | 84.0 | **77.4** | 25.1% |
| `bin/ppocrv5/rec.onnx`（OCR 识别，PP-OCRv5 server） | 80.6 | **72.8** | 23.6% |
| `cv2`（其中 cv2.pyd 67.7→16.2、ffmpeg 后端 27.0→8.8、Haar 数据 9.3→1.1） | 104.7 | 26.2 | 8.9% |
| `onnxruntime`（DirectML.dll 17.7 + onnxruntime.dll 20.1 + pybind 25.3） | 67.0 | 18.7 | 6.3% |
| `src/database.db`（含 3.16 MB SQLite 空闲页） | 13.3 | 8.8 | 3.0% |
| `numpy` + `numpy.libs`（OpenBLAS 19.4 MB） | 42.3 | 8.7 | 2.9% |
| `venv/Lib/test`（CPython 测试套件） | 27.2 | 5.6 | 1.9% |
| `sympy` + `mpmath`（onnxruntime 的 shape 推断工具依赖，OCR 不 import） | 27.2 | 5.8 | 2.0% |
| `pywin32` 全家桶（含 Pythonwin IDE / scintilla / CHM 文档） | 16.5 | 5.3 | 1.8% |
| `venv/DLLs`、pip+setuptools+PyInstaller（构建工具）、其余 | — | ≈20 | ≈7% |

**结论**：两个 OCR 模型就占一半（约 150 MB 压缩后），且 fp32 权重几乎压不动（86~88%）——
体积只能靠换模型解决，其余都是几十 MB 级的"零钱"。

## 二、措施 1：OCR 模型瘦身（server → mobile → v6 small）

| | det | rec | 合计（原始） | 安装包内（压缩后） |
| :--- | ---: | ---: | ---: | ---: |
| PP-OCRv5 server（最初随包） | 88.0 MB | 84.5 MB | 172.5 MB | ≈150 MB |
| PP-OCRv5 mobile（0.18.0 采用） | 4.8 MB | 16.6 MB | 21.4 MB | ≈18 MB |
| **PP-OCRv6 small（0.18.1 采用）** | 9.9 MB | 21.2 MB | 31.1 MB | ≈26 MB |

0.18.1 把 rec 换成 PP-OCRv6 small（det 也从 v5 mobile 换成 v6 small：det 变大 5 MB，
但检测更稳），代价是模型 +9.7 MB、安装包 +约 10 MB，收益是数字类 ROI 的稳定性明显提升
（数字对个数一致 28/39→36/39、ROI 丢数字 8→3、整图相似 0.880→0.929），详见
[ocr-models.md](ocr-models.md) 的实测表。金币招财任务级判定 3/3 通过且文本与旧模型逐字相同。

## 三、措施 2：可移植运行时瘦身（−30 MB）

`build/build_release.py` 的 `_prune_runtime()` 在构造 `build/runtime` 后删除运行期确定用不到的内容，
`_verify_runtime()` 再用运行时自己的解释器导入 29 个后端依赖 + 检查 DirectML 提供器兜底
（删过头会直接构建失败）。

| 删除项 | 原始 MB | 依据 |
| :--- | ---: | :--- |
| `Lib/test`（CPython 测试套件） | 27.2 | 运行期不用 |
| `Lib/idlelib`、`lib2to3`、`ensurepip`、`pydoc_data`、`turtledemo` | 4.5 | 开发/教学工具 |
| `Lib/tkinter` + `DLLs/_tkinter.pyd` + `tcl86t.dll` + `tk86t.dll` | 4.3 | 界面由 PyInstaller 自带 tkinter 提供（launcher 用） |
| `pip` / `setuptools` / `PyInstaller` / `altgraph` / `pefile` / `ordlookup` / `win32ctypes` / `_pyinstaller_hooks_contrib` | 10.8 | 只服务"打安装包"，运行期无人 import（已 grep 确认无 `pkg_resources` 依赖） |
| `sympy` + `mpmath` | 27.2 | 仅 onnxruntime 的 `symbolic_shape_infer` 工具用；OCR 推理不 import |
| `cv2/opencv_videoio_ffmpeg*.dll` | 27.0 | 只用图像 I/O，不读视频 |
| `cv2/data`（Haar 级联） | 9.3 | 未使用 |
| `PyWin32.chm`（2.5）+ `pythonwin/scintilla.dll`/`Pythonwin.exe`/`pywin/`/`win32uiole.pyd`/`dde.pyd` | 4.5 | 程序只用 `win32ui` 取窗口 DC，不用 Pythonwin IDE |
| `DLLs/_testcapi.pyd`、`python_lib.cat` | 0.4 | 测试/签名清单 |
| `Lib/**/__pycache__` | ≈12 | 构建机产生的字节码缓存（源码仍在；自检改用 `python -B` 不再产生） |

## 四、措施 3：压缩档位（−10 MB）

`build/installer.iss`：`Compression=lzma2` → `lzma2/ultra64`（64 MB 字典，仍 `SolidCompression=yes`）。
同一份 release 实测：289.4 MB → 278.9 MB（−10.0 MB，−3.6%）。只影响压缩/解压耗时。

## 五、验证

| 项 | 结果 |
| :--- | :--- |
| 运行时瘦身后导入自检（29 个后端依赖 + DirectML） | 构建期自动执行，通过 |
| 瘦身后的运行时导入 `backend.main` | 通过 |
| 瘦身后的运行时真实 OCR（1600×900 截图） | 通过（90 字，CPU 1.2 s） |
| 金币招财任务级判定（`scripts/ocr_task_check.py`，**发布产物 build/release 内部 venv + 模型**） | 3/3 通过 |
| 发布产物后端真实启动（`_internal/venv/python.exe -m uvicorn backend.main:app`） | 端口 4199 就绪，`/api/utils/version` → 200 `{"ok":true,"version":"0.18.1"}` |
| 回归脚本 `test_scene/verify_installer_size_trim.py`（15 项） | 全 PASS |
| 回归脚本 `test_scene/verify_ocr_model_bundle.py`（12 项） | 全 PASS |
| 后端全量回归批处理 | 57/58 PASS（唯一失败 `verify_render_anomaly.py` 由**本次之前**本地 `src/database.db` 的 ROI 改动引起，与本轮无关） |
| 安装包实测（V0.18.1） | **123,105,000 B（123.1 MB）**，相对最初 285.4 MB 减少 162.3 MB（−56.9%） |

> 未覆盖：`Xuan.exe` GUI 窗口启动（本机自动化 `Start-Process` 会被安全软件卡住，未能在脚本内验证）。
> launcher 代码与 PyInstaller 打包参数本轮未改，`_internal/venv` 内容已由上面「真实启动后端」+
> 「任务级 OCR」两项覆盖；建议发版前手动双击一次安装包确认窗口正常。

## 六、可选但未做（收益小或有功能影响）

| 项 | 估算收益 | 未做原因 |
| :--- | ---: | :--- |
| `_internal/pythonwin`（PyInstaller 重复收集的 mfc140u+scintilla） | 2.2 MB | 需验证 launcher 不依赖，收益小 |
| `PIL/_avif*.pyd` | 1.75 MB | Pillow 插件可能按扩展名导入，怕 AVIF 相关路径报错 |
| `src/database.db` VACUUM（清 3.16 MB 空闲页） | ≈2 MB | 会改动 git 跟踪的数据库文件 |
| 去掉 launcher 的 tkinter 兜底弹窗（改 ctypes MessageBox） | ≈2.3 MB | 需要改 launcher 行为，收益小 |
| server 模型的 fp16 / int8 量化（模型 ≈43~86 MB） | 相对现方案 +25~68 MB | 需要 onnx 量化 + 标定校准，精度验证成本高；仅在 mobile 精度不够时作为中间档 |

## 七、复现

```powershell
# 1. 体积构成（读 build/release，逐类目 LZMA 估算）
.venv-build\Scripts\python.exe scripts\analyze_installer_size.py --preset 6 --json build\size_analysis.json

# 2. 完整构建（runtime 含瘦身与自检 → launcher → assemble(含 OCR 模型自检) → inno）
.venv-build\Scripts\python.exe build\build_release.py runtime launcher assemble inno

# 3. OCR 模型对比与任务级校验
.venv-build\Scripts\python.exe scripts\ocr_task_check.py --scene 招财 --images "<截图目录>"
```

相关回归：`test_scene/verify_installer_size_trim.py`、`test_scene/verify_ocr_model_bundle.py`。
