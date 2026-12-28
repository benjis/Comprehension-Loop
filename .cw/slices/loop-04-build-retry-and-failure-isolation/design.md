# 04: 构建失败自动重试与单 Slice 故障隔离

## 目标与范围

为 `cw-loop` 的构建与验证阶段增加有界自动重试和单 **Slice** 故障隔离。当某个 **Slice** 首次构建或产物校验失败时，编排器自动提取失败摘要并在洁净工作区重跑一次构建；若连续两次失败，则停止自动重试并仅挂起该 **Slice** 触发局部构建失败 **Interrupt**（支持重试、跳过、暂挂并继续其他无依赖 **Slice**、中止或退出保存），同时保证无依赖关系的 **Slice** 可继续完成交付，而依赖该失败 **Slice** 的下游 **Slice** 保持阻塞直至问题解决。

<details>
<summary>Extracted Requirements (R1..Rn)</summary>

- **R1**: 当某个 **Slice** 首次构建或确定性产物验证失败时，编排器自动附带本次失败摘要重新触发一次构建；若第二次成功，则按正常流程合入 **Run Branch**，无需人工介入。
- **R2**: 若连续两次构建或验证均失败，编排器停止自动重试，仅将当前 **Slice** 标记为失败并挂起，触发局部构建失败 **Interrupt**，提供重试、跳过、暂挂继续、中止或退出保存的选择。
- **R3**: 当某个 **Slice** 处于失败挂起状态时，与其无依赖关系的其他 **Slice** 不受阻塞，可继续独立完成设计、构建与合入；直接或间接依赖该失败 **Slice** 的下游 **Slice** 保持阻塞，直至该失败 **Slice** 重试成功或被显式跳过。

</details>

<details>
<summary>Agent Guardrails: Out of Scope / Non-Goals (Not Required for Human Review)</summary>

- 不实现多 **Slice** 并发执行与 **Blast Radius** 串行降级调度（留待 `loop-05-parallel-dispatch-and-blast-radius`）。
- 不实现 Git 合并冲突自动解决与强制重验（留待 `loop-06-auto-merge-conflict-resolution`）。
- 不实现全局状态查询子命令 `status` 与 **Run Summary**（留待 `loop-07-status-and-run-summary`）。
- 不新增可配置的重试次数 CLI 参数或环境变量（v1 固定为自动重试 1 次、总计最多 2 次自动尝试）。

</details>

## 用法

本切片不新增 CLI 子命令或命令行参数，沿用现有 `cw-loop run` 与 `cw-loop resume`。

```text
# 场景 1：首次构建/校验失败，自动附带失败摘要重试一次并自愈成功 (exit code 0)
$ cw-loop run --repo /path/to/repo --yes --agent-cmd "claude -p"
...
[1/2] slice-a: design -> approved
[1/2] slice-a: build -> failed (attempt 1: [AGENT_EXECUTION_FAILED] pytest failed: test_login) — retrying once with failure summary...
[1/2] slice-a: design -> approved | build -> ok (attempt 2) | merged into cw-loop/run-20261229-090000-a1b2c3
...
Run completed: 2/2 slice(s) merged into cw-loop/run-20261229-090000-a1b2c3 (main branch untouched).

# 场景 2：连续两次构建失败 -> 触发局部 Build Failure Interrupt -> 选择暂挂 [d] 让无依赖 Slice 继续，下游保持阻塞 (exit code 0)
[1/3] slice-a: build -> failed (attempt 1: [INVALID_BUILD_ARTIFACTS] missing build-design.md) — retrying once with failure summary...
[1/3] slice-a: build -> failed (attempt 2: [INVALID_BUILD_ARTIFACTS] missing build-design.md)

--- Build Failure Interrupt: slice-a ---
Attempts: 2
Failure summary: [INVALID_BUILD_ARTIFACTS] Slice 'slice-a' missing required non-empty .cw/slices/slice-a/build-design.md.
Blocked downstream slices: slice-b
Decision [t] retry / [s] skip / [d] defer (continue independent slices) / [x] abort / [q] quit & save: d
[1/3] slice-a: suspended (failed); downstream blocked: slice-b. Continuing independent slices...
[2/3] slice-c: design -> ready for review (attempt 1)
...
[2/3] slice-c: design -> approved | build -> ok | merged into cw-loop/run-20261229-090000-a1b2c3
Run paused (20261229-090000-a1b2c3): 1/3 completed, 1 failed (slice-a), 1 blocked (slice-b).
Resume later with:
  cw-loop resume --repo /path/to/repo 20261229-090000-a1b2c3

# 场景 3：稍后执行 resume 解决失败 Slice -> 重试成功后下游 slice-b 自动解除阻塞并完成 (exit code 0)
$ cw-loop resume --repo /path/to/repo 20261229-090000-a1b2c3
Resuming Run 20261229-090000-a1b2c3 on cw-loop/run-20261229-090000-a1b2c3 (1/3 completed)
--- Build Failure Interrupt: slice-a ---
...
Decision [t] retry / [s] skip / [d] defer (continue independent slices) / [x] abort / [q] quit & save: t
[1/3] slice-a: design -> approved | build -> ok (attempt 3) | merged into cw-loop/run-20261229-090000-a1b2c3
[3/3] slice-b: design -> ready for review (attempt 1)
...
Run completed: 3/3 slice(s) merged into cw-loop/run-20261229-090000-a1b2c3 (main branch untouched).
```

## 核心业务逻辑

> 注意：以下核心规则与边界行为不可随意妥协，如有异议请在此处提出。

### 核心规则

| 编号 | 规则 | 核心要求 |
| --- | --- | --- |
| `[D1]` | 有界单次自动重试 | 当某个 **Slice** 首次构建或产物验证失败时，编排器自动附带本次失败摘要再执行一次构建；总自动尝试上限严格为 2 次，绝不无限重试。第二次成功则直接合入 **Run Branch**，不打扰人类。 |
| `[D2]` | 失败摘要透传 | 每次自动重试或人工触发的构建重试，编排器必须将最近一次失败的错误码与截断后的关键错误输出作为失败摘要传给无头 Agent，确保 Agent 知道上次为何失败。 |
| `[D3]` | 构建失败局部 Interrupt 决策 | 连续两次构建或验证失败后，编排器将当前 **Slice** 标记为 `failed`、清理其临时工作区，并触发局部构建失败 **Interrupt**。人类可选择：`retry`（带最新失败摘要再试一次，不叠加自动重试）、`skip`（标记跳过并告警下游）、`defer`（保持该 **Slice** 挂起并继续推进其他无依赖 **Slice**）、`abort`（中止整个 **Run**，退出码 `2`）或 `quit`（保存断点并退出，退出码 `0`）。 |
| `[D4]` | DAG 级联阻塞与故障隔离 | 调度器仅选择所有前置依赖均已 `completed` 或 `skipped` 的就绪 **Slice** 执行。当某个 **Slice** 处于 `failed` 挂起状态时，所有直接或间接依赖它的下游 **Slice** 必须保持阻塞，绝不启动设计或构建；与其无依赖关系的其他 **Slice** 不受影响，照常完成设计、审批、构建与合入。 |
| `[D5]` | 挂起状态持久化与跨会话恢复 | `failed` 状态、累计构建尝试次数与失败摘要实时写入 SQLite 检查点。当所有无依赖 **Slice** 执行完毕且仍有 `failed` **Slice** 未解决时，**Run** 自动进入 `paused` 状态退出（退出码 `0`）；后续 `cw-loop resume` 会重新弹出该 `failed` **Slice** 的构建失败 **Interrupt**，一旦重试成功或被跳过，被阻塞的下游 **Slice** 立即恢复就绪并继续执行。 |

### 业务边界情况

| 场景 / 条件 | 预期行为 |
| --- | --- |
| `[EC1]` 人工选择 `retry` 后再次失败 | 单次人工 `retry` 只执行 1 次构建尝试（不再触发额外自动重试）；若仍失败，更新失败摘要与尝试次数后直接回到该 **Slice** 的构建失败 **Interrupt**。 |
| `[EC2]` 构建成功但 Git 合入失败 | `commit_and_merge_slice` 抛出 Git 错误时不消耗自动构建重试（重跑构建无法修复合入问题），直接将 **Slice** 标记为 `failed`、附带 Git 错误摘要并触发构建失败 **Interrupt**。非构建阶段的 Git 环境错误（如创建隔离工作区失败）则直接向上抛出并由 CLI 以退出码 `1` 快速失败，绝不写入 `failed` 误触构建重试。 |
| `[EC3]` 独立 **Slice** 先行合入导致 **Run Branch** 前进后重试旧失败 **Slice** | 重试（或 `resume` 后重试）挂起的 `failed` **Slice** 时，编排器基于当前最新 **Run Branch** 提交重建洁净工作区并恢复已批准的 `design.md` 快照，避免因基线过期导致快进合入失败。 |
| `[EC4]` 构建失败 **Interrupt** 期间输入 `EOF` 或 `Ctrl-C` | 等价于 `quit`：保持该 **Slice** 为 `failed` 并把 **Run** 标记为 `paused`，输出 `cw-loop resume` 恢复命令后以退出码 `0` 退出。 |
| `[EC5]` 进程在构建第 1 次或第 2 次尝试中途崩溃后执行 `resume` | 每次构建尝试启动前递增 `build_attempts` 并落盘；崩溃恢复 `BUILDING` 状态时直接重跑该次中断的尝试而**不重复递增**计数，确保第 1 次崩溃仍保留自动重试机会，第 2 次崩溃仍严格止步于 2 次上限并进入构建失败 **Interrupt**。 |

<details>
<summary>Agent Guardrails: Technical-Defensive Edge Cases & Test Checklist (Not Required for Human Review)</summary>

- [ ] 无头 Agent 非零退出时，`stderr` 与 `stdout` 均非空时必须合并保留两者尾部内容（总上限最多 20 行 / 2000 字符），避免 `stderr` 仅含无关警告时丢失 `stdout` 中的真实测试报错（如 `pytest`）；单侧为空时仅截取非空侧尾部。
- [ ] 自动重试前若第 1 次失败的构建污染或删除了工作区内的 `design.md`，重建洁净工作区并回写 `design_snapshot` 必须保证已批准设计完好无损。
- [ ] `defer` 仅在当前进程会话内生效（不跨 `resume` 永久静默），重新执行 `cw-loop resume` 时必须再次弹出 `failed` **Slice** 的构建失败 **Interrupt**。
- [ ] 兼容已有 `loop-03` 创建的 `runs.sqlite3`：打开数据库时检测 `slice_states` 是否缺少 `build_attempts` 列，若缺失则原地 `ALTER TABLE ... ADD COLUMN build_attempts INTEGER NOT NULL DEFAULT 0`。
- [ ] 多层传递依赖（如 `A -> B -> C`）中 `A` 失败挂起时，`B` 与 `C` 均计入被阻塞下游且均不被调度；独立 `D` 照常完成；`A` 恢复成功后按 `B -> C` 顺序完成。
- [ ] 任何分支路径（首次失败后重试成功、连续两次失败、`defer`、`skip`、`abort`、`quit`）结束后均不残留多余临时 worktree，且仓库主分支保持未修改。

</details>

## 前提与关键取舍

> 注意：请优先审阅以下默认假设与不可逆取舍；如有分歧请先提出，再看下方架构。

### 假设

| 假设（默认方案） | 备选方案 | 假设错误的影响 |
| --- | --- | --- |
| `[T1]` 自动重试与人工重试均基于最新 **Run Branch** 重建洁净工作区并恢复已批准的 `design.md` 快照，而非在失败的脏工作区上原地修补。 | 保留失败工作区让 Agent 原地增量修复。 | 若某 Agent 严重依赖失败现场的半成品代码，重头实现可能略增耗时；但可彻底消除脏 `.cw/state.json` 污染与 **Run Branch** 基线过期问题。 |
| `[T2]` 失败 **Slice** 触发构建失败 **Interrupt** 后，人类需主动选择 `defer` 才继续执行其他无依赖 **Slice**；当剩余无依赖 **Slice** 全部完成后以 `paused` 退出（退出码 `0`）等待下次 `resume`。 | 首次双失败时不弹 Interrupt、静默先跑完其他无依赖 **Slice** 再统一弹 Interrupt，或以退出码 `1` 结束。 | 若用户习惯完全无人值守先跑完所有独立 **Slice**，需要在首个失败处输入一次 `d`；但避免在串行终端里无提示跳过失败。 |
| `[T3]` 在构建失败 **Interrupt** 中选择 `skip` 跳过失败 **Slice** 后，沿用 `loop-03` 语义：输出受影响下游警告并允许下游继续就绪执行。 | 跳过失败 **Slice** 后连带阻塞或级联跳过所有下游 **Slice**。 | 若人类误以为 `skip` 会阻止下游执行，可能触发下游在缺少上游代码的情况下开始设计；若希望保留下游阻塞应选择 `defer` 而非 `skip`。 |

### 不可逆取舍

| 决策 | 已选方案 | 备选方案 | 理由与代价 |
| --- | --- | --- | --- |
| `[T4]` `runs.sqlite3` 表结构扩展 | 在 `slice_states` 表新增 `build_attempts INTEGER NOT NULL DEFAULT 0` 列（启动时自动兼容迁移旧库）。 | 单独新建 `build_attempts` 历史表。 | 单列即可精确支持有界重试与崩溃恢复且零额外连接开销；代价是不持久化每次历史失败的完整日志（日志隔离留待 `loop-05`）。 |
| `[T5]` 构建失败摘要透传契约 | 通过 `AgentInvocation.failure_summary`、环境变量 `CW_LOOP_FAILURE_SUMMARY` 及 `stdin` 提示词中的 `Previous Build Failure Summary:` 段落透传。 | 复用 `CW_LOOP_FEEDBACK` 环境变量同时承载设计意见与构建报错。 | 明确区分人类设计修订反馈与机器构建失败摘要，避免下游包装脚本混淆阶段语义；一旦外部脚本依赖该变量名即构成契约。 |

## 架构与数据

```text
# src/cw_loop/checkpoint.py
dataclass SliceState (modified):
  # Responsibility: 单个 Slice 在一次 Run 中的持久化状态快照，新增 build_attempts 记录累计构建尝试次数

# src/cw_loop/agent.py
dataclass AgentInvocation (modified):
  # Responsibility: 封装单次无头 Agent 调用的上下文，新增 failure_summary 承载上次构建/校验失败摘要

def format_agent_failure_detail(stderr_text: str, stdout_text: str) -> str:
  # Responsibility: 从非零退出的 Agent 输出中提取截断后的高信号失败摘要（双侧均非空时合并保留两者尾部）
  # Input: Agent 进程的 stderr 与 stdout 文本 — e.g., stderr_text="DeprecationWarning: old api", stdout_text="FAILED tests/test_a.py::test_x\nAssertionError"
  # Output: 截断至最多 20 行 / 2000 字符的摘要文本 — e.g., "stderr:\nDeprecationWarning: old api\nstdout:\nFAILED tests/test_a.py::test_x\nAssertionError"

# src/cw_loop/runner.py
enum BuildDecisionAction(str, Enum):
  # Responsibility: 人类在构建失败 Interrupt 中可选的五种显式决策（RETRY / SKIP / DEFER / ABORT / QUIT）

dataclass BuildInterruptContext:
  # Responsibility: 传递给构建失败 Interrupt 回调的只读展示上下文（含尝试次数、失败摘要与被阻塞下游列表）

dataclass BuildDecision:
  # Responsibility: 封装人类在构建失败 Interrupt 中返回的决策动作

dataclass RunResult (modified):
  # Responsibility: 一次 run/resume 结束后的聚合结果，新增 total_slices、failed_slices 与 blocked_slices 以表达局部故障隔离

def run_serial_loop(
    scope: RunScope,
    agent_cmd: str,
    on_design_interrupt: Callable[[DesignInterruptContext], DesignDecision],
    on_build_interrupt: Callable[[BuildInterruptContext], BuildDecision],
    on_event: Callable[[str], None] | None = None,
) -> RunResult:
  # Responsibility: 创建 Run Branch 与检查点，按 DAG 就绪顺序调度 Slice，执行设计审批、有界构建重试与单 Slice 故障隔离
  # Input: 已确认的 RunScope、Agent 命令模板、设计/构建中断回调 — e.g., scope(3 queued slices), "claude -p", prompt_design_decision, prompt_build_decision
  # Output: 聚合执行结果 RunResult — e.g., RunResult(status=RunStatus.PAUSED, completed_slices=(slice-c,), failed_slices=("slice-a",), blocked_slices=("slice-b",))

def resume_run(
    repo_root: Path,
    on_design_interrupt: Callable[[DesignInterruptContext], DesignDecision],
    on_build_interrupt: Callable[[BuildInterruptContext], BuildDecision],
    run_id: str | None = None,
    cli_agent_cmd: str | None = None,
    on_event: Callable[[str], None] | None = None,
) -> RunResult:
  # Responsibility: 恢复挂起或崩溃的 Run，优先处理未解决的设计/构建 Interrupt 并在解阻后推进下游 Slice
  # Input: 目标仓库路径、设计/构建中断回调与可选 run_id — e.g., Path("/repo"), prompt_design_decision, prompt_build_decision, "20261229-090000-a1b2c3"
  # Output: 恢复后的 RunResult — e.g., RunResult(status=RunStatus.COMPLETED, completed_slices=(slice-c, slice-a, slice-b), failed_slices=(), blocked_slices=())

# src/cw_loop/cli.py
def prompt_build_decision(context: BuildInterruptContext) -> BuildDecision:
  # Responsibility: 在终端渲染构建失败摘要与受阻下游列表，读取并校验人类决策（EOF/Ctrl-C 映射为 QUIT）
  # Input: BuildInterruptContext — e.g., BuildInterruptContext(slice_id="slice-a", build_attempts=2, failure_summary="[INVALID_BUILD_ARTIFACTS] ...", blocked_downstream=("slice-b",))
  # Output: BuildDecision — e.g., BuildDecision(action=BuildDecisionAction.DEFER)
```

```mermaid
flowchart TD
    pick["挑选下一个就绪 Slice (所有前置依赖 completed/skipped)"]
    build1["构建尝试 (洁净工作区 + design.md)"]
    check{"构建与产物校验通过?"}
    merge["合入 Run Branch -> COMPLETED"]
    canRetry{"构建错误且 build_attempts < 2?"}
    autoRetry["附带失败摘要重建工作区 -> 自动重试一次"]
    failState["标记 FAILED 并清理工作区 -> 触发 Build Failure Interrupt"]
    decision{"人类决策"}
    manualRetry["附带失败摘要重建工作区 -> 单次人工重试"]
    skipSlice["标记 SKIPPED 并告警下游"]
    deferSlice["本会话暂挂 FAILED (下游保持阻塞)"]
    abortRun["Run -> ABORTED (exit 2)"]
    quitRun["Run -> PAUSED (exit 0)"]
    moreReady{"仍有就绪独立 Slice?"}
    hasFailed{"仍有未解决 FAILED Slice?"}
    doneRun["Run -> COMPLETED (exit 0)"]

    pick --> build1 --> check
    check -- "通过" --> merge --> moreReady
    check -- "失败" --> canRetry
    canRetry -- "是" --> autoRetry --> build1
    canRetry -- "否" --> failState --> decision
    decision -- "retry" --> manualRetry --> build1
    decision -- "skip" --> skipSlice --> moreReady
    decision -- "defer" --> deferSlice --> moreReady
    decision -- "abort" --> abortRun
    decision -- "quit / EOF" --> quitRun
    moreReady -- "是" --> pick
    moreReady -- "否" --> hasFailed
    hasFailed -- "是" --> quitRun
    hasFailed -- "否" --> doneRun
```

### 影响范围

- 🟡 **修改**
  - `src/cw_loop/checkpoint.py` — `SliceState` 与 `slice_states` 表新增 `build_attempts` 字段及旧库平滑加列逻辑。
  - `src/cw_loop/agent.py` — `AgentInvocation` 新增 `failure_summary`，补充 `CW_LOOP_FAILURE_SUMMARY`、`stdin` 失败摘要段与 `stdout`/`stderr` 截断提取。
  - `src/cw_loop/runner.py` — 将线性 `for` 循环替换为 DAG 就绪调度循环，实现有界 1 次自动重试、构建失败 Interrupt 循环与单 **Slice** 故障隔离。
  - `src/cw_loop/cli.py` — 新增 `prompt_build_decision` 交互提示，更新 `render_run_outcome` 展示 `failed_slices` 与 `blocked_slices`。
  - `tests/test_checkpoint.py`、`tests/test_runner.py`、`tests/test_cli.py` — 补充自动重试自愈、双失败中断决策、单 **Slice** 故障隔离与跨会话恢复解阻测试，并同步更新现有调用方签名。
- 🔴 **删除**
  - `src/cw_loop/runner.py` — 移除旧版线性遍历失败即整体 `RunStatus.FAILED` 中止的分支，以及 `RunResult.failed_slice_id` / `error_code` / `error_message` 过时单故障字段。

<details>
<summary>Agent Guardrails: Mechanical Details & File Layouts (Not Required for Human Review)</summary>

```text
1. SQLite Schema 扩展 (runs.sqlite3):
   - slice_states 新增列: build_attempts INTEGER NOT NULL DEFAULT 0
   - 迁移逻辑: 在 initialize_checkpoint_schema 中执行 PRAGMA table_info(slice_states)，
     若不含 "build_attempts" 则执行 ALTER TABLE slice_states ADD COLUMN build_attempts INTEGER NOT NULL DEFAULT 0。

2. 环境变量与 stdin 提示词契约 (src/cw_loop/agent.py):
   - 环境变量名: CW_LOOP_FAILURE_SUMMARY
     * 当 invocation.phase == AgentPhase.BUILD 且 invocation.failure_summary 非空时写入（strip 后）；
     * 否则从子进程环境中移除，避免污染其他阶段。
   - stdin 提示词（仅 phase == BUILD 且 failure_summary 非空时追加）:
     Previous Build Failure Summary:
       <failure_summary>
     Fix the failure above, complete the implementation and verification, and ensure all required CW artifacts are valid.
   - 失败输出截断上限: MAX_FAILURE_SUMMARY_LINES = 20, MAX_FAILURE_SUMMARY_CHARS = 2000。
     * 当 stderr 与 stdout 均非空时，按尾部优先合并保留两侧内容（先各自取尾部再合入总上限），避免无关 stderr 警告吞掉 stdout 测试失败详情。

3. DAG 调度与阻塞计算 (src/cw_loop/runner.py):
   - 依赖满足判定: 对候选 PENDING Slice 的每个 dep in slice.blocked_by，
     若 dep 不在本次 Run 的 slice_map 中（表示 Run 启动前已完成或被用户预跳过），
     或 slice_map[dep].status in {SliceStatus.COMPLETED, SliceStatus.SKIPPED}，则视为满足。
   - 受阻下游计算: 对给定 failed_slice_id，沿 blocked_by 反向做 BFS/DFS 收集所有直接或间接依赖它的
     非 COMPLETED/非 SKIPPED 下游 Slice（按 order_index 排序），用于 Interrupt 提示与 RunResult.blocked_slices。
   - 调度优先级（每次循环）:
     1) 已处于进行中状态（DESIGNING / AWAITING_DESIGN_APPROVAL / DESIGN_APPROVED / BUILDING）的 Slice；
     2) 未在当前会话 deferred_slice_ids 中的 FAILED Slice（确保 resume 时立即呈现上次挂起的失败 Slice）；
     3) 按 order_index 首个所有前置依赖已满足的 PENDING Slice；
     4) 无可调度 Slice 时：若存在 FAILED Slice 则以 RunStatus.PAUSED 返回，否则以 RunStatus.COMPLETED 返回。

4. 自动重试计数与异常归属边界:
   - MAX_AUTO_BUILD_ATTEMPTS = 2（首次尝试 attempt 1 + 自动重试 attempt 2）。
   - build_attempts 递增时机: 每次启动构建尝试进入 BUILDING 状态落盘前递增 build_attempts；
     当 resume 恢复已处于 BUILDING 状态的崩溃断点时，基于已有 build_attempts 直接重跑本次尝试（不再重复递增）。
   - 仅构建/验证阶段抛出的 AgentContractError（run_headless_agent 或 verify_build_artifacts）触发自动重试；
     合入阶段抛出的 GitOperationError（commit_and_merge_slice）直接转入 FAILED 与 Build Failure Interrupt；
     非构建阶段抛出的 GitOperationError（如创建或重建工作区失败）直接向上抛出由 CLI 以退出码 1 快速失败，绝不写入 SliceStatus.FAILED。
   - 每次重试前统一执行 recreate_clean_worktree(repo_root, run_id, run_branch, slice_state)
     并回写 design_snapshot 到 .cw/slices/<slice_id>/design.md。
   - BuildInterruptContext 渲染:
     * Attempts: <build_attempts>
     * Failure summary: <failure_summary>
     * Blocked downstream slices: <comma-separated or "none">
```

</details>
