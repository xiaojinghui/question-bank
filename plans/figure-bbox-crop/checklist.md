# checklist：figure-bbox-crop 方案 A 实现验收清单

> 用途：impl 实现完成后逐项自检；review 对照本清单审查；integration-test 按清单跑跨服务验证。
> 顺序对应 `design.md` §11 的 S1–S5。

## S1 — 纯函数与坐标契约（`figure_vision.py`）

- [ ] `sanitize_figure_bboxes(raw, *, w, h, ...)` 一次性完成：clamp、排序、越界/非正/过小/整页/低置信丢弃、碎片合并、≤6、先上后下先左后右。
- [ ] 常量集中且命名与 `ingest.py` 现有风格一致：`_MIN_FIG_SIDE_FRACTION=0.05`、`_MAX_PAGE_FRACTION=0.9`、`_MERGE_TOL_FRACTION=0.02`、`_MAX_FIGURES_PER_PAGE=6`、`_MIN_FIG_CONFIDENCE=0.5`。
- [ ] `rel→pt`（PDF）与 `rel→px`（单图）两条换算函数存在并有单测。
- [ ] `_crop_image_region(pil_image, rel_rect)`：越界/空裁切返回 `b""`，正常返回 PNG bytes；裁切前已把 `exif_transpose` 应用于输入图。
- [ ] `test_importing_figure_vision.py` 全绿（设计 §9 列出的用例全覆盖）。

## S2 — 视觉定位调用

- [ ] `AIProvider` 抽象新增 `detect_figures(image_bytes, config) -> list[FigureBBox]`，`GeminiProvider`/`OpenAIProvider` 均实现；返回结构为自包含 bbox（非 `AIQuestion`）。
- [ ] 429 / `RESOURCE_EXHAUSTED` 一律 `raise`（不吞）；其他解析/网络异常在调用方（ingest）处理，不由 provider 静默吞掉导致“0 题图像正常”。
- [ ] `FIGURE_DETECT_PROMPT` 明确要求输出 `{"figures":[{"bbox":[x0,y0,x1,y1],"confidence":…}]}`、归一化 0..1、无图输出 `{"figures":[]}`；不要求除 JSON 外任何内容。
- [ ] 复用 `resolve_active_provider(db, is_vision=True)` 取同一视觉模型/配置，不新增模型配置面。
- [ ] 既有 `test_ai_provider_gemini.py` / `test_ai_provider_openai.py` / `test_importing_extract.py` 全绿（`extract_questions` 契约不变）。

## S3 — PDF 路径接入

- [ ] `PdfIngestor.ingest(..., db=None)`：**先**跑确定性 `locate_figure_regions(page)`；**仅当返回 0 区域**时才对该页 `page-{n}.png` 做视觉定位并裁切。
- [ ] 视觉定位失败（非 429）→ 该页 `figures=[]`，`page-{n}.png` 仍渲染、`images/image_urls` 不受影响。
- [ ] 429 从定位调用向上传播，最终走 worker 现有熔断，不可被页级 try/except 吞掉。
- [ ] `locate_figure_regions` / `_crop_figure` **不删除、不改语义**；原生 PDF（矢量图/独立嵌入位图）不触发视觉调用。
- [ ] `VISION_FIGURE_DETECTION` 开关：`"0"` 时完全跳过视觉定位（= 现状行为）。
- [ ] `doc_processor.ingest_pdf` 与 `worker.process_task` 传 `db`，签名内部扩展、不破坏 `process_pdf` 的公开参数。
- [ ] `test_worker_pdf.py`、`test_importing_ingest.py`（含新增“照片式整页位图→视觉命中”用例）全绿。

## S4 — 单图路径接入

- [ ] `ImageIngestor.ingest`：`Image.open` → `exif_transpose` → 重编码 PNG，作为唯一 `image_data` 并落盘 `uploaded_image.png`；`image_url` 不变。
- [ ] 视觉定位（开关开启时）产出 `doc.figures`（`page=1`，URL `fig-1-{n}.png`）。
- [ ] `DocProcessor.process_image` 调 `extract(..., image_data=doc.image_data, figures=doc.figures, ...)`。
- [ ] provider 侧验证：单图 + figures 时，`vision_items = [整图, *fig 小图]`，`figure_legend` 正常拼入；`@@FIGn@@` 还原为 `image` 节点。
- [ ] `test_importing_ingest.py`、`test_importing_extract.py` 新增单图用例全绿。

## S5 — 收尾与手动 QA

- [ ] `uv run pytest`（backend/）全绿；`pnpm build`（frontend/）通过。
- [ ] 手动 QA 三类输入各一次：
  - 照片转单页 PDF（`/imports?mode=extract`）→ completed 后 `fig-*.png` 可访问、题目 `image` 节点 > 0。
  - 单张截图（`/upload/image-recognition`）→ 复核列表里“带图”的题显示题图缩略图。
  - 原生含矢量/嵌入图 PDF → 题图行为与本次改前一致（回归确认）。
- [ ] 复核页（single）与题库编辑器（batch）均能显示题图、可删除；无新增裸 `@@FIGn@@` 落库。

## 通用红线

- [ ] 不改任何 `/upload/*`、`/imports` 的端点签名与响应结构。
- [ ] 不做 Alembic 迁移；不改 `contracts.py` / `AIQuestion` / `RawQuestion`。
- [ ] 不新增外部 URL 抓取；不碰 `main`/`origin`/`space`；不在 worktree 外提交。
- [ ] 每步一个可独立 revert 的提交，Conventional Commits（`feat(figure-bbox): ...`）。