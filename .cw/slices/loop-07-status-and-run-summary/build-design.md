# 07: Run 状态查询与收尾 Run Summary

- **Approved Design**: `revision 1`
- **Source Commit**: `eb56050431291b28c92ae109e9c89a2ab7982b0b`

## 结构偏差

无 — 实现与已批准设计（revision 1）完全一致，无结构偏差。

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
| `src/cw_loop/summary.py#build_run_summary` (`src/cw_loop/summary.py#build_run_summary`) | 3 条设计 / 2 项需求 |
| `src/cw_loop/summary.py#inspect_run_status` (`src/cw_loop/summary.py#inspect_run_status`) | 3 条设计 / 2 项需求 |
| `src/cw_loop/cli.py#render_run_outcome` (`src/cw_loop/cli.py#render_run_outcome`) | 2 条设计 / 2 项需求 |

**分支覆盖率摘要**（`pytest --cov=cw_loop --cov-branch --cov-report=term-missing -v`）：**78 passed in 47.76s**，总计 **83%**（3103 stmts, 450 miss, 1194 branch, 170 partial）。
- `src/cw_loop/checkpoint.py`: 90%（336 stmts, 26 miss, 76 branch, 10 partial）
- `src/cw_loop/summary.py`: 92%（507 stmts, 25 miss, 244 branch, 37 partial）
- `src/cw_loop/cli.py`: 17%（305 stmts, 246 miss, 112 branch, 8 partial — subprocess 端到端测试）

### 核心规则验证（自动化测试证据）

| 状态 | 规则/边界 | 测试文件 | 对应测试场景 |
| --- | --- | --- | --- |
| ✅ | `[D1]` 严格只读无干扰查询 | `tests/test_checkpoint.py`, `tests/test_cli.py` | 不创建/修改检查点或锁文件，WAL 并发读取不干扰前台写入，只读目录回退 `immutable=1` |
| ✅ | `[D2]` 依赖进度与待处理 Interrupt 聚合 | `tests/test_summary.py`, `tests/test_cli.py` | 拓扑序展示进度、上游 `failed` 传导 `blocked`、仅非终态汇总待处理 Interrupt（终态固定 `0 pending`） |
| ✅ | `[D3]` 收尾 Run Summary 三类重点信号判定 | `tests/test_summary.py`, `tests/test_cli.py` | 终态只读提取高扇入热点（≥2，前 3）、`conflict_merged` 与 `design-drift`（`build-delta` / 非空 `Structural Delta`） |
| ✅ | `[D4]` 按需导读指引与安全边界 | `tests/test_summary.py`, `tests/test_cli.py` | 按信号数量降序排列并输出按需 `/cw-walkthrough` 指引，不自动导读或合入主分支，CLI 输出全英文 |

### 边界情况验证（自动化测试证据）

| 状态 | 规则/边界 | 测试文件 | 对应测试场景 |
| --- | --- | --- | --- |
| ✅ | `[EC1]` 仓库尚未执行过任何 Run | `tests/test_checkpoint.py`, `tests/test_cli.py` | 空仓库 `status` / `status --all` 返回 0 且不建 `.git/cw-loop/`；指定 `run_id` 返回 `RUN_NOT_FOUND`（退出码 1） |
| ✅ | `[EC2]` 非终态 Run 的前台持锁与可恢复区分 | `tests/test_summary.py`, `tests/test_cli.py` | 活跃锁命中时标为 `(active)` 并隐藏 `Resume:` 提示；解锁非终态才提示恢复命令 |
| ✅ | `[EC3]` Run 被用户中止且已有部分 Slice 合入 | `tests/test_summary.py`, `tests/test_cli.py` | `aborted` 且部分合入时仍输出 Run Summary、保留原首行与退出码 2、终态 `0 pending` |
| ✅ | `[EC4]` 历史 Run Branch 已删除或 trace.json 损坏 | `tests/test_summary.py` | 分支删除后回退 `merged_commit`；缺失/损坏或无效 `trace.json` 静默降级并附告警，保留 `conflict_merged` |
| ✅ | `[EC5]` 整个 Run 结束后无任何高亮信号 | `tests/test_summary.py`, `tests/test_cli.py` | 输出 `No high-risk signals detected...` 且不输出导读清单 |

### 独立 Verifier 语义复核

- ✅ 契约与边界完整实现：`R1..R3`、`D1..D4`、`EC1..EC5` 及 `T1..T4` 全部按设计落地，SQLite 只读连接、`LOCK_SH | LOCK_NB` 零写入锁探测、旧库缺失列兼容与主分支未改动安全边界均成立。
- ✅ 测试真实且无作弊：11 个新增单元/黑盒端到端测试覆盖真实并发锁持有、WAL 不可写目录回退、真实冲突合并、已删除分支回退及中英文无偏差过滤，无跳过、无硬编码、无弱化断言。
- ✅ 范围与抽象合规：Blast Radius 零越界（`out_of_bounds: []`），未改动 `runner.py`/`git_ops.py` 或运行时依赖，无投机性抽象、无单调用者包装接口、无生产源码追踪注释。

<details>
<summary>Machine-Verified Evidence (Not Required for Human Review)</summary>

- Full suite command: `.venv/bin/python -m pytest --cov=cw_loop --cov-branch --cov-report=term-missing -v`
- Result: exit code `0`, `78 passed in 47.76s`, total coverage `83%` (3103 stmts, 450 miss, 1194 branch, 170 partial)
- Blast Radius Gate: `exit 0` (`added: ["src/cw_loop/summary.py", "tests/test_summary.py"]`, `modified: ["src/cw_loop/checkpoint.py", "src/cw_loop/cli.py", "tests/test_checkpoint.py", "tests/test_cli.py"]`, `deleted: []`, `out_of_bounds: []`)
- Key new test files & verbatim case names:
  - `tests/test_checkpoint.py`:
    - `test_checkpoint_readonly_queries_never_create_db_and_handle_legacy_columns`
    - `test_checkpoint_readonly_wal_concurrent_read_and_readonly_dir_fallback`
  - `tests/test_summary.py`:
    - `test_parse_trace_signals_hotspots_top3_and_build_deltas`
    - `test_parse_trace_signals_handles_invalid_schema_and_non_dict`
    - `test_has_substantive_structural_delta_filters_no_delta_variants`
    - `test_build_run_summary_branch_fallback_corrupt_trace_and_priority_order`
    - `test_build_run_summary_no_signals_and_missing_commit_warning`
    - `test_format_run_status_active_lock_and_terminal_zero_interrupts`
  - `tests/test_cli.py`:
    - `test_cli_status_empty_repo_errors_and_conflict_flags`
    - `test_cli_status_concurrent_active_run_and_history_list`
    - `test_cli_run_summary_highlights_hotspot_conflict_drift_and_aborted_run`

</details>

## 交付文件

- 🟢 **新增**
  - `src/cw_loop/summary.py`
  - `tests/test_summary.py`
- 🟡 **修改**
  - `src/cw_loop/checkpoint.py`
  - `src/cw_loop/cli.py`
  - `tests/test_checkpoint.py`
  - `tests/test_cli.py`

## 目标与范围

<details>
<summary>Unchanged from Approved Design</summary>

本切片为 `cw-loop` 新增只读的 `status` 子命令与收尾 **Run Summary** 审阅导航。工程师可在前台 **Run** 运行或挂起期间，于另一终端随时查看当前或历史 **Run** 的依赖进度、各 **Slice** 状态、待处理 **Interrupt** 及独立日志路径，且绝不干扰前台进程或写入仓库状态。当 **Run** 结束（完成或中止）时，编排器自动输出精简的 **Run Summary**，标出含高扇入热点、经历过自动冲突合并或发生过实现期设计漂移的 **Slice**，并给出按需拉取代码导读的直接指引，绝不自动执行导读或合入主分支。

- **R1**: 在前台 **Run** 运行或挂起期间，工程师可在另一终端通过只读命令查询当前 **Run** 或历史 **Run** 列表，看到准确的依赖进度、各 **Slice** 状态、待处理 **Interrupt** 以及各 **Slice** 独立日志路径，且不干扰前台进程（User Story #15）。
- **R2**: 当 **Run** 结束时，编排器输出精简的 **Run Summary**，汇总 **Run Branch** 与所有 **Slice** 的最终状态，并准确高亮含高扇入热点、经历过自动冲突合并或存在实现期设计漂移的 **Slice**（User Story #16）。
- **R3**: **Run Summary** 为需要重点关注的 **Slice** 提供按需拉取代码导读的直接指引，且不在 **Run** 结束时自动触发代码导读、不自动将 **Run Branch** 合入主分支（User Story #16 & Out of Scope）。

</details>

## 用法

<details>
<summary>Unchanged from Approved Design</summary>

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

</details>

## 核心业务逻辑

<details>
<summary>Unchanged from Approved Design</summary>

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

</details>

## 前提与关键取舍

<details>
<summary>Unchanged from Approved Design</summary>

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

</details>

## 架构与数据

<details>
<summary>Unchanged from Approved Design</summary>

```python
# --- src/cw_loop/checkpoint.py (新增严格只读查询入口与时间戳暴露) ---

@dataclass(frozen=True)
class RunState:
    run_id: str
    repo_root: Path
    run_branch: str
    agent_cmd: str
    status: RunStatus
    slices: tuple[SliceState, ...]
    created_at: str = ""
    updated_at: str = ""

def load_run_state_readonly(repo_root: Path, run_id: str | None = None) -> RunState | None: ...
def list_runs_readonly(repo_root: Path) -> tuple[RunState, ...]: ...

# --- src/cw_loop/summary.py (新增：只读状态聚合、Run Summary 信号分析与终端格式化) ---

@dataclass(frozen=True)
class HotspotSymbol:
    anchor: str
    design_count: int
    requirement_count: int

@dataclass(frozen=True)
class PendingInterruptInfo:
    slice_id: str
    interrupt_kind: str
    detail: str
    blocked_downstream: tuple[str, ...]

@dataclass(frozen=True)
class SliceSummaryEntry:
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
    run_id: str
    run_branch: str
    run_status: RunStatus
    entries: tuple[SliceSummaryEntry, ...]
    highlighted_entries: tuple[SliceSummaryEntry, ...]

@dataclass(frozen=True)
class RunStatusSnapshot:
    run_state: RunState
    is_active_locked: bool
    effective_slice_statuses: dict[str, str]
    pending_interrupts: tuple[PendingInterruptInfo, ...]
    summary_report: RunSummaryReport | None

def inspect_run_status(repo_root: Path, run_id: str | None = None) -> RunStatusSnapshot | None: ...
def build_run_summary(repo_root: Path, run_state: RunState) -> RunSummaryReport: ...
def format_run_status(snapshot: RunStatusSnapshot, repo_path: Path, total_recorded_runs: int) -> str: ...
def format_run_list(runs: tuple[RunState, ...], repo_root: Path, active_run_ids: frozenset[str]) -> str: ...
def format_run_summary(report: RunSummaryReport) -> str: ...

# --- src/cw_loop/cli.py (注册 status 子命令并在终态渲染 Run Summary) ---

def execute_status_command(repo_path: Path, run_id: str | None, show_all: bool) -> int: ...
```

</details>
