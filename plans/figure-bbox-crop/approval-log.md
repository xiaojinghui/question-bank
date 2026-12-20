# approval-log

status: approved

## 审批记录（按时间倒序）

- `2026-12-17` impl 岗第 2 次（agentId `82b11048-b87b-4e19-9df9-2f967ca7753b`，full-access）完成 S1–S3 三个提交（`09d66f0`/`36db1ff`/`cce143e`）后模型请求超时中断，S4 未完成（`ingest.py` 残留未提交修改）；人工批准切 provider：`claude-deepseek/deepseek-v4-pro`，modeId `bypassPermissions`（等价免审批），新 agentId `6a6b4706-4dee-4b85-8052-f6789c89f940`，回读 cwd 与目标 worktree 一致，续做 S4–S5。
- `2026-12-17` impl 岗首次尝试（agentId `bbc8fa39-28a5-4254-bd96-641f59214a01`，auto-review）因默认沙箱 bwrap 失败（`loopback: Failed RTM_NEWADDR: Operation not permitted`）阻塞，0 改动（worktree 仍 HEAD `9b197e9`）。
- `2026-12-17` 人工批准「同岗改 full-access 重派」；协调者重派 impl 岗 agentId `82b11048-b87b-4e19-9df9-2f967ca7753b`，profile `agent_profile_impl`（codex-glm/mimo-v2.6-pro），已覆盖 modeId: `auto-review` → `full-access`（绕过失效沙箱）；回读 cwd 与目标 worktree 一致。
- `2026-12-16` 协调者派发 impl 岗：agentId `bbc8fa39-28a5-4254-bd96-641f59214a01`，profile `agent_profile_impl`（读回 provider `codex-glm` / model `mimo-v2.6-pro` / 实读 mode `auto-review`；运行期望 `auto-review`，一致未覆盖），workspace `wks_4ddb5a58059a1176`，回读 cwd `/home/ubuntu/.paseo/worktrees/120kwuyi/figure-bbox-crop` 与目标 worktree 一致。任务：按 design §11 S1–S5 实现并按 checklist 自验。
- `2026-12-16` 协调者方案评审通过（L1，方案评审归协调者）：已核实 design 关键代码前提与 worktree 源码一致（`FigureImage`/`CanonicalDoc`、`locate_figure_regions`/`_crop_figure`、`_MAX_PAGE_FRACTION=0.9`、`AIProvider.extract_questions`、`resolve_active_provider(is_vision=True)`、`extract.py` `@@FIGn@@`→`fig_map` 链路、worker 429 熔断），档位 L1 证据成立（不改端点/Schema/contracts）。批准进入 impl，按 S1–S5 实现。
- `2026-12-14` planner 提交方案：L1 / 独立题图定位调用 + 确定性优先 + 归一化 bbox + 复用 `@@FIGn@@` 关联。
- 待协调者 / 人类确认将第 2 行 `status: pending` 改为 `status: approved` 后方可进入 impl。（已于 2026-12-16 由协调者批准）

## 约定

- impl 实现前**必须**确认本文件第 2 行 `status: approved`（人工/协调者已批准）。
- 档位判定：**L1**（不改已发布契约，证据见 `design.md` §6）。
- 变更理由/事实依据以 `design.md` §1 实测为准，必要时在此追加，不改动结论。