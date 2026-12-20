# 方案 A 设计：视觉模型定位题图 bbox → 服务端裁切 → 关联题目

> req-id：`figure-bbox-crop`
> 作者岗位：planner（本文件是**方案设计**，不是实现依据；实现须等 `approval-log.md` 第 2 行 `status: approved`）
> 基于 worktree `paseo/figure-bbox-crop`（HEAD = `9b197e9`，基线 `paseo/final-pdf-fig-crop` 已合入）

## 0. 结论（TL;DR）

在「整页渲染」之外新增一条**独立的「题图定位」视觉调用**，按页输出每张题图在整页图中的**归一化 0..1 bbox**；服务端把这些 bbox 换算成页/图像素框后裁切，复用现有 `@@FIGn@@` → `fig_map` 关联到题干。定位采用 **「确定性 `locate_figure_regions` 优先，命中 0 区域时才走视觉定位」** 的降级策略，故原生 PDF 路径完全不变、零回归。

**档位：L1**。不改任何 HTTP 端点签名/响应结构、不改 DB schema（无迁移）、不改 `AIQuestion`/`RawQuestion`/`QuestionList`/`contracts.py` 契约，纯新增内部「定位→裁切→复用 fig_map」侧链路。证据见 §6。

---

## 1. 背景与根因（以今日实测为准）

| 来源 | 现象 | 根因 |
|---|---|---|
| 单图 `/upload/image-recognition` | 识别 4 题，但 `image` 节点为 0，带「如图」的题没有配图 | `process_image` 从不携带题图小图；`AIExtractor.extract` 未传 `figures`，`@@FIGn@@` 链路空转 |
| 照片转单页 PDF（`/imports?mode=extract`） | completed count=4 failed=0，`page-1.png` 可访问，`fig-1-*.png` 全 404，`image` 节点 0 | 照片 PDF = 1 张覆盖整页位图 + 0 条矢量 drawing；`locate_figure_regions` 位图通道按 `_MAX_PAGE_FRACTION=0.9` 把整页位图当背景过滤，矢量通道无 drawing → `figures=[]` → 无 `fig-*.png` 落盘 |

关键结论：**裁切/关联机制已经在原生 PDF 上跑通**，缺的是「对照片/截图/扫描件这类“整页即一张位图”输入，如何告诉服务端题图在页里的位置」。方案 A 补的就是这个「位置来源」。

---

## 2. 调用形态取舍（设计问题 1）

**候选：**

- **A1 独立「题图定位」调用**：新增一个只做“定位”的视觉调用，输入整页图，输出 bbox JSON；与 `extract_questions` 完全解耦。
- **A2 扩展抽取输出**：给 `AIQuestion` 加 `figures` 字段，让抽取调用同时返回题目 + 题图 bbox。

**对比：**

| 维度 | A1 独立定位调用 | A2 扩展抽取输出 |
|---|---|---|
| 延迟 | +1 次调用/页（输出仅短 JSON，可页级并行） | 无额外调用，但抽取输出变长 |
| 成本 | 图 token 重复一次，输出 token 极小 | 单次，但 prompt + 输出结构都膨胀 |
| 准确率 | 定位/抽取各司其职，prompt 单纯 | 单模型同做两件事，任务互相干扰 |
| **失败隔离** | 定位失败只丢题图，文本抽取**不受影响**（§7 硬需求） | 一次解析/截断失败即毁整批题目 |
| 截断风险 | 零新增（定位独立、短输出） | **放大**：PDF 每批 3 页已 ~65s、4 页必截断（`plans/pdf-import.md` 硬约束） |
| 契约 | 不改 `AIQuestion` / `AI_VISION_EXTRACT_PROMPT` | 改 `AIQuestion` + prompt + provider `response_schema` |
| 429 | 独立调用独立向上抛，复用现有熔断 | 与抽取共享一次调用，无额外 429 面 |
| 模型兼容 | 可后续单独换更便宜模型 | 与抽取强绑，不可分 |

**推荐：A1 独立「题图定位」调用。** 决定性理由就是**失败隔离**（§7）与**截断硬约束**——扩展抽取输出会同时破坏这两条，不可接受。代价（+1 调用）靠「仅对确定性定位判空页触发 + 页级并行 + 短 JSON」摊薄，实际只在照片/扫描页支付。

### 定位调用时机与位次

定位发生在 **ingest 阶段**（页图已渲染、抽取尚未开始），与 `locate_figure_regions` 平行、产出同构的 `figures: list[FigureImage]`。这样 `extract.py` 里 `fig_items/fig_map/restore_figures`（extract.py:99-125）与 `_figure_legend`（ai_provider.py:36）**零改动**即可把裁好的题图小图喂给模型并还原占位符。

---

## 3. 坐标契约（设计问题 2）

### 3.1 归一化 0..1（推荐）

模型输出 `bbox = [x0, y0, x1, y1]`，全部为**相对整页/整图宽高的 0..1 小数**，左上原点，`x0<x1`、`y0<y1`。

理由：视觉模型收到的图在传送/模型内部会被重采样到固定分辨率（provider 传原始 PNG 字节，模型内部缩放），**模型的像素坐标与其“看到”的分辨率绑定**，输出像素值极易错位；归一化坐标与任何分辨率无关，是唯一稳定的跨 provider 契约。服务端裁切时再乘回真实尺寸。

定位输出 JSON schema（独立于 `AIQuestion`，自包含小结构）：

```json
{"figures": [{"bbox": [0.10, 0.20, 0.90, 0.45], "confidence": 0.93}]}
```

### 3.2 防越界 / 翻转 / 误检 / 合并

新增纯函数 `sanitize_figure_bboxes(raw, *, w, h)`（`figure_vision.py`），一次做完：

1. **越界 clamp**：每维 `clip(0,1)`；`x0,x1` 排序、`y0,y1` 排序；`x1-x0<=0` 或 `y1-y0<=0` → 丢弃。
2. **过小**：短边相对值 `< _MIN_FIG_SIDE_FRACTION`（默认 `0.05`，即整图短边的 5%）→ 丢弃（滤掉小图标/页码/装饰点）。
3. **整页误检**：`(x1-x0)*(y1-y0) >= _MAX_PAGE_FRACTION(0.9)` → 丢弃，复用现有常量语义，防止“整页背景”又被当题图（正是本次要修的那类误判）。
4. **混淆/碎片合并**：复用现有 `locate_figure_regions` 的 `_inflate + intersects` 聚合思想，把容差从 pt 语义改成**归一化语义**（`_MERGE_TOL_FRACTION` 默认 `0.02`），把同一题图散落的线条/曲线/图例拼回一个框，而不粘连相邻题图。
5. **每页/每图上限**：沿用 `_MAX_FIGURES_PER_PAGE = 6`，按面积降序保留（与现有 `locate_figure_regions` 一致），再按“先上后下、先左后右”排序，使 `@@FIGn@@` 编号可预期。
6. **置信度**：`confidence` 缺省视为 1.0 参与；低于 `_MIN_FIG_CONFIDENCE`（默认 `0.5`）→ 丢弃并计一条 warning（降级信号）。任一 bbox 被置信度/尺寸过滤时，`doc.figures` 仍以保留项为准，不影响文本。

### 3.3 EXIF 旋转

单图路径的手机照片常带 EXIF Orientation。处理：

- 裁切与定位必须用**同一个转正后的像素矩阵**，否则模型看到的图与像素坐标错位。
- `ImageIngestor.ingest` 落地前用 Pillow `Image.open` → `ImageOps.exif_transpose` → 重编码为 PNG，作为**唯一** `image_data` 与落盘文件 `uploaded_image.png`（PNG 无 EXIF orientation，顺带修好“竖图横显”）。该字节同时送给定位调用与抽取调用。
- PDF 页图无 EXIF 问题（PyMuPDF 按页坐标渲染），不需处理。

### 3.4 坐标换算链条

| 源 | 归一化 → 实际框 | 裁切实现 |
|---|---|---|
| PDF 页图 | `rect = pymupdf.Rect(x0*page_w, y0*page_h, x1*page_w, y1*page_h)`（pt） | 复用 `_crop_figure(page, rect)`（PyMuPDF 288 DPI 高分辨率，`ingest.py:428`） |
| 单图字节 | `box = (x0*w, y0*h, x1*w, y1*h)`（px） | 新增 `_crop_image_region(pil_image, rel_rect)`（Pillow `crop` → PNG bytes） |

两条路径最后都产出 `FigureImage(page, data, url)`，下游统一。

---

## 4. 裁剪与落盘（设计问题 3）

### 4.1 复用边界

- **PDF**：`_crop_figure` 直接用（已处理 clip / 空区域返回 `b""` / `_PAD` 留白，测试覆盖充分）。定位 bbox 换算成 pt rect 后，照现有 `PdfIngestor._render_pages` 里那段“逐张 try/except 裁剪/写盘”逻辑处置，命名与 URL 完全一致。
- **单图**：`_crop_figure` 依赖 PyMuPDF `page` 对象，单图路径拿不到，故新增 `_crop_image_region(image, rel_rect) -> bytes`（约 10 行），同样遵守“空/越界返回 `b""`，调用方跳过”。

### 4.2 命名与 URL（与现有完全一致，不新增约定）

- 文件：`MEDIA_DIR/{task_id}/fig-{page}-{n}.png`（单图路径 page 恒为 `1`）。
- URL：`/static/media/{task_id}/fig-{page}-{n}.png`（`MEDIA_DIR`=`static/media`，`/static`→`STATIC_DIR`，已由 `main.py` mount）。
- `page-{n}.png` 整页图不受影响（仍渲染、仍可访问）——这正修复了实测中“`page-1.png` 可访问、`fig-1-*.png` 404”的落盘缺口。

### 4.3 统一最小落盘新模块

新增 `backend/app/services/importing/figure_vision.py`，容纳：bbox 归一化清洗、Pillow 裁切、视觉定位调用封装、`FigureDetectionResult` 纯数据。所有常量集中在该模块顶部，仿照 ingest.py 现有常量风格。

---

## 5. 与题目关联（设计问题 4）

**零改动**沿用现有链路：

1. `extract.py:99-105` 已把 `figures` 按序编号成 `fig_items[(placeholder, data, page)]` + `fig_map{placeholder → "![图](url)"}`。
2. provider 侧 `vision_items = [*整页图, *(fig 小图)]`（ai_provider.py:406 / 769），`_figure_legend` 告诉模型「随后附有 N 张题图小图，依次对应 `@@FIG1@@`（第N页）…」。
3. 恢复阶段 `_restore_figures`（image_mask.py:120）已完成：编号容错 + 多余占位符清空 + 折叠 legend 页码后缀。`![图](url)` 经 `markdown_to_rich_doc` 转成 v2 `image` 节点。

本次只需改**上游**：让单图/照片 PDF 路径也产出 `figures`，下游原样跑。具体：

- 单图路径：`DocProcessor.process_image` 现在 `_ai_extractor.extract("", db, image_data=doc.image_data, ...)` **不传 figures**——改为传 `figures=doc.figures`。provider 会把 `image_data` 作为第一张（整图），figures 小图随后（`image_items = images or [image_data]`，`vision_items` 再 append figs），与 PDF 语义一致，**provider 无需改**。
- PDF 路径：figures 已在 ingest 产出，`extract` 已传 `figures=figures`，不变。

### 关联错误防护

- **定位端校验**（§3.2）：过小/整页/低置信/越界在进 `fig_map` 前就过滤掉，坏图不参与编号。
- **多余/未解析占位符**：`_restore_figures(questions, {})` 在定位失败（figures 空）时兜底清空所有裸 `@@FIGn@@`（现有代码已保证，视觉路径分支走 `fig_map`）。
- **人工复核**：题目落库默认 `PENDING`，复核页（§8）用现有 v2 编辑器即可看到题图 image 节点并删除；本轮不新增“重裁”逻辑（重裁属后续增强，不在方案 A 范围）。

---

## 6. 契约与档位（设计问题 6）

**定级：L1。**

证据（逐条对照“是否改已发布契约”）：

1. **不改 HTTP 端点签名 / 响应结构**：`/upload/image-recognition`、`/upload/*`、`/imports`、`/imports/{id}` 路由与模型不变。题图落库后体现在题目 `content` 的 image 节点里，这是 `markdown_to_rich_doc` **既有**转换，不是新增响应字段。
2. **不改 DB schema**：无 Alembic 迁移（无新表/新列）。
3. **不改 AI 契约**：`AIQuestion` / `QuestionList` / `RawQuestion` / `ImportDefaults` / `NormalizeReport`（contracts.py）均不动。视觉定位用**独立自包含** bbox JSON，不走 `AIQuestion`；`FigureImage` 在 `ingest.py`（非 contracts.py），本次为其新增来源，字段不变。
4. **纯新增内部侧链路**：`figure_vision.py`（新）+ `AIProvider.detect_figures`（内部抽象方法的新方法，非对外契约）+ 一个内部 prompt 常量。
5. **原生 PDF 裁切路径保留**：`locate_figure_regions` 不删，作为首要/优先通道；视觉定位仅在其判空页触发（§7），原生 PDF 行为一致。

协调者倾向 L1 与证据一致，予以确认。

---

## 7. 失败隔离与降级（设计问题 5）

三档降级（自上而下，后一档绝不影响前一档）：

| 档 | 状态 | 行为 |
|---|---|---|
| 1 | 定位成功 | 裁出题图 → fig_map 关联 |
| 2 | 定位超时/报错/低置信/429 外的异常 | 该页 `figures=[]`，**文本抽取与入库照常** |
| 3 | 抽取失败 | 现有行为（`_extract_pdf_batch` 降批/带失败返回；单图 500）不变 |

具体规则：

- **页级 try/except**：PDF 页逐页、单图整图一图一 try。定位/crop/写盘任一步失败 → log warning + 该页 figures 置空，继续。
- **429 必须向上抛**：定位调用捕获异常时，若 `"429" in str(e) or "RESOURCE_EXHAUSTED" in str(e)` → `raise`，复用 worker `process_task` 的 `SystemExit(1)` 熔断与 `_extract_pdf_batch` 的 429 分支；不可像普通异常那样吞掉（否则无限重试烧额度）。单图同步路径无 worker，429 最终表现为 500，与现有单图抽取 429 行为一致。
- **回退策略**：`PdfIngestor` 先跑确定性 `locate_figure_regions(page)`；**仅当其返回 0 区域**时才对该页页图做视觉定位（照片/扫描页）。原生 PDF 页不会触发视觉调用 → 零成本、零回归。
- **开关**：`VISION_FIGURE_DETECTION`（默认 `"1"`/启用）。设 `"0"` 时完全跳过视觉定位，退化为“仅确定性定位”（即现状）——一键回滚，无需改代码。

---

## 8. 前端复核（设计问题 7）

**结论：本轮不新增前端页面/端点/重裁/删除题图 UI。**

理由与最小改动点：

- 题图最终作为题干里的 v2 `image` 节点被现有富编辑器渲染；`schemaExtensions.ts` 已启用 `ResizableImage`（`frontend/app/components/rich-editor/schemaExtensions.ts:208`）。单图导入复核页（`import/smart.vue` review 步骤）用 `extractedItemToDraft` 映射 v2 草稿，`QuestionEditDialog`/`QuestionListItem` 已能展示并删除题干图片。批量 PDF completed 后跳 `/questions?import_task_id=`，题目 `PENDING`，可在题库编辑器复核。**复用即可**。
- 唯一需验证项（非代码改动）：题图 URL 为 `/static/media/{task_id}/fig-*.png`，确认富编辑器图片预览能正常加载（静态服务已 mount，通常无 CORS 问题）。列入 checklist 的验收“手动 QA”项。

若后续确需“重裁/换图”，属下一轮增强（新增端点 + 前端弹窗），不在方案 A，本设计明确排除。

---

## 9. 测试（设计问题 8）

### 新增文件

**`backend/tests/test_importing_figure_vision.py`**（纯函数，无 AI，无 DB）：

- `test_sanitize_clamps_and_orders_bbox`
- `test_sanitize_drops_out_of_bounds_and_nonpositive`（越界/翻转 `x1<x0`）
- `test_sanitize_drops_tiny_bbox`（短边 < 5%）
- `test_sanitize_drops_whole_page_bbox`（面积 ≥ 0.9）
- `test_sanitize_drops_low_confidence`
- `test_sanitize_merges_fragments_not_neighbors`（碎片合并/相邻不粘连，镜像现有 `test_locate_figure_regions_*`）
- `test_sanitize_caps_at_max_figures_and_sorts`（≤6、先上后下先左后右）
- `test_rel_bbox_to_pt_rect`（归一化 → PyMuPDF pt，PDF 换算）
- `test_rel_bbox_to_pixel_box`（归一化 → 像素，单图换算）
- `test_crop_image_region_size_and_png`（Pillow 裁切尺寸/PNG magic）
- `test_crop_image_region_exif_transposed`（EXIF Orientation 转正后裁切坐标一致）
- `test_crop_image_region_empty_when_invalid`（越界返回 `b""`）
- `test_detect_figures_disabled_returns_none`（开关 `"0"` → 不调用）
- `test_detect_figures_swallows_non_429_and_reraises_429`（失败隔离 + 429 熔断，用 stub provider）

**`backend/tests/test_importing_ingest.py`（增）**：

- `test_pdf_ingestor_uses_vision_when_heuristic_empty`（照片式整页位图：`locate_figure_regions` 判空 → 视觉定位命中 → 产出 `figures`/`fig_urls`，monkeypatch 定位函数）
- `test_pdf_ingestor_keeps_deterministic_for_native_pdf`（原生嵌入图：不触发视觉调用，`figures` 不变）
- `test_image_ingestor_normalizes_exif_and_produces_figures`（`ImageIngestor` 转正 + 视觉定位 stub → `doc.figures` 非空、`figure.page==1`）

**`backend/tests/test_importing_extract.py`（增，1 条）** 或 doc_processor 层：`process_image` 把 `doc.figures` 传给 extract（stub provider 断言 `received_figs` 非 None、`received_image_data` 为整图）。

### 回归约束

`uv run pytest` 全绿；尤其下列既有用例必须继续通过（原生路径不受影响）：`test_locate_figure_regions_*`、`test_pdf_ingestor_crops_figures_and_exposes_public_urls`、`test_extract_passes_pdf_figures_and_restores_placeholders`、`test_importing_review.py` 全部、`test_image_mask.py` 全部。

---

## 10. 回滚（设计问题 9）

见 `rollback-runbook.md`。要点：开关 `VISION_FIGURE_DETECTION=0` 一键回到“原生 PDF 裁切 + 单图无题图”的现状；提交按 §11 三步拆成可独立 `git revert` 的提交。

---

## 11. handoff 拆分（设计问题 10，供 impl 按序执行）

> impl 未确认 `approval-log.md` 第 2 行 `status: approved` 前不得实现。

| 步 | 内容 | 涉及文件 | 验收命令 | 风险 |
|---|---|---|---|---|
| **S1** 纯函数与契约（无行为变化） | `figure_vision.py`：`sanitize_figure_bboxes`、`rel→pt/px` 换算、`_crop_image_region`、常量；不接 AI | 新 `backend/app/services/importing/figure_vision.py`；`test_importing_figure_vision.py` | `uv run pytest backend/tests/test_importing_figure_vision.py` | 低：纯函数，可独立 revert |
| **S2** 视觉定位调用 | `AIProvider.detect_figures`（抽象 + Gemini + OpenAI 实现，返回 `list[FigureBBox]`，429 重抛）；`FIGURE_DETECT_PROMPT` 常量；`resolve` 复用 `resolve_active_provider(is_vision=True)` | `ai_provider.py`、`prompts.py`（或 `figure_vision.py` 内置 prompt）、`provider_config.py` | `uv run pytest backend/tests/test_ai_provider_gemini.py backend/tests/test_ai_provider_openai.py` + 新增 stub 用例 | 中：触及 provider 抽象，需保住既有 `extract_questions` 契约 |
| **S3** PDF 路径接入 | `PdfIngestor.ingest(..., db=None)`：确定性优先，判空页才视觉定位；`ingest_pdf`/worker 传 db | `ingest.py`、`doc_processor.py`、`worker.py` | `uv run pytest backend/tests/test_importing_ingest.py backend/tests/test_worker_pdf.py` | 中：原生 PDF 兼容是硬门槛；429 不得被吞 |
| **S4** 单图路径接入 | `ImageIngestor` EXIF 转正 + 视觉定位；`process_image` 传 `figures=` | `ingest.py`、`doc_processor.py`、`upload.py`（无需改，签名不变） | `uv run pytest backend/tests/test_importing_ingest.py backend/tests/test_importing_extract.py` | 中：`uploaded_image.png` 字节改变（PNG 化），需确认不影响下游 |
| **S5** 收尾 | 全量回归 + 手动 QA（照片/截图/原生 PDF 各抽一次，验证题图落库与复核页可见） | — | `uv run pytest`；前端 `pnpm build` | 低 |

每步独立可验收、独立可 revert；S3/S4 之间有依赖（都用 S2 的 `detect_figures`）。

---

## 12. 风险与边界

1. **HEIC 未覆盖**：后端当前无 HEIC 解码；背景中“HEIC 先转 JPEG”是入口前转换。本轮**不做** HEIC，入口需继续先转 JPEG（或后续单独加 `pillow-heif`，独立立项）。列为已知边界。
2. **EXIF 转正引入字节变化**：S4 把上传图像素归一化为 PNG，会移除 JPEG 元数据/重编码；对“原样保留”语义有轻微影响（仅图片字节，不影响题目文本）。若敏感，可只做 `exif_transpose` 后存回 JPEG，但初始建议 PNG 简化 mime 前端。
3. **模型坐标漂移**：bbox 不准是固有风险，靠 §3.2 阈值 + 人工复核兜底；阈值（5%/0.5/0.9/容差 0.02）需在真实样本上微调，属 S5 调参项。
4. **双调用成本**：照片/扫描页额外一次视觉调用；通过“仅判空页触发”把成本限制在问题源上；后续可把定位路由到更便宜的视觉模型（`VISION_FIGURE_MODEL_ID` 预留，不本轮实现）。
5. **429 双面**：定位调用同样吃额度，429 必须重抛熔断，绝不可静默吞（S2/S3 重点验收）。
6. **安全**：严格遵守“不新增外部 URL 抓取、不改端点签名”，bbox 只是数值，无 SSRF/new-surface 风险。

---

## 附：关键文件地图

- `backend/app/services/importing/ingest.py` — `FigureImage`/`CanonicalDoc`、`locate_figure_regions`(:315)、`_crop_figure`(:428)、`PdfIngestor`/`ImageIngestor`
- `backend/app/services/importing/extract.py` — `@@FIGn@@`→`fig_map` 装配与还原(:99-177)
- `backend/app/services/importing/image_mask.py` — `restore_figures`(:120)
- `backend/app/services/ai_provider.py` — `_figure_legend`(:36)、`GeminiProvider`/`OpenAIProvider.extract_questions`(:359/:719)
- `backend/app/services/importing/provider_config.py` — `resolve_active_provider`(:18)
- `backend/app/services/doc_processor.py` — `process_image`(:73)、`process_pdf`(:113)、`ingest_pdf`(:110)
- `backend/app/worker.py` — `process_task`(:130)、`_extract_pdf_batch`(:43)
- `backend/app/services/question_content_converter.py` — `markdown_to_rich_doc`/`_image`(:300)，`![图](url)`→v2 `image` 节点
- `frontend/app/pages/import/smart.vue` — 单图导入复核;`frontend/app/pages/imports/index.vue` — 批量导入查看