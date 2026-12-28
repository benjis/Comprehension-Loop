# 03: 设计审批 Interrupt 与跨会话断点恢复

- **Approved Design**: `revision 1`
- **Source Commit**: `168ec74f2a05e3ef8f6e7083326d580c8b4ec69e`

## 结构偏差

| 状态 | 位置 | 偏差说明 |
| --- | --- | --- |
| 🟡 拆分 | `src/cw_loop/git_ops.py#prune_stale_worktree_state` | 新增内部辅助函数，用于在恢复与工作区自愈时统一执行 `git worktree prune` 并清理残留临时 worktree 与临时 slice 分支，保持所有 Git 子进程调用收敛在 `git_ops.py`。 |
| 🟡 拆分 | `src/cw_loop/runner.py` / `src/cw_loop/cli.py` | 按状态机阶段与交互职责拆分单职责内部函数（`execute_run_state`、`prepare_slice_for_execution`、`run_design_attempt`、`handle_design_interrupt_loop`、`execute_build_and_merge`、`emit_skip_dependency_warnings`、`execute_resume_command`、`render_run_outcome`、`prompt_design_decision`），完全移除旧版无状态直通 `design -> build` 循环，零公共契约与持久化 Schema 偏差。 |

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
| `src/cw_loop/runner.py#handle_design_interrupt_loop` (`src/cw_loop/runner.py#handle_design_interrupt_loop`) | 6 条设计 / 3 项需求 |
| `src/cw_loop/cli.py#prompt_design_decision` (`src/cw_loop/cli.py#prompt_design_decision`) | 3 条设计 / 2 项需求 |
| `src/cw_loop/checkpoint.py#save_slice_checkpoint` (`src/cw_loop/checkpoint.py#save_slice_checkpoint`) | 2 条设计 / 2 项需求 |

Coverage: `TOTAL 78%` branch+statement coverage (`__init__.py` `100%`, `checkpoint.py` `95%`, `agent.py` `93%`, `scope.py` `92%`, `runner.py` `87%`, `git_ops.py` `79%`, `cli.py` `22%` — CLI invoked via subprocess in `tests/test_cli.py`).

### 核心规则验证（自动化测试证据）

| 状态 | 规则/边界 | 测试文件 | 对应测试场景 |
| --- | --- | --- | --- |
| ✅ Pass | `[D1]` 设计审批硬门禁 | `tests/test_runner.py`, `tests/test_cli.py` | 验证每个 Slice 必经设计 Interrupt 且 `--yes` 不跳过审批，摘要自动剔除 `<details>` 折叠块 |
| ✅ Pass | `[D2]` 手工改稿重验与快照持久化 | `tests/test_runner.py`, `tests/test_cli.py` | 验证批准前重跑确定性校验（空白/删除拦截）、改稿后刷新快照并合入最终 `Run Branch` |
| ✅ Pass | `[D3]` 完整审批决策语义 | `tests/test_runner.py`, `tests/test_cli.py` | 覆盖 `revise <feedback>`、`retry`、`skip`、`abort`（退出码 `2`）与 `quit`（保现场退出码 `0`） |
| ✅ Pass | `[D4]` 持久化状态机、互斥锁与无损恢复 | `tests/test_checkpoint.py`, `tests/test_runner.py`, `tests/test_cli.py` | 验证 SQLite 检查点读写、`fcntl.flock` 防并发重入 `RUN_LOCKED` 及 `paused`/崩溃 `running` 恢复 |
| ✅ Pass | `[D5]` `.git` 内部持久化零污染与工作区清理 | `tests/test_checkpoint.py`, `tests/test_runner.py` | 验证数据库与锁文件位于 `.git/cw-loop/` 不污染 `git status`，仅挂起态保留临时工作区 |

### 边界情况验证（自动化测试证据）

| 状态 | 规则/边界 | 测试文件 | 对应测试场景 |
| --- | --- | --- | --- |
| ✅ Pass | `[EC1]` Interrupt 期间 `EOF`/`Ctrl-C` 安全暂停 | `tests/test_cli.py` | 空输入触发 `EOF` 等价 `quit`，保存断点并输出恢复命令以退出码 `0` 退出 |
| ✅ Pass | `[EC2]` 挂起期间临时工作区丢失自愈 | `tests/test_runner.py` | 外部删除 `/tmp` 挂起 worktree 后 `resume` 警告、重建 worktree 并从 `design_snapshot` 恢复 |
| ✅ Pass | `[EC3]` 跳过上游 Slice 告警下游依赖 | `tests/test_runner.py` | 跳过上游 Slice 后清理其工作区，输出下游依赖警告并继续执行后续排队 Slice |
| ✅ Pass | `[EC4]` 设计阶段失败统一停留 Interrupt | `tests/test_runner.py`, `tests/test_cli.py` | 初次设计、`revise` 或 `retry` 失败不报废 Run，停留 Interrupt 展示错误并支持恢复 |
| ✅ Pass | `[EC5]` `designing`/`design_approved`/`building` 崩溃恢复 | `tests/test_runner.py` | 模拟三种 `RUNNING` 崩溃断点恢复，`design_approved`/`building` 直通构建不重复设计与审批 |

### 独立 Verifier 语义复核

- ✅ 5 项硬性失败模式复核全部通过：无契约违背、无测试作弊、无越界改动或生产代码追溯注释、无单调用方过度抽象。
- ✅ `src/cw_loop/runner.py` 旧版无状态直通 `design -> build` 循环已确认彻底移除，全部 8 个交付文件严格落在声明的影响范围内。

<details>
<summary>Machine-Verified Evidence (Not Required for Human Review)</summary>

- Command: `.venv/bin/python -m pytest --cov=cw_loop --cov-branch --cov-report=term-missing -v`
- Result: `37 passed in 14.79s` (exit 0)
- Coverage summary: `src/cw_loop/__init__.py` 100%, `src/cw_loop/checkpoint.py` 95%, `src/cw_loop/agent.py` 93%, `src/cw_loop/scope.py` 92%, `src/cw_loop/runner.py` 87%, `src/cw_loop/git_ops.py` 79%, `src/cw_loop/cli.py` 22%, `TOTAL` 78% (1361 stmts, 263 miss, 434 branch, 68 partial)
- `check_blast_radius.mjs`: `added: ["src/cw_loop/checkpoint.py", "tests/test_checkpoint.py"]`, `modified: ["src/cw_loop/agent.py", "src/cw_loop/cli.py", "src/cw_loop/git_ops.py", "src/cw_loop/runner.py", "tests/test_cli.py", "tests/test_runner.py"]`, `deleted: []`, `out_of_bounds: []` (exit 0)
- Key tests:
  - `tests/test_checkpoint.py::test_checkpoint_create_load_update_and_git_clean`
  - `tests/test_checkpoint.py::test_checkpoint_load_latest_resumable_and_error_cases`
  - `tests/test_checkpoint.py::test_checkpoint_run_lock_prevents_concurrent_reentry`
  - `tests/test_runner.py::test_extract_design_summary_strips_details_and_truncates`
  - `tests/test_runner.py::test_run_serial_loop_merges_in_topological_order_and_propagates_upstream`
  - `tests/test_runner.py::test_runner_design_interrupt_revise_retry_and_manual_edit_revalidation`
  - `tests/test_runner.py::test_runner_design_interrupt_skip_warns_dependents_and_abort_exits`
  - `tests/test_runner.py::test_runner_initial_design_failure_stays_at_interrupt_and_recovers`
  - `tests/test_runner.py::test_runner_quit_and_resume_with_worktree_self_healing`
  - `tests/test_runner.py::test_runner_crash_recovery_for_designing_design_approved_and_building`
  - `tests/test_cli.py::test_run_command_yes_and_empty_queue_return_exit_0`
  - `tests/test_cli.py::test_cli_run_quit_edit_and_resume_in_new_process`
  - `tests/test_cli.py::test_cli_design_interrupt_eof_pauses_and_abort_exits_2`
  - `tests/test_cli.py::test_cli_resume_error_paths_and_initial_design_failure`

</details>

## 交付文件

- 🟢 **Added**
  - `src/cw_loop/checkpoint.py`
  - `tests/test_checkpoint.py`
- 🟡 **Modified**
  - `src/cw_loop/agent.py`
  - `src/cw_loop/cli.py`
  - `src/cw_loop/git_ops.py`
  - `src/cw_loop/runner.py`
  - `tests/test_cli.py`
  - `tests/test_runner.py`

## 目标与范围

<details>
<summary>Unchanged from Approved Design</summary>

为 `cw-loop` 引入零依赖持久化状态机与设计阶段人工 **Interrupt**。每当一个 **Slice** 完成 **Rolling Design**（或设计失败）后，编排器将当前断点与设计快照持久化并暂停执行，向工程师展示待审阅的设计要点与 `design.md` 路径，等待明确决策（批准构建、附意见重设计、手工改稿后校验批准、重试、跳过、中止或干净退出）。工程师干净退出或进程意外中断后，可在任意新进程中通过 `cw-loop resume` 从上次断点无损恢复，已完成的 **Slice** 与已通过审批的设计绝不重复执行。

</details>

## 用法

<details>
<summary>Unchanged from Approved Design</summary>

```text
# 1. 启动 Run，在每个 Slice 设计完成后暂停等待人工审批，可干净退出 (exit code 0)
$ cw-loop run --repo /path/to/repo --yes --agent-cmd "claude -p"
...
Created Run Branch: cw-loop/run-20261229-083000-a1b2c3 (Run ID: 20261229-083000-a1b2c3)
[1/2] loop-03-design-interrupt-and-resume: design -> ready for review (attempt 1)

--- Design Interrupt: loop-03-design-interrupt-and-resume ---
Design file: /tmp/cw-loop-worktrees/20261229-083000-a1b2c3/loop-03-design-interrupt-and-resume/.cw/slices/loop-03-design-interrupt-and-resume/design.md
...
Decision [a] approve / [r <feedback>] revise / [t] retry / [s] skip / [x] abort / [q] quit & save: q
Run paused (20261229-083000-a1b2c3). Resume later with:
  cw-loop resume --repo /path/to/repo 20261229-083000-a1b2c3

# 2. 新进程恢复（省略 run_id 自动恢复最近挂起或异常中断的 Run）(exit code 0)
$ cw-loop resume --repo /path/to/repo
Resuming Run 20261229-083000-a1b2c3 on cw-loop/run-20261229-083000-a1b2c3 (0/2 completed)
...
Run completed: 2/2 slice(s) merged into cw-loop/run-20261229-083000-a1b2c3 (main branch untouched).
```

| 参数 | 作用 | 默认值 |
| --- | --- | --- |
| `resume [run_id]` | 新增子命令，恢复指定 `run_id` 的挂起或异常中断 **Run** | 省略 `run_id` 时自动选择最近一次 `paused` 或未持锁 `running` 状态的 **Run** |
| `--repo <path>` | 指定目标 Git 仓库路径（`plan`/`run`/`resume` 共用） | `.` |
| `--agent-cmd <command>` | 覆盖本次 `run` 或 `resume` 使用的无头 Coding Agent 命令 | `resume` 时依次回退 `CW_LOOP_AGENT_CMD` 与启动时持久化命令 |
| `--yes` / `-y` | 仅 `run` 可用；跳过启动前范围确认，**绝不**跳过设计审批 **Interrupt** | `false` |

</details>

## 核心业务逻辑

<details>
<summary>Unchanged from Approved Design</summary>

### 核心规则

- `[D1]` 设计审批硬门禁：`--yes` 仅跳过启动前范围确认，绝不跳过设计审批。
- `[D2]` 手工改稿重验：批准前重新执行 `verify_design_artifacts` 并刷新 `design_snapshot`。
- `[D3]` 完整审批决策语义：`revise`/`retry`/`skip`/`abort`（退出 `2`）/`quit`（保留 worktree 退出 `0`）。
- `[D4]` 持久化状态机、单 Run 文件锁与无损恢复：覆盖 `paused` 与未持锁 `running` 崩溃断点。
- `[D5]` 持久化零污染与工作区自愈：存储于 `<git-common-dir>/cw-loop/`。

### 业务边界情况

- `[EC1]` `EOF`/`Ctrl-C` 等价于 `quit` 安全退出（退出码 `0`）。
- `[EC2]` 挂起 worktree 丢失后 `resume` 自动重建并从 `design_snapshot` 恢复。
- `[EC3]` 跳过上游 Slice 时输出下游依赖警告并继续推进队列。
- `[EC4]` 初次设计、`revise` 或 `retry` 失败统一停留设计 Interrupt 供恢复。
- `[EC5]` 恢复 `designing` / `design_approved` / `building` 崩溃断点且绝不重复已完成设计与审批。

</details>

## 前提与关键取舍

<details>
<summary>Unchanged from Approved Design</summary>

- `[T1]` `cw-loop resume` 不要求主工作区洁净，仅校验 Git 仓库与持久化 `Run Branch`。
- `[T2]` 同仓库允许多条历史/挂起 Run 共存，`cw-loop run` 总是创建新 `run_id` 与 `Run Branch`。
- `[T3]` 采用 Python 标准库 `sqlite3`（WAL）+ `fcntl.flock`，保持 `pyproject.toml` 零运行时依赖。
- `[T4]` 数据库 `<git-common-dir>/cw-loop/runs.sqlite3`（`schema_version = 1` 含 `design_snapshot`）与 `<run_id>.lock`。
- `[T5]` 修订反馈通过 `AgentInvocation.feedback`、`stdin` `Revision Feedback:` 段与 `CW_LOOP_FEEDBACK` 透传。

</details>

## 架构与数据

- **局部辅助新增**：`git_ops.py` 新增内部辅助函数 `prune_stale_worktree_state`；`runner.py` 与 `cli.py` 按职责拆分为显式单职责辅助函数，核心公开签名与已批准设计完全一致。

<details>
<summary>Unchanged from Approved Design</summary>

其余核心数据结构与公开函数签名（`RunStatus`、`SliceStatus`、`SliceState`、`RunState`、`CheckpointError`、`acquire_run_lock`、`create_run_checkpoint`、`load_run_checkpoint`、`save_slice_checkpoint`、`save_run_status`、`AgentInvocation`、`extract_design_summary`、`resolve_git_common_dir`、`DesignDecisionAction`、`DesignInterruptContext`、`DesignDecision`、`RunResult`、`run_serial_loop`、`resume_run`）与已批准设计一致。

</details>
