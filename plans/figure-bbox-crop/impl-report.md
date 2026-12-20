# impl-report：figure-bbox-crop S4–S5 自审报告

> req-id：`figure-bbox-crop`
> 作者岗位：impl（续做 S4–S5，S1–S3 已由前序提交完成）
> 基线：`cce143e`（S3 完成）；补充提交见 §1。
> 结论：**S4 完成，S5 全量回归通过**（423 passed / 1 skipped，1 skipped 为需真实 MySQL 的迁移用例）。

---

## 1. 提交清单

| 提交 | 内容 | 类型 |
|---|---|---|
| （本次 S4） | `ingest.py` ImageIngestor EXIF 转正 + 视觉定位；`doc_processor.process_image` 传 `figures`；新增/更新单图测试 | `feat(figure-bbox): S4 …` |
| （本次 S5） | 本自审报告 `impl-report.md` | `docs(figure-bbox): …` |

> 说明：`plans/figure-bbox-crop/` 下 `design.md`/`checklist.md`/`approval-log.md`/`rollback-runbook.md` 为 planner 产出，先前未随代码入库、仍处未跟踪状态，本次不动；只新增 impl 岗自己的 `impl-report.md`。`backend/app/services/importing/ingest.py` 上一轮残留的未提交改动（仅一行 `import io`）已并入 S4 提交正式落地。

---

## 2. S4 实现明细

### 2.1 `ingest.py` — `ImageIngestor`

1. **EXIF 转正 + PNG 归一化**（新增 `_normalize_image`）：`Image.open` → `ImageOps.exif_transpose` → 非 RGB/RGBA 统一 `convert` → 重编码 `PNG`，返回 `(PNG字节, 宽, 高)`。该字节作为唯一 `image_data` 写盘 `uploaded_image.png`，并同时送给定位调用与抽取调用（同一像素矩阵，避免竖图横显与坐标错位）。PNG 本身无 EXIF Orientation，转正即移除。
2. **视觉定位 + 裁切**（新增 `_vision_figures`）：`db is None` 直接返回空（纯摄取语义不变）；否则调 `figure_vision.detect_figures(image_data, db=db, w=width, h=height)`，开关关闭/无结果返回空，**429 由 `detect_figures` 向上抛**；命中后逐张 `figure_vision._crop_image_region(image, box.as_tuple())` 裁切、`fig-1-{n}.png` 落盘，产出 `FigureImage(page=1, data, url)`；逐张 try/except 隔离，单张裁切/写盘失败只跳过该张。
3. `ingest` 签名新增可选 `db=None`，向后兼容（不传 `db` 时行为与 S1–S3 之前的纯摄取一致，仅新增“有损的 PNG 归一化”这一有意变化）。

### 2.2 `doc_processor.py` — `process_image`

- `_image_ingestor.ingest(image_file, task_id=task_id, db=db)`：把 `db` 传给摄取，使单图路径具备视觉定位条件。
- `_ai_extractor.extract("", db, image_data=doc.image_data, figures=doc.figures, …)`：把 `doc.figures` 与整图一起交给抽取；provider 侧 `image_items = [image_data]`（整图第一张）→ `vision_items = [整图, *fig小图]`，`@@FIGn@@` 还原链路零改动复用（`extract.py`/`image_mask.py`/`ai_provider.py` 的 `_figure_legend` 均未改）。

### 2.3 未改动边界（按设计红线）

- 未改 `/upload/*`、`/imports` 端点签名/响应结构；`upload.py` 无需改。
- 无 Alembic 迁移；`contracts.py`/`AIQuestion`/`RawQuestion` 未改。
- 未新增外部 URL 抓取；未新增模型/前端面。
- `_crop_image_region`/`detect_figures`/`rel_bbox_to_pixel_box` 等 S1–S2 既有权重函数未改语义。

---

## 3. 测试结果

### 3.1 全量回归（`uv run pytest`，backend/）

```
423 passed, 1 skipped in 26.90s
```

- 1 skipped = `tests/test_migrations.py::test_no_model_migration_drift`（需 `MYSQL_TEST_URL` 指向真实 MySQL，与本改动无关，基线即 skip）。
- 设计 §9 列出的回归约束项全部通过：`test_locate_figure_regions_*`、`test_pdf_ingestor_crops_figures_and_exposes_public_urls`、`test_extract_passes_pdf_figures_and_restores_placeholders`、`test_importing_review.py`、`test_image_mask.py` 全绿。

### 3.2 S4 新增/更新用例

`tests/test_importing_ingest.py`：

- 更新 `test_image_ingestor_returns_normalized_png_and_public_url`：改为断言归一化后为 PNG（原用例用非法字节 `b"\x89PNG-bytes"`，因 EXIF/PNG 归一化已无法直接通过）。
- 新增 `test_image_ingestor_normalizes_exif_transpose`：EXIF Orientation=6 竖图（4×8）转正为横向（8×4）PNG。
- 新增 `test_image_ingestor_produces_figures_when_vision_hits`：视觉命中 → `figures` 非空、`figure.page==1`、落盘 `fig-1-1.png`。
- 新增 `test_image_ingestor_skips_vision_without_db`：无 `db` 不做定位。
- 新增 `test_image_ingestor_propagates_429_from_vision`：429 不吞。
- 新增 `test_image_ingestor_skips_vision_when_disabled`：开关 `"0"` 跳过。
- 新增 `test_image_ingestor_isolates_figure_crop_failure`：单张裁切失败只丢题图，整图照常。

`tests/test_importing_extract.py`：

- 新增 `test_process_image_passes_figures_to_extract`：`process_image` 把 `doc.figures`（非 None）与整图 `image_data` 传给 extract，`questions` 结果正常返回。

### 3.3 未跑项与说明

- **前端 `pnpm build` 未跑**：本轮为纯后端改动，前端未改，无构建面；按用户任务要求 S5 只要求“全量 `uv run pytest`”。如需在 CI 一并验证，前端不受影响。
- **手动 QA 受限**：本环境无法发起真实视觉模型调用（需有效 API key 与额度）；三档手动 QA（照片转 PDF / 单张截图 / 原生 PDF 回归）列为待 `integration-test` 岗或具备 key 的环境执行。逻辑层已用 monkeypatch 覆盖定位命中/失败/429/开关/裁切失败各分支。

---

## 4. checklist 自检（S4/S5 相关项）

- [x] `ImageIngestor.ingest`：transpose → 重编码 PNG → 唯一 `image_data` 并落盘 `uploaded_image.png`；`image_url` 不变。
- [x] 视觉定位（开关开启 + 有 `db`）产出 `doc.figures`（`page=1`、`fig-1-{n}.png`）。
- [x] `DocProcessor.process_image` 调 `extract(..., image_data=doc.image_data, figures=doc.figures, ...)`。
- [x] 单图 + figures 时 provider `vision_items = [整图, *fig小图]`（由既有 `ai_provider.py` 逻辑保证，未改，测试间接覆盖）。
- [x] `test_importing_ingest.py`、`test_importing_extract.py` 新增单图用例全绿。
- [x] `uv run pytest`（backend/）全绿（423 passed）。
- [ ] 手动 QA 三类输入（受环境限制，待 integration-test / 有 key 环境）。
- [x] 通用红线：不改端点签名、无迁移、不改 contracts、不新增外部抓取、worktree 内提交。

---

## 5. 风险与已知边界

1. **字节语义变化（有意）**：单图上传由“原样保存”改为“归一化 PNG”，会移除 JPEG EXIF 元数据并重编码。仅影响图片字节，不影响题目文本；设计 §12 已列为可接受。
2. **HEIC 未覆盖**：后端无 HEIC 解码；入口仍需先转 JPEG（设计明示边界）。
3. **模型坐标漂移**：bbox 不准靠 §3.2 阈值过滤 + 人工复核兜底；阈值在真实样本上的微调属 S5 调参（非本报告范围）。
4. **429 双面**：定位调用 429 会向上抛；单图同步路径最终 500，与现有单图抽取 429 行为一致。
5. 回滚：`VISION_FIGURE_DETECTION=0` 一键回退；S4 提交可独立 `git revert`。

---

## 6. 复核建议（给 review 岗）

- 关注点 1：`_normalize_image` 的 mode 分支——CMYK/LA 等罕见模式是否安全（已统一转 RGB/RGBA，`P` 转 RGB 防调色板）。
- 关注点 2：`_vision_figures` 中 `boxes` 来自 `figure_vision.detect_figures`（已清洗并排序），裁切用 `box.as_tuple()` 直接传 `_crop_image_region`（归一化语义），请确认未误用 `rel_bbox_to_pixel_box` 的像素框再二次乘 width。
- 关注点 3：`db=None` 分支的“纯摄取”是否仍满足非视觉流程（如未来可能的直接调用方）。

---

## 7. integration-test 验收报告（`2026-12-20`，integration-test 岗）

### 7.1 测试复核结果

| 项目 | 结果 | 输出 |
|---|---|---|
| 指定文件：`test_importing_ingest.py` + `test_importing_extract.py` + `test_importing_figure_vision.py` | ✅ | 修复前 `61 passed in 2.23s`；F1 修复后 `62 passed in 2.31s`（+1 为 F1 补充用例） |
| 全量回归 `uv run pytest`（backend/） | ✅ | 修复前 **`423 passed, 1 skipped, 2 warnings in 23.95s`**——核实 §3.1 声明属实；修复后 **`424 passed, 1 skipped`** |
| 1 skipped 归属 | ✅ | `tests/test_migrations.py:60`：`MYSQL_TEST_URL not set (needs a real MySQL)`，与本改动无关，基线即 skip |
| `pnpm build`（frontend/） | ✅ | 先 `pnpm install`（worktree 缺 node_modules），`nuxt build` 完成：`Σ Total size: 2.21 MB`，`✨ Build complete!`；构建后工作区无脏文件 |

### 7.2 F1 瑕疵核对与补充修复

**核对结论：F1 属实。** `ImageIngestor._vision_figures`（`ingest.py:320`）对 `figure_vision.detect_figures` 的调用无整体兜底，而 `detect_figures` 内部 try 仅包住 `provider.detect_figures`；`resolve_active_provider`（DB 查询）、`get_ai_provider`、`sanitize_figure_bboxes` 任一抛非 429 异常都会使 `/upload/image-recognition` 整体 500，违反 design §7「档 2 失败 → `figures=[]`，文本抽取照常」，且与 PDF 路径（`_vision_regions` 已整体兜底）行为不一致。

**修复（review 建议方案 1，提交 `945c7f3`）**：`_vision_figures` 对 `detect_figures` 整体 try/except——非 429 异常 `logger.warning` 后返回 `[]`；`429`/`RESOURCE_EXHAUSTED` 重抛（既有 `test_image_ingestor_propagates_429_from_vision` 仍绿，熔断语义不变）。补充用例 `test_image_ingestor_isolates_vision_config_failure`：patch `resolve_active_provider` 抛 `RuntimeError("db down")`，断言 `ingest` 仍成功、`figures == []`、`uploaded_image.png` 正常落盘——覆盖 review 指出的解析前置路径。

### 7.3 checklist 状态更新（S5）

- [x] `uv run pytest`（backend/）全绿（修复后 424 passed / 1 skipped）。
- [x] `pnpm build`（frontend/）通过。
- [ ] 手动 QA 三类输入（照片转 PDF / 单张截图 / 原生 PDF 回归）：**仍待补**——本环境无有效视觉模型 key 与额度，无法发起真实调用；逻辑层各分支（命中/无 db/429/开关关闭/裁切失败/前置配置失败）已由 monkeypatch 单测覆盖。
- [ ] 复核页/题库编辑器题图可见可删、无裸 `@@FIGn@@`：依赖上述手动 QA，**待补**。

### 7.4 最终验收结论

**代码侧验收通过（S1–S4 + S5 自动化项），F1 已修复；S5 手动 QA 待有 key 环境补跑后整项闭环。**

- 全量回归复核通过（423 passed / 1 skipped 属实；含 F1 修复与补充用例后为 424 passed / 1 skipped）；`pnpm build` 通过；通用红线逐项复核未破（`git diff cce143e..HEAD --name-status` 仅后端 4 文件 + 报告，无迁移、无契约改动）。
- F1 由 integration-test 核实为真实缺陷并已按 review 建议修复（`945c7f3`），两条路径（PDF/单图）失败隔离语义现已一致。
- 剩余两项（三类手动 QA、前端题图展示验证）不阻塞代码合并，建议在具备视觉模型 key 的环境按 review §3 的 4 步清单补跑后，在 approval-log 追加最终闭环记录。