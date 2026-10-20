# PDF 导入题图裁剪 — 集成测试报告

- **执行角色**: integration-test
- **执行日期**: 2026-10-20
- **被测分支/worktree**: `paseo/impl-2026-10-20/pdf-fig-crop`（`/home/ubuntu/.paseo/worktrees/3krez0ic/impl-2026-10-20-pdf-fig-crop`）
- **解释器**: 主仓 venv `/home/ubuntu/workspace/question-bank/backend/.venv/bin/python`（Python 3.13）
- **样本**: `2024-2026三年高考数学真题分类汇编：专题07 函数.pdf`（14 页，期望真图 11 张 = p2×1 / p3×5 / p4×4 / p10×1）
- **约束遵守**: 未修改任何业务代码与测试；临时脚本仅写 `/tmp`（`it_step2_locate.py`、`it_step3_crop_restore.py`）；结论全部来自本次真实执行输出。

## 总体结论

**通过集成测试，建议交付合并。** 全量回归无回归；真实样本上题图定位/裁剪落库/占位符还原全链路验收项全过；无裸 `@@FIGn@@`、无 `（第N页）` 脏文本残留路径。

---

## 第 1 步：全量后端回归 ✅

命令（在 worktree `backend/` 下执行）：

```
PYTHONDONTWRITEBYTECODE=1 /home/ubuntu/workspace/question-bank/backend/.venv/bin/python -B -m pytest -p no:cacheprovider -q
```

关键输出：

```
388 passed, 1 skipped, 2 warnings in 24.34s
```

- `1 skipped` = `tests/test_migrations.py:60`（需真实 MySQL 的 `MYSQL_TEST_URL`，环境未配置；与本改动无关，属既有跳过项）。
- 2 条 warning 均为既有 SQLAlchemy SAWarning（tags 关联 / alembic 表排序），非本次改动引入。
- **判定：无回归。**

## 第 2 步：题图定位端到端（真实样本，无 AI）✅

脚本 `/tmp/it_step2_locate.py`：对样本 14 页逐页调真实 `locate_figure_regions`。

```
pages = 14
total_regions = 11
distribution = {2: 1, 3: 5, 4: 4, 10: 1}
[CHECK] total == 11: True
[CHECK] dist == {2:1, 3:5, 4:4, 10:1}: True
[CHECK] pages with 0 regions (expect 1,5,6,7,8,9,11,12,13,14): [1, 5, 6, 7, 8, 9, 11, 12, 13, 14]
```

装饰横幅剔除验证（直接探查 `get_image_info` 原始候选，证明横幅确实存在且被过滤，而非本来没有）：

```
--- page 1 raw bitmap candidates ---
  bbox w=252.7 h=51.5 aspect=4.9      ← 装饰横幅，被剔除（页1 最终 0 区域）
--- page 2 raw bitmap candidates ---
  bbox w=254.0 h=52.7 aspect=4.8      ← 装饰横幅，被剔除
  bbox w=25.9  h=26.8 aspect=1.0      ← 小图标（长边<48pt），below_figure_size 剔除
  bbox w=114.0 h=105.7 aspect=1.1     ← 真题图，保留（页2 唯一区域）
```

- 区域形状抽查：页 2 区域 130.0×121.7（aspect 1.07）、页 10 区域 127.0×127.7（aspect 0.99）——均非横幅形态。
- **判定：总数 11 ✅、分布 ✅、页 1/2 横幅剔除 ✅、页 5-8/9/11-14 为 0 ✅。**

## 第 3 步：裁剪落库与还原端到端（真实样本，无 AI）✅

脚本 `/tmp/it_step3_crop_restore.py`（Part A/B）：调真实 `PdfIngestor._render_pages` + 真实 `restore_figures`。

### Part A — 裁剪落库

```
pages rendered: 14, page_urls: 14, figures: 11
figures pages = [2, 3, 3, 3, 3, 3, 4, 4, 4, 4, 10]
on-disk fig files (11): ['fig-10-1.png', 'fig-2-1.png', 'fig-3-1.png', ..., 'fig-4-4.png']
[PASS] A5 所有 fig-*.png 非空且 PIL 可打开 | bad=[]
first url = /static/media/itfig-1792471335/fig-2-1.png
figure data sizes(bytes): fig-2-1=11023, fig-3-5=16830, fig-10-1=9026, ...（11 张均 6.7KB~16.8KB）
```

- 落库路径/命名 = `/static/media/{task_id}/fig-{page}-{n}.png`，页内序号从 1 连续，与 `figures` 列表 `page` 字段一一对应。
- **视觉抽查**（Read 工具直接查看 PNG）：`fig-2-1.png` 为完整三次函数曲线图、`fig-3-5.png` 为带虚线渐近线的分式函数图——裁剪内容干净，无表格线/横幅/正文混入。

### Part B — `restore_figures` 还原矩阵（全部真实实现）

| 用例 | 输入 | 结果 | 判定 |
|---|---|---|---|
| B1 普通 `@@FIG1@@` | 含占位符题干 | 精确换回 `![图](.../fig-2-1.png)` | ✅ |
| B2 `@@FIG1@@（第2页）` | 占位符+页码后缀 | 后缀折叠，换回干净，无 `（第2页）` 残留 | ✅ |
| B3 合法编号 `@@FIG9@@` | 11 图映射内 | 精确换回 `fig-4-3.png` | ✅ |
| B4 嵌套 dict/list | `{"content": ..., "analysis": [...]}` | 递归还原正确 | ✅ |
| B5 空 mapping | `@@FIG1@@` + 空 map | 兜底清空（dropped=1） | ✅ |
| B6a 超界 `@@FIG99@@`（有未引用图） | 真幻觉编号 | 容错补配给未引用图，无裸占位符 | ✅ |
| B6b 超界 `@@FIG99@@`（11 图全被引用） | 真幻觉编号 | 清空（dropped=1），无裸占位符 | ✅ |
| B7 混合探针 | 后缀/超界/普通混合 | 无裸 `@@FIG`、无 `（第N页）` 残留 | ✅ |

> 说明：任务原文的「幻觉 `@@FIG9@@`」在 11 张题图的完整映射下是**合法编号**（对应 fig-4-3），精确还原属正确行为；真正超界的幻觉编号是 `@@FIG12+@@`，由 B6a/B6b 覆盖。

## 第 4 步：review 三点验证 ✅

脚本 Part C：走**真实** `AIExtractor.extract` 编号与还原链路，仅 stub 四个外部依赖（DB 会话、PromptBuilder.build、AI provider 调用、KP 富化）——extract 内部的题图编号 `enumerate(figures,1)`、`_restore_figures`、`restore_figures` 全部为真实代码。

**① 无 `（第N页）` 残留**（P2-1 修复验证）：
```
Q1.content = '函数 f(x) 的图象如图所示 ![图](/static/media/itfig-1792471335/fig-2-1.png)，则单调递增区间为'
[PASS] C4 Q1 无页码残留
[PASS] C8 全部结果无 '（第N页）' 残留
```
模型照抄 legend 页码后缀（`@@FIG1@@（第2页）`）的场景被 `FIG_PAGE_SUFFIX_RE` 折叠，还原后干净。

**② 页 2 真题图编号为 `@@FIG1@@`**：
```
provider 收到 figs 编号: [('@ FIG1@@', 2), ('@@FIG2@@', 3), ... ('@@FIG11@@', 10)]   # 首项即页2图
真实 _figure_legend 输出(节选): '...依次对应编号 @@FIG1@@（第2页）、@@FIG2@@（第3页）、...'
[PASS] C1 页2题图编号为 @@FIG1@@(页2唯一图,从1起)
[PASS] C2 legend 中页2图显示为 '@@FIG1@@（第2页）'
```
编号逻辑 = `figures` 按页序排列后 `enumerate(start=1)`，页 2 唯一图 → `@@FIG1@@` ✅。

**③ 漏写编号只缺图、无裸占位符**：
```
Q2.content = '本函数图象无占位符（模型漏写编号），仅有文字描述'
[PASS] C6 Q2(漏写编号) 题干缺图但不出现裸占位符
```

补充：超界幻觉 `@@FIG99@@` 场景（C7）——`[PASS]`，不留裸占位符；存在未引用图时按文档化容错语义补配（本例补配 fig-3-1），全部图已引用时清空（B6b）。

## 验收项汇总

| # | 验收项 | 结果 | 证据 |
|---|---|---|---|
| 1 | 全量回归无回归 | ✅ | 388 passed, 1 skipped（既有 MySQL 跳过） |
| 2 | 定位总数 = 11 | ✅ | `total_regions = 11` |
| 3 | 分布 {2:1, 3:5, 4:4, 10:1} | ✅ | `distribution` 输出一致 |
| 4 | 页 1/2 装饰横幅剔除 | ✅ | 原始候选含 252.7×51.5 / 254.0×52.7（aspect≈5）被滤 |
| 5 | 页 5-8/11-14 为 0 | ✅ | 空页列表输出（另含页 1/9，符合分布） |
| 6 | fig-*.png 落库 11 张、非空、PIL 可开 | ✅ | A4/A5 |
| 7 | figures page/url 正确 | ✅ | A3/A6 |
| 8 | 还原无裸占位符、无页码残留 | ✅ | B1-B7、C4/C5/C8/C9 |
| 9 | 页 2 图 = `@@FIG1@@` | ✅ | C1/C2 |
| 10 | 漏写编号只缺图无残留 | ✅ | C6 |
| 11 | 裁剪内容为真图（视觉抽查） | ✅ | fig-2-1 / fig-3-5 为完整函数图 |

## 观察与备注（非缺陷）

1. **超界幻觉编号的补配行为**：`@@FIGn@@`（n 超出题图数）在存在未引用题图时会**补配**给未引用图（可能显示"错"图），仅在全部题图已被引用时才清空。这是 `restore_images` 同款文档化容错语义（review 已通过），且保证无裸占位符落库的不变式；如未来希望幻觉编号直接清空，属策略调整，非本轮缺陷。
2. **真实 AI 视觉抽取未跑**：需配 provider + 网络 + 较长耗时，任务明确本轮不强制；AI 抽取环节（含 Gemini/OpenAI `figs` 参数、legend 组装）已由 impl 的 fake-provider 单测覆盖（`test_ai_provider_gemini.py` 等包含在本轮 388 passed 中）。若需上线前最终确认，**建议人工验证**：配置真实视觉 provider 后导入该样本 PDF，抽查页 2 题目题干是否引用 `![图](.../fig-2-1.png)` 且前端显示正常。
