# 05: 并发调度、Blast Radius 串行降级与日志隔离

## 目标与范围

为 `cw-loop` 引入面向无依赖就绪 **Slice** 的多工作区并发调度、基于 **Blast Radius** 的自动串行降级以及按 **Slice** 隔离的过程日志落盘。当多个 **Slice** 同时就绪时，编排器在各自隔离工作区中并行执行 **Rolling Design**，待整批并发活动完全定格后再按确定性顺序逐一弹出设计 **Interrupt**；审批通过后自动比对各 **Slice** 声明的 **Blast Radius**，无文件交集则并行构建并合入 **Run Branch**，存在交集则自动拆波降级为串行构建与早合入，同时将每个 **Slice** 的子进程原始输出独立落盘以防冲乱主终端。

<details>
<summary>Extracted Requirements (R1..Rn)</summary>

- **R1**: 当依赖图中同时存在多个无前置阻塞的就绪 **Slice** 且各自 **Blast Radius** 互不重叠时，编排器在各自独立隔离工作区中并行完成设计与构建，并全部成功合入 **Run Branch**（User Story #11）。
- **R2**: 当同一批并发 **Slice** 的 **Blast Radius** 存在文件交集时，编排器自动将重叠的 **Slice** 降级为串行依次构建与早合入 **Run Branch**，避免并发写入同一文件边界（User Story #11）。
- **R3**: 并发执行期间，每个 **Slice** 的无头 Coding Agent 原始过程输出各自独立落盘保存，主终端仅展示简洁状态进展，不混杂子进程刷屏输出（User Story #12）。
- **R4**: 当同一并发批次中有多个 **Slice** 同时到达 **Interrupt**（设计审批或构建失败）时，编排器等待该批次所有并发活动完全定格后再按确定性顺序逐一呈现审批交互，不出现输入提示被后台日志打断的情况（User Story #12）。

</details>

<details>
<summary>Agent Guardrails: Out of Scope / Non-Goals (Not Required for Human Review)</summary>

- 不实现代码合并冲突时的无头 Agent 自动解冲突与强制重验（留待 `loop-06-auto-merge-conflict-resolution`；本切片仅对并发合入必碰的 `.cw/state.json` 做确定性 JSON 合并，真实代码冲突仍回退并走构建失败 **Interrupt**）。
- 不实现只读 `status` 子命令或收尾 **Run Summary**（留待 `loop-07-status-and-run-summary`；本切片仅落盘各 **Slice** 独立日志路径供其读取）。
- 不新增 `--max-workers` 等投机性 CLI 参数或环境变量，不引入第三方运行时依赖（保持 `pyproject.toml` `dependencies = []`）。
- 不自动将 **Run Branch** 合入主分支，也不放宽 `--yes` 跳过设计审批门禁。

</details>

## 用法

本切片不新增 CLI 子命令或命令行参数，沿用现有 `cw-loop run` 与 `cw-loop resume`。

```text
# 场景 1：两个无依赖 Slice 并行设计 -> 整批定格后按序审批 -> Blast Radius 无交集 -> 并行构建并合入 Run Branch (exit code 0)
$ cw-loop run --repo /path/to/repo --yes --agent-cmd "claude -p"
...
Created Run Branch: cw-loop/run-20261229-100000-a1b2c3 (Run ID: 20261229-100000-a1b2c3)
Dispatching parallel design batch (2 slices): slice-a, slice-b
[1/3] slice-a: design -> ready for review (attempt 1)
[2/3] slice-b: design -> ready for review (attempt 1)

--- Design Interrupt: slice-a ---
Design file: /tmp/cw-loop-worktrees/20261229-100000-a1b2c3/slice-a/.cw/slices/slice-a/design.md
Log file: /path/to/repo/.git/cw-loop/logs/20261229-100000-a1b2c3/slice-a.log
...
Decision [a] approve / [r <feedback>] revise / [t] retry / [s] skip / [x] abort / [q] quit & save: a

--- Design Interrupt: slice-b ---
Design file: /tmp/cw-loop-worktrees/20261229-100000-a1b2c3/slice-b/.cw/slices/slice-b/design.md
Log file: /path/to/repo/.git/cw-loop/logs/20261229-100000-a1b2c3/slice-b.log
...
Decision [a] approve / [r <feedback>] revise / [t] retry / [s] skip / [x] abort / [q] quit & save: a
Dispatching parallel build wave (2 slices): slice-a, slice-b
[1/3] slice-a: design -> approved | build -> ok (attempt 1) | merged into cw-loop/run-20261229-100000-a1b2c3
[2/3] slice-b: design -> approved | build -> ok (attempt 1) | merged into cw-loop/run-20261229-100000-a1b2c3
...
Run completed: 3/3 slice(s) merged into cw-loop/run-20261229-100000-a1b2c3 (main branch untouched).

# 场景 2：同一批已审批 Slice 存在 Blast Radius 交集 -> 自动降级为串行构建与早合入 (exit code 0)
Blast Radius overlap detected: slice-a <-> slice-b (src/shared.py); downgrading overlapping slices to serial build & merge.
[1/2] slice-a: design -> approved | build -> ok (attempt 1) | merged into cw-loop/run-20261229-100500-d4e5f6
[2/2] slice-b: design -> approved | build -> ok (attempt 1) | merged into cw-loop/run-20261229-100500-d4e5f6
Run completed: 2/2 slice(s) merged into cw-loop/run-20261229-100500-d4e5f6 (main branch untouched).
```

## 核心业务逻辑

> 注意：以下是不可违背的并发调度、冲突降级与交互同步规则——若有任何不认同，请在此直接指出。

### 核心规则

| 编号 | 规则 | 核心要求 |
| --- | --- | --- |
| `[D1]` | 就绪批次并行设计 | 每轮循环收集所有前置阻塞依赖已满足（`completed` 或 `skipped`）的 `pending` **Slice**（及崩溃恢复中的 `designing` **Slice**），在各自独立工作区中并行执行 **Rolling Design**（受并发上限保护）。 |
| `[D2]` | 批次定格后有序交互 | 并发设计批次或并发构建波次启动后，编排器必须等待该批次内所有后台工作线程全部结束，才按 `order_index` 顺序逐一弹出待处理的 **Interrupt**，交互期间绝无后台线程运行或输出。 |
| `[D3]` | Blast Radius 冲突判定与波次降级 | 当前批次所有设计审批结束后，解析每个已批准 **Slice** 的 `design.md` 中声明的 **Blast Radius** 并按 `order_index` 贪心分波：路径无交集的 **Slice** 留在同一波次并行构建；存在文件交集、目录父子包含或无法解析 **Blast Radius** 的 **Slice** 自动拆入后续波次串行构建与早合入，并在主终端明确提示冲突双方与重叠路径。 |
| `[D4]` | 早合入基线继承与安全合并 | 串行降级的后续波次在启动构建前，必须基于已推进的最新 **Run Branch** 重建洁净工作区并恢复其已批准设计快照；同一并发波次内非首合入的 **Slice** 通过隔离工作区内的 Git 合并推进 **Run Branch**，若仅 `.cw/state.json` 发生合并冲突则由编排器按 `slices.<slice_id>` 做确定性 JSON 合并，绝不触碰主工作区与主分支。 |
| `[D5]` | 独立日志落盘与终端降噪 | 每次无头 Coding Agent 调用（含设计与构建及重试）的原始 `stdout`/`stderr` 均追加写入该 **Slice** 专属日志文件，绝不直接透传到主终端；主终端仅输出单行状态进展、降级告警与 **Interrupt** 提示。 |

### 业务边界情况

| 场景 / 条件 | 预期行为 |
| --- | --- |
| `[EC1]` 同一并发批次中一个 **Slice** 设计失败，另一个设计成功 | 编排器等待整批设计全部结束后，按 `order_index` 依次进入各 **Slice** 的设计 **Interrupt**；失败 **Slice** 附带错误与日志路径等待决策，成功 **Slice** 正常审阅审批，互不阻断。 |
| `[EC2]` 三个并发就绪 **Slice**（`A`、`B`、`C`）中仅 `A` 与 `B` 文件重叠，`C` 完全独立 | 贪心分波将 `A` 与 `C` 排入第 1 波并行构建，`B` 降级至第 2 波在 `A` 合入 **Run Branch** 后基于最新基线构建并合入，兼顾并行度与安全性。 |
| `[EC3]` 已批准 **Slice** 的 `design.md` 缺少 `### Blast Radius` / `### 影响范围` 章节或未提取出任何文件路径 | 保守判定为未知边界（与同批其他 **Slice** 均视为冲突），自动降级为独占波次串行构建并输出降级原因提示，避免误判并发导致文件碰撞。 |
| `[EC4]` 同一并发构建波次中 `A` 成功合入、`B` 自动重试后仍失败 | 等待整波并发构建全部定格后，`A` 保持 `completed` 且已合入 **Run Branch**，仅为 `B` 弹出构建失败 **Interrupt**；选 `defer` 时 `B` 及其下游挂起而仅依赖 `A` 的下游正常推进；若选 `quit` 或 `abort` 则立即短路停止后续波次，其中 `abort` 还会统一清理本批次所有尚未执行的活跃工作区。 |
| `[EC5]` 批量设计审批中途工程师对第 2 个 **Slice** 选择 `quit` 或 `abort` | 选择 `quit` 时，第 1 个已批准 **Slice** 保持 `design_approved`，第 2 个及后续未审批 **Slice** 保持 `awaiting_design_approval` 且各自工作区均持久化保留，`resume` 时仅补审未审批 **Slice** 后一起进入 **Blast Radius** 比对；选择 `abort` 时统一清理本批次所有活跃工作区并以退出码 `2` 退出。 |

<details>
<summary>Agent Guardrails: Technical-Defensive Edge Cases & Test Checklist (Not Required for Human Review)</summary>

- [ ] 并发工作线程中对主仓 Git 元数据（`worktree add`/`remove`/`prune`、`update-ref`）与 `on_event` 回调加进程内 `threading.Lock` 串行保护，防止 Git `index.lock` 竞争与终端行交错；无头 Agent 子进程与产物校验在无锁状态下真正并行执行。
- [ ] SQLite 连接启用 `timeout=30.0` 与 `PRAGMA busy_timeout=5000;`（配合现有 WAL 模式），防止多线程同时写 `save_slice_checkpoint` 触发 `database is locked`。
- [ ] `Blast Radius` 解析忽略 `.cw/state.json`、`.cw/slices/<slice_id>/...` 与 `<details>` 折叠块内文本，仅读取 `### Blast Radius` / `### 影响范围` 章节中每条列表项在说明分隔符（`—` / ` - `）之前的路径（支持单行多反引号路径）；统一标准化为 POSIX 相对路径（去除前导 `./` 与尾部 `/`），并检测精确相等及目录父子前缀包含。
- [ ] 并发合入 `Run Branch` 时若 `git merge --no-edit` 出现除 `.cw/state.json` 外的任意代码冲突，必须执行 `git merge --abort` 清理现场并抛出 `GitOperationError("MERGE_FAILED", ...)`，转入单 **Slice** 构建失败 **Interrupt**（不消耗自动重试）。
- [ ] 并发工作区中多个 **Slice** 同时执行 `run_headless_agent` 时，必须通过带时间戳与阶段/尝试编号的段落头追加写入各自独立的 `<slice_id>.log`，验证不同 **Slice** 日志内容互不串写且主终端不含子进程原始输出。
- [ ] 崩溃恢复时若存在多个 `design_approved` 或 `building` 状态的 **Slice**，`resume` 仍按 **Blast Radius** 分波并尊重 `building` 已有 `build_attempts` 计数与失败摘要，不重复设计与审批。
- [ ] 使用确定性桩程序（在临时文件记录进入/退出时间戳或使用文件锁/屏障）端到端验证：无交集批次确实发生并发重叠执行，有交集批次严格串行且后序 **Slice** 在构建时已看到先序 **Slice** 的合入代码。

</details>

## 前提与关键取舍

> 注意：请先审阅以下默认前提与不可逆边界；若有异议，请在阅读架构章节前指出。

### 假设

| 假设（默认采用） | 备选方案 | 假设不成立的影响 |
| --- | --- | --- |
| `[T1]` 并发上限内置为 `MAX_PARALLEL_WORKERS = 4`，暂不暴露 `--max-workers` CLI 参数。 | 暴露 `--max-workers <N>` 参数或环境变量。 | 若用户在超大仓库需要临时限制为单线程调试或放宽至 8+ 并发，需在后续切片补充 CLI 选项。 |
| `[T2]` 批次内所有并发 **Slice** 共享同一波次的同步边界（设计批次全员定格后再逐一审批，审批后再统一分波构建）。 | 单个 **Slice** 设计完成立刻中断主终端审批，同时后台继续跑其他 **Slice**。 | 若单个极慢 **Slice** 拖住整批进入审批的时间，用户体验会略慢于流式审批；但换来了零后台刷屏干扰与完整的同批 **Blast Radius** 全局比对能力。 |
| `[T3]` 因 **Blast Radius** 重叠降级至后续波次的 **Slice**，在先序波次合入 **Run Branch** 后直接基于最新代码基线沿用已审批的 `design.md` 构建，不重跑 **Rolling Design**。 | 降级后丢弃已审批设计并基于最新 **Run Branch** 重新执行 **Rolling Design** 与二次人工审批。 | 避免工程师重复审阅同一份设计；但若先序波次大幅改动了重叠文件的公共接口，后序波次可能出现轻微实现期设计漂移或需依赖构建重试自愈。 |

### 不可逆取舍

| 决策项 | 选定方案 | 备选方案 | 理由与代价 |
| --- | --- | --- | --- |
| `[T4]` 并发执行原语与零依赖边界 | 使用 Python 标准库 `concurrent.futures.ThreadPoolExecutor` + `threading.Lock`，保持 `pyproject.toml` 零运行时依赖。 | 引入 `asyncio` 重写子进程与 SQLite 栈，或引入 LangGraph 运行时依赖。 | 无头 Agent 均为独立子进程，线程池已具备真正的多进程并行度且不破坏现有同步测试与零依赖基线；代价是需显式维护 Git 元数据锁与日志锁。 |
| `[T5]` 独立日志存储布局与 SQLite Schema 扩展 | 日志固定存放于 `<git-common-dir>/cw-loop/logs/<run_id>/<slice_id>.log`，并在 `slice_states` 表幂等新增 `log_path TEXT` 列（延续 `schema_version = 1` 自动加列迁移）。 | 将日志写入 `/tmp` 临时目录（重启易丢）或写入仓库 `.cw/logs/`（污染 `git status`）。 | 复用 `.git/cw-loop/` 零污染边界，跨会话可追溯，且 `loop-07` 可直接从 SQLite 读取各 **Slice** 日志位置；代价是需长期兼容该目录结构与 `log_path` 字段。 |
| `[T6]` 并发合入 `.cw/state.json` 确定性合并 | 当同波并发 **Slice** 合入已前进的 **Run Branch** 且仅 `.cw/state.json` 冲突时，由 `git_ops.py` 确定性合并 `slices.<slice_id>` 条目并完成合并提交。 | 强制所有 **Slice** 串行构建，或将 `.cw/state.json` 冲突当作构建失败抛给人类。 | 每个 **Slice** 竣工必改 `.cw/state.json`，若不做确定性合并则任何两路并发构建在合入时必撞车；代价是 `git_ops.py` 需承担 `.cw/state.json` 的 JSON 合并契约。 |

## 架构与数据

```python
# --- src/cw_loop/blast_radius.py (新增纯逻辑模块) ---

@dataclass(frozen=True)
class BlastRadiusConflict:
    # Responsibility: 表示一对因 Blast Radius 交集或未知边界而触发串行降级的 Slice 冲突记录
    first_slice_id: str
    second_slice_id: str
    overlapping_paths: tuple[str, ...]


@dataclass(frozen=True)
class BuildSchedule:
    # Responsibility: 表示按 Blast Radius 贪心分波后的构建波次序列及降级冲突明细
    waves: tuple[tuple[str, ...], ...]
    conflicts: tuple[BlastRadiusConflict, ...]


def parse_blast_radius(design_markdown: str, slice_id: str | None = None) -> frozenset[str] | None:
    # Responsibility: 从 design.md 的 Blast Radius / 影响范围章节提取说明分隔符之前的标准化相对文件路径集合
    # Input: design_markdown="### 影响范围\n- 🟡 **修改**\n  - `src/cw_loop/runner.py` — 并发调度（含 `threading.Lock`）", slice_id="loop-05-parallel-dispatch-and-blast-radius"
    # Output: 标准化路径集合（忽略说明正文符号、.cw/state.json 及 .cw/slices/<slice_id>/），若章节缺失或无有效路径则返回 None — 例如 frozenset({"src/cw_loop/runner.py"})


def partition_build_waves(
    ordered_slice_ids: tuple[str, ...],
    blast_radius_by_slice: dict[str, frozenset[str] | None],
) -> BuildSchedule:
    # Responsibility: 按 order_index 将已批准 Slice 贪心划分为无 Blast Radius 交集的构建波次
    # Input: ordered_slice_ids=("slice-a", "slice-b", "slice-c"), blast_radius_by_slice={"slice-a": frozenset({"src/shared.py"}), "slice-b": frozenset({"src/shared.py"}), "slice-c": frozenset({"src/c.py"})}
    # Output: BuildSchedule(waves=(("slice-a", "slice-c"), ("slice-b",)), conflicts=(BlastRadiusConflict("slice-a", "slice-b", ("src/shared.py",)),))


# --- src/cw_loop/checkpoint.py (增量修改) ---

@dataclass(frozen=True)
class SliceState:
    # Responsibility: 表示单个 Slice 在 SQLite 检查点中的持久化状态（新增 log_path）
    ...
    log_path: str | None


def resolve_slice_log_path(repo_root: Path, run_id: str, slice_id: str) -> Path:
    # Responsibility: 计算单个 Slice 在 <git-common-dir>/cw-loop/logs/<run_id>/<slice_id>.log 下的独立日志路径
    # Input: repo_root=Path("/repo"), run_id="20261229-100000-a1b2c3", slice_id="slice-a"
    # Output: Path("/repo/.git/cw-loop/logs/20261229-100000-a1b2c3/slice-a.log")


# --- src/cw_loop/agent.py (增量修改) ---

@dataclass(frozen=True)
class AgentInvocation:
    # Responsibility: 表示单次无头 Agent 调用的阶段、工作区、重试上下文与独立日志目标路径
    ...
    log_path: Path | None = None


# --- src/cw_loop/git_ops.py (增量修改) ---

def commit_and_merge_slice(
    repo_root: Path,
    run_branch: str,
    worktree: SliceWorktree,
    required_artifact_paths: tuple[str, ...],
) -> str:
    # Responsibility: 提交工作区产物并原子推进 Run Branch（基线未变则 fast-forward，已前进则在工作区内合并并确定性合并 .cw/state.json）
    # Input: repo_root=Path("/repo"), run_branch="cw-loop/run-20261229-100000-a1b2c3", worktree=SliceWorktree(...), required_artifact_paths=(".cw/slices/slice-b/design.md", ...)
    # Output: 合入后的提交 SHA 字符串，或代码冲突时回退并抛出 GitOperationError("MERGE_FAILED", ...) — 例如 "9f2a1c4..."


# --- src/cw_loop/runner.py (核心调度重构) ---

def run_loop(
    scope: RunScope,
    agent_cmd: str,
    on_design_interrupt: Callable[[DesignInterruptContext], DesignDecision],
    on_build_interrupt: Callable[[BuildInterruptContext], BuildDecision],
    on_event: Callable[[str], None] | None = None,
) -> RunResult:
    # Responsibility: 创建 Run Branch 与检查点并执行支持并发分波与 Blast Radius 降级的 DAG 编排循环（取代旧版 run_serial_loop）
    # Input: scope=RunScope(...), agent_cmd="claude -p", on_design_interrupt=prompt_design_decision, on_build_interrupt=prompt_build_decision
    # Output: 聚合完成、跳过、失败与阻塞 Slice 的 RunResult — 例如 RunResult(status=RunStatus.COMPLETED, completed_slices=(...), ...)
```

```mermaid
flowchart TD
    startNode["收集就绪 Slice 或恢复未完成批次"] --> checkAwait{"存在待审批设计?"}
    checkAwait -->|是| designInterrupts["按 order_index 逐一执行设计 Interrupt"]
    checkAwait -->|否| checkApproved{"存在已批准/构建中 Slice?"}
    designInterrupts --> checkQuitAbort{"用户选择 quit / abort?"}
    checkQuitAbort -->|是| exitRun["持久化状态或清理工作区并退出"]
    checkQuitAbort -->|否| checkApproved
    checkApproved -->|否| checkPending{"存在就绪 pending/designing Slice?"}
    checkPending -->|否| finishRun["结算 completed 或 paused 并返回 RunResult"]
    checkPending -->|是| parallelDesign["ThreadPoolExecutor 并行执行 Rolling Design（独立日志落盘）"]
    parallelDesign --> waitDesign["等待整批设计线程全部定格"]
    waitDesign --> designInterrupts
    checkApproved -->|是| partitionWaves["解析 Blast Radius 并贪心划分构建波次"]
    partitionWaves --> waveLoop["依次执行每个构建波次"]
    waveLoop --> rebaseWave["若 Run Branch 已前进则重建工作区并恢复设计快照"]
    rebaseWave --> runWave["波次内并行构建并加锁依次合入 Run Branch"]
    runWave --> waitWave["等待本波所有构建线程全部定格"]
    waitWave --> buildInterrupts["按 order_index 逐一处理失败 Slice 的构建 Interrupt"]
    buildInterrupts --> checkBuildExit{"用户选择 quit / abort?"}
    checkBuildExit -->|是| exitRun
    checkBuildExit -->|否| startNode
```

### 影响范围

- 🟢 **新增**
  - `src/cw_loop/blast_radius.py` — 实现 `design.md` 的 **Blast Radius** 解析、路径归一化与重叠判定，以及按 `order_index` 的贪心无冲突波次划分。
  - `tests/test_blast_radius.py` — 覆盖中英文 `Blast Radius` 解析、目录前缀包含、`.cw/state.json` 忽略、缺失/空边界保守降级与多 **Slice** 分波单元测试。
- 🟡 **修改**
  - `src/cw_loop/checkpoint.py` — `SliceState` 与 `slice_states` 表新增 `log_path` 字段及旧库幂等加列迁移，新增 `resolve_slice_log_path`，并为 SQLite 连接增加并发 `busy_timeout`。
  - `src/cw_loop/agent.py` — `AgentInvocation` 新增 `log_path`，在 `run_headless_agent` 中将原始 `stdout`/`stderr` 追加落盘至专属日志文件。
  - `src/cw_loop/git_ops.py` — 扩展 `commit_and_merge_slice`，支持在 **Run Branch** 已前进时于隔离工作区内执行 `git merge` 并对 `.cw/state.json` 做确定性 JSON 合并，非状态文件冲突时执行 `git merge --abort` 并抛出 `MERGE_FAILED`。
  - `src/cw_loop/runner.py` — 用并发批次设计、批次定格后有序 **Interrupt** 队列与 **Blast Radius** 分波构建循环替代单 **Slice** 串行调度，在 `DesignInterruptContext` / `BuildInterruptContext` 暴露 `log_path`，并引入 `threading.Lock` 保护主仓 Git 元数据与事件输出。
  - `src/cw_loop/cli.py` — 改调 `run_loop`，并在设计/构建 **Interrupt** 提示中展示 `Log file` 路径。
  - `tests/test_checkpoint.py`、`tests/test_runner.py`、`tests/test_cli.py` — 同步 `run_loop` 签名，补充多 **Slice** 真正并行执行、**Blast Radius** 重叠串行降级、独立日志隔离、多 **Interrupt** 定格后有序排队及中途暂停恢复的端到端测试。
- 🔴 **删除**
  - `src/cw_loop/runner.py` — 移除旧版单 **Slice** 入口 `run_serial_loop` 与单步串行选择器 `select_next_slice`。

<details>
<summary>Agent Guardrails: Mechanical Details & File Layouts (Not Required for Human Review)</summary>

```text
1. 独立日志落盘格式与目录布局:
   - 目录: <git-common-dir>/cw-loop/logs/<run_id>/
   - 文件: <slice_id>.log
   - 追加段落格式:
     === [<ISO-8601-UTC>] phase=<design|build> slice=<slice_id> ===
     --- stdout ---
     <raw stdout>
     --- stderr ---
     <raw stderr>
     --- exit_code=<N|OSError> ---
   - 失败时仍保持现有 format_agent_failure_detail(stderr, stdout) 截断逻辑用于 failure_summary。

2. SQLite Schema 增量迁移 (runs.sqlite3):
   - slice_states 新增列: log_path TEXT
   - ensure_slice_states_columns 检查 PRAGMA table_info(slice_states)，若不含 "log_path" 则执行:
     ALTER TABLE slice_states ADD COLUMN log_path TEXT
   - open_checkpoint_connection 使用 sqlite3.connect(str(db_path), timeout=30.0) 并执行 PRAGMA busy_timeout=5000;。
   - create_run_checkpoint 初始化每个 SliceState 时即写入 resolve_slice_log_path(...)。

3. Blast Radius 解析规则 (src/cw_loop/blast_radius.py):
   - 定位三级标题: ^###\s+(?:Blast Radius|影响范围)\s*$ (忽略英文大小写)。
   - 扫描范围: 从该标题下一行开始，至下一个 ^#{2,3}\s+ 标题、^<details\b 或文件末尾为止。
   - 跳过分组标题行（如 "- 🟢 **新增**" / "- 🟡 **Modified**" / "- 🔴 **Deleted**"）以及 "None —" / "无 —" 声明行。
   - 每条列表项先按说明分隔符（" — " / "—" / " - "）截断，仅在分隔符左侧的路径前缀段提取路径，彻底忽略右侧说明正文中的代码符号（如 `threading.Lock`、`run_loop`）。
   - 在路径前缀段中，优先提取所有反引号内路径 token（支持单行多路径，如 `` `tests/test_checkpoint.py`、`tests/test_runner.py` ``）；若无反引号，则取 "- " 后首个路径形态 token（需包含 "/" 或文件扩展名）。
   - 路径归一化: 将 "\" 转为 "/"，去除前导 "./" 与尾部 "/"；过滤掉 ".cw/state.json"；若传入 slice_id 则过滤 ".cw/slices/<slice_id>/..."，否则过滤 ".cw/slices/..." 自身产物路径。
   - 若章节缺失或提取结果为空集合，返回 None（表示未知边界）。
   - 重叠判定:
     * 任一方为 None -> 视为冲突，返回 ("<unknown>",)。
     * 否则对任意 (p1, p2): 若 p1 == p2，或 p1 + "/" 是 p2 前缀，或 p2 + "/" 是 p1 前缀 -> 冲突。

4. 并发合入与 .cw/state.json 确定性合并 (src/cw_loop/git_ops.py):
   - 在 runner 持有 git_lock 期间调用 commit_and_merge_slice:
     1) stage_and_commit_if_needed -> 得到 slice_head_sha。
     2) current_run_head = resolve_branch_commit(repo_root, run_branch)。
     3) 若 current_run_head == worktree.base_commit:
        直接校验产物 + fast-forward update-ref (原路径)。
     4) 若 current_run_head != worktree.base_commit:
        a) 在 worktree 内执行: git merge --no-edit <current_run_head>
        b) 若 returncode != 0:
           - 执行 git diff --name-only --diff-filter=U 获取冲突文件列表。
           - 若冲突列表严格等于 [".cw/state.json"]:
             * 读取 git show <current_run_head>:.cw/state.json 为 base_state (dict)
             * 读取 git show <slice_head_sha>:.cw/state.json 为 slice_state (dict)
             * 合并规则: 复制 base_state，确保 merged["slices"] 为 dict，将 slice_state["slices"][worktree.slice_id] 写入 merged["slices"][worktree.slice_id]，写回 worktree/.cw/state.json（json.dumps(..., indent=2) + "\n"），执行 git add -f .cw/state.json && git commit --no-edit。
           - 否则（存在任意其他冲突文件或 JSON 解析失败）:
             * 执行 git merge --abort
             * 抛出 GitOperationError("MERGE_FAILED", ...)
        c) final_head_sha = resolve_worktree_head_commit(worktree.worktree_path)
        d) verify_artifacts_in_commit_tree(repo_root, final_head_sha, ...)
        e) verify_fast_forward_ancestry(repo_root, current_run_head, final_head_sha, run_branch)
        f) update_run_branch_atomically(repo_root, run_branch, final_head_sha, current_run_head)
        g) 返回 final_head_sha。

5. 并发调度循环优先级 (src/cw_loop/runner.py):
   - MAX_PARALLEL_WORKERS = 4
   - 每轮循环顺序:
     1) 若存在 status == AWAITING_DESIGN_APPROVAL 的 Slice -> 按 order_index 逐一走 handle_design_interrupt_loop（若用户选 quit/abort 立即返回）。
     2) 若存在 status in {DESIGN_APPROVED, BUILDING} 的 Slice -> 解析各自 Blast Radius，调用 partition_build_waves 分波；对每波：
        - 若 wave 长度 > 1，输出并发波次提示并用 ThreadPoolExecutor 并行执行；
        - 若存在冲突降级，输出冲突双方与重叠路径提示；
        - 若某 Slice 的 worktree 不存在或其 base_commit != 当前 run_branch HEAD，重建洁净 worktree 并恢复 design_snapshot；
        - 等待整波所有线程结束后，再按 order_index 逐一处理本波产生的 FAILED Slice（进入 handle_build_interrupt_loop）；若用户选择 quit 或 abort 则立即短路跳出 waveLoop 与主循环，其中 abort 必须统一清理本 Run 所有处于活跃状态（含后续尚未执行波次的 DESIGN_APPROVED / AWAITING_DESIGN_APPROVAL）的临时 worktree 并清空其持久化 worktree 字段。
     3) 若存在未 defer 的 FAILED Slice（例如 resume 时直接恢复的失败 Slice）-> 按 order_index 逐一处理 handle_build_interrupt_loop。
     4) 收集所有前置依赖已满足（COMPLETED/SKIPPED）的 PENDING Slice 及崩溃恢复中的 DESIGNING Slice（按 order_index 取最多 MAX_PARALLEL_WORKERS 个）：
        - 若非空 -> 用 ThreadPoolExecutor 并行执行设计（或单 Slice 直接执行），等待整批全部定格后进入下一轮（第 1 步处理所有 AWAITING_DESIGN_APPROVAL）。
        - 若为空 -> 无更多可执行工作：若有未解决 FAILED Slice 则返回 PAUSED，否则返回 COMPLETED。
```

</details>
