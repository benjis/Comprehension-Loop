# 02: 单 Slice 隔离执行与早合入闭环

- **Approved Design**: `revision 1`
- **Source Commit**: `301931cbbebde4d14aecff8d1126472952ed9503`

## 结构偏差

| 状态 | 位置 | 偏差说明 |
| --- | --- | --- |
| 🟡 微调 | `src/cw_loop/runner.py#run_serial_loop` | 新增可选回调参数 `on_event: Callable[[str], None] | None = None`，用于在 CLI 中实时输出 `Created Run Branch` 与每个 Slice 的阶段结果。 |
| 🟡 微调 | `src/cw_loop/cli.py#run_interactive_confirmation` | 返回类型调整为 `RunScope | None`（取消/EOF 返回 `None`，确认或交互跳过后队列为空返回更新后的 `RunScope`），避免空队列或已跳过 Slice 误建 Run Branch。 |
| 🟡 拆分 | `git_ops.py` / `agent.py` / `runner.py` | 按外部 I/O 与校验职责拆分内部具名辅助函数（如 `stage_and_commit_if_needed`、`verify_artifacts_in_commit_tree`、`verify_fast_forward_ancestry`、`update_run_branch_atomically`、`tokenize_agent_command`、`verify_slice_completed_in_state`、`build_required_artifact_paths`），未改变任何公共业务契约。 |

## 验证与覆盖

*三重验证（Triple Verification）：确定性图审计 + 自动化测试证据 + 独立 Verifier 语义复核*

### 确定性图审计（Deterministic Graph Audit）

| 检查项 | 状态 | 说明 |
| --- | --- | --- |
| 测试覆盖缺口 | ✅ 全部覆盖 | 0 个需求缺验收测试，0 个边界缺测试 |
| 未关联设计的代码 | ⚠️ 发现 1 处 | 请确认是否存在超出设计范围的改动（详见下表） |
| 实现期设计调整 | ✅ 无 | 未在实现期新增设计微调 |

#### 重点审阅代码

> 以下代码被多条设计规则共同依赖，改一处影响面最大，建议优先审阅。

| 符号与位置 | 影响范围 |
| --- | --- |
| `src/cw_loop/runner.py#run_serial_loop` (`src/cw_loop/runner.py#run_serial_loop`) | 3 条设计 / 4 项需求 |
| `src/cw_loop/cli.py#main` (`src/cw_loop/cli.py#main`) | 3 条设计 / 3 项需求 |
| `src/cw_loop/git_ops.py#create_slice_worktree` (`src/cw_loop/git_ops.py#create_slice_worktree`) | 2 条设计 / 2 项需求 |

#### 未关联设计的代码

> 以下代码没有任何设计规则指向，请确认是否属于范围蔓延或遗漏映射。

| 符号与位置 | 说明 |
| --- | --- |
| `src/cw_loop/cli.py#build_argument_parser` (`src/cw_loop/cli.py#build_argument_parser`) | 未关联任何设计规则 |

Coverage: `TOTAL 78%` branch+statement coverage (`__init__.py` `100%`, `runner.py` `95%`, `agent.py` `92%`, `scope.py` `92%`, `git_ops.py` `80%`, `cli.py` `30%` — CLI invoked via subprocess in `tests/test_cli.py`).

### 核心规则验证（自动化测试证据）

| 状态 | 规则/边界 | 测试文件 | 对应测试场景 |
| --- | --- | --- | --- |
| ✅ Pass | `[D1]` 主分支与主工作区零污染 | `tests/test_runner.py` | 隔离工作区位于系统临时目录且不触碰 `main` 分支，原子快进仅移动 Run Branch |
| ✅ Pass | `[D2]` 拓扑串行与 Rolling Design 基线 | `tests/test_runner.py` | 按拓扑顺序执行多个 Slice，下游设计阶段可直接读取上游代码与 CW 产物 |
| ✅ Pass | `[D3]` 无头 Agent 契约与确定性产物门禁 | `tests/test_runner.py`, `tests/test_cli.py` | 校验命令行/环境变量解析、占位符、`stdin`/环境变量注入、退出码 `0` 与分阶段产物契约 |
| ✅ Pass | `[D4]` 早合入产物闭环与工作区必回收 | `tests/test_runner.py` | 对被 `.gitignore` 忽略的 4 项 CW 产物执行强制暂存与提交树校验，并在 `finally` 中回收临时工作区与父目录 |
| ✅ Pass | `[D5]` 失败即止与现场保全 | `tests/test_runner.py`, `tests/test_cli.py` | Agent 或产物失败时立即中止退出 `1`，保留已完成提交且绝不合入失败半成品 |

### 边界情况验证（自动化测试证据）

| 状态 | 规则/边界 | 测试文件 | 对应测试场景 |
| --- | --- | --- | --- |
| ✅ Pass | `[EC1]` 支持 Agent 自行提交或未提交改动 | `tests/test_runner.py` | 工作区脏时自动暂存提交；Agent 预提交且洁净时直接校验并合入 |
| ✅ Pass | `[EC2]` 空交付拦截 | `tests/test_runner.py` | 无新提交且无工作区变更时抛出 `EMPTY_SLICE_COMMIT` |
| ✅ Pass | `[EC3]` 取消/EOF/空队列不建分支 | `tests/test_cli.py` | 取消/EOF 退出 `2`、空队列免 `--agent-cmd` 退出 `0`，均不创建 Run Branch |
| ✅ Pass | `[EC4]` 第 k 个失败保留前 k-1 个成果 | `tests/test_runner.py`, `tests/test_cli.py` | 报告 Run Branch 名称与已合入数量，仅清理失败 Slice 临时工作区 |
| ✅ Pass | `[EC5]` 支持 Detached HEAD 仓库启动 | `tests/test_runner.py` | 从游离 `HEAD` 创建 Run Branch 执行且保持原 `HEAD` 不变 |

### 独立 Verifier 语义复核

- ✅ 已逐项核对 `R1..R4`、`D1..D5`、`EC1..EC5` 及 Agent Guardrails：无头 Agent 调用禁用 `shell=True` 且仅按退出码与确定性 CW 产物推进；隔离 worktree 位于系统临时目录且通过 `update-ref` 原子快进合入 Run Branch；`finally` 必清理临时 worktree 与临时分支，生产代码零追踪注释。
- ✅ 无作弊测试（无跳过、无弱化断言、无硬编码输出），变更严格限定在 6 个声明文件内，无越界修改、无单调用方过度抽象、无声明删除项。

<details>
<summary>Machine-Verified Evidence (Not Required for Human Review)</summary>

- Command: `.venv/bin/python -m pytest --cov=cw_loop --cov-branch --cov-report=term-missing -v`
- Result: `27 passed in 5.92s` (exit 0)
- Coverage summary: `src/cw_loop/__init__.py` 100%, `src/cw_loop/agent.py` 92%, `src/cw_loop/cli.py` 30%, `src/cw_loop/git_ops.py` 80%, `src/cw_loop/runner.py` 95%, `src/cw_loop/scope.py` 92%, `TOTAL` 78% (799 stmts, 160 miss, 276 branch, 46 partial)
- `check_blast_radius.mjs`: `added: ["src/cw_loop/agent.py", "src/cw_loop/git_ops.py", "src/cw_loop/runner.py", "tests/test_runner.py"]`, `modified: ["src/cw_loop/cli.py", "tests/test_cli.py"]`, `deleted: []`, `out_of_bounds: []` (exit 0)
- `tests/test_runner.py`:
  - `test_resolve_agent_command_cli_env_and_validation`
  - `test_run_headless_agent_passes_env_stdin_placeholders_and_handles_errors`
  - `test_verify_design_and_build_artifacts_enforce_contracts`
  - `test_git_ops_worktree_outside_dot_git_and_force_stages_ignored_cw`
  - `test_git_ops_rejects_empty_slice_commit_and_missing_committed_artifacts`
  - `test_git_ops_supports_agent_pre_committed_slice_and_detects_moved_run_branch`
  - `test_run_serial_loop_merges_in_topological_order_and_propagates_upstream`
  - `test_run_serial_loop_preserves_prior_merges_on_failure_and_supports_detached_head`
- `tests/test_cli.py`:
  - `test_run_command_interactive_skip_and_confirm`
  - `test_run_command_cancel_and_eof_return_exit_2`
  - `test_run_command_yes_and_empty_queue_return_exit_0`
  - `test_run_command_missing_agent_and_artifact_failure`

</details>

## 交付文件

- 🟢 **Added**
  - `src/cw_loop/agent.py`
  - `src/cw_loop/git_ops.py`
  - `src/cw_loop/runner.py`
  - `tests/test_runner.py`
- 🟡 **Modified**
  - `src/cw_loop/cli.py`
  - `tests/test_cli.py`

## 目标与范围

<details>
<summary>Unchanged from Approved Design</summary>

在工程师通过 `cw-loop run` 确认待执行范围后，编排器为本次 **Run** 创建独立的 **Run Branch**，按拓扑顺序逐个推进就绪的 **Slice**，且全程绝不修改仓库主分支与主工作区。每个 **Slice** 仅在其全部上游依赖满足后，才基于最新 **Run Branch** 拉起独立临时工作区，调用工程师配置的本地无头 Coding Agent 依次完成 **Rolling Design** 与构建，并在确定性产物校验通过后将代码与 CW 上下文产物早合入 **Run Branch**、回收临时工作区。

</details>

## 用法

<details>
<summary>Unchanged from Approved Design</summary>

```text
# 1. Happy path: confirm scope and run queued slices serially on an isolated Run Branch (exit code 0)
$ cw-loop run --repo /path/to/repo --yes --agent-cmd "claude -p"
...
Created Run Branch: cw-loop/run-20261229-061500-a1b2c3
[1/2] loop-02-serial-slice-runner: design -> ok | build -> ok | merged into cw-loop/run-20261229-061500-a1b2c3
[2/2] loop-03-design-interrupt: design -> ok | build -> ok | merged into cw-loop/run-20261229-061500-a1b2c3
Run completed: 2/2 slice(s) merged into cw-loop/run-20261229-061500-a1b2c3 (main branch untouched).

# 2. Using CW_LOOP_AGENT_CMD environment variable instead of --agent-cmd (exit code 0)
$ CW_LOOP_AGENT_CMD="python3 /path/to/stub_agent.py" cw-loop run --repo /path/to/repo --yes

# 3. Failure paths (exit code 1)
$ cw-loop run --repo /path/to/repo --yes
Error [MISSING_AGENT_CMD]: No headless agent command configured. Pass --agent-cmd or set CW_LOOP_AGENT_CMD.
```

| 参数 | 作用 | 默认值 |
| --- | --- | --- |
| `--repo <path>` | 指定目标 Git 仓库路径（沿用 Slice 01） | `.` |
| `--skip <slice-id>` | 手动跳过指定 **Slice**，可重复传入（沿用 Slice 01） | 空列表 |
| `--yes` / `-y` | 跳过交互确认提示，直接启动执行（沿用 Slice 01） | `false` |
| `--agent-cmd <command>` | 仅 `run` 子命令可用；配置本地无头 Coding Agent 启动命令（支持 `{phase}`、`{slice_id}`、`{worktree}` 可选占位符） | 读取 `CW_LOOP_AGENT_CMD` 环境变量；均未设置且存在待执行 **Slice** 时报错 |

</details>

## 核心业务逻辑

<details>
<summary>Unchanged from Approved Design</summary>

### 核心规则

| 编号 | 规则 | 核心要求 |
| --- | --- | --- |
| `[D1]` | 主分支与主工作区零污染 | 仅基于当前 `HEAD` 创建独立 **Run Branch**，所有操作在隔离临时工作区完成，无检出快进合入 **Run Branch**。 |
| `[D2]` | 拓扑串行与 Rolling Design 基线 | 待执行 **Slice** 按拓扑顺序串行推进；前置依赖全部满足后才从最新 **Run Branch** 拉起隔离工作区。 |
| `[D3]` | 无头 Agent 契约与确定性产物门禁 | 仅依据退出码 `0` 与确定性 CW 产物推进（`design` 后非空 `design.md`；`build` 后非空 `design.md` 与 `build-design.md`、合法 JSON 对象 `trace.json`、`state.json` 完成状态）。 |
| `[D4]` | 早合入产物闭环与工作区必回收 | 强制暂存 4 项必需 CW 产物并在快进前校验它们存在于目标提交树中；无论成败均回收临时工作区与分支。 |
| `[D5]` | 失败即止与现场保全 | 任一环节失败即中止退出 `1`，保留已合入成果且半成品不进 **Run Branch**。 |

### 业务边界情况

- `[EC1]` 同时支持 Agent 自行提交与未提交工作区变更。
- `[EC2]` 空交付抛出 `EMPTY_SLICE_COMMIT`。
- `[EC3]` 取消/EOF/空队列不创建 **Run Branch**。
- `[EC4]` 第 k 个失败时保留前 k-1 个已合入提交并清理失败工作区。
- `[EC5]` 支持 Detached HEAD 仓库启动。

</details>

## 前提与关键取舍

<details>
<summary>Unchanged from Approved Design</summary>

- `[T1]` Python 3.11+ 零第三方依赖；LangGraph 与人工 **Interrupt** 留待 `loop-03`。
- `[T2]` 纯 Python 非空与 JSON 结构校验，不跨进程调 Node.js 脚本。
- `[T3]` `design` 阶段仅要求 `design.md`，`build` 阶段要求全套 4 项产物。
- `[T4]` 自动提交依赖目标仓库 `.gitignore` 与本地 Git 提交环境。
- `[T5]` `--agent-cmd` / `CW_LOOP_AGENT_CMD` + `shlex.split`（禁用 `shell=True`）+ `CW_LOOP_*` 环境变量 + `stdin` 提示契约。
- `[T6]` `cw-loop/run-*` 分支命名、系统临时目录 `cw-loop-worktrees/<run-id>/<slice-id>`、`git update-ref` 原子快进。

</details>

## 架构与数据

- **局部签名调整**：`run_serial_loop(scope, agent_cmd, on_event=None)` 新增可选进度回调；`run_interactive_confirmation(initial_scope)` 返回 `RunScope | None`。

<details>
<summary>Unchanged from Approved Design</summary>

其余核心数据结构与公开函数签名（`SliceWorktree`、`GitOperationError`、`create_run_branch`、`create_slice_worktree`、`commit_and_merge_slice`、`cleanup_slice_worktree`、`AgentPhase`、`AgentInvocation`、`AgentContractError`、`resolve_agent_command`、`run_headless_agent`、`verify_design_artifacts`、`verify_build_artifacts`、`SliceExecutionRecord`、`RunResult`）与已批准设计一致。

</details>
