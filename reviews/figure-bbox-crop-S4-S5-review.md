# Review：figure-bbox-crop S4–S5 代码审查

> req-id：`figure-bbox-crop`
> 审查岗位：review（只读；未修改任何业务代码、测试或计划文件）
> 审查范围：`cce143e..HEAD` —— S4 `e591137`（`ingest.py` / `doc_processor.py` / 两个测试文件）、S5 `b453ad9`（`plans/figure-bbox-crop/impl-report.md`）
> 规范依据：`plans/figure-bbox-crop/design.md`（§3.3、§5、§7、§11）、`plans/figure-bbox-crop/checklist.md`（S4/S5、通用红线）
> 审查方式：静态审查 + 既有提交逐行核对。**未运行 pytest**（避免在共享 worktree 产生落盘/缓存），impl-report 中的 `423 passed / 1 skipped` 待 integration-test 复核。

---

## 0. 结论

**有条件通过（Conditional Pass）。**

- **S4 实现**：与 design §3.3/§5 和 checklist S4 各条静态核对一致；EXIF 转正、PNG 归一化、视觉定位、`fig-1-{n}.png` 落盘、`process_image` 透传 `figures` 均按要求落地；既有 `@@FIGn@@` 关联链路与 PDF 路径零改动；通用红线未破。
- **阻塞项（合并前建议修复）**：**F1 单图视觉定位的失败隔离不完整**——非 429 的定位前置错误（如 provider 配置解析/DB 异常）会拖垮整个单图上传，违反 design §7 的硬要求。修复量小，建议本轮修掉。
- **S5 验收未完成**：`pnpm build`、三类手动 QA、复核页展示均未执行（impl-report 自述），checklist S5 三项未勾；需 integration-test 在具 key 环境补跑后才可宣告 S5 完成。
- 其余为成本/可维护性建议，不阻塞合并。

---

## 1. 发现（按严重度）

### F1【重要｜建议修复】单图路径定位失败隔离不完整，可能连带丢失文本抽取

**位置**：`backend/app/services/importing/ingest.py:307`（`ImageIngestor._vision_figures`）、`backend/app/services/importing/figure_vision.py:287-326`（`detect_figures`）

**现象**：`_vision_figures` 直接 `await figure_vision.detect_figures(...)`，没有像 `PdfIngestor._vision_regions`（`ingest.py:618`）那样对整体调用做 try/except 兜底。而 `detect_figures` 内只有 `provider.detect_figures(...)` 被包在 try 中（`figure_vision.py:318-324`）；以下步骤都在 try 之外：

- `resolve_active_provider(db, is_vision=True)`（`figure_vision.py:311`）——DB 查询，异常时直接抛出；
- `get_ai_provider(provider_name)`（`:315`）；
- `sanitize_figure_bboxes(raw, ...)`（`:326`）。

**影响**：一次短暂的 DB 异常/配置读取失败会让 `ImageIngestor.ingest` 抛出 → `DocProcessor.process_image` → `/upload/image-recognition` 整体 500，**文本抽取也无法进行**。这与 design §7「档 2：定位超时/报错 → 该页 `figures=[]`，文本抽取与入库照常」直接冲突；PDF 路径因 `_vision_regions` 整体兜底而不受影响，两条路径行为不一致。

**建议**（择一）：

1. 在 `_vision_figures` 中对 `detect_figures` 整体 try/except，复用 `_vision_regions` 的模式：`429`/`RESOURCE_EXHAUSTED` 重抛，其余 `logger.warning` 后返回 `[]`；或
2. 把 `detect_figures` 的配置解析与清洗也纳入其内部 try（注意 429 重抛语义保持不变）。

**补充用例**：`resolve_active_provider` 抛非 429 异常时，`ImageIngestor.ingest` 仍成功返回、`doc.figures == []`、`uploaded_image.png` 正常落盘。现有 `test_detect_figures_swallows_non_429_and_reraises_429` 只覆盖 provider 调用异常（注入 `provider=`），未覆盖解析前置路径。

---

### F2【建议】S5 验收项缺失，`impl-report` 结论略超前

**位置**：`plans/figure-bbox-crop/impl-report.md`、`plans/figure-bbox-crop/checklist.md` S5

- checklist S5 的 `pnpm build`、三类手动 QA、复核页展示均未完成；impl-report §3.3 已如实说明，但标题「S5 全量回归通过」易被误读为 S5 全部完成。
- 建议：由 integration-test 补跑后再把 S5 标记完成；若本轮不打算跑手动 QA，建议在报告中把 S5 状态改为「代码侧就绪，验收待补」。

---

### F3【建议】单图 PNG 归一化的成本与体积

**位置**：`ingest.py:291-305`（`_normalize_image`）

- 每次单图上传固定多一次视觉调用（即使整图无题图），这是方案 A 对单图路径的固有成本（design §2 已接受，但 §2 的“仅判空页触发”摊薄只适用于 PDF，单图无此优惠）。
- 整图重编码为 PNG：照片类输入体积显著增大（落盘 + base64 送模型），且 `exif_transpose` + `save` 会带来 2–3 份全尺寸像素的内存峰值。

建议：对超大图加长边上限后再送模型/落盘，或 `image.save(..., optimize=True)`；若可接受保留 JPEG 语义，改为“剥 EXIF 后按 JPEG 重编码”可显著降低体积。属优化项，可后续迭代。

---

### F4【建议】无法解码图片的错误语义

**位置**：`ingest.py:291-305` → `backend/app/api/v1/endpoints/upload.py:181-190`

Pillow 无法解码（HEIC、损坏文件）时异常会走到 `/upload/image-recognition` 的通用 `except Exception` → 500。HEIC 属 design §12.1 明示边界，前端 `accept="image/*"` 也未做转换，用户侧只能看到 500。建议后端对 `UnidentifiedImageError` 返回 400 +「请转 JPEG/PNG」，或后续引入 `pillow-heif`/前端预转换。

---

### F5【建议】裁切落盘逻辑重复

`ImageIngestor._vision_figures`（`ingest.py:307-365`）与 `PdfIngestor._crop_and_store_figures`（`ingest.py:650`）的“逐张 try/except → 空字节跳过 → 写盘失败跳过 → 追加 FigureImage”几乎同构。可抽一个共享 helper（差异仅在 crop 函数与文件名），降低后续两路行为漂移风险。

---

### F6【Nit】类型注解

`ImageIngestor.ingest(..., db=None)`（`ingest.py:257-259`）与 `_vision_figures(..., db)`（`:307-315`）未标注 `Optional[AsyncSession]`；AGENTS.md 要求「Use type annotations throughout」。建议补上（与 `DocProcessor` 现有注解风格一致）。

---

### F7【Nit】重复 EXIF 转正

`figure_vision._crop_image_region` 每次调用都 `ImageOps.exif_transpose(image)`（`figure_vision.py:257`），但 `_vision_figures` 传入的已是归一化 PNG（无 EXIF）。每张题图会多一次全图 copy。可在打开时转正一次后直接裁切，或给 `_crop_image_region` 增加 `transposed=True` 开关。

---

## 2. checklist 逐项核对

### S4 — 单图路径接入

| 条目 | 结果 | 证据 |
|---|---|---|
| EXIF 转正 + 重编码 PNG 作为唯一 `image_data` 并落盘 `uploaded_image.png`；`image_url` 不变 | ✅ | `ingest.py:257-305`；`_normalize_image` 为 `PIL.Image` → `exif_transpose` → 非 RGB/RGBA 统一转换 → PNG |
| 视觉定位开启（有 db）产出 `doc.figures`（`page=1`、`fig-1-{n}.png`） | ✅ | `ingest.py:307-365`；`FigureImage(page=1, ...)`，URL `/static/media/{task_id}/fig-1-{n}.png` |
| `process_image` 调 `extract(..., image_data=doc.image_data, figures=doc.figures, ...)` | ✅ | `doc_processor.py:86-94` |
| provider 侧 `vision_items = [整图, *figs]`、`figure_legend` 正常拼入 | ✅（静态） | `ai_provider.py:429-444`（Gemini）/ OpenAI 同构；本次未改；`figs` 为空时行为不变 |
| 新增单图用例全绿 | ✅（用例齐备，执行结果待复核） | 新增 7 条 ingest 用例 + 1 条 extract 用例（`test_importing_ingest.py:34-152`、`test_importing_extract.py:425`） |

### S5 — 收尾与手动 QA

| 条目 | 结果 | 说明 |
|---|---|---|
| `uv run pytest` 全绿 | ⚠️ 未复核 | impl-report 声称 423 passed / 1 skipped；review 未执行 |
| `pnpm build` 通过 | ❌ 未执行 | 纯后端改动，风险低，但 checklist 未勾 |
| 手动 QA：照片转 PDF / 单截图 / 原生 PDF 回归 | ❌ 未执行 | 需真实视觉模型 key |
| 复核页/题库编辑器题图可见可删、无裸 `@@FIGn@@` | ❌ 未验证 | 依赖手动 QA |

### 通用红线

| 红线 | 结果 | 证据 |
|---|---|---|
| 不改 `/upload/*`、`/imports` 端点签名/响应结构 | ✅ | 改动仅 `ingest.py` / `doc_processor.py` 内部签名与实现 |
| 无 Alembic 迁移；不改 `contracts.py` / `AIQuestion` / `RawQuestion` | ✅ | `git diff cce143e..HEAD --name-status` 仅 4 个后端文件 + 1 个报告 |
| 不新增外部 URL 抓取 | ✅ | 仅新增视觉模型调用与本地裁切 |
| 每步可独立 revert、Conventional Commits | ✅ | `e591137` / `b453ad9` 边界清晰 |

---

## 3. 验证建议（交 integration-test）

```bash
cd backend
uv run pytest tests/test_importing_ingest.py tests/test_importing_extract.py tests/test_importing_figure_vision.py
uv run pytest            # 核实 423 passed / 1 skipped
```

手动 QA（需有效视觉模型 key）：

1. 照片转单页 PDF（`/imports?mode=extract`）→ completed 后 `fig-*.png` 可访问、题目 `image` 节点 > 0。
2. 单张截图（`/upload/image-recognition`）→ 复核列表带图题显示缩略图；`fig-1-*.png` 可访问。
3. 原生含矢量/嵌入图 PDF → 题图行为与改前一致（不触发第二次视觉调用）。
4. 关闭开关 `VISION_FIGURE_DETECTION=0` → 单图回到无题图、文本正常。

---

## 4. 其他

- `plans/figure-bbox-crop/` 下 `design.md` / `checklist.md` / `approval-log.md` / `rollback-runbook.md` 仍为未跟踪文件；本次审查以工作区内容为准。若审批记录需要可追溯，建议后续随代码一并入库（不影响本次代码结论）。
- 未发现安全问题：无新增端点、无外部 URL 抓取；PNG 重编码反而移除了照片中的 EXIF（含地理位置）元数据，属隐私正向变化。
