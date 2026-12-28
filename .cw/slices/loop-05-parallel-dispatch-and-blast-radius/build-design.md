# 05: 并发调度、Blast Radius 串行降级与日志隔离

- **Approved Design**: `revision 1`
- **Source Commit**: `1783da06cadf4a94f130aa16de93861851921a15`

## 结构偏差

| 状态 | 位置 | 偏差说明 |
| --- | --- | --- |
| 🟡 拆分 | `src/cw_loop/blast_radius.py` / `src/cw_loop/git_ops.py` / `src/cw_loop/agent.py` / `src/cw_loop/runner.py` | 按单职责拆分 plain helpers（`extract_blast_radius_section_lines`、`extract_candidate_path_tokens`、`normalize_blast_radius_path`、`is_valid_tracked_path`、`find_overlapping_paths`、`merge_advanced_run_branch_into_worktree`、`list_conflicted_files`、`abort_active_merge`、`resolve_state_json_conflict`、`read_json_object_from_commit`、`check_is_ancestor`、`append_agent_log_entry`、`PreparedBuildItem`、`execute_design_batch`、`execute_scheduled_build_waves`、`run_build_wave_workers`、`prepare_and_design_slice`、`ensure_awaiting_design_worktree`、`prepare_build_item`、`cleanup_all_active_worktrees`、`emit_blast_radius_conflict_notices`、`emit_event_locked`、`read_design_markdown_for_slice`、`resolve_effective_log_path`），零过度抽象与公共契约偏差。 |
| 🟡 命名 | `src/cw_loop/runner.py#ACTIVE_WORKTREE_STATUSES` | 原 `IN_PROGRESS_SLICE_STATUSES` 重命名为 `ACTIVE_WORKTREE_STATUSES`（状态集合不变），更准确表达多波次活跃工作区清理语义。 |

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
| `src/cw_loop/runner.py#execute_design_batch` (`src/cw_loop/runner.py#execute_design_batch`) | 3 条设计 / 2 项需求 |
| `src/cw_loop/runner.py#execute_run_state` (`src/cw_loop/runner.py#execute_run_state`) | 3 条设计 / 2 项需求 |
| `src/cw_loop/blast_radius.py#partition_build_waves` (`src/cw_loop/blast_radius.py#partition_build_waves`) | 2 条设计 / 2 项需求 |

Coverage: `TOTAL 82%` branch+statement coverage (`__init__.py` `100%`, `checkpoint.py` `96%`, `blast_radius.py` `95%`, `agent.py` `93%`, `runner.py` `93%`, `scope.py` `92%`, `git_ops.py` `78%`, `cli.py` `19%` — CLI invoked via subprocess in `tests/test_cli.py`).

### 核心规则验证（自动化测试证据）

| 状态 | 规则/边界 | 测试文件 | 对应测试场景 |
| --- | --- | --- | --- |
| ✅ Pass | `[D1]` 就绪批次并行设计 | `tests/test_runner.py` | 双无依赖 Slice 通过跨进程屏障验证在各自工作区真实并行完成 Rolling Design |
| ✅ Pass | `[D2]` 批次定格后有序交互 | `tests/test_runner.py` | 并行设计批次与构建波次全部结束后，按 `order_index` 依次弹出 Interrupt，期间无后台刷屏 |
| ✅ Pass | `[D3]` Blast Radius 冲突判定与波次降级 | `tests/test_blast_radius.py`, `tests/test_runner.py` | 验证中英文影响范围解析、说明分隔符左侧提取、单行多路径、目录父子包含与重叠降级告警 |
| ✅ Pass | `[D4]` 早合入基线继承与安全合并 | `tests/test_runner.py` | 验证降级波次基于最新 Run Branch 重建洁净工作区、`state.json` 确定性合并与真实代码冲突 `merge --abort` 回退（断言 `MERGE_HEAD` 清除与无未合并文件） |
| ✅ Pass | `[D5]` 独立日志落盘与终端降噪 | `tests/test_runner.py`, `tests/test_cli.py` | 验证 `stdout`/`stderr`/`OSError` 追加写入专属日志且主终端无原始子进程输出混杂 |

### 边界情况验证（自动化测试证据）

| 状态 | 规则/边界 | 测试文件 | 对应测试场景 |
| --- | --- | --- | --- |
| ✅ Pass | `[EC1]` 并发批次单 Slice 设计失败 | `tests/test_runner.py` | 等待整批完成后按序进入 Design Interrupt，失败 Slice 带错误信息等待重试，成功 Slice 正常审批 |
| ✅ Pass | `[EC2]` 三 Slice 仅两两重叠 | `tests/test_blast_radius.py`, `tests/test_runner.py` | 贪心分波将 `A` 与 `C` 排入第 1 波并行构建，`B` 降级至第 2 波并看到 `A` 合入代码 |
| ✅ Pass | `[EC3]` 缺失或空 Blast Radius | `tests/test_blast_radius.py`, `tests/test_runner.py` | 保守判定为未知边界，自动降级为独占波次串行构建并输出降级提示 |
| ✅ Pass | `[EC4]` 并发构建波次部分失败与短路退出 | `tests/test_runner.py` | 整波定格后 `A` 保持完成、`B` 触发构建失败 Interrupt；`defer` 放行后续，`abort` 短路剩余波次并清理全部活跃工作区 |
| ✅ Pass | `[EC5]` 批量审批中途 `quit` / `abort` | `tests/test_runner.py` | `quit` 保留已批准与未审批工作区，`resume` 仅补审未审批 Slice；`abort` 清理本批次全部活跃工作区 |

### 独立 Verifier 语义复核

- ✅ 全部需求（`R1..R4`）、核心规则（`[D1]..[D5]`）、边界情况（`[EC1]..[EC5]`）、关键取舍（`[T1]..[T6]`）与 Agent Guardrails 均已通过第 2 轮独立复核；第 1 轮指出的 `MERGE_HEAD` 断言缺陷已修复为真实 Git 状态校验，无测试作弊或越界改动。
- ✅ 旧版 `run_serial_loop` 与 `select_next_slice` 已从 `src/cw_loop/runner.py` 彻底移除，`pyproject.toml` 保持零运行时依赖，无生产追溯注释与单调用方过度抽象。

<details>
<summary>Machine-Verified Evidence (Not Required for Human Review)</summary>

- Command: `.venv/bin/python -m pytest --cov=cw_loop --cov-branch --cov-report=term-missing -v`
- Result: `59 passed in 31.79s` (exit 0)
- Coverage summary: `src/cw_loop/__init__.py` 100%, `src/cw_loop/checkpoint.py` 96%, `src/cw_loop/blast_radius.py` 95%, `src/cw_loop/agent.py` 93%, `src/cw_loop/runner.py` 93%, `src/cw_loop/scope.py` 92%, `src/cw_loop/git_ops.py` 78%, `src/cw_loop/cli.py` 19%, `TOTAL` 82% (2066 stmts, 324 miss, 734 branch, 92 partial)
- `check_blast_radius.mjs`: `added: ["src/cw_loop/blast_radius.py", "tests/test_blast_radius.py"]`, `modified: ["src/cw_loop/agent.py", "src/cw_loop/checkpoint.py", "src/cw_loop/cli.py", "src/cw_loop/git_ops.py", "src/cw_loop/runner.py", "tests/test_checkpoint.py", "tests/test_cli.py", "tests/test_runner.py"]`, `deleted: []`, `out_of_bounds: []` (exit 0)
- Key tests:
  - `tests/test_blast_radius.py::test_parse_blast_radius_chinese_and_english_sections_with_description_separators`
  - `tests/test_blast_radius.py::test_parse_blast_radius_returns_none_when_missing_or_empty`
  - `tests/test_blast_radius.py::test_parse_blast_radius_filters_slices_prefix_without_slice_id`
  - `tests/test_blast_radius.py::test_partition_build_waves_greedy_and_overlap_detection`
  - `tests/test_blast_radius.py::test_partition_build_waves_detects_directory_containment`
  - `tests/test_blast_radius.py::test_partition_build_waves_treats_unknown_blast_radius_as_solo_wave`
  - `tests/test_checkpoint.py::test_checkpoint_create_load_update_and_git_clean`
  - `tests/test_checkpoint.py::test_checkpoint_migrates_legacy_db_missing_build_attempts_column`
  - `tests/test_runner.py::test_agent_log_file_appends_stdout_stderr_and_oserror`
  - `tests/test_runner.py::test_git_ops_concurrent_merge_resolves_state_json_and_aborts_code_conflict`
  - `tests/test_runner.py::test_runner_parallel_design_and_disjoint_build_overlap_with_isolated_logs`
  - `tests/test_runner.py::test_runner_blast_radius_overlap_and_unknown_downgrade_to_serial_waves`
  - `tests/test_runner.py::test_runner_parallel_design_failure_and_batch_quit_abort_resume`
  - `tests/test_runner.py::test_runner_parallel_build_wave_partial_failure_defer_and_abort_cleanup`
  - `tests/test_runner.py::test_runner_resume_multiple_design_approved_and_building_slices`
  - `tests/test_cli.py::test_cli_parallel_dispatch_log_isolation_and_overlap_notice`
  - `tests/test_cli.py::test_cli_build_retry_defer_eof_and_resume_unblock`

</details>

## 交付文件

- 🟢 **Added**
  - `src/cw_loop/blast_radius.py`
  - `tests/test_blast_radius.py`
- 🟡 **Modified**
  - `src/cw_loop/agent.py`
  - `src/cw_loop/checkpoint.py`
  - `src/cw_loop/cli.py`
  - `src/cw_loop/git_ops.py`
  - `src/cw_loop/runner.py`
  - `tests/test_checkpoint.py`
  - `tests/test_cli.py`
  - `tests/test_runner.py`

## 目标与范围

<details>
<summary>Unchanged from Approved Design</summary>

为 `cw-loop` 引入面向无依赖就绪 **Slice** 的多工作区并发调度、基于 **Blast Radius** 的自动串行降级以及按 **Slice** 隔离的过程日志落盘。当多个 **Slice** 同时就绪时，编排器在各自隔离工作区中并行执行 **Rolling Design**，待整批并发活动完全定格后再按确定性顺序逐一弹出设计 **Interrupt**；审批通过后自动比对各 **Slice** 声明的 **Blast Radius**，无文件交集则并行构建并合入 **Run Branch**，存在交集则自动拆波降级为串行构建与早合入，同时将每个 **Slice** 的子进程原始输出独立落盘以防冲乱主终端。

</details>

## 用法

<details>
<summary>Unchanged from Approved Design</summary>

本切片不新增 CLI 子命令或命令行参数，沿用现有 `cw-loop run` 与 `cw-loop resume`。主终端输出 `Dispatching parallel design batch`、`Log file:`、`Blast Radius overlap detected:` 与 `Dispatching parallel build wave` 等单行状态提示，并隔离保存各 **Slice** 原始子进程输出至 `.git/cw-loop/logs/<run_id>/<slice_id>.log`。

</details>

## 核心业务逻辑

<details>
<summary>Unchanged from Approved Design</summary>

### 核心规则

- `[D1]` 就绪批次并行设计：每轮收集所有依赖满足的 `pending`（及崩溃恢复中 `designing`）Slice 并行执行 Rolling Design（上限 4 路）。
- `[D2]` 批次定格后有序交互：整批设计或整波构建全部结束后再按 `order_index` 顺序弹出待处理 Interrupt。
- `[D3]` Blast Radius 冲突判定与波次降级：解析 `design.md` 中说明分隔符前的路径并按 `order_index` 贪心分波，重叠或未知边界降级至后续波次串行构建。
- `[D4]` 早合入基线继承与安全合并：后续波次基于最新 Run Branch 重建洁净工作区并恢复设计快照；仅 `.cw/state.json` 冲突时执行确定性 JSON 合并，真实代码冲突回退并报 `MERGE_FAILED`。
- `[D5]` 独立日志落盘与终端降噪：每次 Agent 调用的原始 `stdout`/`stderr` 追加写入专属日志文件，不透传主终端。

### 业务边界情况

- `[EC1]` 并发批次单 Slice 设计失败时整批定格后按序弹出 Interrupt。
- `[EC2]` 三 Slice 仅 `A`/`B` 重叠时 `A`/`C` 第 1 波并行、`B` 第 2 波串行。
- `[EC3]` 缺失或空 Blast Radius 视为未知边界，降级为独占波次串行构建。
- `[EC4]` 并发构建波次部分失败后 `defer` 放行后续，`quit`/`abort` 立即短路剩余波次且 `abort` 清理全部活跃工作区。
- `[EC5]` 批量审批中途 `quit` 保留已批准与未审批工作区，`abort` 统一清理本批次全部活跃工作区并退出码 `2`。

</details>

## 前提与关键取舍

<details>
<summary>Unchanged from Approved Design</summary>

- `[T1]` 内置并发上限 `MAX_PARALLEL_WORKERS = 4`，不新增投机性 `--max-workers` 参数。
- `[T2]` 批次级同步边界，防止后台输出干扰审批并支持同批 Blast Radius 全局比对。
- `[T3]` 重叠降级波次直接沿用已审批 `design.md` 在最新基线上构建，不重跑 Rolling Design。
- `[T4]` 使用 Python 标准库 `ThreadPoolExecutor` + `threading.Lock`，保持 `pyproject.toml` 零运行时依赖。
- `[T5]` 日志存储于 `<git-common-dir>/cw-loop/logs/<run_id>/<slice_id>.log`，`slice_states` 幂等新增 `log_path TEXT`。
- `[T6]` 仅 `.cw/state.json` 冲突时由 `git_ops.py` 确定性合并 `slices.<slice_id>`，真实代码冲突回退并升级 `MERGE_FAILED`。

</details>

## 架构与数据

- **局部辅助与常量**：`blast_radius.py` 拆分为 `extract_blast_radius_section_lines`、`extract_candidate_path_tokens`、`normalize_blast_radius_path`、`is_valid_tracked_path`、`find_overlapping_paths`；`git_ops.py` 拆分为 `merge_advanced_run_branch_into_worktree`、`list_conflicted_files`、`abort_active_merge`、`resolve_state_json_conflict`、`read_json_object_from_commit`、`check_is_ancestor`；`agent.py` 新增 `append_agent_log_entry`；`runner.py` 以 `ACTIVE_WORKTREE_STATUSES`、`PreparedBuildItem` 及批次/波次辅助函数取代旧版 `run_serial_loop` 与 `select_next_slice`。

<details>
<summary>Unchanged from Approved Design</summary>

核心公开数据结构与签名（`BlastRadiusConflict`、`BuildSchedule`、`parse_blast_radius(design_markdown, slice_id=None)`、`partition_build_waves`、`SliceState.log_path`、`resolve_slice_log_path`、`AgentInvocation.log_path`、`commit_and_merge_slice`、`run_loop`）与已批准设计一致。

</details>
