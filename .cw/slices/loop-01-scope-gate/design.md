# 01: 启动前范围预览与依赖校验

## 目标与范围

在正式启动 **Run** 前，读取目标仓库 `.cw/slices/` 下已拆解的 **Slice** 及其前置阻塞关系，校验 Git 工作区洁净度与依赖图完整性，并识别已完成或疑似已完成的 **Slice**。向工程师输出拓扑顺序下的范围预览，支持在零仓库改动、零模型调用的前提下跳过特定 **Slice** 或确认本次执行范围，为后续 **Run** 执行提供确定性的范围输入。

<details>
<summary>Extracted Requirements (R1..Rn)</summary>

- **R1**: 在不修改目标 Git 仓库（无分支、提交或工作区改动）且不调用外部 Coding Agent 的前提下，解析并按拓扑顺序预览所有 **Slice** 及其前置阻塞依赖关系（User Story #1）。
- **R2**: 在启动前自动校验目标路径为有效 Git 仓库、代码工作区洁净、**Slice** 列表非空、依赖图无环且无悬空引用，任一不满足时立即报错中止且不污染仓库（User Story #2）。
- **R3**: 自动识别已标记完成的 **Slice** 并归类为跳过且不阻塞下游；对未标记完成但本地已存在竣工产物（`build-design.md`）的 **Slice** 醒目标记为疑似已完成以提醒确认（User Story #3）。
- **R4**: 允许工程师在启动前通过参数或交互确认指定跳过特定 **Slice**、确认执行范围或取消启动，被跳过的 **Slice** 不会进入后续待执行清单（User Story #3）。

</details>

<details>
<summary>Agent Guardrails: Out of Scope / Non-Goals (Not Required for Human Review)</summary>

- 不创建或切换 **Run Branch**，不创建 Git worktree，不执行任何 `git commit` / `git merge` 写操作（留待 `loop-02-serial-slice-runner`）。
- 不调用无头 Coding Agent，不执行 **Rolling Design**、构建、测试或 LangGraph 检查点持久化（留待 `loop-02` / `loop-03`）。
- 不兼容非 CW 原生任务清单格式（如外部 ticket 文件），仅解析 `.cw/slices/<slice-id>/slice.md` 与 `.cw/state.json`。
- 不实现 `cw-loop status` 查询或 **Run Summary** 生成（留待 `loop-07-status-and-run-summary`）。

</details>

## 用法

```text
# 1. Non-interactive read-only preview (validates + prints topological scope, exit code 0)
$ cw-loop plan --repo /path/to/repo --skip loop-02-serial-slice-runner

Run Scope Preview (/path/to/repo)
------------------------------------------------------------
Order  Slice ID                        Status                   Blocked By
1      loop-01-scope-gate              [completed -> auto-skip] -
2      loop-02-serial-slice-runner     [user-skip]              loop-01-scope-gate
3      loop-03-design-interrupt        [suspected completed]    loop-02-serial-slice-runner
4      loop-04-build-retry             [pending]                loop-03-design-interrupt

Warning: loop-03-design-interrupt depends on manually skipped loop-02-serial-slice-runner; ensure upstream code is already in place.
Summary: 4 slice(s) total | 2 queued | 1 auto-skip | 1 user-skip | 1 suspected completed (kept queued by default)

# 2. Interactive scope confirmation (y to confirm / s <slice-id> to skip / n to cancel)
$ cw-loop run --repo /path/to/repo
...(same preview table as above)...
Proceed with the 2 queued slice(s)? [y] confirm / [s <slice-id>] skip / [n] cancel: s loop-03-design-interrupt
Added loop-03-design-interrupt to the skip list.
Proceed with the 1 queued slice(s)? [y] confirm / [s <slice-id>] skip / [n] cancel: y
Scope confirmed: 1 slice(s) queued for execution.

# 3. Key failure paths (dirty worktree / cycle / missing dependency, exit code 1)
$ cw-loop plan --repo /path/to/dirty-repo
Error [DIRTY_WORKTREE]: Uncommitted changes found (src/app.py, .cw/slices/loop-01-scope-gate/slice.md). Commit or stash all changes before running cw-loop.

$ cw-loop plan --repo /path/to/cyclic-repo
Error [DEPENDENCY_CYCLE]: Circular dependency detected: loop-a -> loop-b -> loop-a

# 4. User cancel or non-TTY EOF without --yes (exit code 2)
$ echo "" | cw-loop run --repo /path/to/repo
Aborted: no confirmation received.
```

| 参数 | 作用 | 默认值 |
| --- | --- | --- |
| `plan` | 仅校验并输出只读范围预览，不进入交互确认 | 无（子命令，与 `run` 二选一） |
| `run` | 校验并预览范围，经工程师交互确认后锁定本次待执行范围（Slice 01 确认后直接退出） | 无（子命令，与 `plan` 二选一） |
| `--repo <path>` | 指定目标 Git 仓库根目录路径 | `.`（当前工作目录） |
| `--skip <slice-id>` | 手动跳过指定 **Slice**，可重复传入多次 | 无（空列表） |
| `--yes` / `-y` | 仅 `run` 子命令可用；跳过交互提示直接确认当前待执行范围 | `false` |

## 核心业务逻辑

> 注意：以下为本切片不可妥协的核心业务规则与边界约定，如有异议请在此处提出。

### 核心规则

| 编号 | 规则 | 核心要求 |
| --- | --- | --- |
| `[D1]` | 严格只读无副作用 | 范围预览、依赖校验与交互确认全过程绝不创建或切换 Git 分支、绝不产生提交或修改目标仓库文件、绝不调用外部 Coding Agent。 |
| `[D2]` | 前置健康与 DAG 门禁 | 必须依次将 `--repo` 归一化到 Git 仓库根目录，并校验整个工作区洁净（含 `.cw/` 在内无未提交或未跟踪改动）、`.cw/slices/` 至少存在 1 个 **Slice**、且 `Blocked by` 无环且无悬空引用；任一失败立即输出明确错误并以退出码 `1` 中止。 |
| `[D3]` | 确定性拓扑与状态识别 | 所有 **Slice** 按稳定拓扑序输出（同层按 `slice_id` 字典序）；`slice.md` 与 `.cw/state.json` 统一按忽略大小写匹配 `completed`/`done`，命中时自动归类为跳过且不阻塞下游；未标完成但本地存在 `build-design.md` 时必须醒目标记为 `[suspected completed]`。 |
| `[D4]` | 范围确认、跳过隔离与退出码 | 工程师通过 `--skip` 或交互命令跳过的 **Slice** 绝不进入最终待执行清单；`cw-loop run` 返回明确退出码：`0` 为确认成功或无待执行切片，`1` 为校验或参数错误，`2` 为人工取消或非 TTY EOF 中止。 |
| `[D5]` | 全英文 CLI 输出 | `cw-loop` 的全部终端输出（表头、状态标签、警告、摘要、交互提示、取消与报错信息）必须使用英文，不包含中文字符。 |

### 业务边界情况

| 场景 / 条件 | 预期行为 |
| --- | --- |
| `[EC1]` 目标仓库 `.cw/` 目录内存在未提交或未跟踪文件（即使业务代码洁净） | 视作工作区不洁净，触发 `DIRTY_WORKTREE` 并以退出码 `1` 中止，确保 Slice 02 基于 `HEAD` 拉起的隔离 worktree 看到的 `.cw/` 快照与预览完全一致。 |
| `[EC2]` 工程师手动跳过某未完成的 **Slice**，而下游待执行 **Slice** 依赖它 | 视作工程师已自行处理该前置依赖，允许下游继续留在待执行清单中，但必须在预览底部输出显式英文风险警告，指出下游依赖了被手动跳过的 **Slice**。 |
| `[EC3]` 某 **Slice** 未标记完成，但本地已存在 `.cw/slices/<slice-id>/build-design.md` | 默认保留在待执行清单中并标注 `[suspected completed]`，绝不静默跳过；由工程师通过 `--skip` 或交互指令决定是否跳过。 |
| `[EC4]` 仓库中所有 **Slice** 均已标记完成或被工程师全部跳过 | 不视为错误；预览正常展示各 **Slice** 状态，底部提示无待执行 **Slice**，`plan` 与 `run` 均以退出码 `0` 正常结束（`run` 无需再弹出确认提示）。 |
| `[EC5]` `--skip` 参数或交互输入中指定了不存在的 `<slice-id>` | 命令行参数传入不存在的 ID 时立即报错并以退出码 `1` 中止；交互确认中输入不存在的 ID 时输出英文无效提示并停留在当前确认循环等待重新输入。 |

<details>
<summary>Agent Guardrails: Technical-Defensive Edge Cases & Test Checklist (Not Required for Human Review)</summary>

- [ ] 目标路径不存在、非目录或不是有效 Git 仓库（`git rev-parse --show-toplevel` 失败）时，报错 `NOT_A_GIT_REPO` 并返回退出码 `1`；在仓库子目录运行时自动归一化 `repo_root` 为 `--show-toplevel` 返回的根目录。
- [ ] `.cw/slices/` 目录缺失或目录下不包含任何 `*/slice.md` 时，报错 `EMPTY_SLICES` 并返回退出码 `1`；不得用目录名正则静默忽略包含 `slice.md` 的子目录。
- [ ] `slice.md` 缺少 `**Blocked by:**` 或包含自环（`Blocked by: <self>`）、多节点环（`A -> B -> C -> A`）、悬空引用（指向不存在的 `slice_id`）时，分别给出明确错误码（`INVALID_SLICE_FORMAT` / `DEPENDENCY_CYCLE` / `MISSING_DEPENDENCY`）并在报错信息中列出具体 `slice_id` 或环路径。
- [ ] `**Blocked by:**` 支持 `None`、`None (can start immediately)`（忽略大小写及括号说明）表示无依赖，以及逗号分隔的多个 `slice_id`（自动去除首尾空白）。
- [ ] `.cw/state.json` 不存在时按空状态处理；若存在但为损坏 JSON、顶层非对象、`slices` 非对象、某切片条目非对象或非空 `status` 非字符串，报错 `INVALID_STATE_FILE` 并返回退出码 `1`；缺失键或 `status` 为 `null` 时安全回退为 `None`。
- [ ] `git status --porcelain=v1 -z --untracked-files=all` 按 NUL 分隔解析以兼容空格/引号路径与 rename/copy，且不再过滤 `.cw/`（全仓任意未提交或未跟踪改动均触发 `DIRTY_WORKTREE`）。
- [ ] `run` 子命令在非 TTY 环境下若未传 `--yes` 且遇到 EOF，输出英文中止提示并返回退出码 `2`，避免挂起或抛出未捕获 `EOFError`。
- [ ] 所有 stdout/stderr CLI 输出均不得包含非 ASCII 中文字符，并在测试中断言。
- [ ] 端到端验收测试必须在真实临时 Git 仓库中通过子进程调用 `cw-loop` CLI 验证：正常拓扑预览前后 `git status` / `git rev-parse HEAD` / `git branch` 完全不变；子目录运行可正确归一化到根目录；业务代码脏或 `.cw/` 脏均返回退出码 `1`；空切片、循环依赖、悬空依赖、损坏/异常结构 `state.json` 均返回退出码 `1`；非 kebab-case 含 `slice.md` 目录会被纳入解析；已完成自动跳过（兼容 `done` 与大小写）、疑似已完成醒目标记、命令行与交互跳过生效；取消与 EOF 返回退出码 `2`。

</details>

## 前提与关键取舍

> 注意：请先审阅以下默认前提与不可逆取舍，如有分歧请先提出再阅读后续架构部分。

### 假设

| 默认假设 | 考虑过的备选方案 | 假设不成立时的影响 |
| --- | --- | --- |
| `[T1]` 仅解析 CW 原生 `.cw/slices/<slice-id>/slice.md` 的 `**Blocked by:**` / `**Status:**` 字段与 `.cw/state.json` 的 `slices.<id>.status` | 引入额外 `slices.yaml` 清单文件或用正则解析自由文本正文 | 若上游 `cw-slices` 调整 `slice.md` 字段名，需要同步更新解析规则。 |
| `[T2]` 本切片仅使用 Python 3.11+ 标准库实现，不在 Slice 01 提前引入 LangGraph 依赖 | 在 Slice 01 即安装 LangGraph 并将范围预览包装成单节点状态图 | 无架构返工成本；Slice 02 可直接将本切片产出的 `RunScope` 传入 LangGraph 初始状态。 |

### 不可逆取舍

| 决策项 | 选定方案 | 备选方案 | 理由与代价 |
| --- | --- | --- | --- |
| `[T3]` CLI 入口、退出码与输出语言契约 | 建立 Python `src/cw_loop/` 包与 `cw-loop plan` / `cw-loop run` 两个顶层子命令（`--repo`、`--skip`、`--yes`），退出码 `0`=成功/`1`=校验或参数错误/`2`=人工取消或 EOF，且全部 CLI 输出为英文 | 单一 `cw-loop run --dry-run`、取消返回 `0`、或中文 CLI 输出 | 语义清晰、便于自动化脚本区分取消与成功、跨语言终端兼容性好；代价是子命令、参数名与退出码一旦确定需在后续切片保持兼容。 |

## 架构与数据

```text
# 模块: src/cw_loop/scope.py

enum SliceClassification:
  # Responsibility: 表示单个 Slice 在本次 Run 范围门禁中的最终归类状态。
  PENDING | COMPLETED_SKIP | USER_SKIP | SUSPECTED_COMPLETED

dataclass SliceNode:
  # Responsibility: 表示从 .cw/slices/<slice-id>/ 解析出的单个 Slice 元数据与本地完成态快照。
  slice_id: str
  blocked_by: tuple[str, ...]
  declared_status: str
  state_status: str | None
  has_build_design: bool

dataclass PlannedSlice:
  # Responsibility: 表示经依赖校验与跳过策略计算后、按拓扑序排列的单个待展示/待调度 Slice 条目。
  slice_id: str
  blocked_by: tuple[str, ...]
  classification: SliceClassification

dataclass RunScope:
  # Responsibility: 表示范围门禁产出的只读执行计划，作为 CLI 预览与后续 Slice 02 Run 执行器的输入契约。
  repo_root: Path
  ordered_slices: tuple[PlannedSlice, ...]
  warnings: tuple[str, ...]
  # 派生属性: queued_ids() -> tuple[str, ...]（返回 classification 为 PENDING 或 SUSPECTED_COMPLETED 的有序 ID）

class ScopeValidationError(Exception):
  # Responsibility: 表示前置健康检查或依赖图校验失败的结构化业务异常。
  code: str
  message: str

def build_run_scope(repo_root: Path, skip_ids: Iterable[str] = ()) -> RunScope:
  # Responsibility: 依次执行 Git 工作区洁净度校验、Slice 解析、DAG 无环与引用完整性校验、拓扑排序及跳过归类。
  # Input: 目标仓库路径与手动跳过 ID 集合 — e.g., Path("/tmp/demo-repo"), ["loop-02-serial-slice-runner"]
  # Output: 通过全部校验的只读 RunScope，或在校验失败时抛出 ScopeValidationError — e.g., RunScope(ordered_slices=(...), warnings=(...))

def apply_user_skips(scope: RunScope, extra_skip_ids: Iterable[str]) -> RunScope:
  # Responsibility: 在交互确认阶段基于已有 RunScope 追加手动跳过并重新计算依赖警告，不重复读取磁盘。
  # Input: 当前 RunScope 与新增跳过 ID 集合 — e.g., scope, ["loop-03-design-interrupt"]
  # Output: 更新归类与警告后的新 RunScope，或在 ID 不存在时抛出 ScopeValidationError(code="UNKNOWN_SKIP_ID")

# 模块: src/cw_loop/cli.py

def format_scope_preview(scope: RunScope) -> str:
  # Responsibility: 将 RunScope 渲染为人类可读的终端预览表格、风险警告与统计摘要。
  # Input: 经校验的 RunScope — e.g., RunScope(repo_root=Path("/tmp/demo"), ordered_slices=(...), warnings=(...))
  # Output: 可直接打印到标准输出的纯文本预览字符串 — e.g., "Run Scope Preview (/tmp/demo)\n..."

def main(argv: Sequence[str] | None = None) -> int:
  # Responsibility: 解析 `cw-loop plan` / `cw-loop run` 参数，驱动范围校验、全英文预览渲染与交互确认，返回进程退出码。
  # Input: 命令行参数列表 — e.g., ["plan", "--repo", "/tmp/demo-repo"]
  # Output: 进程退出码（0 表示成功或无待执行切片，1 表示校验或参数错误，2 表示取消或非 TTY EOF） — e.g., 0
```

### 影响范围

- 🟢 **新增**
  - `pyproject.toml`
  - `src/cw_loop/__init__.py`
  - `src/cw_loop/scope.py`
  - `src/cw_loop/cli.py`
  - `tests/test_scope.py`
  - `tests/test_cli.py`

<details>
<summary>Agent Guardrails: Mechanical Details & File Layouts (Not Required for Human Review)</summary>

```text
# 1. pyproject.toml 最小配置
- Python >= 3.11，build-system 使用标准 hatchling 或 setuptools（不引入第三方运行期依赖）。
- [project.scripts] 定义 cw-loop = "cw_loop.cli:cli_entry"（调用 sys.exit(main())）。
- pytest 作为 dev 依赖用于运行 tests/。

# 2. slice.md 与 state.json 元数据解析规则
- 扫描 `<repo>/.cw/slices/` 的所有一级子目录；凡包含 `slice.md` 的目录均纳入解析（以目录名作为 `slice_id`，不用正则静默过滤非 kebab-case 目录名）。
- `**Blocked by:** <deps>`（大小写不敏感匹配字段名）：
  - 若 `<deps>` 为 `none` 或以 `none (` / `none（` 开头，解析为空元组 `()`。
  - 否则按逗号 `,`（兼容中文逗号 `，`）切分，去空白并过滤空项。
- `**Status:** <status>`：取首行文本去空白并转小写；缺失时默认为 `"ready-for-design"`。
- `.cw/state.json` 解析：
  - 不存在时视为 `{}`。
  - 若存在：JSON 解析失败、顶层非 `dict`、`slices`（若存在）非 `dict`、任一 `slices[id]` 非 `dict` 或其非 `null` 的 `status` 非 `str` -> 抛出 `INVALID_STATE_FILE`。
  - 缺失 `slices`、缺失 `slice_id` 或 `status` 缺失/`null` -> `state_status = None`。
  - 读取到字符串 `status` 时统一执行 `strip().lower()`。
- 完成态判定：
  - `COMPLETED_SKIP`: `declared_status in {"completed", "done"}` 或 `state_status in {"completed", "done"}`。
  - `USER_SKIP`: 非 `COMPLETED_SKIP` 且 `slice_id` 在 `skip_ids` 中。
  - `SUSPECTED_COMPLETED`: 非上述两者且 `<repo>/.cw/slices/<slice-id>/build-design.md` 存在。
  - `PENDING`: 其余情况。

# 3. Git 根目录归一化与洁净度校验
- `git -C <repo> rev-parse --show-toplevel` -> 非 0 抛出 `NOT_A_GIT_REPO`；成功时将 `repo_root` 归一化为输出路径（`Path(...).resolve()`）。
- `git -C <repo_root> status --porcelain=v1 -z --untracked-files=all` -> 按 `\0` 切分条目；对于 rename/copy（状态含 `R`/`C`）额外消耗后续源路径字段；保留所有条目（包括 `.cw/` 下的任何未提交或未跟踪文件）；若非空，抛出 `DIRTY_WORKTREE` 并用英文列出前 5 个脏文件路径。

# 4. 稳定拓扑排序与环检测
- 先校验所有 `blocked_by` 引用的 ID 均存在于已解析集合中；若存在缺失，抛出 `MISSING_DEPENDENCY`（列出缺失映射如 `loop-02 -> missing-slice`）。
- 使用最小堆（`heapq`）执行 Kahn 拓扑排序，确保同层节点按 `slice_id` 字典序稳定输出。
- 若排序结果长度小于总节点数，使用 DFS 在剩余子图中定位一条具体环路径（如 `a -> b -> a`），抛出 `DEPENDENCY_CYCLE`。

# 5. 交互式确认协议（`cw-loop run` 且未传 `--yes`，全英文输出）
- 循环读取用户输入（去除首尾空白）：
  - `y` / `yes`（忽略大小写）-> 输出 `Scope confirmed: <N> slice(s) queued for execution.` 并返回 `0`。
  - `n` / `no` / `q` / `quit` 或 EOF -> 输出 `Aborted: no confirmation received.` 或 `Cancelled by user.` 并返回 `2`。
  - `s <slice-id>` / `skip <slice-id>` -> 调用 `apply_user_skips`；若有效则打印更新后的预览与摘要（若全部跳过则输出 `No queued slices remain.` 并返回 `0`）；若 ID 不存在或已被跳过则输出英文提示并继续询问。
  - 其他无效输入 -> 输出英文用法提示（`Invalid input. Enter 'y' to confirm, 's <slice-id>' to skip, or 'n' to cancel.`）并继续询问。
```

</details>
