# PDF 上传导入功能 — 实现规格

> 本文件是**实现依据**，不是讨论稿。所有关键决策均已通过真实 API 实测确定，请按此实现，不要重新论证方案选型。

## 1. 目标

让用户能上传 PDF 题库文档，自动抽取题目进入现有「草稿 → 复核 → 发布」流程。

覆盖小学/初中/高中，**必须支持复杂数学公式**（分式、根号、上下标、集合符号、函数图像、表格）。

## 2. 为什么是"渲染成图 + 视觉模型"

已实测对照（样本：`2024-2026三年高考数学真题分类汇编：专题07 函数.pdf`）：

| 内容 | `pdftotext` 文本提取 | 渲染成图 + 视觉模型 |
|---|---|---|
| `f(x)=2^{-x}-2^x` | `f    x    2   2`（指数全丢） | ✅ 完好 |
| `A_f ∩ A_g` vs `A_f ∪ A_g` | **两者都变成 `A f  Ag`，无法区分** | ✅ 清晰区分 |
| 函数图像 | 整张图消失 | ✅ 自动转文字描述 |
| 表格 | 结构塌陷 | ✅ 完好 |

**文本提取路线已否决**：`∩ ∪ = + ≥ ∈` 等符号丢失会造成语义级破坏，无法后处理修复。

## 3. 实测确定的硬约束

| 参数 | 实测值 | 依据 |
|---|---|---|
| **每批页数上限** | **3 页** | 2 页 ✅ / 3 页 ✅（`finish_reason: stop`）/ 4 页 ❌ 4 次不同配置全部截断 |
| **单批耗时** | **~65s**（生产 prompt）/ ~31s（精简 prompt） | 见下方"耗时修正" |
| 失败形态 | JSON 截断，`finish_reason: length` | `--max-tokens=16384` 与 `--thinking disabled` 均无法突破 |
| 生产 endpoint | `https://modelhub.mimouse.com/v1` | 用户确认 |
| 视觉模型 | `doubao-seed-2.0`（`AI_VISION_MODEL_ID`） | 用户确认 |

**推论**：14 页文档 ≈ 5 批 ≈ **6 分钟** → **仍必须异步**（单批 65s 已远超 HF 反代超时）。

### 耗时修正（2026-09-22 复测）

初版规格里的"单批 ~200s"来自探针脚本，条件是 **200 DPI + 要求模型连解析一起输出的重 prompt**，
与生产路径不可比。用实现岗的实际代码路径复测：

| 场景 | 耗时 | 结果 |
|---|---|---|
| 生产 `DEFAULT_EXTRACT_PROMPT`，3 页 | **64.9s** | 14 题，13/14 含答案，0/14 含解析（prompt 要求"原样保留"，PDF 本无解析，正确行为） |
| 精简 prompt，3 页 | 31.2s | 14 题，公式全部正确 |

两点差异需留意：
- **渲染 DPI**：实现用 `pymupdf.Matrix(2, 2)` = **144 DPI**，低于探针验证的 200 DPI。
  本轮实测公式（`\frac`、`2^{-x}`、`\cap`、`\cup`、`\mathbb{R}`）全部正确，故 144 DPI 对当前样本够用。
  若后续更复杂的公式出现识别退化，**调 `Matrix(2.78, 2.78)` 即 200 DPI** 是第一个杠杆。
- **生产 prompt 不生成解析**（0/14），这也是耗时低于探针的原因之一。

### 已验证无效的优化（不要再试）
- 精简 prompt 只提取不解答 → 耗时仅从 301s 降到 251s，且仍截断
- `thinking: {"type": "disabled"}` → 触发 4096 token 封顶，更早截断
- 显式 `max_tokens: 16384` → 被代理忽略，仍在 8342 截断

## 4. 架构决策：走异步通道

**复用现有 `ImportTask` + `worker.py` 通道**，不新建。

> 🎯 **关键收益**：异步后，200s 的 AI 调用发生在 **worker → provider** 之间，**不经过 HF Spaces 反向代理**。浏览器只发毫秒级轮询请求，**HF proxy 超时问题自然消失**。

**不要**照抄 `/upload/docx` 的同步模式。

## 5. 通知机制设计

### 5.1 三层通知

| 层 | 机制 | 必须性 |
|---|---|---|
| 站内角标 | 把轮询从 `/imports` 页**提升为全局 composable**（挂 default layout），侧边栏"导入"显示进行中数量 | 必须 |
| 完成 toast | 全局 composable 维护 `Map<taskId, status>` 快照，轮询对比出 `pending/processing → completed/failed` **跃迁**，弹 toast + "查看"跳转 | 必须 |
| 桌面通知 | Notification API，仅当 `document.hidden` 时触发，需授权开关 | 可选 |

**不要引入 SSE/WebSocket**：HF Spaces 反代对长连接不友好，且用户量少，轮询足够。

### 5.2 进度可见性

一个 14 页 PDF = 1 个任务 ≈ 17 分钟。当前 status 仅 `pending/processing/completed`，用户看不到进度。

**worker 每批结束后增量写 `result_summary`**：

```json
{"stage": "processing", "batch": 3, "total_batches": 5, "questions_so_far": 21}
```

前端据此渲染进度条。

> **复用 `result_summary` 以避免 Alembic 迁移。不要新增 `progress` 字段。**

### 5.3 批次与失败处理

- **3 页/批**，串行执行
- **自适应降批（必须实现）**：某批 JSON 解析失败或被截断 → **对半拆（3→2→1）重试一次**；仍失败则跳过该批继续，任务最终标 `completed`，并在 `result_summary` 标注 `failed_batches`
- 各批结果累积，最后**一次性**走 `question_importer.import_batch`

> 没有自适应降批，用户传 5 页文档就会整单失败。

## 6. 涉及文件

### 后端

| 文件 | 改动 |
|---|---|
| `backend/app/services/importing/ingest.py` | 新增 `PdfIngestor`：PyMuPDF 渲染每页为 PNG → 存 `MEDIA_DIR/{task_id}/page-N.png`；**扩展 `CanonicalDoc`** 增加 `images: list[bytes]` / `image_urls: list[str]`（保留现有单图字段） |
| `backend/app/services/ai_provider.py` | `:317`(Gemini) 与 `:657`(OpenAI) **两处** `extract_questions` 支持多图。**必须保留 `image_data` 单图参数向后兼容** |
| `backend/app/services/importing/extract.py` | `AIExtractor.extract` 传递多图；**同步修改 `mask_images`/`restore_images` 的跳过判据**（现为 `if not image_data`） |
| `backend/app/services/doc_processor.py` | 新增 `_pdf_ingestor` + `process_pdf`（参考 `process_docx` 结构） |
| `backend/app/worker.py` | 新增 `elif task.file_type == 'pdf'` 分支；实现分批 + 自适应降批 + 增量写进度 |
| `backend/app/api/v1/endpoints/import_tasks.py` | `create_import_tasks` 接受 `.pdf`（`ext == '.pdf'` → `file_type = 'pdf'`） |
| `backend/pyproject.toml` | 新增 `PyMuPDF` 依赖 |

### 前端

| 文件 | 改动 |
|---|---|
| `frontend/app/composables/` | 新增全局导入队列 composable（轮询 + 状态快照 diff + toast） |
| `frontend/app/layouts/default.vue` | 挂载全局 composable，侧边栏"导入"角标 |
| `frontend/app/pages/imports/index.vue` | 接受 `.pdf`；渲染批进度条 |
| `frontend/app/pages/import/smart.vue` | PDF 引导至批量导入（或直接提示改用导入页） |

## 7. 必须避免的改动

- ❌ **不要动 `packages.txt`**：HF Space 用 Docker SDK，`packages.txt` / 根 `requirements.txt` 会被**完全忽略**。加系统依赖必须改根 `Dockerfile`
- ❌ 不要新增 `progress` 数据库字段（避免迁移）
- ❌ 不要改 `import_tasks.py` 的 `worker` 轮询机制本身（`source == "batch_upload"` 过滤保持不变）
- ❌ 不要碰 `backend/app/services/ai_provider.py` 中**已有的未提交改动**（JSON 解析健壮性修复）——它们是本次工作的前置，必须保留
- ❌ 不要提交 `/home/ubuntu/workspace/probe_pdf_vision.py`（探针脚本在仓库外，仅供参考）

## 8. 验收标准

- [ ] 上传 14 页高考数学 PDF，任务进入 `pending` → `processing` → `completed`，**不阻塞浏览器**
- [ ] 抽取结果中 `$f(x)=2^{-x}-2^x$`、`$A_f\cap A_g$`、`$A_f\cup A_g$` 等公式**正确且可区分**
- [ ] 函数图像以 `![图](描述)` 形式保留在题干中
- [ ] 分批不丢题、不重复（总题数与文档实际题数一致）
- [ ] `result_summary` 在 processing 期间反映批次进度
- [ ] 4 页以上批次触发截断时，**自适应降批生效**，任务不整单失败
- [ ] 用户离开 `/imports` 页后，任务完成时**仍能收到 toast 通知**
- [ ] 现有 `/upload/image-recognition` 单图导入**功能不回归**
- [ ] 现有 docx / markdown / zip 导入**功能不回归**
- [ ] `uv run pytest` 通过

## 9. 已知风险

1. **worker 串行**：一个 17 分钟 PDF 会阻塞其他导入任务。用户量少可接受，但 UI 需提示排队
2. **HF 容器休眠/重启**：任务卡在 `processing`。已有 `POST /imports/reset-stuck` 端点，需确认前端入口可达
3. **多图改造回归**：`extract_questions` 被现有图片导入共用
4. **`mask_images` 跳过判据**：漏改会导致文本路径错误还原图片

## 10. 本次不做

跨页题目合并、图形区域裁剪、扫描件 OCR、文本+视觉混合管线、独立 progress 字段迁移。
