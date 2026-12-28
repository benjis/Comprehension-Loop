# 02: 单 Slice 隔离执行与早合入闭环

## 目标与范围

在工程师通过 `cw-loop run` 确认待执行范围后，编排器为本次 **Run** 创建独立的 **Run Branch**，按拓扑顺序逐个推进就绪的 **Slice**，且全程绝不修改仓库主分支与主工作区。每个 **Slice** 仅在其全部上游依赖满足后，才基于最新 **Run Branch** 拉起独立临时工作区，调用工程师配置的本地无头 Coding Agent 依次完成 **Rolling Design** 与构建，并在确定性产物校验通过后将代码与 CW 上下文产物早合入 **Run Branch**、回收临时工作区。

<details>
<summary>Extracted Requirements (R1..Rn)</summary>

- **R1**: **Run** 启动后创建独立的 **Run Branch**，整个执行过程中仓库主分支的提交历史与主工作区保持完全不变（User Story #4）。
- **R2**: 存在前置依赖的 **Slice** 仅在其所有上游 **Slice** 都已合入 **Run Branch**（或启动前已跳过/完成）后才开始执行 **Rolling Design**，且其隔离工作区能够直接读取到上游最新代码与 CW 竣工产物（User Story #5）。
- **R3**: 编排器通过工程师配置的本地无头 Coding Agent 命令行驱动设计与构建，仅依据进程退出码与确定性 CW 产物推进流转，不依赖特定厂商 SDK 或非结构化对话文本（User Story #7, D3）。
- **R4**: 每个 **Slice** 构建与确定性校验通过后，其代码变更与该 **Slice** 的设计、竣工及追溯产物一同提交并早合入 **Run Branch**，并回收对应的临时隔离工作区与临时分支（User Story #6, D4）。

</details>

<details>
<summary>Agent Guardrails: Out of Scope / Non-Goals (Not Required for Human Review)</summary>

- 不在本切片引入 LangGraph 持久化检查点、设计审批人工 **Interrupt** 或跨会话断点恢复（属于 `loop-03-design-interrupt-and-resume`）。
- 不在本切片实现构建失败自动重试或单 **Slice** 故障隔离继续推进（属于 `loop-04-build-retry-and-failure-isolation`）。
- 不在本切片实现多 **Slice** 并发调度、**Blast Radius** 冲突判定或按 **Slice** 落盘独立日志文件（属于 `loop-05-parallel-dispatch-and-blast-radius`）。
- 不在本切片实现三方合并冲突自动解决与重验（属于 `loop-06-auto-merge-conflict-resolution`）。
- 不在本切片实现 `status` 查询子命令或 **Run Summary** 生成（属于 `loop-07-status-and-run-summary`）。
- 不自动将 **Run Branch** 合入主分支，也不自动清理 `.cw/` 产物。

</details>

## 用法

```text
# 1. Happy path: confirm scope and run queued slices serially on an isolated Run Branch (exit code 0)
$ cw-loop run --repo /path/to/repo --yes --agent-cmd "claude -p"

Run Scope Preview (/path/to/repo)
------------------------------------------------------------
Order  Slice ID                     Status                   Blocked By
1      loop-01-scope-gate           [completed -> auto-skip] -
2      loop-02-serial-slice-runner  [pending]                loop-01-scope-gate
3      loop-03-design-interrupt     [pending]                loop-02-serial-slice-runner

Summary: 3 slice(s) total | 2 queued | 1 auto-skip | 0 user-skip | 0 suspected completed (kept queued by default)
Scope confirmed: 2 slice(s) queued for execution.
Created Run Branch: cw-loop/run-20261229-061500-a1b2c3
[1/2] loop-02-serial-slice-runner: design -> ok | build -> ok | merged into cw-loop/run-20261229-061500-a1b2c3
[2/2] loop-03-design-interrupt: design -> ok | build -> ok | merged into cw-loop/run-20261229-061500-a1b2c3
Run completed: 2/2 slice(s) merged into cw-loop/run-20261229-061500-a1b2c3 (main branch untouched).

# 2. Using CW_LOOP_AGENT_CMD environment variable instead of --agent-cmd (exit code 0)
$ CW_LOOP_AGENT_CMD="python3 /path/to/stub_agent.py" cw-loop run --repo /path/to/repo --yes

# 3. Failure path: missing headless agent command when queued slices exist (exit code 1, before Run Branch creation)
$ cw-loop run --repo /path/to/repo --yes
Error [MISSING_AGENT_CMD]: No headless agent command configured. Pass --agent-cmd or set CW_LOOP_AGENT_CMD.

# 4. Failure path: design/build artifact contract violation or non-zero agent exit (exit code 1)
$ cw-loop run --repo /path/to/repo --yes --agent-cmd "python3 /path/to/broken_agent.py"
...
Created Run Branch: cw-loop/run-20261229-061800-d4e5f6
[1/2] loop-02-serial-slice-runner: design -> failed
Error [INVALID_DESIGN_ARTIFACTS]: Slice 'loop-02-serial-slice-runner' missing required non-empty .cw/slices/loop-02-serial-slice-runner/design.md.
Run aborted on cw-loop/run-20261229-061800-d4e5f6 (0/2 slice(s) merged; temporary worktree cleaned up).
```

| 参数 | 作用 | 默认值 |
| --- | --- | --- |
| `--repo <path>` | 指定目标 Git 仓库路径（沿用 Slice 01） | `.` |
| `--skip <slice-id>` | 手动跳过指定 **Slice**，可重复传入（沿用 Slice 01） | 空列表 |
| `--yes` / `-y` | 跳过交互确认提示，直接启动执行（沿用 Slice 01） | `false` |
| `--agent-cmd <command>` | 仅 `run` 子命令可用；配置本地无头 Coding Agent 启动命令（支持 `{phase}`、`{slice_id}`、`{worktree}` 可选占位符） | 读取 `CW_LOOP_AGENT_CMD` 环境变量；均未设置且存在待执行 **Slice** 时报错 |

## 核心业务逻辑

> 注意：以下为不可妥协的核心业务法则与边界行为，如有异议请在此处直接提出。

### 核心规则

| 编号 | 规则 | 核心要求 |
| --- | --- | --- |
| `[D1]` | 主分支与主工作区零污染 | 编排器绝不在主工作区执行分支切换或写入；仅基于当前 `HEAD` 创建独立 **Run Branch**，所有 **Slice** 的设计与构建都在隔离临时工作区完成，并通过无检出快进合入 **Run Branch**。 |
| `[D2]` | 拓扑串行与 Rolling Design 基线 | 确认范围内的待执行 **Slice** 严格按拓扑顺序串行推进；每个 **Slice** 仅当其全部前置阻塞依赖已合入 **Run Branch**（或启动前已跳过/完成）后，才从最新 **Run Branch** 拉起隔离工作区执行设计，确保直接读取上游最新代码与 CW 竣工产物。 |
| `[D3]` | 无头 Agent 契约与确定性产物门禁 | 每个 **Slice** 依次调用配置的无头命令执行 `design` 与 `build` 两阶段，通过工作目录、标准环境变量与 `stdin` 任务提示传递上下文；仅当退出码为 `0` 且确定性产物校验通过（`design` 后存在非空 `design.md`；`build` 后存在非空 `design.md` 与 `build-design.md`、合法 JSON 对象 `trace.json` 且 `.cw/state.json` 中该 **Slice** 状态为 `completed`/`done`）才继续推进，绝不解析 Agent 对话文本。 |
| `[D4]` | 早合入产物闭环与工作区必回收 | 每个 **Slice** 通过构建校验后，编排器将其代码变更与该 **Slice** 的 4 项必需 CW 产物（`design.md`、`build-design.md`、`trace.json`、`.cw/state.json`）提交进临时分支（强制暂存这 4 项以防被 `.gitignore` 忽略），并在快进 **Run Branch** 前校验它们真实存在于目标提交树中；无论单个 **Slice** 成功还是失败，临时工作区与临时切片分支都必须立即回收清理。 |
| `[D5]` | 失败即止与现场保全 | 任意 **Slice** 发生 Agent 非零退出、产物契约不合规或合入失败时，立即中止本次 **Run** 并以退出码 `1` 退出；已合入 **Run Branch** 的前置 **Slice** 保持完整，失败 **Slice** 的半成品绝不进入 **Run Branch**。 |

### 业务边界情况

| 场景 / 条件 | 预期行为 |
| --- | --- |
| `[EC1]` Agent 在 `build` 阶段自行完成了 `git commit`，或仅修改了临时工作区文件而未提交 | 两种行为均支持：若工作区有未提交或未跟踪改动，编排器自动 `git add -A` 并提交 `cw-loop: complete <slice-id>`；若 Agent 已自行提交且工作区洁净，编排器直接将该临时分支的新提交早合入 **Run Branch**。 |
| `[EC2]` `build` 校验通过，但临时分支相对 **Run Branch** 无任何新增提交且工作区无任何变更 | 视作空交付异常（`EMPTY_SLICE_COMMIT`）并中止 **Run**，防止无效空跑被误认为已完成交付。 |
| `[EC3]` 工程师在交互确认阶段取消/EOF，或待执行队列为空（0 个待执行 **Slice**） | 绝不创建 **Run Branch** 且不拉起临时工作区；待执行队列为空时，即使未提供 `--agent-cmd` 也直接以退出码 `0` 结束。 |
| `[EC4]` 第 $k$ 个 **Slice** 执行失败，但前 $k-1$ 个 **Slice** 已成功合入 **Run Branch** | 保留 **Run Branch** 及其上已完成的 $k-1$ 个 **Slice** 提交，仅清理第 $k$ 个 **Slice** 的临时工作区与临时分支，并在英文错误输出中报告 **Run Branch** 名称与已合入数量。 |
| `[EC5]` 目标仓库启动时处于 Detached HEAD 状态 | 允许基于当前 `HEAD` 提交创建新的 **Run Branch** 并正常执行；全程原 `HEAD` 指向保持不变。 |

<details>
<summary>Agent Guardrails: Technical-Defensive Edge Cases & Test Checklist (Not Required for Human Review)</summary>

- [ ] `--agent-cmd` 为纯空白字符串或包含未闭合引号导致 `shlex.split` 失败时，在创建 **Run Branch** 前报错 `INVALID_AGENT_CMD` 并退出 `1`。
- [ ] `--agent-cmd` 指定的程序不存在（`FileNotFoundError`）或无执行权限（`PermissionError`）时，捕获并转为 `AGENT_EXECUTION_FAILED`，确保 `finally` 块正常回收临时工作区与临时切片分支。
- [ ] 命令模板中若出现未支持的 `{unknown}` 占位符，提前报错 `INVALID_AGENT_CMD` 并退出 `1`，禁止使用 `shell=True`。
- [ ] `design.md` 或 `build-design.md` 仅包含空白字符时，判定为非空校验失败（`INVALID_DESIGN_ARTIFACTS` / `INVALID_BUILD_ARTIFACTS`）；`build` 阶段同步复验 `design.md` 未被破坏或删除。
- [ ] `trace.json` 或 `.cw/state.json` 为非合法 JSON、顶层非 JSON 对象（例如数组或字符串）或 `.cw/state.json` 缺少 `slices.<slice_id>.status` 时，判定为产物校验失败。
- [ ] 提交前对 4 项必需 CW 产物执行 `git add -f`，并在快进 **Run Branch** 前通过 `git cat-file -e <slice_head_sha>:<path>` 校验 4 项产物全部存在于最终提交树中；若缺失（例如 Agent 自行提交但漏提被 `.gitignore` 忽略的 `.cw/` 文件）则报错 `MISSING_COMMITTED_ARTIFACTS` 并中止。
- [ ] 临时工作区位于系统临时目录 `<tempfile.gettempdir()>/cw-loop-worktrees/<run-id>/<slice-id>`，清理使用 `git worktree remove --force <path>` 后再执行 `git branch -D <slice-branch>`；即使子进程抛异常或产物校验失败，也必须在 `finally` 中完成清理并移除空的 `<run-id>` 临时父目录。
- [ ] 原子快进更新 **Run Branch** 时若目标引用已被外部进程移动导致 `git update-ref` 失败，报错 `MERGE_FAILED` 并中止，绝不强行覆盖 **Run Branch**。
- [ ] 全部终端输出（进度、摘要、错误消息）保持纯英文，延续 Slice 01 `[D5]` 约束。

</details>

## 前提与关键取舍

> 注意：请先审阅以下默认假设与不可逆取舍；如有不同意见，请在阅读架构前直接提出。

### 假设

| 默认假设 | 考虑过的备选方案 | 假设不成立时的影响 |
| --- | --- | --- |
| `[T1]` 本切片继续保持 Python 3.11+ 零第三方依赖，用纯串行循环跑通隔离执行与早合入闭环；LangGraph 持久化与人工 **Interrupt** 留待 `loop-03` 引入 | 在 `loop-02` 提前安装 LangGraph 并将串行循环封装为无中断状态图 | `loop-03` 接入 LangGraph 时只需将 `execute_slice` 的 `design` / `build` / `merge` 步骤接入图节点，无需重写底层 Git 与 Agent 契约。 |
| `[T2]` `cw-loop` 在本切片直接通过文件存在性、非空校验与 JSON 结构校验验证 CW 产物，不跨进程调用 Node.js `cw-design` 校验脚本 | 在 Python 中定位并执行宿主机 Node.js `validate_draft.mjs` | 若后续需要在人工手改设计后复跑完整 Markdown 模板校验，可在 `loop-03` 增加可选外部校验器而不破坏当前产物门禁。 |
| `[T3]` 跨工具 CW 产物时机与 Schema 契约：`design` 阶段仅要求产出非空 `design.md`（为 `loop-03` 设计审批前 **Interrupt** 留出兼容空间）；`build` 阶段完成后必须具备非空 `design.md` 与 `build-design.md`、合法 JSON 对象 `trace.json`，以及 `.cw/state.json` 中 `slices.<slice_id>.status` 为 `completed`/`done` | 在 `design` 阶段即强校验 `trace.json` 或引入额外自定义状态文件 | 若上游 CW 技能变更产物路径或 `.cw/state.json` 字段结构，需同步更新 `agent.py` 校验规则；但与现行 `cw-design`/`cw-build` 产物时机完全对齐。 |
| `[T4]` 自动提交未暂存改动时依赖目标仓库已配置合理的 `.gitignore` 与可用的本地 Git 提交环境（`user.name`/`user.email`、签名及 hook 配置） | 仅按文件白名单提交或强制注入 `--no-verify` / 伪造 Git 作者 | 若仓库缺少 `.gitignore` 规则，测试缓存等临时文件可能被 `git add -A` 一并提交到 **Run Branch**；若本地 Git 未配身份或 hook 失败，合入阶段将按错误中止并提示。 |

### 不可逆取舍

| 决策项 | 选定方案 | 备选方案 | 理由与代价 |
| --- | --- | --- | --- |
| `[T5]` 无头 Coding Agent 调用契约 | 通过 `--agent-cmd`（回退 `CW_LOOP_AGENT_CMD`）传入命令字符串，经 `shlex.split` 解析（支持 `{phase}`、`{slice_id}`、`{worktree}` 可选占位符，禁用 `shell=True`），在隔离工作区 `cwd` 下运行并通过 `stdin` 传入结构化任务提示及 `CW_LOOP_*` 环境变量 | 内置 Claude/Codex/Gemini 厂商专用适配器，或通过 `shell=True` 拼接命令 | 统一适配主流无头 CLI 与确定性测试桩且无 shell 注入风险；代价是该命令与环境变量契约一旦确立，后续切片需保持兼容。 |
| `[T6]` **Run Branch** 与隔离工作区生命周期机制 | **Run Branch** 命名为 `cw-loop/run-<YYYYMMDD-HHMMSS>-<6位hex>`，隔离 `git worktree` 统一创建于系统临时目录 `<tempfile.gettempdir()>/cw-loop-worktrees/<run-id>/<slice-id>`，通过无检出 `git update-ref` 原子快进合入 **Run Branch** | 放在 `<repo>/.git/` 内部（会触发 Agent `.git/` 写保护及搜索工具忽略）或在主工作区直接 `git checkout` | 既保证主分支与主工作区零污染、无需改 `.gitignore`，又确保工作区绝对路径不含 `/.git/`；代价是本切片仅支持串行快进，`loop-06` 引入并发分叉后再扩展三方合并。 |

## 架构与数据

```python
# --- src/cw_loop/git_ops.py ---

@dataclass(frozen=True)
class SliceWorktree:
    # Responsibility: Holds the active isolated worktree path, temp branch, and base Run Branch SHA for a single slice execution.
    slice_id: str
    worktree_path: Path
    slice_branch: str
    base_commit: str

class GitOperationError(Exception):
    # Responsibility: Represents a deterministic Git setup, commit, merge, or cleanup failure with a machine-readable error code.
    code: str
    message: str

def create_run_branch(repo_root: Path, run_id: str) -> str:
    # Responsibility: Create an isolated Run Branch at current HEAD without checking it out or touching the main worktree.
    # Input: repo_root — e.g. Path("/tmp/demo-repo"); run_id — e.g. "20261229-061500-a1b2c3"
    # Output: created Run Branch name — e.g. "cw-loop/run-20261229-061500-a1b2c3", or raises GitOperationError

def create_slice_worktree(repo_root: Path, run_id: str, run_branch: str, slice_id: str) -> SliceWorktree:
    # Responsibility: Create an isolated git worktree and temporary branch anchored at the latest Run Branch HEAD.
    # Input: repo_root — e.g. Path("/tmp/demo-repo"); run_id — e.g. "20261229-061500-a1b2c3"; run_branch — e.g. "cw-loop/run-20261229-061500-a1b2c3"; slice_id — e.g. "loop-02-serial-slice-runner"
    # Output: SliceWorktree describing the created worktree and base SHA, or raises GitOperationError

def commit_and_merge_slice(
    repo_root: Path,
    run_branch: str,
    worktree: SliceWorktree,
    required_artifact_paths: tuple[str, ...],
) -> str:
    # Responsibility: Commit any uncommitted slice changes (force-staging required CW artifacts), verify non-empty delta and committed artifacts in tree, and atomically fast-forward Run Branch.
    # Input: repo_root — e.g. Path("/tmp/demo-repo"); run_branch — e.g. "cw-loop/run-20261229-061500-a1b2c3"; worktree — SliceWorktree for "loop-02-serial-slice-runner"; required_artifact_paths — e.g. (".cw/slices/loop-02/design.md", ".cw/slices/loop-02/build-design.md", ".cw/slices/loop-02/trace.json", ".cw/state.json")
    # Output: new Run Branch HEAD commit SHA — e.g. "9f8e7d6c5b4a3210...", or raises GitOperationError

def cleanup_slice_worktree(repo_root: Path, worktree: SliceWorktree) -> None:
    # Responsibility: Force-remove the temporary git worktree and delete its temporary slice branch.
    # Input: repo_root — e.g. Path("/tmp/demo-repo"); worktree — SliceWorktree for "loop-02-serial-slice-runner"
    # Output: None (best-effort removal of empty run worktree parent directory)


# --- src/cw_loop/agent.py ---

class AgentPhase(str, Enum):
    # Responsibility: Identifies the execution stage passed to the headless Coding Agent.
    DESIGN = "design"
    BUILD = "build"

@dataclass(frozen=True)
class AgentInvocation:
    # Responsibility: Captures the resolved command template and target context for a single headless agent subprocess call.
    phase: AgentPhase
    slice_id: str
    worktree_path: Path
    run_branch: str
    repo_root: Path

class AgentContractError(Exception):
    # Responsibility: Represents a missing/invalid agent command, non-zero agent exit, or CW artifact contract violation.
    code: str
    message: str

def resolve_agent_command(cli_agent_cmd: str | None) -> str:
    # Responsibility: Resolve and validate the headless agent command template from CLI flag or CW_LOOP_AGENT_CMD env var.
    # Input: cli_agent_cmd — e.g. "python3 /tmp/stub_agent.py" or None
    # Output: validated non-empty command template string — e.g. "python3 /tmp/stub_agent.py", or raises AgentContractError

def run_headless_agent(command_template: str, invocation: AgentInvocation) -> None:
    # Responsibility: Execute the configured headless agent in the slice worktree with standard env vars and stdin prompt, enforcing exit code 0.
    # Input: command_template — e.g. "claude -p"; invocation — AgentInvocation(phase=AgentPhase.DESIGN, slice_id="loop-02-serial-slice-runner", ...)
    # Output: None on exit code 0, or raises AgentContractError("AGENT_EXECUTION_FAILED", ...)

def verify_design_artifacts(worktree_path: Path, slice_id: str) -> None:
    # Responsibility: Verify deterministic design-phase CW artifact (non-empty design.md).
    # Input: worktree_path — e.g. Path("/tmp/cw-loop-worktrees/20261229-061500-a1b2c3/loop-02"); slice_id — e.g. "loop-02-serial-slice-runner"
    # Output: None if valid, or raises AgentContractError("INVALID_DESIGN_ARTIFACTS", ...)

def verify_build_artifacts(worktree_path: Path, slice_id: str) -> None:
    # Responsibility: Verify full build-phase CW artifacts (non-empty design.md & build-design.md, valid JSON object trace.json, completed status in .cw/state.json).
    # Input: worktree_path — e.g. Path("/tmp/cw-loop-worktrees/20261229-061500-a1b2c3/loop-02"); slice_id — e.g. "loop-02-serial-slice-runner"
    # Output: None if valid, or raises AgentContractError("INVALID_BUILD_ARTIFACTS", ...)


# --- src/cw_loop/runner.py ---

@dataclass(frozen=True)
class SliceExecutionRecord:
    # Responsibility: Records the completed commit outcome for a single slice merged into Run Branch.
    slice_id: str
    merged_commit: str

@dataclass(frozen=True)
class RunResult:
    # Responsibility: Summarizes the final outcome of a serial loop execution on a Run Branch.
    run_id: str
    run_branch: str
    completed_slices: tuple[SliceExecutionRecord, ...]
    failed_slice_id: str | None
    error_code: str | None
    error_message: str | None

def run_serial_loop(scope: RunScope, agent_cmd: str) -> RunResult:
    # Responsibility: Create the Run Branch and execute each queued slice serially in topological order with isolated worktrees and early merges.
    # Input: scope — confirmed RunScope with queued slices; agent_cmd — validated command string e.g. "python3 stub.py"
    # Output: RunResult with Run Branch name, merged slice records, and optional failure details
```

```mermaid
flowchart TD
    start["Confirm RunScope & Resolve Agent Cmd"] --> createBranch["Create Run Branch at HEAD (no checkout)"]
    createBranch --> nextSlice{"Next queued slice?"}
    nextSlice -->|No| done["Return RunResult (all merged)"]
    nextSlice -->|Yes| mkWt["Create isolated worktree from Run Branch"]
    mkWt --> design["Run headless agent (design) & verify artifacts"]
    design -->|Pass| build["Run headless agent (build) & verify artifacts"]
    design -->|Fail| failCleanup["Cleanup worktree & temp branch"]
    build -->|Pass| merge["Commit if dirty & fast-forward Run Branch"]
    build -->|Fail| failCleanup
    merge -->|Pass| okCleanup["Cleanup worktree & temp branch"]
    merge -->|Fail| failCleanup
    okCleanup --> nextSlice
    failCleanup --> abort["Return RunResult (aborted, Run Branch kept)"]
```

### 影响范围

- 🟢 **新增**
  - `src/cw_loop/git_ops.py`
  - `src/cw_loop/agent.py`
  - `src/cw_loop/runner.py`
  - `tests/test_runner.py`
- 🟡 **修改**
  - `src/cw_loop/cli.py`
  - `tests/test_cli.py`

<details>
<summary>Agent Guardrails: Mechanical Details & File Layouts (Not Required for Human Review)</summary>

```text
1. Run ID & Branch / Worktree Naming:
   - run_id: UTC timestamp + 6-char hex, e.g. "20261229-061500-a1b2c3"
   - run_branch: f"cw-loop/run-{run_id}"
   - slice_branch: f"cw-loop/work-{run_id}-{slice_id}"
   - worktree_base_dir: Path(tempfile.gettempdir()) / "cw-loop-worktrees" / run_id
   - worktree_path: worktree_base_dir / slice_id  (never inside <repo>/.git/ so agent & search tools never hit /.git/ guardrails)

2. Git Commands (Zero Main-Worktree Mutation):
   - Create Run Branch: `git -C <repo_root> branch <run_branch> HEAD`
   - Resolve Run Branch SHA: `git -C <repo_root> rev-parse refs/heads/<run_branch>`
   - Create Slice Worktree: `git -C <repo_root> worktree add -b <slice_branch> <worktree_path> <run_branch>`
   - Required CW artifacts for slice (relative POSIX paths):
       `.cw/slices/<slice_id>/design.md`
       `.cw/slices/<slice_id>/build-design.md`
       `.cw/slices/<slice_id>/trace.json`
       `.cw/state.json`
   - Stage & commit if worktree has uncommitted/untracked changes OR any required artifact is untracked/ignored:
       `git -C <worktree_path> add -A`
       `git -C <worktree_path> add -f <required_artifact_paths...>`
       Check `git -C <worktree_path> diff --cached --quiet`; if staged changes exist, run `git -C <worktree_path> commit -m "cw-loop: complete <slice_id>"`
   - Verify non-empty delta: `slice_head_sha != worktree.base_commit` (else raise GitOperationError("EMPTY_SLICE_COMMIT", ...))
   - Verify all 4 required CW artifacts exist in target commit tree:
       for each rel_path in required_artifact_paths:
         `git -C <repo_root> cat-file -e <slice_head_sha>:<rel_path>` (if non-zero, raise GitOperationError("MISSING_COMMITTED_ARTIFACTS", ...))
   - Verify fast-forward ancestry: `git -C <repo_root> merge-base --is-ancestor <worktree.base_commit> <slice_head_sha>`
   - Atomic fast-forward update: `git -C <repo_root> update-ref refs/heads/<run_branch> <slice_head_sha> <worktree.base_commit>`
   - Cleanup (always in finally):
       `git -C <repo_root> worktree remove --force <worktree_path>`
       `git -C <repo_root> branch -D <slice_branch>`
       Remove empty `<tempfile.gettempdir()>/cw-loop-worktrees/<run_id>` if no children remain.

3. Headless Agent Invocation Contract:
   - Allowed placeholders in `--agent-cmd`: `{phase}`, `{slice_id}`, `{worktree}`.
   - Tokenize with `shlex.split(command_template)` and apply placeholder replacement per token (never `shell=True`).
   - Environment variables injected on top of `os.environ.copy()`:
       CW_LOOP_PHASE="design" | "build"
       CW_LOOP_SLICE_ID="<slice_id>"
       CW_LOOP_WORKTREE="<absolute worktree_path>"
       CW_LOOP_RUN_BRANCH="<run_branch>"
       CW_LOOP_REPO_ROOT="<absolute repo_root>"
   - Structured stdin prompt (UTF-8):
       Phase: design|build
       Slice ID: <slice_id>
       Slice Spec: .cw/slices/<slice_id>/slice.md
       Instructions:
         - design: Read .cw/slices/<slice_id>/slice.md and current repository code/artifacts, then produce .cw/slices/<slice_id>/design.md.
         - build: Read .cw/slices/<slice_id>/design.md, implement and verify the slice, produce .cw/slices/<slice_id>/build-design.md and .cw/slices/<slice_id>/trace.json, and mark slices.<slice_id>.status as "completed" in .cw/state.json.

4. Deterministic CW Artifact Verification:
   - Design phase (`verify_design_artifacts`):
     - `.cw/slices/<slice_id>/design.md` exists and `.read_text(encoding="utf-8").strip() != ""`
   - Build phase (`verify_build_artifacts`):
     - `.cw/slices/<slice_id>/design.md` exists and `.read_text(encoding="utf-8").strip() != ""`
     - `.cw/slices/<slice_id>/build-design.md` exists and `.read_text(encoding="utf-8").strip() != ""`
     - `.cw/slices/<slice_id>/trace.json` exists, parses as JSON `dict`
     - `.cw/state.json` exists, parses as JSON `dict`, and `slices.<slice_id>.status` (case-insensitive) is in `{"completed", "done"}`

5. CLI Integration (`src/cw_loop/cli.py`):
   - `cw-loop run` order of checks:
     1. `build_run_scope(repo_path, skip_ids=parsed_args.skip)`
     2. Print `format_scope_preview(scope)`
     3. If `len(scope.queued_ids()) == 0`: print `"No queued slices remain."` and return `0`
     4. `agent_cmd = resolve_agent_command(parsed_args.agent_cmd)` (fail fast with exit `1` before interactive prompt if missing/invalid)
     5. Confirm scope (`--yes` or `run_interactive_confirmation` returning updated `RunScope | None`; if cancelled/EOF return `2`; if user skipped all remaining slices during interaction, return `0` without creating Run Branch)
     6. Execute `run_serial_loop(confirmed_scope, agent_cmd)`
     7. Print per-slice progress and final English summary; return `0` on full completion or `1` on failure.
```

</details>
