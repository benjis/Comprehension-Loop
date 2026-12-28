# 07: Run 状态查询与收尾 Run Summary

## 目标与范围

本切片为 `cw-loop` 新增只读的 `status` 子命令与收尾 **Run Summary** 审阅导航。工程师可在前台 **Run** 运行或挂起期间，于另一终端随时查看当前或历史 **Run** 的依赖进度、各 **Slice** 状态、待处理 **Interrupt** 及独立日志路径，且绝不干扰前台进程或写入仓库状态。当 **Run** 结束（完成或中止）时，编排器自动输出精简的 **Run Summary**，标出含高扇入热点、经历过自动冲突合并或发生过实现期设计漂移的 **Slice**，并给出按需拉取代码导读的直接指引，绝不自动执行导读或合入主分支。

<details>
<summary>Extracted Requirements (R1..Rn)</summary>

- **R1**: 在前台 **Run** 运行或挂起期间，工程师可在另一终端通过只读命令查询当前 **Run** 或历史 **Run** 列表，看到准确的依赖进度、各 **Slice** 状态、待处理 **Interrupt** 以及各 **Slice** 独立日志路径，且不干扰前台进程（User Story #15）。
- **R2**: 当 **Run** 结束时，编排器输出精简的 **Run Summary**，汇总 **Run Branch** 与所有 **Slice** 的最终状态，并准确高亮含高扇入热点、经历过自动冲突合并或存在实现期设计漂移的 **Slice**（User Story #16）。
- **R3**: **Run Summary** 为需要重点关注的 **Slice** 提供按需拉取代码导读的直接指引，且不在 **Run** 结束时自动触发代码导读、不自动将 **Run Branch** 合入主分支（User Story #16 & Out of Scope）。

</details>

<details>
<summary>Agent Guardrails: Out of Scope / Non-Goals (Not Required for Human Review)</summary>

- 不新增 `--json`、`--watch`、过滤参数、日志 tail 预览或自定义热点阈值等投机性开关（仅提供 `cw-loop status [RUN_ID] [--repo PATH] [--all]`）。
- 不自动执行 `/cw-walkthrough`、不自动切换工作区分支、不自动将 **Run Branch** 合并回主分支，也不自动清理 CW 产物。
- 不修改现有 `cw-loop plan`、`cw-loop run`、`cw-loop resume` 的核心编排状态机与退出码语义，也不修改 `src/cw_loop/runner.py` 或 `src/cw_loop/git_ops.py`。
- 不引入任何第三方运行时依赖（保持 `pyproject.toml` `dependencies = []`）。

</details>

## 用法

```text
# 场景 1：前台 Run 运行或挂起期间，在另一终端只读查询最新 Run 状态（exit code 0）
$ cw-loop status --repo /path/to/repo
Run Status: 20261229-110000-a1b2c3
Status: paused | Run Branch: cw-loop/run-20261229-110000-a1b2c3
Progress: 1/4 completed | 0 skipped | 1 failed | 1 blocked | 1 pending
Updated At: 2026-12-29T11:05:12+00:00

Order  Slice ID   Status                    Blocked By  Log Path
1      slice-a    completed                 -           /path/to/repo/.git/cw-loop/logs/20261229-110000-a1b2c3/slice-a.log
2      slice-b    failed                    slice-a     /path/to/repo/.git/cw-loop/logs/20261229-110000-a1b2c3/slice-b.log
3      slice-c    blocked                   slice-b     /path/to/repo/.git/cw-loop/logs/20261229-110000-a1b2c3/slice-c.log
4      slice-d    awaiting_design_approval  slice-a     /path/to/repo/.git/cw-loop/logs/20261229-110000-a1b2c3/slice-d.log

Pending Interrupts:
  - slice-b [build/merge failure]: [MERGE_REVERIFY_FAILED] Re-verification test command failed (blocks: slice-c)
  - slice-d [design approval]: design ready for review (/tmp/cw-loop-worktrees/20261229-110000-a1b2c3/slice-d/.cw/slices/slice-d/design.md)
Resume: cw-loop resume --repo /path/to/repo 20261229-110000-a1b2c3
(2 recorded run(s) in this repository. Use --all to list all runs.)

# 场景 2：列出所有进行中、已挂起与历史 Run（exit code 0）
$ cw-loop status --all --repo /path/to/repo
Recorded Runs (/path/to/repo)
------------------------------------------------------------
Run ID                  Status            Progress       Interrupts  Run Branch                             Updated At
20261229-110000-a1b2c3  paused            1/4 completed  2 pending   cw-loop/run-20261229-110000-a1b2c3     2026-12-29T11:05:12+00:00
20261228-093000-9f8e7d  completed         2/2 completed  0 pending   cw-loop/run-20261228-093000-9f8e7d     2026-12-28T09:45:00+00:00

# 场景 3：Run 结束时（或用 cw-loop status <RUN_ID> 回看已完成 Run）自动输出收尾 Run Summary（exit code 0）
Run completed: 2/2 slice(s) merged into cw-loop/run-20261229-120000-deadbe (main branch untouched).

=== Run Summary ===
Run Branch: cw-loop/run-20261229-120000-deadbe
Final Status: 2/2 completed | 0 skipped | 0 failed | 0 blocked

Order  Slice ID  Final Status  Highlights
1      slice-a   completed     hotspot
2      slice-b   completed     conflict-merged, design-drift

Attention Required (Recommended Walkthroughs):
  1. slice-b [conflict-merged, design-drift]
     - Auto conflict merge: resolved code merge conflict and passed mandatory re-verification.
     - Design drift: 1 build-delta design node(s) (BD1); structural delta recorded in build-design.md.
     - Walkthrough: git checkout cw-loop/run-20261229-120000-deadbe && run /cw-walkthrough --slice slice-b (artifact: .cw/slices/slice-b/build-design.md)
  2. slice-a [hotspot]
     - High fan-in hotspots: src/app/core.py#dispatch (3 designs / 2 reqs)
     - Walkthrough: git checkout cw-loop/run-20261229-120000-deadbe && run /cw-walkthrough --slice slice-a (artifact: .cw/slices/slice-a/build-design.md)

Next steps: Run Branch 'cw-loop/run-20261229-120000-deadbe' is ready for review (main branch untouched; not auto-merged).

# 场景 4：查询不存在的 Run ID（exit code 1）
$ cw-loop status unknown-id --repo /path/to/repo
Error [RUN_NOT_FOUND]: Run 'unknown-id' was not found for this repository.
```

| 参数 | 作用 | 默认值 |
| --- | --- | --- |
| `run_id`（位置参数，可选） | 查询指定 **Run** 的详细状态；若该 **Run** 已结束（`completed`/`aborted`），一并输出其 **Run Summary** | 最近更新的一次 **Run** |
| `--repo PATH` | 目标 Git 仓库根目录路径 | `.` |
| `--all` | 列出该仓库全部进行中、已挂起与历史 **Run** 摘要表（不可与 `run_id` 同时使用） | `False` |

## 核心业务逻辑

> 注意：以下是不可违背的只读状态查询与收尾审阅导航规则——若有任何不认同，请在此直接指出。

### 核心规则

| 编号 | 规则 | 核心要求 |
| --- | --- | --- |
| `[D1]` | 严格只读无干扰查询 | `cw-loop status` 绝不获取前台运行互斥锁、不修改或创建检查点数据库与锁文件、不切换或改动 Git 工作区；前台 **Run** 正在运行时，另一终端可并发读取快照且不影响前台推进。 |
| `[D2]` | 依赖进度与待处理 Interrupt 聚合 | 状态查询按拓扑顺序展示所有 **Slice** 的当前状态、前置依赖与独立日志路径；对因上游 `failed` 而无法推进的下游 `pending` **Slice** 标为 `blocked`，并仅对非终态 **Run**（`running`/`paused`）集中列出所有处于 `awaiting_design_approval` 或 `failed` 状态的待处理 **Interrupt**（终态 **Run** 固定为 `0 pending`）。 |
| `[D3]` | 收尾 Run Summary 三类重点信号判定 | 当 **Run** 达到终态（`completed` 或 `aborted`）时，编排器针对每个已完成的 **Slice** 从检查点与 **Run Branch** 提交树只读提取三类高亮信号：(1) **高扇入热点（`hotspot`）**：`trace.json` 中关联设计数 ≥ 2 或关联需求数 ≥ 2 的代码符号（每 **Slice** 最多展示前 3 个）；(2) **自动冲突合并（`conflict-merged`）**：检查点 `conflict_merged` 为真；(3) **实现期设计漂移（`design-drift`）**：`trace.json` 含 `origin="build-delta"` 的设计节点，或 `build-design.md` 的 `## Structural Delta` / `## 结构偏差` 章节含非空实质偏差内容。 |
| `[D4]` | 按需导读指引与安全边界 | **Run Summary** 按信号数量从高到低（同数按拓扑序）排列重点关注的 **Slice**，逐项给出切换 **Run Branch** 并按需执行 `/cw-walkthrough --slice <slice-id>` 的指引；编排器绝不在结束时自动触发代码导读、绝不自动合入主分支，且全部 CLI 输出保持英文与现有终端契约一致。 |

### 业务边界情况

| 场景 / 条件 | 预期行为 |
| --- | --- |
| `[EC1]` 仓库尚未执行过任何 **Run**（检查点数据库不存在） | `cw-loop status` 与 `cw-loop status --all` 输出 `No recorded runs found for this repository.` 并以退出码 `0` 退出，绝不在 `.git/` 下创建空数据库或目录；指定了 `run_id` 时输出 `Error [RUN_NOT_FOUND]` 并以退出码 `1` 退出。 |
| `[EC2]` 非终态 **Run** 的前台持锁与可恢复区分 | 只要非阻塞锁探测命中活跃持锁（`is_active_locked` 为真，无论持久化状态为 `running` 还是 `paused`），均统一标为活跃持锁（`<status> (active)`）并隐藏 `cw-loop resume` 提示，避免诱导用户触发锁冲突；仅当非终态 **Run** 未持锁时标为可恢复（如 `running (stale - resumable)` 或 `paused`）并提示 `cw-loop resume` 命令。 |
| `[EC3]` **Run** 被用户中止（`aborted`）且已有部分 **Slice** 合入 **Run Branch** | 收尾仍输出 **Run Summary**，列出已合入、已跳过、失败及未开始 **Slice** 的最终状态，并为已合入部分计算高扇入热点、自动冲突合并与设计漂移高亮，同时保留原有 `Run aborted on ...` 首行与退出码 `2`。 |
| `[EC4]` 历史已完成 **Run** 的 **Run Branch** 已被工程师手动删除或合并清理，或某个 **Slice** 缺少/损坏 `trace.json` | 优先从 `Run Branch` 读取产物，若分支已不存在则回退到该 **Slice** 记录的 `merged_commit`；若产物仍缺失或 JSON 损坏，不崩溃，静默跳过该信号（保留检查点中的 `conflict_merged` 信号），并在该 **Slice** 备注一行告警。 |
| `[EC5]` 整个 **Run** 结束后没有任何 **Slice** 触发三类高亮信号 | **Run Summary** 仍展示 **Run Branch** 与全量 **Slice** 最终状态表，在重点关注区输出 `No high-risk signals detected (no hotspots, auto conflict merges, or design drift).`，不输出多余的导读清单。 |

<details>
<summary>Agent Guardrails: Technical-Defensive Edge Cases & Test Checklist (Not Required for Human Review)</summary>

- [ ] SQLite 只读连接优先使用 `sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=SQLITE_CONNECT_TIMEOUT_SECONDS)`，设置 `PRAGMA busy_timeout=5000;` 与 `PRAGMA query_only=ON;`，绝不调用 `mkdir`、`CREATE TABLE` 或 `ALTER TABLE`；针对检查点库处于 `WAL` 模式且目标目录不可写（无法创建 `-shm`）导致 `mode=ro` 抛出 `sqlite3.OperationalError` 的罕见只读文件系统场景，按需回退以 `mode=ro&immutable=1` 读取静态快照（绝不在前台活跃持锁时使用 `immutable=1`），并在旧库缺少 `conflict_merged` / `log_path` 等后增列时按实际列名安全回退默认值而不改表结构。
- [ ] 非阻塞锁探测 `is_run_currently_locked` 在锁文件存在时以只读方式探测（或确保不创建新锁文件），绝不写入 `.git/cw-loop/`。
- [ ] `cw-loop status --all <run_id>` 同时传入时由 CLI 参数校验报错退出（退出码 `2`），提示 `--all` 与 `run_id` 不可同时使用。
- [ ] `--repo` 指向非 Git 目录或不存在路径时，复用 `resolve_git_repository_root` 输出 `Error [NOT_A_GIT_REPO]` 到 `stderr` 并以退出码 `1` 退出。
- [ ] `trace.json` 解析严格遵循 CW 规范：`schemaVersion == 1`、`code` 节点按 `anchor` 分组，统计指向该 `code` 节点的去重 `design` 节点数（`implemented_by`）及经由 `realized_by`/`bounded_by`/`constrained_by` 关联的去重 `requirement` 节点数；满足 `design_count >= 2 or requirement_count >= 2` 判定为热点，按 `(design_count DESC, requirement_count DESC, anchor ASC)` 排序取前 3；`design` 节点满足 `origin == "build-delta"` 判定为实现期设计漂移。
- [ ] `build-design.md` 结构偏差解析匹配 `## Structural Delta` 或 `## 结构偏差` 标题直至下一个 `##` 标题；忽略空行、HTML 注释与纯 Markdown 表格表头/分隔线，对候选行先剥离行首列表符（`-`/`*`/`+`）、引用符（`>`）、反引号与表格单元格管道符（`|`）后再过滤常见无偏差表述（`none`、`n/a`、`no structural delta`、`no deviations`、`无`、`无偏差` 及其带 `—`/`-`/`:` 说明后缀的形式），仅当剩余实质内容行非空时判定 `has_structural_delta = True`。
- [ ] 所有 CLI 标准输出仅使用英文 ASCII 字符（满足现有 `tests/test_cli.py` 的 `assert_english_only` 约束），且 `render_run_outcome` 保留原有 `Run completed: ...` 与 `Run aborted on ...` 首行格式，不破坏任何既有端到端测试。
- [ ] 端到端与单元测试覆盖：(1) 前台子进程在 Design Interrupt 阻塞持有运行锁期间，另一进程并发执行 `cw-loop status` 与 `cw-loop status --all` 准确读取进度、标明 `(active)` 且隐藏 `resume` 提示、展示待处理 Interrupt 与独立日志路径且前台不受影响；(2) 无历史 Run 的洁净仓库执行 `cw-loop status` 返回 0 且不创建 `.git/cw-loop/`，以及 WAL 库只读查询不干扰前台写入并在只读目录降级可读；(3) 完整 Run 结束输出 Run Summary，准确高亮高扇入热点、`conflict_merged` 标志、`build-delta` / `Structural Delta` 设计漂移及 `/cw-walkthrough` 指引，主分支未改动且未自动执行导读；(4) `aborted` Run 结束与 `cw-loop status <aborted_or_completed_run_id>` 均正确展示 Run Summary 且终态固定显示 `0 pending` 中断；(5) Run Branch 已删除、`trace.json` 损坏或 `build-design.md` 写有 `- None` / `No structural delta` / `N/A` 时正确降级且不误报 `design-drift`。

</details>

## 前提与关键取舍

> 注意：请先审阅以下默认前提与不可逆边界；若有异议，请在阅读架构章节前指出。

### 假设

| 假设（默认采用） | 备选方案 | 假设不成立的影响 |
| --- | --- | --- |
| `[T1]` 高扇入热点阈值沿用 CW 统一标准：在每个 **Slice** 各自的 `trace.json` 内独立计算（单符号关联设计数 ≥ 2 或关联需求数 ≥ 2），每 **Slice** 展示排序前 3 个热点符号，不做跨 **Slice** 的共享文件/符号聚合。 | 允许通过 CLI 参数自定义阈值、展示全量符号，或跨本次 **Run** 聚合多个 **Slice** 共同修改同一符号/文件的收敛热点。 | 若某共享核心符号被多个 **Slice** 反复修改但在单 **Slice** 内扇入仅为 1，不会在 v1 **Run Summary** 中作为热点暴露；但保持与 CW `trace.json` 契约完全一致，无需引入跨切片符号分析复杂度。 |
| `[T2]` 实现期设计漂移同时采信 `trace.json` 中的 `origin="build-delta"` 节点与 `build-design.md` 中的非空 `## Structural Delta` / `## 结构偏差` 章节（满足其一即标出 `design-drift`）。 | 仅检查 `trace.json` 的 `build-delta`，忽略 `build-design.md` 结构偏差。 | 兼容“仅记录文件越界偏差但未新增 `BD*` 设计节点”的真实 CW 竣工场景；代价是需维护一份轻量 Markdown 章节解析逻辑。 |
| `[T3]` 代码导读指引以纯文本命令提示形式输出（指引工程师检出 **Run Branch** 并按需调用 `/cw-walkthrough --slice <slice-id>`），不直接读取或耦合本地 CW 技能脚本安装路径。 | 在指引中拼接本机 `~/.gemini/.../load_context.mjs` 绝对路径。 | 保持输出与具体宿主机路径解耦、跨环境稳定；代价是工程师需在自己的 Agent 会话中手动触发 `/cw-walkthrough`。 |

### 不可逆取舍

| 决策项 | 选定方案 | 备选方案 | 理由与代价 |
| --- | --- | --- | --- |
| `[T4]` `cw-loop status` CLI 契约 | 新增 `cw-loop status [RUN_ID] [--repo PATH] [--all]` 只读子命令，并在 `completed`/`aborted` 终态输出固定结构的 `=== Run Summary ===` 区块。 | 拆分为 `cw-loop status`、`cw-loop list`、`cw-loop summary` 三个独立子命令。 | 单一子命令覆盖实时监控、历史列表与收尾回看，心智负担最低且无冗余命令；对外 CLI 契约确定后需保持兼容。 |

## 架构与数据

```python
# --- src/cw_loop/checkpoint.py (新增严格只读查询入口与时间戳暴露) ---

@dataclass(frozen=True)
class RunState:
    # Responsibility: 表示持久化检查点中的单次 Run 完整状态（扩展 created_at / updated_at 供只读状态展示）
    run_id: str
    repo_root: Path
    run_branch: str
    agent_cmd: str
    status: RunStatus
    slices: tuple[SliceState, ...]
    created_at: str = ""
    updated_at: str = ""

def load_run_state_readonly(repo_root: Path, run_id: str | None = None) -> RunState | None:
    # Responsibility: 以 SQLite mode=ro 只读加载指定或最近一次 Run 的完整快照，不创建/修改任何文件且不加锁
    # Input: repo_root — 目标仓库路径，如 Path("/tmp/demo-repo")；run_id — 可选 Run ID，如 "20261229-110000-a1b2c3"
    # Output: 命中的 RunState，若库不存在且 run_id 为 None 则返回 None；指定 run_id 不存在时抛出 CheckpointError("RUN_NOT_FOUND", ...)

def list_runs_readonly(repo_root: Path) -> tuple[RunState, ...]:
    # Responsibility: 以只读方式按最近更新时间倒序列出目标仓库的全部 Run 记录
    # Input: repo_root — 目标仓库路径，如 Path("/tmp/demo-repo")
    # Output: RunState 元组（库不存在或无记录时返回空元组 ()）


# --- src/cw_loop/summary.py (新增：只读状态聚合、Run Summary 信号分析与终端格式化) ---

@dataclass(frozen=True)
class HotspotSymbol:
    # Responsibility: 表示 trace.json 中检出的单个高扇入代码符号及其关联设计/需求计数
    anchor: str
    design_count: int
    requirement_count: int

@dataclass(frozen=True)
class PendingInterruptInfo:
    # Responsibility: 表示当前等待人类决策的单个挂起 Interrupt 摘要（设计审批或构建/合并失败）
    slice_id: str
    interrupt_kind: str
    detail: str
    blocked_downstream: tuple[str, ...]

@dataclass(frozen=True)
class SliceSummaryEntry:
    # Responsibility: 表示收尾 Run Summary 中单个 Slice 的最终状态、三类重点高亮信号及导读指引
    order_index: int
    slice_id: str
    final_status: str
    conflict_merged: bool
    hotspots: tuple[HotspotSymbol, ...]
    build_delta_ids: tuple[str, ...]
    has_structural_delta: bool
    walkthrough_hint: str | None
    warning: str | None = None

@dataclass(frozen=True)
class RunSummaryReport:
    # Responsibility: 表示整次 Run 结束时的审阅导航报告，汇总 Run Branch、各 Slice 终态与重点关注清单
    run_id: str
    run_branch: str
    run_status: RunStatus
    entries: tuple[SliceSummaryEntry, ...]
    highlighted_entries: tuple[SliceSummaryEntry, ...]

@dataclass(frozen=True)
class RunStatusSnapshot:
    # Responsibility: 表示单次 Run 的只读运行进度快照，含活动锁状态、依赖阻塞展示与待处理 Interrupt
    run_state: RunState
    is_active_locked: bool
    effective_slice_statuses: dict[str, str]
    pending_interrupts: tuple[PendingInterruptInfo, ...]
    summary_report: RunSummaryReport | None

def inspect_run_status(repo_root: Path, run_id: str | None = None) -> RunStatusSnapshot | None:
    # Responsibility: 聚合单次 Run 的只读状态快照（含非阻塞活动锁探测、依赖阻塞状态与终态 Run Summary）
    # Input: repo_root — 目标仓库路径，如 Path("/tmp/demo-repo")；run_id — 可选 Run ID，如 "20261229-110000-a1b2c3"
    # Output: RunStatusSnapshot，仓库无历史记录且 run_id 为 None 时返回 None；指定 run_id 不存在抛出 CheckpointError

def build_run_summary(repo_root: Path, run_state: RunState) -> RunSummaryReport:
    # Responsibility: 基于检查点与 Run Branch 提交树只读计算每个 Slice 的高扇入热点、自动冲突合并与设计漂移
    # Input: repo_root — 目标仓库路径，如 Path("/tmp/demo-repo")；run_state — 目标 RunState
    # Output: 包含全量终态与按优先级排序高亮清单的 RunSummaryReport

def format_run_status(snapshot: RunStatusSnapshot, repo_path: Path, total_recorded_runs: int) -> str:
    # Responsibility: 将单次 Run 状态快照格式化为英文终端视图（终态自动附加 Run Summary）
    # Input: snapshot — RunStatusSnapshot；repo_path — CLI 传入仓库路径，如 Path(".")；total_recorded_runs — 总记录数，如 3
    # Output: 可直接打印到 stdout 的多行英文状态文本

def format_run_list(runs: tuple[RunState, ...], repo_root: Path, active_run_ids: frozenset[str]) -> str:
    # Responsibility: 将仓库全部历史与活动 Run 列表格式化为英文摘要表
    # Input: runs — 按更新时间倒序排列的 RunState 元组；repo_root — 仓库路径；active_run_ids — 当前持有锁的 run_id 集合
    # Output: 可直接打印到 stdout 的多行英文 Run 列表文本

def format_run_summary(report: RunSummaryReport) -> str:
    # Responsibility: 将 RunSummaryReport 格式化为精简英文收尾审阅导航与按需导读指引
    # Input: report — 已生成的 RunSummaryReport
    # Output: 以 "=== Run Summary ===" 开头的英文多行摘要文本


# --- src/cw_loop/cli.py (注册 status 子命令并在终态渲染 Run Summary) ---

def execute_status_command(repo_path: Path, run_id: str | None, show_all: bool) -> int:
    # Responsibility: 处理 cw-loop status 子命令的参数校验、只读查询与终端输出
    # Input: repo_path — 仓库路径，如 Path(".")；run_id — 可选 Run ID；show_all — 是否传 --all
    # Output: 进程退出码（0 成功，1 仓库或 Run 不存在，2 参数冲突）
```

### 影响范围

- 🟢 **新增**
  - `src/cw_loop/summary.py` — 只读状态快照聚合、`trace.json` 热点与设计漂移分析、`build-design.md` 结构偏差解析与终端格式化。
  - `tests/test_summary.py` — 单元测试：覆盖高扇入热点、设计漂移、结构偏差解析、状态快照、待处理 Interrupt 汇总与异常产物降级。
- 🟡 **修改**
  - `src/cw_loop/checkpoint.py` — 为 `RunState` 暴露 `created_at` / `updated_at`，新增严格只读查询函数 `load_run_state_readonly` 与 `list_runs_readonly`。
  - `src/cw_loop/cli.py` — 新增 `status` 子命令与 `execute_status_command`，并在 `render_run_outcome` 终态分支附加输出 `Run Summary`。
  - `tests/test_checkpoint.py` — 补充只读查询不创建数据库、并发活动锁期间无阻塞读取与旧库列兼容测试。
  - `tests/test_cli.py` — 补充 `cw-loop status`（前台并发运行、挂起、历史 `--all`、不存在 ID）与收尾 `Run Summary`（热点、自动冲突合并、设计漂移、导读指引）黑盒端到端测试。

<details>
<summary>Agent Guardrails: Mechanical Details & File Layouts (Not Required for Human Review)</summary>

```text
# 1. SQLite 只读连接与查询细节 (src/cw_loop/checkpoint.py)
- 路径定位：复用 resolve_checkpoint_db_path(repo_root) -> <git-common-dir>/cw-loop/runs.sqlite3
- 文件存在校验：若 db_path.is_file() 为 False：
  - list_runs_readonly -> 返回 ()
  - load_run_state_readonly(run_id=None) -> 返回 None
  - load_run_state_readonly(run_id=<id>) -> 抛出 CheckpointError("RUN_NOT_FOUND", ...)
- 连接方式：
  uri = f"{db_path.resolve().as_uri()}?mode=ro"
  sqlite3.connect(uri, uri=True, timeout=SQLITE_CONNECT_TIMEOUT_SECONDS)
  PRAGMA busy_timeout=5000;
  PRAGMA query_only=ON;
  （WAL 只读目录降级：若该 WAL 库所在目录不可写导致 `mode=ro` 抛出 `sqlite3.OperationalError`，且非活跃写入场景，回退使用 `mode=ro&immutable=1` 打开静态快照；绝不在存在活跃写锁时使用 `immutable=1`）
- 兼容性：读取 slice_states 行时用 row.keys() 判断列是否存在：
  - 缺 conflict_merged -> 默认 False
  - 缺 log_path 或为空 -> 推导 resolve_slice_log_path(repo_root, run_id, slice_id)
  - 缺 build_attempts -> 默认 0
- 锁探测：is_run_currently_locked 在锁文件不存在时直接返回 False；存在时以只读模式 open("rb") 并尝试 fcntl.flock(fd, LOCK_SH | LOCK_NB)（成功即释放返回 False，BlockingIOError 返回 True），确保零写入副作用。

# 2. 依赖阻塞状态推导 (src/cw_loop/summary.py)
- 复用拓扑关系：若某 Slice 持久化状态为 pending，且其任意上游（含传递上游）处于 failed 状态，则在状态展示与终态摘要中展示为 "blocked"（不改写 SQLite 中的 pending 状态）。
- Pending Interrupts 收集范围：
  - 仅当 run_state.status 处于非终态（running / paused）时收集；终态（completed / aborted / failed）Run 固定返回空元组 ()（展示为 0 pending）。
  - status == awaiting_design_approval -> interrupt_kind="design approval"，detail 含 design.md 路径（若 worktree_path 存在）或摘要提示
  - status == failed -> interrupt_kind="build/merge failure"，detail 含 [error_code] error_message，blocked_downstream 列出受其阻塞的下游 Slice 列表
- 活跃锁与 Resume 提示判定：
  - 只要 is_active_locked 为 True（无论 run_state.status 为 running 还是 paused），展示 "<status> (active)" 且绝不输出 Resume 提示行；
  - 仅当 run_state.status in (running, paused) 且 is_active_locked 为 False 时，输出 Resume: cw-loop resume --repo <repo_path> <run_id>（running 未持锁时状态标为 "running (stale - resumable)"）。

# 3. Git 产物只读读取与信号提取 (src/cw_loop/summary.py)
- 复用 git_ops.resolve_branch_commit / read_json_object_from_commit / read_text_file_from_commit：
  - 对每个 status == completed 的 Slice，确定读取基线 commit_ref：
    1) 若 Run Branch 仍存在，使用 Run Branch tip SHA；
    2) 否则回退到 slice_state.merged_commit；
    3) 两者皆不可用则仅保留 checkpoint 中的 conflict_merged，并记录 warning。
  - 读取路径：
    - .cw/slices/<slice_id>/trace.json
    - .cw/slices/<slice_id>/build-design.md
- 高扇入热点（与 CW validate_build_trace.mjs / trace_overview.mjs 对齐）：
  - HIGH_FAN_IN_THRESHOLD = 2
  - MAX_HIGH_FAN_IN_HOTSPOTS = 3
  - requirement -> design 边关系集合：{"realized_by", "bounded_by", "constrained_by"}
  - design -> code 边关系："implemented_by"
  - 按 code 节点 anchor 分组计算 (design_count, requirement_count)，过滤 >= 2，按 (-design_count, -requirement_count, anchor) 排序取前 3。
- 实现期设计漂移：
  - trace.json：收集 type == "design" 且 origin == "build-delta" 的节点 ID（去重保序）
  - build-design.md：查找 ^##\s+(?:Structural Delta|结构偏差)\s*$ 至下一个 ^##\s+，剔除空行、HTML 注释与纯 Markdown 表格表头/分隔线；对剩余行剥离行首列表符（-/*/+）、引用符（>）、反引号与表格单元格管道符（|）后，过滤常见无偏差表述（^(?:none|n/a|no structural delta|no deviations|无|无偏差)(?:\s*(?:—|-|:|\.).*)?$，忽略大小写），若仍有非空实质行则 has_structural_delta = True。
- 高亮排序规则：
  - 仅包含至少命中一项信号（conflict_merged or len(hotspots) > 0 or len(build_delta_ids) > 0 or has_structural_delta）的 Slice。
  - 排序键：(-signal_category_count, not conflict_merged, not has_drift, order_index)，其中 signal_category_count ∈ {1, 2, 3}。
```

</details>
