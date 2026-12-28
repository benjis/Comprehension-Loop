# 06: 编排器驱动的自动合并冲突解决与重验

## 目标与范围

当已构建完成的 **Slice** 尝试早合入已前进的 **Run Branch** 并发生真实代码合并冲突时，编排器不再直接中止合并并把底层冲突抛给人类，而是在该 **Slice** 的隔离工作区中汇总冲突双方的设计与竣工上下文，驱动无头 Coding Agent 自动解决冲突。冲突解决后，编排器强制重新运行该 **Slice** 声明的测试与确定性产物校验，全部通过才提交合并并推进 **Run Branch**，同时记录该 **Slice** 经历过自动冲突合并供后续 **Run Summary** 标出；若自动解冲突或重验任一环节失败，则干净回退合并现场（确保 **Run Branch** 保持洁净）并升级为人工 **Interrupt**。

<details>
<summary>Extracted Requirements (R1..Rn)</summary>

- **R1**: 当已完成的 **Slice** 合入 **Run Branch** 发生真实代码冲突时，编排器汇总冲突双方的设计与竣工上下文，在隔离工作区中驱动无头 Coding Agent 自动完成冲突合并（User Story #14）。
- **R2**: 冲突解决后，编排器强制检查无残留冲突标记，并重新运行该 **Slice** 的测试与确定性 CW 产物校验；仅当全部验证通过时才将合并结果提交并推进 **Run Branch**（User Story #14）。
- **R3**: 若自动解冲突失败或强制重验未通过，编排器干净回退本次合并操作（不留下半成品冲突状态到 **Run Branch**），并触发人工 **Interrupt** 交由工程师决策（User Story #14）。
- **R4**: 编排器在检查点中持久化记录经历过自动代码冲突合并的 **Slice** 标记，供后续 `loop-07` 生成 **Run Summary** 时准确高亮（User Story #16 衔接契约）。

</details>

<details>
<summary>Agent Guardrails: Out of Scope / Non-Goals (Not Required for Human Review)</summary>

- 不实现只读 `status` 子命令或收尾 **Run Summary** 展示（留待 `loop-07-status-and-run-summary`；本切片仅在 SQLite 检查点落盘 `conflict_merged` 标记）。
- 不新增 CLI 子命令、参数或冲突重试次数配置项（不增加投机性开关），沿用现有 `cw-loop run`、`cw-loop resume` 与 `--agent-cmd` / `CW_LOOP_AGENT_CMD`。
- 不引入任何第三方运行时依赖（保持 `pyproject.toml` `dependencies = []`）。
- 不在冲突升级的 **Interrupt** 中提供交互式终端三方合并工具或手工编辑冲突文件流程；人类决策沿用现有构建失败 **Interrupt**（`retry` / `skip` / `defer` / `abort` / `quit`）。

</details>

## 用法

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

## 核心业务逻辑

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

<details>
<summary>Agent Guardrails: Technical-Defensive Edge Cases & Test Checklist (Not Required for Human Review)</summary>

- [ ] `git merge --no-edit` 失败但 `git diff --name-only --diff-filter=U` 为空（非内容冲突，如本地未跟踪文件冲突）时，立即 `git merge --abort` 并抛出 `GitOperationError("MERGE_FAILED", ...)`，不触发 Agent 解冲突。
- [ ] 读取当前 **Slice** 的 `slices.<slice_id>.build.test_commands` 必须从合并前提交（`slice_head_sha:.cw/state.json`）读取，冲突上游 **Slice** 的 `build.test_commands` 从 `current_run_head:.cw/state.json` 读取并保序去重，防止冲突解决阶段的 Agent 篡改或清空测试命令绕过重验。
- [ ] 合并提交定格（`git add -A` + `--diff-filter=U` 校验 + `git commit --no-edit`，或自提交场景下的 `git status --porcelain` 洁净校验）必须在运行 `build.test_commands` **之前**完成，保证测试对象与合入 `Run Branch` 的提交树完全一致且测试产生的缓存/覆盖率文件不会被误提交；若后续重验失败，统一由 `git reset --hard <slice_head_sha>` 回退本地合并提交。
- [ ] 冲突标记扫描仅检查仍存在于磁盘且可按 UTF-8 解码的曾冲突文件，按行首匹配 `<<<<<<<`、`=======`、`>>>>>>>`；对删除/修改冲突中已合法删除的文件或二进制文件不崩溃，并依赖 `git add -A` + `git diff --name-only --diff-filter=U` 为空兜底。
- [ ] 重验测试命令在隔离工作区目录中通过 `subprocess.run(cmd, shell=True, cwd=worktree_path, capture_output=True, text=True)` 依次执行（兼容 `PYTHONPATH=src ...` 等真实 CW 测试命令），每条命令的 `stdout`/`stderr` 与退出码均追加写入该 **Slice** 专属日志文件，不污染主终端。
- [ ] 锁顺序固定为 `merge_lock` → `git_lock`（绝不反向获取），防止并发波次死锁；`update_run_branch_atomically` 仍保留 `expected_old_commit_sha` 原子 CAS 校验作为最后防线。
- [ ] 上游冲突 **Slice** 识别优先检索 `base_commit..current_run_head` 中触及任意代码冲突文件的提交，从提交变更路径的 `.cw/slices/<id>/` 或已知已合并提交反查上游 `slice_id`；若因重命名等原因未按路径命中，则回退为该区间内所有已合入的 **Slice**，并从 `current_run_head` 通过 `git show` 读取其 `design.md` 与 `build-design.md`。
- [ ] 端到端黑盒测试覆盖：(1) 两路并发 **Slice** 声明不重叠但真实修改同一文件导致合并冲突 -> Agent 收到双方 `design.md`/`build-design.md` 上下文 -> 解冲突后同时重跑当前与上游 **Slice** 的 `build.test_commands`（保序去重）并全部通过 -> 合入 **Run Branch**、无测试临时文件被误提交且 SQLite `conflict_merged=1`；(2) Agent 解冲突后当前测试或上游回归测试任一失败 -> 本地合并提交被 `git reset --hard` 回退且 **Run Branch** 保持原 commit 零污染 -> 触发人工 **Interrupt** -> 选 `retry` 基于最新 **Run Branch** 成功合入；(3) Agent 残留冲突标记、自提交后工作区留脏改动、偷跑 `git merge --abort` 或当前 **Slice** 缺失 `build.test_commands` -> 均干净回退并升级 **Interrupt**；(4) 冲突同时涉及 `.cw/state.json` 与代码文件 -> 合并后双方在 `.cw/state.json` 的状态均完好保留。

</details>

## 前提与关键取舍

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

## 架构与数据

```python
# --- src/cw_loop/git_ops.py (扩展合并事务与上下文读取) ---

@dataclass(frozen=True)
class IncomingSliceContext:
    # Responsibility: 表示 Run Branch 上与当前 Slice 发生冲突的上游 Slice 设计与竣工文档上下文
    slice_id: str
    design_markdown: str
    build_design_markdown: str


@dataclass(frozen=True)
class MergeConflictContext:
    # Responsibility: 表示一次待自动解决的真实代码合并冲突现场及双方上下文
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
    # Responsibility: 表示 Slice 成功合入 Run Branch 后的提交结果与是否经历自动代码冲突解决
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
) -> MergeOutcome:
    # Responsibility: 提交工作区改动并合入 Run Branch；遇真实代码冲突时依次执行 on_conflict_resolve、隔离工作区定格合并提交与双祖先校验、on_conflict_reverify，全部通过后原子推进 Run Branch，任一步失败则洁净回退合并现场
    # Input: repo_root=Path("/repo"), run_branch="cw-loop/run-20261229-110000-a1b2c3", worktree=SliceWorktree(slice_id="slice-b", ...), required_artifact_paths=(".cw/slices/slice-b/design.md", ...), on_conflict_resolve=resolve_conflict_with_agent, on_conflict_reverify=reverify_merged_slice
    # Output: MergeOutcome(merged_commit="9f8e7d...", conflict_merged=True, conflicted_files=("src/shared.py",))；失败时回退工作区并抛出 GitOperationError / AgentContractError


def verify_no_conflict_markers(worktree_path: Path, conflicted_files: tuple[str, ...]) -> None:
    # Responsibility: 扫描曾冲突的文本文件，确保无残留 Git 冲突标记（<<<<<<< / ======= / >>>>>>>）
    # Input: worktree_path=Path("/tmp/cw-loop-worktrees/run-1/slice-b"), conflicted_files=("src/shared.py",)
    # Output: None；若发现残留冲突标记则抛出 GitOperationError("MERGE_CONFLICT_UNRESOLVED", ...)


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
) -> tuple[str, ...]:
    # Responsibility: 从 slice_head_sha 提取当前 Slice 必选的 build.test_commands（缺失/空则 fail-closed 抛错），并追加 current_run_head 中冲突上游 Slice 的 build.test_commands（保序去重）
    # Input: repo_root=Path("/repo"), slice_head_sha="a1b2c3...", slice_id="slice-b", current_run_head="d4e5f6...", incoming_slice_ids=("slice-a",)
    # Output: (".venv/bin/python -m pytest tests/test_b.py", ".venv/bin/python -m pytest tests/test_a.py")；当前 Slice 缺失或无效时抛出 AgentContractError("MERGE_REVERIFY_FAILED", ...)


def run_slice_verification_tests(
    worktree_path: Path,
    slice_id: str,
    test_commands: tuple[str, ...],
    log_path: Path | None = None,
) -> None:
    # Responsibility: 在隔离工作区依次重跑该 Slice 的测试命令并将输出追加到独立日志文件
    # Input: worktree_path=Path("/tmp/cw-loop-worktrees/run-1/slice-b"), slice_id="slice-b", test_commands=(".venv/bin/python -m pytest tests/ -v",), log_path=Path("/repo/.git/cw-loop/logs/run-1/slice-b.log")
    # Output: None；任一命令退出码非 0 时抛出 AgentContractError("MERGE_REVERIFY_FAILED", ...)


# --- src/cw_loop/checkpoint.py (增量持久化 conflict_merged) ---

@dataclass(frozen=True)
class SliceState:
    # Responsibility: 表示单个 Slice 在 SQLite 检查点中的持久化状态（新增 conflict_merged: bool = False）
    ...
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

### 影响范围

- 🟡 **修改**
  - `src/cw_loop/git_ops.py` — 扩展 `commit_and_merge_slice` 支持真实代码冲突回调、上游冲突上下文读取、`.cw/state.json` 预合并与保留校验、冲突标记检查、双祖先校验及洁净回退
  - `src/cw_loop/agent.py` — 新增 `AgentPhase.MERGE_CONFLICT`、`AgentInvocation` 冲突上下文入参、`collect_reverification_test_commands` 与 `run_slice_verification_tests`
  - `src/cw_loop/checkpoint.py` — 为 `SliceState` 与 `slice_states` 表幂等新增 `conflict_merged` 布尔列
  - `src/cw_loop/runner.py` — 引入 `merge_lock` 串行保护合入与解冲突阶段，接入 `resolve_conflict_with_agent` 与 `reverify_merged_slice` 并在成功时持久化 `conflict_merged=True`、失败时跳过自动重试直接升级人工 **Interrupt**
  - `tests/test_runner.py` — 适配 `commit_and_merge_slice` 返回 `MergeOutcome` 并新增自动解冲突成功、重验失败回退与升级、冲突标记残留、偷跑 abort、`.cw/state.json` 并发双冲突等端到端测试
  - `tests/test_checkpoint.py` — 补充 `conflict_merged` 列读写与旧库幂等迁移测试
- 🔴 **删除**
  - `src/cw_loop/git_ops.py` — 移除 `merge_advanced_run_branch_into_worktree` 中遇到代码冲突直接无条件中止报错的旧分支（由自动解冲突 + 失败回退事务取代）

<details>
<summary>Agent Guardrails: Mechanical Details & File Layouts (Not Required for Human Review)</summary>

```text
# 1. Agent 环境变量与 stdin 提示契约 (phase = merge_conflict)
Env vars:
  CW_LOOP_PHASE=merge_conflict
  CW_LOOP_SLICE_ID=<slice_id>
  CW_LOOP_WORKTREE=<worktree_path>
  CW_LOOP_RUN_BRANCH=<run_branch>
  CW_LOOP_REPO_ROOT=<repo_root>
  CW_LOOP_CONFLICT_FILES=<newline-separated conflicted code file paths>
  CW_LOOP_INCOMING_SLICES=<comma-separated incoming slice IDs>

Stdin prompt structure:
  Phase: merge_conflict
  Slice ID: <slice_id>
  Run Branch: <run_branch>
  Conflicted Files:
    - <path1>
    - <path2>
  Current Slice Context (<slice_id>):
    [design.md]: <visible text, bounded to 4000 chars>
    [build-design.md]: <visible text, bounded to 4000 chars>
  Incoming Conflicting Slice(s) on Run Branch:
    - <incoming_slice_id>:
      [design.md]: <visible text, bounded to 4000 chars>
      [build-design.md]: <visible text, bounded to 4000 chars>
  Instructions:
    - Resolve all Git merge conflicts in the worktree while preserving the intended behavior of both slices.
    - Remove all conflict markers (<<<<<<<, =======, >>>>>>>) and ensure all CW artifacts remain valid.

# 2. 冲突标记扫描规则
- 扫描目标：conflicted_files 中仍存在于磁盘的文件（以 UTF-8 解码，UnicodeDecodeError 跳过）
- 行首匹配：line.startswith("<<<<<<<") or line.strip() == "=======" or line.startswith(">>>>>>>")

# 3. 合并回退规则 (rollback_failed_merge)
- 若 git rev-parse -q --verify MERGE_HEAD 成功 -> 执行 git merge --abort
- 否则若 HEAD != slice_head_sha -> 执行 git reset --hard <slice_head_sha>

# 4. .cw/state.json 完整性校验
- 合并完成后，校验提交树中的 .cw/state.json 包含 current_run_head 中原有的全部 slices.<id> 键以及当前 slices.<slice_id> 键；若丢失则以 MERGE_CONFLICT_FAILED 回退。

# 5. SQLite 幂等迁移
- ensure_slice_states_columns 检查 pragma table_info(slice_states)：
  if "conflict_merged" not in existing_columns:
      ALTER TABLE slice_states ADD COLUMN conflict_merged INTEGER NOT NULL DEFAULT 0
```

</details>
