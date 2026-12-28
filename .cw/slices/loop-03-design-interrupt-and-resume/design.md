# 03: 设计审批 Interrupt 与跨会话断点恢复

## 目标与范围

为 `cw-loop` 引入零依赖持久化状态机与设计阶段人工 **Interrupt**。每当一个 **Slice** 完成 **Rolling Design**（或设计失败）后，编排器将当前断点与设计快照持久化并暂停执行，向工程师展示待审阅的设计要点与 `design.md` 路径，等待明确决策（批准构建、附意见重设计、手工改稿后校验批准、重试、跳过、中止或干净退出）。工程师干净退出或进程意外中断后，可在任意新进程中通过 `cw-loop resume` 从上次断点无损恢复，已完成的 **Slice** 与已通过审批的设计绝不重复执行。

<details>
<summary>Extracted Requirements (R1..Rn)</summary>

- **R1**: 每个 **Slice** 完成 **Rolling Design** 并通过确定性校验后均触发设计审批 **Interrupt** 暂停，在获得人类明确批准前绝不启动该 **Slice** 的构建。
- **R2**: 工程师在设计 **Interrupt** 时可执行完整决策集：批准进入构建、提供修改意见触发重新设计、手工修改工作区 `design.md` 后再经确定性校验批准、无意见重试设计、仅跳过当前 **Slice**、立即中止整个 **Run**，或干净退出并保留现场。
- **R3**: 将 **Run** 与各 **Slice** 的状态及待处理 **Interrupt** 上下文持久化落盘；工程师退出或进程中断后可在任意新进程中恢复该 **Run**，精确从上次断点继续等待或推进，已完成的 **Slice** 与已通过的设计不被重复执行。

</details>

<details>
<summary>Agent Guardrails: Out of Scope / Non-Goals (Not Required for Human Review)</summary>

- 不实现构建失败后的自动重试与单 Slice 故障隔离（留待 `loop-04-build-retry-and-failure-isolation`）。
- 不实现多 Slice 并发调度、Blast Radius 交集降级或独立日志分流（留待 `loop-05-parallel-dispatch-and-blast-radius`）。
- 不实现自动合并冲突解决（留待 `loop-06-auto-merge-conflict-resolution`）或只读 `status` 子命令与收尾 **Run Summary**（留待 `loop-07-status-and-run-summary`）。
- 不实现 v1 排除的低风险设计自动放行或对抗审阅结果集成（规格 `D6`）。

</details>

## 用法

```text
# 1. 启动 Run，在每个 Slice 设计完成后暂停等待人工审批，可干净退出 (exit code 0)
$ cw-loop run --repo /path/to/repo --yes --agent-cmd "claude -p"
...
Created Run Branch: cw-loop/run-20261229-083000-a1b2c3 (Run ID: 20261229-083000-a1b2c3)
[1/2] loop-03-design-interrupt-and-resume: design -> ready for review (attempt 1)

--- Design Interrupt: loop-03-design-interrupt-and-resume ---
Design file: /tmp/cw-loop-worktrees/20261229-083000-a1b2c3/loop-03-design-interrupt-and-resume/.cw/slices/loop-03-design-interrupt-and-resume/design.md
Summary:
  # 03: Design Interrupt & Resume
  ## Goal & Scope
  Add persistent checkpoints and design approval interrupts...
Edit design.md directly on disk, then enter 'a' to re-validate and approve.
Decision [a] approve / [r <feedback>] revise / [t] retry / [s] skip / [x] abort / [q] quit & save: q
Run paused (20261229-083000-a1b2c3). Resume later with:
  cw-loop resume --repo /path/to/repo 20261229-083000-a1b2c3

# 2. 数小时或数天后在新进程恢复（省略 run_id 时自动恢复最近挂起或异常中断的 Run）(exit code 0)
$ cw-loop resume --repo /path/to/repo
Resuming Run 20261229-083000-a1b2c3 on cw-loop/run-20261229-083000-a1b2c3 (0/2 completed)

--- Design Interrupt: loop-03-design-interrupt-and-resume ---
Design file: /tmp/cw-loop-worktrees/20261229-083000-a1b2c3/loop-03-design-interrupt-and-resume/.cw/slices/loop-03-design-interrupt-and-resume/design.md
...
Decision [a] approve / [r <feedback>] revise / [t] retry / [s] skip / [x] abort / [q] quit & save: a
[1/2] loop-03-design-interrupt-and-resume: design -> approved | build -> ok | merged into cw-loop/run-20261229-083000-a1b2c3
...
Run completed: 2/2 slice(s) merged into cw-loop/run-20261229-083000-a1b2c3 (main branch untouched).

# 3. 失败路径：无挂起/可恢复 Run、另一进程正持有 Run 锁，或 Run 分支被外部删除 (exit code 1)
$ cw-loop resume --repo /path/to/repo
Error [NO_RESUMABLE_RUN]: No paused or interrupted run found for this repository.

$ cw-loop resume --repo /path/to/repo 20261229-083000-a1b2c3
Error [RUN_LOCKED]: Run '20261229-083000-a1b2c3' is currently active in another process.

$ cw-loop resume --repo /path/to/repo 20261229-083000-a1b2c3
Error [RUN_BRANCH_MISSING]: Run Branch 'cw-loop/run-20261229-083000-a1b2c3' no longer exists.
```

| 参数 | 作用 | 默认值 |
| --- | --- | --- |
| `resume [run_id]` | 新增子命令，恢复指定 `run_id` 的挂起或异常中断 **Run** | 省略 `run_id` 时自动选择该仓库最近一次 `paused` 或已释放进程锁的 `running` 状态 **Run** |
| `--repo <path>` | 指定目标 Git 仓库路径（`plan`/`run`/`resume` 共用） | `.` |
| `--agent-cmd <command>` | 覆盖本次 `run` 或 `resume` 使用的无头 Coding Agent 命令 | `resume` 时依次回退 `CW_LOOP_AGENT_CMD` 与启动该 **Run** 时持久化的命令 |
| `--yes` / `-y` | 仅 `run` 可用；跳过启动前范围确认，**绝不**跳过设计审批 **Interrupt** | `false` |

## 核心业务逻辑

> 注意：以下为本切片不可妥协的核心业务法则与边界行为，若有任何异议请在此直接提出。

### 核心规则

| 编号 | 规则 | 核心要求 |
| --- | --- | --- |
| `[D1]` | 设计审批硬门禁 | 每个 **Slice** 完成 `design` 并通过确定性校验后必须暂停进入设计 **Interrupt**，向工程师展示设计要点与工作区 `design.md` 路径；无论是否传入 `--yes`，未获明确 `approve` 前绝不启动 `build`。 |
| `[D2]` | 手工改稿重验 | 工程师可在外部直接编辑工作区内的 `design.md`；每次输入 `approve` 后，编排器在进入 `build` 之前必须重新执行 `verify_design_artifacts`，若文件被改为空或删除则拒绝推进并留在当前 **Interrupt** 提示修正；校验通过后同步持久化已批准的 `design.md` 快照。 |
| `[D3]` | 完整审批决策语义 | `revise <feedback>` 将反馈透传给 Agent 重新生成设计并再次进入 **Interrupt**；`retry` 无反馈重生成设计并再次进入 **Interrupt**；`skip` 仅略过当前 **Slice** 并清理其临时工作区后继续后续队列；`abort` 清理当前临时工作区、标记 **Run** 为 `aborted` 并以退出码 `2` 结束；`quit` 保留当前临时工作区与断点、标记 **Run** 为 `paused` 并以退出码 `0` 安全退出。 |
| `[D4]` | 持久化状态机、互斥锁与无损恢复 | 每次状态转换均原子写入本地持久化检查点；同一 `run_id` 通过单 Run 文件锁防止双终端并发重入（冲突时返回 `RUN_LOCKED`）。新进程执行 `cw-loop resume` 时可无损恢复 `paused` 或已无持锁进程的 `running` 崩溃断点，已合入的 **Slice** 与已标记 `design_approved` 的设计绝不重复执行。 |
| `[D5]` | 持久化零污染与工作区自愈 | 检查点数据库与锁文件存放在目标仓库 `.git` 目录下的内部路径，绝不写入仓库工作区或干扰 `git status` 检查；**Run** 结束、跳过或中止时仍严格回收对应临时工作区，仅在 `paused` 状态下保留当前挂起 **Slice** 的工作区供人工审阅与编辑。 |

### 业务边界情况

| 场景 / 条件 | 预期行为 |
| --- | --- |
| `[EC1]` 设计 **Interrupt** 提示期间遇到 `EOF` 或 `Ctrl-C` | 等价于 `quit`：原子保存当前 `paused` 断点、保留临时工作区与已编辑草稿，打印恢复命令并以退出码 `0` 安全退出。 |
| `[EC2]` 挂起期间临时工作区被系统重启或外部清理，随后执行 `resume` | 编排器输出工作区已丢失的警告提示，清理残留 git worktree 元数据并自动基于 `Run Branch` 重建工作区：若检查点存有 `design_snapshot` 则自动恢复 `design.md` 并回到 **Interrupt**（或直接继续 `build`），提示用户挂起后的未保存手工编辑可能已丢失；若无快照则自动重跑设计回到 **Interrupt**，绝不让 **Run** 永久卡死。 |
| `[EC3]` 在设计 **Interrupt** 选择 `skip` 跳过某上游 **Slice**，且队列中仍有依赖它的下游 **Slice** | 仅略过当前 **Slice** 并清理其临时工作区，向终端输出依赖跳过警告后继续推进后续排队 **Slice**（与 `cw-loop run --skip` 语义保持一致）。 |
| `[EC4]` 初次设计、`revise <feedback>` 或 `retry` 期间无头 Agent 退出码非零或产出无效 `design.md` | 统一不崩溃也不报废当前 **Run** 检查点；向终端打印本次失败原因并停留在当前 **Slice** 的设计 **Interrupt**，允许用户继续 `retry`、`revise`、手工创建或修复 `design.md` 后 `approve`、`skip`、`abort` 或 `quit`。 |
| `[EC5]` 进程在 `designing`、`design_approved` 或 `building` 阶段异常中断（崩溃或 Agent 执行中按 `Ctrl-C`），随后执行 `resume` | `resume` 获取单 Run 文件锁后识别未持锁的 `running` 检查点：`designing` 断点重建/复用工作区重新执行设计进入 **Interrupt**；`design_approved` 断点校验（或从快照恢复）`design.md` 后跳过设计与审批直接进入 `build`；`building` 断点基于 `Run Branch` 重建干净工作区并写入已批准的 `design_snapshot` 后直接重跑 `build`，绝不重复设计或审批。 |

<details>
<summary>Agent Guardrails: Technical-Defensive Edge Cases & Test Checklist (Not Required for Human Review)</summary>

- [ ] `revise` 命令未提供非空反馈文本（如仅输入 `r` 或 `revise   `）时，在交互循环内提示必须提供反馈内容，不触发 Agent 调用。
- [ ] `resume` 指定不存在的 `run_id` 返回 `Error [RUN_NOT_FOUND]`（退出码 `1`）；指定状态为 `completed` / `aborted` / `failed` 的 `run_id` 返回 `Error [RUN_NOT_RESUMABLE]`（退出码 `1`）；指定正被另一进程持有锁的 `run_id` 返回 `Error [RUN_LOCKED]`（退出码 `1`）。
- [ ] `resume` 省略 `run_id` 时按 `updated_at DESC` 检索状态为 `paused` 或 `running` 的记录：跳过当前正被其他进程持锁的 `running` 记录；若所有 `paused`/`running` 记录均被锁或不存在，分别返回 `RUN_LOCKED` 或 `NO_RESUMABLE_RUN`。
- [ ] `resume` 启动前校验 `run_branch` 仍存在于目标仓库，缺失时返回 `Error [RUN_BRANCH_MISSING]`（退出码 `1`）。
- [ ] `extract_design_summary` 过滤 `<details>...</details>` 折叠块，仅展示人类可见的设计要点（最多 20 行非空可见文本，超出部分截断提示），避免 Agent Guardrails 刷屏终端。
- [ ] 所有 CLI 输出、错误消息与交互提示保持纯英文（延续现有 `tests/test_cli.py` 的 `assert_english_only` 约束）。
- [ ] 所有单测与 E2E 测试通过可替换桩程序与真实临时 Git 仓库跨子进程验证（含 `quit` -> 手工修改 `design.md` -> `resume` 批准、删除 `/tmp` 工作区后 `resume` 自愈、首次设计失败停留 Interrupt、模拟 `design_approved` 崩溃后 `resume` 直通构建、并发锁冲突 `RUN_LOCKED`），不调用真实大模型。

</details>

## 前提与关键取舍

> 注意：请优先审阅以下默认假设与不可逆取舍；若不同意，请先提出修改再看架构部分。

### 假设

| 默认假设 | 备选方案 | 假设失效的影响 |
| --- | --- | --- |
| `[T1]` `cw-loop resume` 不要求仓库主工作区处于洁净状态，仅校验目标为合法 Git 仓库且持久化 `Run Branch` 存在。 | 强制要求 `resume` 时主工作区必须洁净。 | 若要求主工作区洁净，工程师数天后在主分支有未提交改动时将无法恢复独立 **Run Branch** 上的挂起任务；改为仅校验 `Run Branch` 可随时恢复且零风险（全程不触碰主工作区）。 |
| `[T2]` 同一仓库允许存在多个历史或挂起的 **Run**，新执行 `cw-loop run` 总是创建新 `run_id` 与新 **Run Branch**，不覆盖既有挂起记录。 | 存在未完成 `paused` Run 时阻止启动新 `run`。 | 若后续希望限制单仓库同时仅一个活跃 Run，可在入口增加门禁，不破坏现有数据库结构。 |

### 不可逆取舍

| 决策项 | 已选方案 | 备选方案 | 理由与代价 |
| --- | --- | --- | --- |
| `[T3]` 持久化状态机实现与运行时依赖边界 | 已确认采用 Python 标准库 `sqlite3`（WAL 模式）+ `fcntl.flock` 单 Run 文件锁实现轻量持久化状态机，保持 `pyproject.toml` 运行时依赖 `dependencies = []`（严格遵循 `AGENTS.md`）。 | 在 `pyproject.toml` 中引入 `langgraph` + `langgraph-checkpoint-sqlite`（规格 `D1` 原方案）并放宽 `AGENTS.md` 依赖约束。 | 零第三方依赖、安装极快、完全离线确定性测试，且 SQLite WAL 天然支持 `loop-07` 跨终端只读查询；代价是状态机图流转与并发合并逻辑需在 `cw_loop` 内部自行维护，无法直接复用 LangGraph 生态原语。 |
| `[T4]` 持久化数据库存放位置与 Schema 契约 | 存放在 `<git-common-dir>/cw-loop/runs.sqlite3`（包含 `runs` 与 `slice_states` 两张表，带 `schema_version = 1` 及 `design_snapshot` 列），锁文件存放在同目录 `<run_id>.lock`。 | 存放在用户主目录 `~/.cw-loop/` 或仓库 `.cw/loop-state.json`。 | 放在 `.git` 内部彻底免于污染 `git status`，按仓库天然隔离且支持 `tmp_path` 并发测试；一旦落盘将作为 `loop-04`~`loop-07` 的共享持久化契约，后续变更需维护 schema 迁移。 |
| `[T5]` 修订反馈透传契约 | 在 `AgentInvocation` 新增可选 `feedback`，通过 `stdin` 的 `Revision Feedback:` 段与环境变量 `CW_LOOP_FEEDBACK` 传给无头 Agent，不新增 `--agent-cmd` 占位符。 | 在 `--agent-cmd` 新增 `{feedback}` 命令行占位符。 | 避免多行反馈在 shell 参数转义中损坏，同时 100% 兼容 Slice 02 已有 `--agent-cmd` 配置；下游无头 Agent 需读取 `stdin` 或 `CW_LOOP_FEEDBACK` 获取修改意见。 |

## 架构与数据

```text
# --- src/cw_loop/checkpoint.py ---
class RunStatus(str, Enum):  # RUNNING | PAUSED | COMPLETED | ABORTED | FAILED
    # Responsibility: Persisted lifecycle status of a single Run.

class SliceStatus(str, Enum):  # PENDING | DESIGNING | AWAITING_DESIGN_APPROVAL | DESIGN_APPROVED | BUILDING | COMPLETED | SKIPPED | FAILED
    # Responsibility: Persisted state-machine phase of an individual Slice within a Run.

@dataclass(frozen=True)
class SliceState:
    # Responsibility: Persisted checkpoint snapshot for one Slice's progress, worktree binding, design snapshot, and revision count.
    slice_id: str
    order_index: int
    blocked_by: tuple[str, ...]
    status: SliceStatus
    design_attempts: int
    worktree_path: str | None
    slice_branch: str | None
    base_commit: str | None
    merged_commit: str | None
    design_snapshot: str | None
    last_feedback: str | None
    error_code: str | None
    error_message: str | None

@dataclass(frozen=True)
class RunState:
    # Responsibility: Persisted checkpoint snapshot for an entire Run and its ordered Slice states.
    run_id: str
    repo_root: Path
    run_branch: str
    agent_cmd: str
    status: RunStatus
    slices: tuple[SliceState, ...]

class CheckpointError(Exception):
    # Responsibility: Structured error for missing, locked, or non-resumable Run checkpoints.

@contextmanager
def acquire_run_lock(repo_root: Path, run_id: str) -> Iterator[None]:
    # Responsibility: Acquire a non-blocking exclusive file lock (<git-common-dir>/cw-loop/<run_id>.lock) to prevent concurrent execution or resume of the same Run.
    # Input: repo_root=Path("/repo"), run_id="20261229-083000-a1b2c3"
    # Output: Yields while holding the lock, or raises CheckpointError("RUN_LOCKED").

def create_run_checkpoint(repo_root: Path, run_id: str, run_branch: str, agent_cmd: str, queued_slices: tuple[PlannedSlice, ...]) -> RunState:
    # Responsibility: Initialize the SQLite database under <git-common-dir>/cw-loop/runs.sqlite3 and atomically persist a new Run and its queued Slices.
    # Input: repo_root=Path("/repo"), run_id="20261229-083000-a1b2c3", run_branch="cw-loop/run-20261229-083000-a1b2c3", agent_cmd="claude -p", queued_slices=(PlannedSlice("loop-03", ("loop-02",), PENDING),)
    # Output: Persisted RunState with status=RunStatus.RUNNING and all slices in SliceStatus.PENDING.

def load_run_checkpoint(repo_root: Path, run_id: str | None = None) -> RunState:
    # Responsibility: Load a specific Run by run_id, or the latest resumable (PAUSED or unlocked RUNNING) Run for the repository.
    # Input: repo_root=Path("/repo"), run_id=None (or "20261229-083000-a1b2c3")
    # Output: RunState snapshot, or raises CheckpointError("NO_RESUMABLE_RUN" | "RUN_NOT_FOUND" | "RUN_NOT_RESUMABLE" | "RUN_LOCKED").

def save_slice_checkpoint(repo_root: Path, run_id: str, slice_state: SliceState) -> None:
    # Responsibility: Atomically persist a single Slice state transition (including design_snapshot) and update Run updated_at timestamp.
    # Input: repo_root=Path("/repo"), run_id="20261229-083000-a1b2c3", slice_state=SliceState(slice_id="loop-03", status=AWAITING_DESIGN_APPROVAL, ...)
    # Output: None (committed to SQLite WAL).

def save_run_status(repo_root: Path, run_id: str, status: RunStatus, agent_cmd: str | None = None) -> None:
    # Responsibility: Atomically update Run-level terminal, running, or paused status (and optional overridden agent_cmd on resume).
    # Input: repo_root=Path("/repo"), run_id="20261229-083000-a1b2c3", status=RunStatus.PAUSED, agent_cmd=None
    # Output: None (committed to SQLite WAL).

# --- src/cw_loop/agent.py (modifications) ---
@dataclass(frozen=True)
class AgentInvocation:
    # Responsibility: Immutable invocation context for a single headless agent design or build run (extended with optional revision feedback).
    phase: AgentPhase
    slice_id: str
    worktree_path: Path
    run_branch: str
    repo_root: Path
    feedback: str | None = None

def extract_design_summary(worktree_path: Path, slice_id: str, max_lines: int = 20) -> str:
    # Responsibility: Extract human-visible design highlights from design.md while stripping collapsed <details> Agent Guardrails.
    # Input: worktree_path=Path("/tmp/cw-loop-worktrees/run-1/loop-03"), slice_id="loop-03", max_lines=20
    # Output: Trimmed multi-line preview string suitable for terminal Interrupt display (or empty string if file is missing).

# --- src/cw_loop/git_ops.py (addition) ---
def resolve_git_common_dir(repo_root: Path) -> Path:
    # Responsibility: Resolve the repository's shared .git directory path so checkpoint storage and lock files never pollute the working tree.
    # Input: repo_root=Path("/repo")
    # Output: Resolved Path("/repo/.git"), or raises GitOperationError("GIT_COMMON_DIR_FAILED").

# --- src/cw_loop/runner.py (modifications) ---
class DesignDecisionAction(str, Enum):  # APPROVE | REVISE | RETRY | SKIP | ABORT | QUIT
    # Responsibility: Enumerated human decision choices at a design-phase Interrupt.

@dataclass(frozen=True)
class DesignInterruptContext:
    # Responsibility: Read-only presentation payload passed to the Interrupt handler when a Slice design is ready for review or needs recovery after a design error.
    run_id: str
    run_branch: str
    slice_id: str
    slice_index: int
    total_slices: int
    design_attempt: int
    design_file_path: Path
    design_summary: str
    last_error: str | None = None

@dataclass(frozen=True)
class DesignDecision:
    # Responsibility: Structured human decision returned by the Interrupt handler.
    action: DesignDecisionAction
    feedback: str | None = None

@dataclass(frozen=True)
class RunResult:
    # Responsibility: Final observable outcome of starting or resuming a Run.
    run_id: str
    run_branch: str
    status: RunStatus
    completed_slices: tuple[SliceExecutionRecord, ...]
    skipped_slices: tuple[str, ...]
    paused_slice_id: str | None
    failed_slice_id: str | None
    error_code: str | None
    error_message: str | None

def run_serial_loop(scope: RunScope, agent_cmd: str, on_design_interrupt: Callable[[DesignInterruptContext], DesignDecision], on_event: Callable[[str], None] | None = None) -> RunResult:
    # Responsibility: Create a new Run Branch, acquire the Run lock, persist checkpoint, and drive the stateful serial loop with design Interrupts.
    # Input: scope=RunScope(...), agent_cmd="claude -p", on_design_interrupt=prompt_design_decision, on_event=print
    # Output: RunResult with final RunStatus (COMPLETED | PAUSED | ABORTED | FAILED).

def resume_run(repo_root: Path, on_design_interrupt: Callable[[DesignInterruptContext], DesignDecision], run_id: str | None = None, cli_agent_cmd: str | None = None, on_event: Callable[[str], None] | None = None) -> RunResult:
    # Responsibility: Reload a paused or interrupted Run checkpoint under its Run lock, heal missing worktrees from Run Branch + design_snapshot if needed, and continue from the exact saved state.
    # Input: repo_root=Path("/repo"), on_design_interrupt=prompt_design_decision, run_id=None, cli_agent_cmd=None, on_event=print
    # Output: RunResult with final RunStatus, or raises CheckpointError / GitOperationError / AgentContractError.
```

```mermaid
stateDiagram-v2
    [*] --> pending
    pending --> designing : "create worktree + run design agent"
    designing --> awaiting_approval : "verify ok (save snapshot) or design error"
    designing --> awaiting_approval : "crash recovery -> recreate worktree + re-run design"
    awaiting_approval --> awaiting_approval : "revise / retry / invalid manual edit"
    awaiting_approval --> paused : "quit / EOF / Ctrl-C (keep worktree + snapshot)"
    paused --> awaiting_approval : "resume (reuse or heal worktree from snapshot)"
    awaiting_approval --> skipped : "skip (cleanup worktree)"
    awaiting_approval --> aborted : "abort (cleanup worktree)"
    awaiting_approval --> design_approved : "approve + re-verify ok (refresh snapshot)"
    design_approved --> building : "run build agent (resume heals from snapshot if needed)"
    building --> completed : "verify_build + early merge + cleanup"
    building --> failed : "build or merge error"
```

### 影响范围

- 🟢 **新增**
  - `src/cw_loop/checkpoint.py`
  - `tests/test_checkpoint.py`
- 🟡 **修改**
  - `src/cw_loop/git_ops.py`
  - `src/cw_loop/agent.py`
  - `src/cw_loop/runner.py`
  - `src/cw_loop/cli.py`
  - `tests/test_runner.py`
  - `tests/test_cli.py`
- 🔴 **删除**
  - `src/cw_loop/runner.py` 中未经持久化状态机与设计审批门禁即直接从 `design` 串行进入 `build` 的旧版无状态循环路径

<details>
<summary>Agent Guardrails: Mechanical Details & File Layouts (Not Required for Human Review)</summary>

```text
SQLite Storage & Lock Location:
  <git-common-dir>/cw-loop/runs.sqlite3
  <git-common-dir>/cw-loop/<run_id>.lock   (POSIX fcntl.flock LOCK_EX | LOCK_NB)
  PRAGMA journal_mode=WAL;
  PRAGMA foreign_keys=ON;

SQLite Schema (schema_version = 1):
  TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)
    - ('schema_version', '1')
  TABLE runs (
    run_id TEXT PRIMARY KEY,
    repo_root TEXT NOT NULL,
    run_branch TEXT NOT NULL,
    agent_cmd TEXT NOT NULL,
    status TEXT NOT NULL,          -- running | paused | completed | aborted | failed
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
  )
  TABLE slice_states (
    run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    slice_id TEXT NOT NULL,
    order_index INTEGER NOT NULL,
    blocked_by_json TEXT NOT NULL, -- JSON array of slice IDs
    status TEXT NOT NULL,          -- pending | designing | awaiting_design_approval | design_approved | building | completed | skipped | failed
    design_attempts INTEGER NOT NULL DEFAULT 0,
    worktree_path TEXT,
    slice_branch TEXT,
    base_commit TEXT,
    merged_commit TEXT,
    design_snapshot TEXT,          -- Persisted design.md text for self-healing if /tmp worktree is cleaned
    last_feedback TEXT,
    error_code TEXT,
    error_message TEXT,
    PRIMARY KEY (run_id, slice_id)
  )

Worktree Self-Healing on Resume:
  When resuming a Slice whose worktree_path does not exist on disk (or when recovering a crashed 'building' / 'designing' slice):
  1. Run 'git worktree prune' and delete stale slice_branch if present.
  2. Recreate worktree cleanly from run_branch via create_slice_worktree.
  3. If design_snapshot is present, write it to <worktree>/.cw/slices/<slice_id>/design.md.
  4. Update persisted worktree_path / slice_branch / base_commit in SQLite.

CLI Exit Codes:
  0 (EXIT_OK):        Run completed | Run paused cleanly via quit/EOF/Ctrl-C | plan ok | empty queue
  1 (EXIT_ERROR):     Validation / checkpoint / lock / git / agent / artifact error
  2 (EXIT_CANCELLED): User cancelled at scope confirmation OR chose 'abort' at design Interrupt

Interrupt Input Grammar (case-insensitive command token):
  a | approve             -> DesignDecision(APPROVE)
  r <text> | revise <text>-> DesignDecision(REVISE, feedback=<text>)
  t | retry               -> DesignDecision(RETRY)
  s | skip                -> DesignDecision(SKIP)
  x | abort               -> DesignDecision(ABORT)
  q | quit | EOF | Ctrl-C -> DesignDecision(QUIT)

Agent Prompt & Env Extension for Revision Feedback:
  - Env: set CW_LOOP_FEEDBACK=<feedback> when feedback is non-empty.
  - Stdin: append:
      Revision Feedback:
        <feedback>
      Revise .cw/slices/<slice_id>/design.md to address the feedback above.

Resume Resolution Order for agent_cmd:
  1. Explicit --agent-cmd CLI option
  2. CW_LOOP_AGENT_CMD environment variable
  3. Persisted runs.agent_cmd from SQLite checkpoint
  (Validate resolved command via resolve_agent_command before invoking agent.)
```

</details>
