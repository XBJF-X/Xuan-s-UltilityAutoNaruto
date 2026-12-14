# OCR 模型（随包分发）

> 本文记录 `bin/ppocrv5/` 里随安装包分发的 OCR 模型：来源、校验值、为什么选它、
> 换模型时的验证方法与回滚步骤。ONNX 大文件不进 git（见 `.gitignore` 的
> `/bin/ppocrv5/*.onnx`），本地构建必须放好；CI 会从 HuggingFace 下载并按本文
> SHA-256 校验。字典 `ppocrv5_dict.txt` 随代码版本化，保证模型与字典配对。
>
> 目录名与文件名保持 `ppocrv5` 是**故意**的：热更新不携带模型，老安装包里的
> `bin/ppocrv5/` 仍是旧模型，代码按同一路径读取即可继续工作（模型与字典永远成对来自
> 同一个安装包，不会和代码版本错配）。0.18.1 起这三份文件的**实际内容**是 PP-OCRv6 small。

## 当前模型：PP-OCR**v6** small（0.18.1 起）

| 文件 | 体积 | SHA-256 |
| :--- | ---: | :--- |
| `det.onnx`（文本检测，PP-OCRv6_small_det） | 9.9 MB | `d73e0058b7a8086bbd57f3d10b8bcd4ff95363f67e06e2762b5e814fe9c9410e` |
| `rec.onnx`（文本识别，PP-OCRv6_small_rec） | 21.2 MB | `5435fd747c9e0efe15a96d0b378d5bd157e9492ed8fd80edf08f30d02fa24634` |
| `ppocrv5_dict.txt`（18708 字字典，**v6 专用**） | 94 KB | `8f2516d536b003c4caead6e87bcc2ebb3e2427e2ea0ded7717a4aadac8adb7a2` |

- 来源：HuggingFace `PaddlePaddle/PP-OCRv6_small_det_onnx`、`PaddlePaddle/PP-OCRv6_small_rec_onnx`
  （Apache-2.0），文件 `inference.onnx`；国内直连 huggingface.co 不通时用镜像
  `https://hf-mirror.com/PaddlePaddle/PP-OCRv6_small_{det,rec}_onnx/resolve/main/inference.onnx`。
- **字典必须换**：v6 rec 输出 18710 类（blank + 18708 字 + 空格），v5 的 18383 字字典不匹配。
  字典从 `PP-OCRv6_small_rec_onnx/inference.yml` 的 `PostProcess.character_dict` 逐行抽出，
  落成 `bin/ppocrv5/ppocrv5_dict.txt`（沿用文件名，代码零改动）。
- 与现用 pipeline 的接口完全一致：det 输入 `[B,3,H,W]` → 输出 `[B,1,H,W]` 概率图；
  rec 输入 `[B,3,48,W]` → 输出 `[B,T,C]` 的 CTC logits（单输出），
  `backend/core/legacy/OnnxOcr` 无需改动。

### 为什么是 v6 small

v5 mobile（0.18.0 起）已经把安装包从 285 MB 压到 116 MB，但它的 rec 在
「`1/8` 这类数字对」上不够稳（线上 `StepFailedError` 的根因就是数字对没读全）。
v6 small 在**只增大约 10 MB 模型**的前提下，几乎所有精度口径都明显更好（见下表），
而体积仍远小于 v5 server（172.5 MB）。

## 实测精度（基线 = PP-OCRv5 server）

测试集：`C:\Users\ATRI_Robots\Desktop\OCR识别金币招财补强\screenshot\金币招财`（3 张，
线上报 `StepFailedError` 的现场截图）+ `log\玄不救非\2026-12-02\screenshot`（20 张，
去重后 15 张）。工具：`scripts/ocr_model_bench.py`、`scripts/ocr_task_check.py`。

| 口径 | 现用 v6 small | 对比：v5 mobile（0.18.0） | 对比：v5 server（旧） |
| :--- | :--- | :--- | :--- |
| 金币招财任务级判定（走 `JinBiZhaoCai` 解析逻辑） | **3/3 通过** | 3/3（逐字相同） | 3/3 |
| 全部 15 张图真实文字行（597 行 rec-only） | **492/597 一致（82.4%）**，相似 0.914 | 464/597（77.7%），0.905 | 1.000 |
| 场景库 43 个 OCR_ROI × 15 图（525 裁剪样本） | **字符相似 0.951，丢数字 3/525** | 0.936，丢 8/525 | 1.000 |
| 数字对个数一致（基线含 `\d+/\d+` 的 39 个 ROI 样本） | **36/39** | 28/39 | 39/39 |
| 整图（1600×900）行召回 / 相似度 | **0.841 / 0.929** | 0.778 / 0.880 | 1.000 / 1.000 |
| 速度 | 0.42 s/张（整图） | 0.52 s/张 | 1.2~1.5 s/张 |

- 「数字对个数一致」是给 `JinBiZhaoCai` 这类任务准备的关键指标：它要求 ROI 里正好
  1 个或 2 个数字对，个数一变就会 `StepFailedError`。v6 small 把这类失败从 11/39 降到 3/39。
- 剩余差异集中在长列表/公告类噪声 ROI（`活动列表`、`列表文本`、水印 `2002MK-2017…`），
  以及 `1/8` 被截成 `1/` 的个例；**干净数字 UI 区域与 server 输出一致**。
- det 侧：v5 的 `limit_side_len=960` / `box_thresh=0.6` 等阈值沿用未调（v6 默认值可能略有差异，
  实测精度已达标，未做进一步调参）。

## 候选方案对比（2026-12-05 实测，含未采用档位）

PaddleOCR 3.7 起提供 PP-OCRv6，官方直接发 ONNX。体积为「模型 + 字典，LZMA 压缩后为安装包内体积」：

| 方案 | det | rec | 原始合计 | 压缩后 | 安装包估算 |
| :--- | ---: | ---: | ---: | ---: | ---: |
| PP-OCRv5 server | 88.0 MB | 84.5 MB | 172.5 MB | 150.2 MB | ≈248 MB |
| PP-OCRv5 mobile（0.18.0 现用，已退役） | 4.8 MB | 16.6 MB | 21.4 MB | 18.3 MB | 115.8 MB（实测） |
| PP-OCRv6 tiny | 1.8 MB | 4.5 MB | 6.2 MB | 5.6 MB | ≈103 MB |
| PP-OCRv6 tiny det + small rec（混搭） | 1.8 MB | 21.2 MB | 23.0 MB | 19.8 MB | ≈117 MB |
| **PP-OCRv6 small（当前采用）** | 9.9 MB | 21.2 MB | 31.0 MB | 25.6 MB | **123.1 MB（实测）** |
| PP-OCRv6 medium | 62.0 MB | 76.6 MB | 138.6 MB | — | ≈260 MB（未测） |

| 方案 | 整图相似 | 行召回 | 真实文字行完全一致 | ROI 字符相似 | ROI 丢数字 | 数字对个数一致 | 速度 |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| PP-OCRv5 mobile | 0.880 | 0.778 | 77.7% | 0.936 | 8/525 | 28/39 | 0.52 s/张 |
| PP-OCRv6 tiny | 0.884 | 0.775 | 74.2% | 0.928 | 5/525 | 24/39 | 0.15 s/张 |
| PP-OCRv6 混搭（tiny det + small rec） | 0.903 | 0.809 | 82.4% | 0.945 | 3/525 | 36/39 | 0.37 s/张 |
| **PP-OCRv6 small（采用）** | **0.929** | **0.841** | **82.4%** | **0.951** | **3/525** | **36/39** | 0.42 s/张 |

结论与取舍：

- **v6 small**：精度最高档里体积可接受的一档，数字对稳定性与混搭并列第一；
- **混搭（23 MB / ≈117 MB 安装包）**：体积和 v5 mobile 基本持平、精度接近 v6 small，
  但整图"行准确"略低（tiny det 会把大号艺术字拆成单字框 `高`/`十`/`通`/`灵`）；
- **v6 tiny（6.2 MB / ≈103 MB）**：最省体积最快，但字典只有 6904 字（实测 `累`→`翠`），
  数字对一致仅 24/39，数字类任务风险偏高；
- **v6 medium（138.6 MB）**：官方称比 v5 server 精度 +5.1%，安装包会回到 ≈260 MB，不划算。

## CI 下载

`.github/workflows/release.yml` 的「下载 OCR 模型」步骤会从 HuggingFace 主源、
`hf-mirror.com` 备源下载 `det.onnx` / `rec.onnx`，并按上表 SHA-256 校验；
字典直接使用 git 中的 `bin/ppocrv5/ppocrv5_dict.txt`，同样校验 SHA-256。
本地构建仍需自己放好三份文件。

## 回滚

ONNX 模型不在 git 里，回滚 = 换回旧文件后**重新打包**（`build_release.py assemble inno`）。

```powershell
# 回滚到 0.18.0 的 v5 mobile（21.4MB，安装包 115.8MB）
Copy-Item build\ocr_eval\v5_mobile\det.onnx bin\ppocrv5\det.onnx -Force
Copy-Item build\ocr_eval\v5_mobile\rec.onnx bin\ppocrv5\rec.onnx -Force
Copy-Item build\ocr_eval\v5_mobile\ppocr_keys_ocrv5.txt bin\ppocrv5\ppocrv5_dict.txt -Force

# 回滚到最早的 v5 server（172.5MB）
Copy-Item build\ocr_eval\server_backup\det.onnx bin\ppocrv5\det.onnx -Force
Copy-Item build\ocr_eval\server_backup\rec.onnx bin\ppocrv5\rec.onnx -Force
Copy-Item build\ocr_eval\server_backup\ppocrv5_dict.txt bin\ppocrv5\ppocrv5_dict.txt -Force
```

| 版本 | det | rec | 字典 |
| :--- | ---: | ---: | --- |
| v5 server | 88.0 MB `61824840…` | 84.5 MB `59190b4c…` | `ppocrv5_dict.txt` 18383 字 |
| v5 mobile | 4.8 MB `4d97c44a…` | 16.6 MB `cacf09bb…` | `ppocr_keys_ocrv5.txt`（与 v5 dict 内容一致） |

> 体积预算护栏：`test_scene/verify_ocr_model_bundle.py::ShippedModelBudgetTest`
> 限制随包模型 ≤ 40 MB（v6 small 为 31 MB）。放回 v5 server 需要同步改该常量并在这里记录原因。

## 换模型时的验证流程

```powershell
# 1. 候选模型三口径对比（整图 / 真实文字行 rec-only / 全库 ROI；基线用 server 备份最稳）
.venv-build\Scripts\python.exe scripts\ocr_model_bench.py --baseline build\ocr_eval\server_backup `
    --variant "candidate=build\ocr_eval\v6_small" `
    --images "C:\...\screenshot\金币招财" --images "log\玄不救非\2026-12-02\screenshot" `
    --rec-only --out build\ocr_eval\report_rec_candidate.json

.venv-build\Scripts\python.exe scripts\ocr_model_bench.py --baseline build\ocr_eval\server_backup `
    --variant "candidate=build\ocr_eval\v6_small" `
    --images "C:\...\screenshot\金币招财" --roi-db src\database.db `
    --out build\ocr_eval\report_roi_candidate.json

# 2. 任务级判定（真正决定任务会不会报 StepFailedError）
.venv-build\Scripts\python.exe scripts\ocr_task_check.py --scene 招财 `
    --images "C:\Users\ATRI_Robots\Desktop\OCR识别金币招财补强\screenshot\金币招财" `
    --model-dir build\ocr_eval\v6_small

# 3. 单元/构建自检
.venv\Scripts\python.exe -X utf8 test_scene\verify_ocr_model_bundle.py
```

> v6 的字典必须从 `inference.yml` 抽：`PostProcess.character_dict` 是一行一个字符的 YAML 列表
> （`scripts/ocr_model_bench.py` 不负责抽字典，换模型时先用 `inference.yml` 生成 txt 放到模型目录）。

## 体积与安装包

| 阶段 | 安装包 |
| :--- | ---: |
| 最初（v5 server，未做任何瘦身） | 285.4 MB |
| 0.18.0（v5 mobile + 运行时瘦身 + lzma2/ultra64） | 115.8 MB |
| **0.18.1（v6 small + 运行时瘦身 + lzma2/ultra64）** | **123.1 MB**（123,105,000 B；相对最初 −56.9%） |

详见 [installer-size-analysis.md](installer-size-analysis.md)。
