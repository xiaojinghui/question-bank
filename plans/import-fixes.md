# 导入功能修复 — 实现规格

> 本文件是**实现依据**，两个 bug 均已通过真实 API 定位到精确根因，请按此实现，不要重新论证。

## 背景

PDF 导入功能已上线并验证通过（21 题全部抽出、公式正确）。但暴露两个前端缺陷，均**后端能力已就绪、纯前端修复**，无需改后端、无需数据库迁移。

## 问题 1：导入成功后「查看题目」跳转过去是空列表

### 根因（已复现）

导入的题目 `subject_id` 全部为 `None`（导入时未分配学科）。而「查看」按钮跳转 `/questions?import_task_id=X` 后，questions 页的**全局学科上下文**会把 sidebar 当前选中的学科塞进 `subject_id` 查询参数，后端按 `subject_id AND import_task_id` 过滤，`subject_id=None` 的题目被 AND 掉 → 空列表。

实测对照（生产环境任务 id=2，共 21 题）：

| 请求 | 结果 |
|---|---|
| `?import_task_id=2`（不带 subject_id） | **21 题** |
| `?import_task_id=2&subject_id=1/2/3` | **0 题** |

### 涉及代码

- `frontend/app/pages/questions/index.vue`
  - 第 129-136 行：`watch(selectedSubjectId, ..., { immediate: true })` 把全局学科写进 `filters.subject_id`。
  - 第 146 行：`if (filters.subject_id && filters.subject_id !== '0') params.subject_id = ...` 无条件把 subject 加进请求。
  - 第 301-309 行：已有一个 `watch(questions, ...)`，在「查看任务且无学科选中」时用首题的 `subject_id` 回填学科 tab——但这个逻辑与上面冲突，且对 `subject_id=null` 的题目不生效。

### 修复方向（关键约束）

当用户通过 `import_task_id`（或 `import_task_name`）查看某次导入的题目时，**不应再用全局学科去过滤**——因为导入题目的学科可能为 null 或与当前全局学科不一致。具体：

1. `queryParams`（第 146 行）在 `filters.import_task_id` 或 `filters.import_task_name` 存在时，**跳过 `subject_id` 参数**（即「按导入任务查看」优先于「按学科查看」）。
2. 同时检查「按 id 查看」分支（第 143-147 行的 `filters.id`）——它已经跳过了 subject，保持一致即可。

> ⚠️ 注意：不要破坏「普通浏览（无 import_task_id）时按学科过滤」的现有行为。只在存在 `import_task_id`/`import_task_name` 过滤时跳过 subject。

### 验收标准（问题 1）

- [ ] 导入完成后点「查看题目」，跳转 `/questions?import_task_id=X` 能显示该批全部题目（21 题场景下 total=21）。
- [ ] 切换 sidebar 学科后，正常浏览题库仍按学科过滤（不回归）。
- [ ] 题目学科为 null 时也能通过 import_task_id 正常查看。

## 问题 2：失败的任务支持「重新处理」

### 根因（已定位）

后端 `POST /imports/{task_id}/retry` 已支持重试，且明确允许「completed 但 0 题」的任务重试（`import_tasks.py:361-368`：`result_summary.count == 0` 时可重试）。

但前端 imports 页的重试按钮**只对 `failed` / `cancelled` 状态显示**（`index.vue:683`），对「completed 但 0 题」（即抽题失败的任务，如之前的任务 id=1）只显示「查看题目」链接，**没有重试入口**。

### 涉及代码

- `frontend/app/pages/imports/index.vue`
  - 第 682-686 行：重试按钮 `v-if="['failed', 'cancelled'].includes(task.status)"`。
  - 第 688-694 行：completed 分支只显示「查看题目」链接。
  - `retryTask`（第 285 行）已存在，直接复用。

### 修复方向

对 `completed` 但**抽题数为 0** 的任务，也显示「重试」按钮。需要从任务详情/列表拿到抽题数。确认前端任务数据结构里 `result_summary` 字段是否可用（`result_summary` 是 JSON 字符串，内含 `count`）。若列表接口未返回 `result_summary`，需在后端列表端点补上该字段，或前端对 completed 任务额外拉详情判断。

实现要点：

1. 判断「completed 且 0 题」：解析 `task.result_summary`（JSON），`count == 0` 时视为可重试。
2. 重试按钮显示条件扩展为：`failed` / `cancelled` / （`completed` 且 count==0）。
3. 对「completed 且 0 题」的任务，重试按钮与「查看题目」链接**并存**（用户可选择重试或查看）。

### 验收标准（问题 2）

- [ ] 一个抽题失败（completed 但 0 题）的任务，界面上出现「重试」按钮。
- [ ] 点击重试后，任务回到 `pending` → `processing` → `completed`，且用正确模型重抽成功。
- [ ] `failed` / `cancelled` 任务的原有重试功能不回归。

## 涉及文件汇总

| 文件 | 改动 |
|---|---|
| `frontend/app/pages/questions/index.vue` | 问题 1：`queryParams` 里 import_task_id 存在时跳过 subject_id 过滤 |
| `frontend/app/pages/imports/index.vue` | 问题 2：重试按钮显示条件扩展为含「completed 且 0 题」 |
| （可能）`backend/app/api/v1/endpoints/import_tasks.py` | 仅当列表接口未返回 `result_summary` 时补字段，否则不动后端 |

## 必须避免的改动

- ❌ 不要动后端 `retry` 端点逻辑（已正确）。
- ❌ 不要改 `questions` 后端的 `get_multi_with_filters` 过滤逻辑（AND 关系是合理的，问题在前端不该乱带 subject）。
- ❌ 不要引入数据库迁移。
- ❌ 不要碰 worker 线程化修复（`run.py` / `worker.py`），那是 PDF 功能能跑的根本。

## 已知风险

1. **问题 1 的边界**：如果某次导入的题目确实都分配了同一个学科，跳过 subject 过滤不会造成任何视觉差异；但如果未来导入支持「跨学科」，跳过 subject 反而是正确行为。当前跳过 subject 是安全的。
2. **问题 2 的 `result_summary` 可用性**：需实现岗先确认列表接口返回的 task 对象里有没有 `result_summary` 字段，没有则需要后端补（这是唯一可能动后端的点）。
