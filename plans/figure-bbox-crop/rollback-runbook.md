# rollback-runbook：figure-bbox-crop

> 前提：本 worktree `paseo/figure-bbox-crop`，基线 `paseo/final-pdf-fig-crop`（已合入 HEAD，见 `9b197e9`）。以下均在 worktree 内、不碰 `main`/`origin`/`space`。

## 0. 回滚总原则

1. **运行期开关优先，先于代码 revert**：`VISION_FIGURE_DETECTION=0` 一键退回“原生 PDF 裁切 + 单图无题图”的现状，无需起新提交。
2. **代码按提交边界独立 revert**：实现按 S1–S5 顺序提交，回滚与之逆序、逐提交 `git revert`，避免一次性大回退。
3. 回滚后立即跑回归 `uv run pytest` + 手动 QA 确认题图行为回到基线。

## 1. 运行期开关（最快，且不影响代码）

| 开关 | 值 | 效果 |
|---|---|---|
| `VISION_FIGURE_DETECTION` | `1`（默认，启用） | 照片/扫描页走视觉定位；原生 PDF 页不触发 |
| `VISION_FIGURE_DETECTION` | `0` | 完全跳过视觉定位：`PdfIngestor` 只跑 `locate_figure_regions`，`ImageIngestor` 不产出 figures（= 本次改前的行为） |

命令（自托管/桌面把变量落在 `.env` 或 config）：

```bash
# backend/ 下，重启 worker / API 生效
export VISION_FIGURE_DETECTION=0
uv run fastapi dev app/main.py
uv run python -m app.worker
```

## 2. 提交边界（与 design.md §11 对齐，假设 SHA 记为 S1..S5）

| 提交 | 内容 | 单独回滚命令 | 回滚后残余影响 |
|---|---|---|---|
| S1 | 纯函数 `figure_vision.py` + 测试 | `git revert <S1>` | 无行为变化，可安全 revert |
| S2 | `AIProvider.detect_figures` + `FIGURE_DETECT_PROMPT` | `git revert <S2>` | 无调用点引用时可安全 revert；若 S3/S4 已引用则需先 revert 它们 |
| S3 | PDF 路径接入 | `git revert <S3>` | PDF 回到纯确定性定位；单图不受影响 |
| S4 | 单图路径接入（EXIF 转正 + figures） | `git revert <S4>` | 单图回到无题图；`uploaded_image.png` 回到原始字节直存 |
| S5 | 收尾/文档 | `git revert <S5>` | 无功能影响 |

**顺序约束**：S2 是 S3/S4 的依赖。整体回退顺序 = 逆提交序（S5→…→S1）。若只想关掉“照片题图”而保留原生 PDF 能力，优先用 §1 开关，不必 revert。

## 3. 单步 revert 标准流程

```bash
cd /home/ubuntu/.paseo/worktrees/120kwuyi/figure-bbox-crop
git log --oneline -8          # 找到要回滚的提交 SHA
git revert --no-edit <SHA>    # 若依赖链报冲突，逐条按逆序 revert
cd backend && uv run pytest   # 回归
```

## 4. 完全回到基线（整特性作废）

```bash
cd /home/ubuntu/.paseo/worktrees/120kwuyi/figure-bbox-crop
# 记录当前分支，切回基线并另开干净分支
git checkout -b paseo/figure-bbox-crop-rolled-back paseo/final-pdf-fig-crop
# 验证
cd backend && uv run pytest
```

> 说明：`paseo/final-pdf-fig-crop` 是本次 worktree 的基线（原生 PDF 裁切特性），切回去即得到“无视觉定位”的稳定状态。

## 5. 回滚后的验证清单

- [ ] `VISION_FIGURE_DETECTION=0`（或已 revert）后，原生 PDF 导入 `fig-*.png` 仍正常（回归）。
- [ ] 照片转单页 PDF 回到“无题图但文本正常”（对照本特性之前的已知降级态，可接受）。
- [ ] 单图导入回到“`image` 节点 0、文本识别正常”。
- [ ] `uv run pytest` 全绿；worker 无 429 吞异常回归。

## 6. 数据/落盘兜底

- 裁切产物 `fig-*.png` 属可再生媒体（源 = 整页图 + bbox），删除不影响源；回滚后残留的旧 `fig-*.png` 是孤儿文件，可随任务删除自动清理（`delete_import_task` 只删 `task.file_path`，媒体目录不会被主动清理，与基线一致——不额外处理）。
- 已入库题目的 `content` 里若已含题图 `image` 节点，回滚不会自动移除；如需清理需人工编辑题目（与任何“内容修改”一致，非本特性回滚职责）。