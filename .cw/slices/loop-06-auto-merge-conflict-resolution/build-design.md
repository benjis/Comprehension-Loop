# 06: 编排器驱动的自动合并冲突解决与重验

- **Approved Design**: `revision 1`
- **Source Commit**: `43eef90f575123862bb3c9239daa31ea5566a2c8`

## 结构偏差

| 位置 | 偏差说明 | 影响与理由 |
| --- | --- | --- |
| `tests/test_cli.py` | 经 `check_blast_radius.mjs` 检出为 Blast Radius 范围外修改（唯一 `out_of_bounds` 文件） | 仅新增端到端 CLI 验收测试 `test_cli_auto_merge_conflict_resolution_and_failure_escalation`，覆盖全局测试接缝与双层 TDD 中 `cw-loop run` 自动解冲突、`conflict_merged` SQLite 持久化及 `MERGE_REVERIFY_FAILED` 回退升级路径，无生产代码越界。 |
| `src/cw_loop/git_ops.py#merge_advanced_run_branch_into_worktree` | 当 `on_conflict_resolve is None` 时保留原有中止合并并抛出 `GitOperationError("MERGE_FAILED", ...)` 分支 | 保障未传入回调的底层单元测试调用方维持安全中止语义，不影响 `runner.py` 始终传入回调的生产主路径。 |

## 验证与覆盖

采用三重验证（Trace 审计 + 自动化测试与分支覆盖 + 独立 Verifier 语义复核）。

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
| `src/cw_loop/runner.py#execute_build_with_retry` (`src/cw_loop/runner.py#execute_build_with_retry`) | 6 条设计 / 4 项需求 |
| `src/cw_loop/git_ops.py#merge_advanced_run_branch_into_worktree` (`src/cw_loop/git_ops.py#merge_advanced_run_branch_into_worktree`) | 3 条设计 / 2 项需求 |
| `src/cw_loop/git_ops.py#rollback_failed_merge` (`src/cw_loop/git_ops.py#rollback_failed_merge`) | 2 条设计 / 2 项需求 |

**分支覆盖率摘要**（`pytest --cov=cw_loop --cov-branch --cov-report=term-missing -v`）：**67 passed in 48.64s**（及 CLI 验收测试补强 SQLite 断言后复跑 `tests/test_cli.py -k test_cli_auto_merge_conflict_resolution_and_failure_escalation` 1 passed），总计 **83%**（2432 stmts, 366 miss, 894 branch, 128 partial）。
- `src/cw_loop/__init__.py`: 100%（0 miss）
- `src/cw_loop/agent.py`: 90%（365 stmts, 27 miss, 140 branch, 25 partial）
- `src/cw_loop/blast_radius.py`: 95%（140 stmts, 5 miss, 76 branch, 6 partial）
- `src/cw_loop/checkpoint.py`: 96%（218 stmts, 7 miss, 36 branch, 3 partial）
- `src/cw_loop/cli.py`: 19%（259 stmts, 203 miss — subprocess 端到端测试）
- `src/cw_loop/git_ops.py`: 81%（437 stmts, 69 miss, 172 branch, 47 partial）
- `src/cw_loop/runner.py`: 93%（702 stmts, 37 miss, 234 branch, 20 partial）
- `src/cw_loop/scope.py`: 92%（309 stmts, 18 miss, 140 branch, 19 partial）

### 核心规则验证（自动化测试证据）

| 状态 | 规则/边界 | 测试文件 | 对应测试场景 |
| --- | --- | --- | --- |
| ✅ | `[D1]` 真实代码冲突触发与上下文汇总 | `tests/test_runner.py` | 并发两路修改同一文件触发真实冲突，汇总双方设计与竣工文档并调用 `phase=merge_conflict` |
| ✅ | `[D2]` 强制重验门禁（先定格提交，再跑测试与产物校验） | `tests/test_runner.py` | 扫冲突标记、先定格提交再重跑测试与产物校验（不误提测试临时文件）并保序去重执行上游测试 |
| ✅ | `[D3]` 失败洁净回退与单次升级 | `tests/test_runner.py` | 残留标记、偷跑 abort、重验失败等场景均回退并跳过自动重试直接升级 Interrupt |
| ✅ | `[D4]` 冲突合并事实持久化 | `tests/test_runner.py`, `tests/test_checkpoint.py` | 仅真实代码冲突自动解决置 `conflict_merged=1`，纯 `state.json` 合并与旧库迁移保持 `0` |

### 边界情况验证（自动化测试证据）

| 状态 | 规则/边界 | 测试文件 | 对应测试场景 |
| --- | --- | --- | --- |
| ✅ | `[EC1]` 代码文件与 `.cw/state.json` 同时冲突 | `tests/test_runner.py` | 预合并并暂存 `state.json`，仅代码路径交由 Agent，重验确认双方记录完好保留 |
| ✅ | `[EC2]` 缺失或为空的 `build.test_commands` 默认拒绝 | `tests/test_runner.py`, `tests/test_cli.py` | 缺失或空列表均 fail-closed 抛出 `MERGE_REVERIFY_FAILED` 并回退升级 |
| ✅ | `[EC3]` Agent 自提交、脏改动遗留或违规 `git merge --abort` | `tests/test_runner.py` | 洁净自提交被接受；留脏改动或违规 abort 均 `git reset --hard` 回退 |
| ✅ | `[EC4]` 冲突升级 **Interrupt** 后选择 `retry`（`t`） | `tests/test_runner.py` | 基于最新 `Run Branch` 重建洁净工作区并附带失败摘要重建成功 |
| ✅ | `[EC5]` 独立 `merge_lock` 串行化并发合入与解冲突 | `tests/test_runner.py`, `tests/test_cli.py` | 并发波次合入与解冲突受 `merge_lock` 保护，无竞争或死锁 |

### 独立 Verifier 语义复核

- ✅ 无测试作弊与零追踪注释：新增与适配测试均基于真实 Git 仓库、子进程 CLI 与 SQLite 检查点验证，无削弱断言、跳过或过度 mock；全部生产文件 diff 中零 `# [R1]` 类追踪注释。
- ✅ `Prune / Retire` 已完成：`merge_advanced_run_branch_into_worktree` 中遇代码冲突无条件直接中止报错的旧分支已由自动解冲突、定格提交校验、强制重验与失败回退事务取代（仅 `on_conflict_resolve is None` 保留安全中止）。
- ✅ 并发锁与死锁防护确认：`execute_build_with_retry` 通过独立 `merge_lock` 串行化“合并 → 解冲突 → 重验 → 原子推进 `Run Branch`”，全程不持有 `git_lock`（慢速 Agent 与重验测试不阻塞其他工作区清理），且保留 `update_run_branch_atomically` CAS 校验兜底。

<details>
<summary>Machine-Verified Evidence (Not Required for Human Review)</summary>

- Full suite command: `.venv/bin/python -m pytest --cov=cw_loop --cov-branch --cov-report=term-missing -v`
- Result: exit code `0`, `67 passed in 48.64s`, total coverage `83%` (2432 stmts, 366 miss, 894 branch, 128 partial)
- Follow-up acceptance test command (after adding `conflict_merged` SQLite assertion in `tests/test_cli.py`): `.venv/bin/python -m pytest tests/test_cli.py -k test_cli_auto_merge_conflict_resolution_and_failure_escalation -v` -> `1 passed in 3.36s`
- Key test files & verbatim case names:
  - `tests/test_cli.py`:
    - `test_cli_auto_merge_conflict_resolution_and_failure_escalation`
  - `tests/test_checkpoint.py`:
    - `test_checkpoint_create_load_update_and_git_clean`
    - `test_checkpoint_migrates_legacy_db_missing_build_attempts_column`
  - `tests/test_runner.py`:
    - `test_verify_no_conflict_markers_checks_text_files_and_skips_deleted_or_binary`
    - `test_collect_reverification_test_commands_dedups_and_fails_closed`
    - `test_run_slice_verification_tests_logs_output_and_raises_on_failure`
    - `test_git_ops_code_conflict_resolution_premerges_state_and_commits_before_reverify`
    - `test_git_ops_code_conflict_edge_cases_and_clean_rollback`
    - `test_runner_auto_resolves_real_merge_conflict_runs_both_tests_and_persists_flag`
    - `test_runner_conflict_failure_rolls_back_escalates_without_autoretry_and_retry_succeeds`
    - `test_git_ops_concurrent_merge_resolves_state_json_and_aborts_code_conflict`

</details>

## 交付文件

- 🟡 **修改**
  - `src/cw_loop/agent.py`
  - `src/cw_loop/checkpoint.py`
  - `src/cw_loop/git_ops.py`
  - `src/cw_loop/runner.py`
  - `tests/test_checkpoint.py`
  - `tests/test_cli.py`
  - `tests/test_runner.py`

## 目标与范围

<details>
<summary>Unchanged from Approved Design</summary>

当已构建完成的 **Slice** 尝试早合入已前进的 **Run Branch** 并发生真实代码合并冲突时，编排器不再直接中止合并并把底层冲突抛给人类，而是在该 **Slice** 的隔离工作区中汇总冲突双方的设计与竣工上下文，驱动无头 Coding Agent 自动解决冲突。冲突解决后，编排器强制重新运行该 **Slice** 声明的测试与确定性产物校验，全部通过才提交合并并推进 **Run Branch**，同时记录该 **Slice** 经历过自动冲突合并供后续 **Run Summary** 标出；若自动解冲突或重验任一环节失败，则干净回退合并现场（确保 **Run Branch** 保持洁净）并升级为人工 **Interrupt**。

- **R1**: 当已完成的 **Slice** 合入 **Run Branch** 发生真实代码冲突时，编排器汇总冲突双方的设计与竣工上下文，在隔离工作区中驱动无头 Coding Agent 自动完成冲突合并（User Story #14）。
- **R2**: 冲突解决后，编排器强制检查无残留冲突标记，并重新运行该 **Slice** 的测试与确定性 CW 产物校验；仅当全部验证通过时才将合并结果提交并推进 **Run Branch**（User Story #14）。
- **R3**: 若自动解冲突失败或强制重验未通过，编排器干净回退本次合并操作（不留下半成品冲突状态到 **Run Branch**），并触发人工 **Interrupt** 交由工程师决策（User Story #14）。
- **R4**: 编排器在检查点中持久化记录经历过自动代码冲突合并的 **Slice** 标记，供后续 `loop-07` 生成 **Run Summary** 时准确高亮（User Story #16 衔接契约）。

</details>

## 用法

<details>
<summary>Unchanged from Approved Design</summary>

本切片不新增 CLI 子命令或命令行参数，沿用现有 `cw-loop run` 与 `cw-loop resume`。

```text
# 场景 1：并发构建合入 Run Branch 发生真实代码冲突 -> Agent 自动解冲突 -> 强制重跑测试与校验通过 -> 合入 Run Branch (exit code 0)
$ cw-loop run --repo /path/to/repo --yes --agent-cmd "claude -p"
...
Dispatching parallel build wave (2 slices): slice-a, slice-b
[1/2] slice-a: design -> approved | build -> ok (attempt 1) | merged into cw-loop/run-20261229-110000-a1b2c3
[2/2] slice-b: merge conflict detected (src/shared.py) -> resolving with agent...
[2/2] slice-b: conflict resolved & re-verified -> merged into cw-loop/run-20261229-110000-a1b2c3
Run completed: 2/2 slice(s) merged into cw-loop/run-20261229-110000-a1b2c3 (main branch untouched).

# 场景 2：自动解冲突失败或重跑测试未通过 -> 干净回退合并 -> 触发人工 Interrupt 升级处理
[2/2] slice-b: merge conflict detected (src/shared.py) -> resolving with agent...
[2/2] slice-b: merge conflict resolution failed ([MERGE_REVERIFY_FAILED] Test command failed...) -> rolled back merge

--- Build Failure Interrupt: slice-b ---
Log file: /path/to/repo/.git/cw-loop/logs/20261229-110000-a1b2c3/slice-b.log
Attempts: 1
Failure summary: [MERGE_REVERIFY_FAILED] Re-verification test command failed for slice 'slice-b' after conflict resolution (exit code 1): ...
Blocked downstream slices: slice-c
Decision [t] retry / [s] skip / [d] defer (continue independent slices) / [x] abort / [q] quit & save:
```

</details>

## 核心业务逻辑

<details>
<summary>Unchanged from Approved Design</summary>

> 注意：以下是不可违背的自动解冲突、强制重验与回退规则——若有任何不认同，请在此直接指出。

### 核心规则

| 编号 | 规则 | 核心要求 |
| --- | --- | --- |
| `[D1]` | 真实代码冲突触发与上下文汇总 | 当 **Slice** 合入已前进的 **Run Branch** 发生包含代码文件的合并冲突时，编排器先对同时冲突的 `.cw/state.json` 做确定性预合并（暂不提交），再收集当前 **Slice** 与 `base_commit..current_run_head` 区间内触及冲突文件的上游 **Slice** 的 `design.md` 和 `build-design.md`，以 `phase=merge_conflict` 调用无头 Coding Agent 解决冲突，所有子进程输出写入该 **Slice** 独立日志。 |
| `[D2]` | 强制重验门禁（先定格提交，再跑测试与产物校验） | Agent 退出后，编排器在隔离工作区按严格顺序执行：(1) 扫描曾冲突文件确保无残留冲突标记；(2) **先在隔离工作区定格合并提交**（若 `MERGE_HEAD` 仍在则 `git add -A`、校验 `--diff-filter=U` 为空后 `git commit --no-edit`；若 Agent 已自提交则校验工作区完全洁净），并校验该提交同时继承当前 **Slice** 与 `current_run_head` 双祖先（防止偷跑 `git merge --abort`）；(3) 针对该定格提交重验确定性 CW 产物且 `.cw/state.json` 未丢失 **Run Branch** 上已有 **Slice** 记录；(4) 从合并前提交读取当前 **Slice** 的 `build.test_commands`（缺失或为空按失败拦截），并合并冲突上游 **Slice** 在 `current_run_head` 中声明的 `build.test_commands`（保序去重），全部顺序重跑通过后才原子推进 **Run Branch**。 |
| `[D3]` | 失败洁净回退与单次升级 | 自动解冲突与重验每个合并冲突仅自动尝试一次；任一环节失败时，编排器立即在隔离工作区回退合并状态、保持 **Run Branch** 引用纹丝不动、清理临时工作区，并不消耗构建自动重试，直接标记该 **Slice** 为 `failed` 触发人工 **Interrupt**（同波其他独立 **Slice** 不受阻断）。 |
| `[D4]` | 冲突合并事实持久化 | 仅当真实代码冲突经由无头 Agent 自动解决并全部重验通过后，编排器才在检查点中将该 **Slice** 的 `conflict_merged` 标记置为 `true`；纯 `.cw/state.json` 确定性合并或无冲突合入不置位。 |

### 业务边界情况

| 场景 / 条件 | 预期行为 |
| --- | --- |
| `[EC1]` 代码文件与 `.cw/state.json` 在同一次合并中同时冲突 | 编排器先确定性合并并暂存 `.cw/state.json`，仅将代码冲突文件清单交给 Agent；重验后确认 `.cw/state.json` 同时保留当前与上游 **Slice** 条目，防止 Agent 误覆盖其他 **Slice** 状态。 |
| `[EC2]` 冲突解决期间，`.cw/state.json` 中缺失 `slices.<slice_id>.build.test_commands` 或为空列表 | 采取默认拒绝（fail-closed）策略：视为重验失败（`MERGE_REVERIFY_FAILED`），干净回退合并并升级人工 **Interrupt**，绝不跳过测试直接合入 **Run Branch**。 |
| `[EC3]` Agent 自行执行了 `git commit` 完成合并提交、提交后又在工作区遗留未提交改动，或违规执行了 `git merge --abort` 后返回退出码 `0` | 若 Agent 已自提交且工作区洁净（`git status --porcelain` 为空）、`HEAD` 同时包含当前 **Slice** 与 `current_run_head` 两个祖先、无冲突标记且全部重验通过，则直接接受该合并提交；若存在未提交脏改动或缺少 `current_run_head` 祖先，均判定失败并 `git reset --hard <slice_head_sha>` 回退升级。 |
| `[EC4]` 冲突升级到人工 **Interrupt** 后，工程师选择 `retry`（`t`） | 沿用现有重建逻辑：基于已包含冲突方最新代码的 **Run Branch** 重建洁净工作区并附带上次冲突失败摘要重新执行构建，避免再次撞上同一基线冲突。 |
| `[EC5]` 并行波次中两个 **Slice** 同时准备合入 **Run Branch**，其中一个进入耗时的 Agent 解冲突流程 | 通过独立合入串行锁保护“合并 → 解冲突 → 重验 → 推进 `Run Branch`”全过程，防止 `Run Branch` 在解冲突期间被另一并发 **Slice** 再次推进引发二次冲突，同时不阻塞其他工作区清理操作。 |

</details>

## 前提与关键取舍

<details>
<summary>Unchanged from Approved Design</summary>

> 注意：请先审阅以下默认前提与不可逆边界；若有异议，请在阅读架构章节前指出。

### 假设

| 假设（默认采用） | 备选方案 | 假设不成立的影响 |
| --- | --- | --- |
| `[T1]` 每次代码合并冲突仅自动驱动 Agent 尝试解决与重验 **1 次**，失败即回退并升级人工 **Interrupt**。 | 允许自动循环重试解冲突 2–3 次。 | 若 Agent 首次解冲突因轻微语法笔误导致测试失败，需要人类在 Interrupt 按 `t` 重试；但避免了冲突修复陷入反复试错的高额 token 消耗。 |
| `[T2]` 强制重验以当前 **Slice** 在 `slice_head_sha:.cw/state.json` 中声明的 `build.test_commands` 为必选基准（缺失即 fail-closed），并一并读取冲突上游 **Slice** 在 `current_run_head:.cw/state.json` 中声明的 `build.test_commands`（保序去重后顺序执行）；若上游未声明则仅跳过该上游列表而不阻断。 | 仅重跑当前 **Slice** 测试，或新增 `--test-cmd` 参数/自动猜测全仓测试命令。 | 同时覆盖当前 **Slice** 正确性与冲突上游 **Slice** 回归风险且不引入猜测逻辑；代价是若冲突涉及多个上游且测试耗时较长，合并重验时间会相应增加。 |
| `[T3]` 冲突升级沿用现有 `BuildInterruptContext` 与构建失败交互菜单（`retry`/`skip`/`defer`/`abort`/`quit`），通过错误码与失败摘要清晰区分冲突解决失败与普通构建失败。 | 新增独立的 `MergeInterruptContext` 与专属交互提示。 | 保持 CLI 与 `runner.py` 交互模型精简统一，无需为罕见路径引入额外回调契约；代价是暂不支持在 Interrupt 现场手动保留冲突工作区直接编辑。 |

### 不可逆取舍

| 决策项 | 选定方案 | 备选方案 | 理由与代价 |
| --- | --- | --- | --- |
| `[T4]` 无头 Agent 阶段枚举扩展 | 在 `AgentPhase` 中新增 `MERGE_CONFLICT = "merge_conflict"`，通过 `CW_LOOP_PHASE=merge_conflict`、`CW_LOOP_CONFLICT_FILES`、`CW_LOOP_INCOMING_SLICES` 环境变量及结构化 `stdin` 提示传入双方上下文。 | 复用 `AgentPhase.BUILD` 并仅靠 `CW_LOOP_FAILURE_SUMMARY` 塞入冲突信息。 | 外部自定义 Agent 命令（含 `{phase}` 占位符）可明确区分正常构建与解冲突阶段；代价是新增一个对外可见的 `phase` 取值契约，后续需保持兼容。 |
| `[T5]` SQLite 检查点扩展 `conflict_merged` 列 | 在 `slice_states` 表幂等新增 `conflict_merged INTEGER NOT NULL DEFAULT 0` 列（沿用 `schema_version = 1` 自动迁移模式）。 | 不落盘该标记，留待 `loop-07` 通过解析 Git 合并提交历史反推。 | `loop-07` 可零歧义区分“纯 `.cw/state.json` 合并”与“真实代码自动冲突合并”；代价是增加一个持久化字段并需长期维护列兼容。 |

</details>

## 架构与数据

<details>
<summary>Unchanged from Approved Design</summary>

```python
# --- src/cw_loop/git_ops.py (扩展合并事务与上下文读取) ---

@dataclass(frozen=True)
class IncomingSliceContext:
    slice_id: str
    design_markdown: str
    build_design_markdown: str


@dataclass(frozen=True)
class MergeConflictContext:
    slice_id: str
    run_branch: str
    worktree_path: Path
    base_commit: str
    current_run_head: str
    slice_head_sha: str
    conflicted_files: tuple[str, ...]
    incoming_slices: tuple[IncomingSliceContext, ...]


@dataclass(frozen=True)
class MergeOutcome:
    merged_commit: str
    conflict_merged: bool
    conflicted_files: tuple[str, ...] = ()


def commit_and_merge_slice(
    repo_root: Path,
    run_branch: str,
    worktree: SliceWorktree,
    required_artifact_paths: tuple[str, ...],
    on_conflict_resolve: Callable[[MergeConflictContext], None] | None = None,
    on_conflict_reverify: Callable[[MergeConflictContext, str], None] | None = None,
) -> MergeOutcome: ...


def verify_no_conflict_markers(worktree_path: Path, conflicted_files: tuple[str, ...]) -> None: ...


# --- src/cw_loop/agent.py (新增 MERGE_CONFLICT 阶段与重验测试执行) ---

class AgentPhase(str, Enum):
    DESIGN = "design"
    BUILD = "build"
    MERGE_CONFLICT = "merge_conflict"


def collect_reverification_test_commands(
    repo_root: Path,
    slice_head_sha: str,
    slice_id: str,
    current_run_head: str,
    incoming_slice_ids: tuple[str, ...],
) -> tuple[str, ...]: ...


def run_slice_verification_tests(
    worktree_path: Path,
    slice_id: str,
    test_commands: tuple[str, ...],
    log_path: Path | None = None,
) -> None: ...


# --- src/cw_loop/checkpoint.py (增量持久化 conflict_merged) ---

@dataclass(frozen=True)
class SliceState:
    ...
    conflict_merged: bool = False
```

```mermaid
flowchart TD
    MergeTry["git merge Run Branch into worktree"] --> MergeOk{"退出码为 0?"}
    MergeOk -- "是" --> VerifyArt["校验产物并推进 Run Branch"]
    MergeOk -- "否" --> OnlyState{"仅 .cw/state.json 冲突?"}
    OnlyState -- "是" --> StateMerge["确定性合并 state.json 并提交"] --> VerifyArt
    OnlyState -- "否" --> HasCode{"存在代码冲突文件?"}
    HasCode -- "否" --> Rollback["回退合并现场 (Run Branch 洁净)"]
    HasCode -- "是" --> PreState["预合并 state.json (若同时冲突) + 汇总双方设计/竣工上下文"]
    PreState --> AgentResolve["调用无头 Agent (phase=merge_conflict)"]
    AgentResolve --> CommitLocal["扫冲突标记 -> 隔离工作区暂存并定格合并提交 (校验 --diff-filter=U / 工作区洁净 / 双祖先)"]
    CommitLocal --> LocalOk{"定格提交成功?"}
    LocalOk -- "否" --> Rollback
    LocalOk -- "是" --> Reverify["校验产物与 state.json 完整性 + 重跑当前与冲突上游 build.test_commands"]
    Reverify --> ReverifyOk{"全部重验通过?"}
    ReverifyOk -- "是" --> Finalize["原子更新 Run Branch + 记录 conflict_merged=1"]
    ReverifyOk -- "否" --> Rollback
    Rollback --> Interrupt["清理工作区 -> 标记 FAILED -> 触发人工 Interrupt"]
```

</details>
