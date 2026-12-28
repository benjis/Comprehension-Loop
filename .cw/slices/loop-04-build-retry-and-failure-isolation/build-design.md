# 04: 构建失败自动重试与单 Slice 故障隔离

- **Approved Design**: `revision 1`
- **Source Commit**: `944c147a35182179949f0339792ff028976e4c8f`

## 结构偏差

| 状态 | 位置 | 偏差说明 |
| --- | --- | --- |
| 🟡 行为细节 | `src/cw_loop/runner.py#build_run_result` | `completed_slices` 与 `skipped_slices` 按 `order_index` 顺序汇总，而非实际完成执行顺序（独立 **Slice** 仍按 DAG 先行执行，无契约违背）。 |
| 🟡 拆分 | `src/cw_loop/agent.py` / `src/cw_loop/checkpoint.py` / `src/cw_loop/runner.py` | 按单职责拆分 plain helpers（`split_tail_budget`、`truncate_tail_text`、`ensure_slice_states_columns`、`select_next_slice`、`are_slice_dependencies_satisfied`、`compute_blocked_downstream_ids`、`collect_all_blocked_slice_ids`、`collect_failed_slice_ids`、`build_run_result`、`collect_remaining_non_terminal_slices`、`restore_design_snapshot_if_present`），零过度抽象与公共契约偏差。 |
| 🟡 恢复保真 | `src/cw_loop/runner.py#prepare_slice_for_execution` | `BUILDING` 崩溃恢复改为保留 `SliceStatus.BUILDING`（不再回退 `DESIGN_APPROVED`），配合 `pending_retry_state` 保留上次失败摘要，确保 `[EC5]` 计数精确且第 2 次崩溃恢复仍携带第 1 次失败摘要。 |

## 验证与覆盖

*三重验证（Triple Verification）：确定性图审计 + 自动化测试证据 + 独立 Verifier 语义复核*

### 确定性图审计（Deterministic Graph Audit）

| 检查项 | 状态 | 说明 |
| --- | --- | --- |
| 测试覆盖缺口 | ✅ 全部覆盖 | 0 个需求缺验收测试，0 个边界缺测试 |
| 未关联设计的代码 | ✅ 无 | 所有新增/修改代码均已关联设计规则 |
| 实现期设计调整 | ✅ 无 | 未在实现期新增设计微调 |

#### 重点审阅代码

> 以下代码被多条设计规则共同依赖，改一处影响面最大，建议优先审阅。

| 符号与位置 | 影响范围 |
| --- | --- |
| `src/cw_loop/runner.py#execute_build_with_retry` (`src/cw_loop/runner.py#execute_build_with_retry`) | 4 条设计 / 2 项需求 |
| `src/cw_loop/runner.py#handle_build_interrupt_loop` (`src/cw_loop/runner.py#handle_build_interrupt_loop`) | 3 条设计 / 2 项需求 |
| `src/cw_loop/cli.py#render_run_outcome` (`src/cw_loop/cli.py#render_run_outcome`) | 2 条设计 / 2 项需求 |

Coverage: `TOTAL 80%` branch+statement coverage (`__init__.py` `100%`, `checkpoint.py` `96%`, `agent.py` `92%`, `runner.py` `92%`, `scope.py` `92%`, `git_ops.py` `80%`, `cli.py` `20%` — CLI invoked via subprocess in `tests/test_cli.py`).

### 核心规则验证（自动化测试证据）

| 状态 | 规则/边界 | 测试文件 | 对应测试场景 |
| --- | --- | --- | --- |
| ✅ Pass | `[D1]` 有界单次自动重试 | `tests/test_runner.py` | 首次构建删除 `design.md` 并失败后自动重建洁净工作区、恢复快照并重试第 2 次自愈合入，全程无 Interrupt 且主分支未改 |
| ✅ Pass | `[D2]` 失败摘要透传 | `tests/test_runner.py` | 验证仅 `stderr`、仅 `stdout`、双侧尾部合并截断（≤20 行 / ≤2000 字符），及 `BUILD` 专用环境变量与 `stdin` 段不污染 `DESIGN` |
| ✅ Pass | `[D3]` 构建失败局部 Interrupt 决策 | `tests/test_runner.py`, `tests/test_cli.py` | 覆盖 `retry`、`skip`（告警并放行下游）、`defer`、`abort`（退出码 `2`）、`quit`（退出码 `0`）与非法输入重提示 |
| ✅ Pass | `[D4]` DAG 级联阻塞与故障隔离 | `tests/test_runner.py` | `A -> B -> C` 中 `A` 挂起时 `B` 与 `C` 均计入阻塞且不被调度，独立 `D` 先行完成；`A` 恢复后按 `B -> C` 顺序完成 |
| ✅ Pass | `[D5]` 挂起状态持久化与跨会话恢复 | `tests/test_checkpoint.py`, `tests/test_runner.py`, `tests/test_cli.py` | 验证 `build_attempts` 读写、旧库幂等加列迁移、`defer` 不跨会话静默、`resume` 重现 Interrupt 并在解决后 3/3 完成 |

### 边界情况验证（自动化测试证据）

| 状态 | 规则/边界 | 测试文件 | 对应测试场景 |
| --- | --- | --- | --- |
| ✅ Pass | `[EC1]` 人工选择 `retry` 后再次失败 | `tests/test_runner.py` | 双自动失败进入 Interrupt（`attempts=2`）后选择 `RETRY`，仅执行第 3 次尝试且不再自动重试，失败后直接返回 Interrupt（`attempts=3`） |
| ✅ Pass | `[EC2]` 合入失败与非构建 Git 错误归属 | `tests/test_runner.py` | `commit_and_merge_slice` 报 `MERGE_FAILED` 时不消耗自动重试（`attempts=1`）；`create_slice_worktree` 报 `WORKTREE_CREATE_FAILED` 时直接向上抛出 |
| ✅ Pass | `[EC3]` 基线前进后重试旧失败 Slice | `tests/test_runner.py` | 独立 `slice-d` 先行合入后 `resume` 重试 `slice-a`，断言重试工作区包含 `slice_d.py` 且基于最新 `run_branch` HEAD |
| ✅ Pass | `[EC4]` 构建失败 Interrupt 期间 `EOF`/`Ctrl-C` | `tests/test_cli.py` | 在 `resume` 的构建失败 Interrupt 输入空 stdin（EOF），干净暂停并输出恢复命令、退出码 `0` |
| ✅ Pass | `[EC5]` 构建第 1/2 次尝试中途崩溃恢复 | `tests/test_runner.py` | `BUILDING` 崩溃恢复不重复递增 `build_attempts`：`1` 仍保留自动重试至 `2` 中断，`2` 直接止步于 `2` 中断 |

### 独立 Verifier 语义复核

- ✅ 全部需求（`R1..R3`）、核心规则（`[D1]..[D5]`）、边界情况（`[EC1]..[EC5]`）与 Agent Guardrails 均完整实现且通过验证，无测试作弊、无越界改动、零生产追溯注释。
- ✅ 旧版线性失败即整体 `RunStatus.FAILED` 中止分支、`RunResult.failed_slice_id`/`error_code`/`error_message` 与 `cli.py` `RunStatus.FAILED` 分支已确认彻底移除，无单调用方过度抽象。

<details>
<summary>Machine-Verified Evidence (Not Required for Human Review)</summary>

- Command: `.venv/bin/python -m pytest --cov=cw_loop --cov-branch --cov-report=term-missing -v`
- Result: `45 passed in 21.54s` (exit 0)
- Coverage summary: `src/cw_loop/__init__.py` 100%, `src/cw_loop/checkpoint.py` 96%, `src/cw_loop/agent.py` 92%, `src/cw_loop/runner.py` 92%, `src/cw_loop/scope.py` 92%, `src/cw_loop/git_ops.py` 80%, `src/cw_loop/cli.py` 20%, `TOTAL` 80% (1660 stmts, 294 miss, 562 branch, 73 partial)
- `check_blast_radius.mjs`: `added: []`, `modified: ["src/cw_loop/agent.py", "src/cw_loop/checkpoint.py", "src/cw_loop/cli.py", "src/cw_loop/runner.py", "tests/test_checkpoint.py", "tests/test_cli.py", "tests/test_runner.py"]`, `deleted: []`, `out_of_bounds: []` (exit 0)
- Key tests:
  - `tests/test_checkpoint.py::test_checkpoint_create_load_update_and_git_clean`
  - `tests/test_checkpoint.py::test_checkpoint_migrates_legacy_db_missing_build_attempts_column`
  - `tests/test_runner.py::test_format_agent_failure_detail_and_env_stdin_contract`
  - `tests/test_runner.py::test_runner_build_auto_retry_succeeds_without_interrupt_and_restores_design`
  - `tests/test_runner.py::test_runner_double_build_failure_manual_retry_defer_isolation_and_resume_unblock`
  - `tests/test_runner.py::test_runner_build_interrupt_skip_abort_quit_and_crash_attempt_accounting`
  - `tests/test_runner.py::test_runner_merge_git_error_skips_auto_retry_and_worktree_error_propagates`
  - `tests/test_runner.py::test_runner_crash_recovery_for_designing_design_approved_and_building`
  - `tests/test_cli.py::test_cli_build_retry_defer_eof_and_resume_unblock`
  - `tests/test_cli.py::test_cli_build_interrupt_abort_exits_2`

</details>

## 交付文件

- 🟡 **Modified**
  - `src/cw_loop/agent.py`
  - `src/cw_loop/checkpoint.py`
  - `src/cw_loop/cli.py`
  - `src/cw_loop/runner.py`
  - `tests/test_checkpoint.py`
  - `tests/test_cli.py`
  - `tests/test_runner.py`

## 目标与范围

<details>
<summary>Unchanged from Approved Design</summary>

为 `cw-loop` 的构建与验证阶段增加有界自动重试和单 **Slice** 故障隔离。当某个 **Slice** 首次构建或产物校验失败时，编排器自动提取失败摘要并在洁净工作区重跑一次构建；若连续两次失败，则停止自动重试并仅挂起该 **Slice** 触发局部构建失败 **Interrupt**（支持重试、跳过、暂挂并继续其他无依赖 **Slice**、中止或退出保存），同时保证无依赖关系的 **Slice** 可继续完成交付，而依赖该失败 **Slice** 的下游 **Slice** 保持阻塞直至问题解决。

</details>

## 用法

<details>
<summary>Unchanged from Approved Design</summary>

本切片不新增 CLI 子命令或命令行参数，沿用现有 `cw-loop run` 与 `cw-loop resume`。首次构建/校验失败时自动附带失败摘要重试一次；连续两次失败触发 `Build Failure Interrupt`（`[t]` retry / `[s]` skip / `[d]` defer / `[x]` abort / `[q]` quit & save）；存在未解决失败 **Slice** 且所有无依赖 **Slice** 完成后以 `paused`（退出码 `0`）退出并提示 `cw-loop resume` 命令。

</details>

## 核心业务逻辑

<details>
<summary>Unchanged from Approved Design</summary>

### 核心规则

- `[D1]` 有界单次自动重试：总自动尝试上限严格为 2 次，第二次成功直接合入。
- `[D2]` 失败摘要透传：错误码与双侧尾部合并截断摘要（≤20 行 / ≤2000 字符）透传至每次自动与人工构建重试。
- `[D3]` 构建失败局部 Interrupt 决策：`retry`（单次人工尝试）/`skip`/`defer`/`abort`（退出 `2`）/`quit`（退出 `0`）。
- `[D4]` DAG 级联阻塞与故障隔离：仅调度前置依赖均已 `completed`/`skipped` 的 **Slice**，失败 **Slice** 阻塞直接与间接下游。
- `[D5]` 挂起状态持久化与跨会话恢复：SQLite 持久化 `failed`、`build_attempts` 与失败摘要，`resume` 重新弹出 Interrupt 并解阻下游。

### 业务边界情况

- `[EC1]` 人工 `retry` 仅执行 1 次尝试，不再叠加自动重试。
- `[EC2]` 合入 `GitOperationError` 跳过自动重试直达 Interrupt；非构建 Git 错误直接向上抛出快速失败（退出码 `1`）。
- `[EC3]` 基线前进后重试旧失败 **Slice** 基于最新 **Run Branch** 重建洁净工作区并恢复 `design_snapshot`。
- `[EC4]` 构建失败 Interrupt 期间 `EOF`/`Ctrl-C` 等价 `quit` 安全暂停（退出码 `0`）。
- `[EC5]` 构建尝试启动前递增并落盘 `build_attempts`；崩溃恢复 `BUILDING` 不重复递增。

</details>

## 前提与关键取舍

<details>
<summary>Unchanged from Approved Design</summary>

- `[T1]` 自动与人工重试均基于最新 **Run Branch** 重建洁净工作区并恢复 `design.md` 快照。
- `[T2]` 双失败后需显式选择 `defer` 才继续独立 **Slice**，全部独立完成后以 `paused`（退出 `0`）退出。
- `[T3]` 构建失败后 `skip` 沿用 `loop-03` 语义：输出下游告警并放行下游（阻塞下游选 `defer`）。
- `[T4]` `slice_states` 新增 `build_attempts INTEGER NOT NULL DEFAULT 0` 并支持旧库自动幂等加列迁移。
- `[T5]` 通过 `AgentInvocation.failure_summary`、`CW_LOOP_FAILURE_SUMMARY` 与 `Previous Build Failure Summary:` 段透传，与 `CW_LOOP_FEEDBACK` 严格分离。

</details>

## 架构与数据

- **局部辅助新增**：`agent.py` 新增 `split_tail_budget`/`truncate_tail_text`；`checkpoint.py` 新增 `ensure_slice_states_columns`；`runner.py` 拆分为 `select_next_slice`、`are_slice_dependencies_satisfied`、`compute_blocked_downstream_ids`、`collect_all_blocked_slice_ids`、`collect_failed_slice_ids`、`build_run_result`、`collect_remaining_non_terminal_slices` 与 `restore_design_snapshot_if_present`，并已彻底移除旧版线性失败即中止循环与 `RunResult` 过时单故障字段。

<details>
<summary>Unchanged from Approved Design</summary>

核心数据结构与公开签名（`SliceState.build_attempts`、`AgentInvocation.failure_summary`、`format_agent_failure_detail`、`BuildDecisionAction`、`BuildInterruptContext`、`BuildDecision`、`RunResult`、`run_serial_loop`、`resume_run`、`prompt_build_decision`）与已批准设计一致。

</details>
