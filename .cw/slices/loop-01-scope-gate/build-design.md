# 01: 启动前范围预览与依赖校验

- **Approved Design**: `revision 1`
- **Source Commit**: `079da6eae0469c4dd64a864f276754e0ab3d8057`

## 结构偏差

无 — 实现与已批准设计（`revision 1`）一致，无结构偏差（仅在 `src/cw_loop/cli.py` 末尾补充标准 `if __name__ == "__main__": cli_entry()` 入口以支持 `python -m cw_loop.cli` 子进程调用）。

## 验证与覆盖

*三重验证（Triple Verification）：确定性图审计 + 自动化测试证据 + 独立 Verifier 语义复核*

### 确定性图审计（Deterministic Graph Audit）

| 检查项 | 状态 | 说明 |
| --- | --- | --- |
| 测试覆盖缺口 | ✅ 全部覆盖 | 0 个需求缺验收测试，0 个边界缺测试 |
| 未关联设计的代码 | ⚠️ 发现 1 处 | 请确认是否存在超出设计范围的改动（详见下表） |
| 实现期设计调整 | ✅ 无 | 未在实现期新增设计微调 |

#### 重点审阅代码

> 以下代码被多条设计规则共同依赖，改一处影响面最大，建议优先审阅。

| 符号与位置 | 影响范围 |
| --- | --- |
| `src/cw_loop/cli.py#run_interactive_confirmation` (`src/cw_loop/cli.py#run_interactive_confirmation`) | 2 条设计 / 3 项需求 |
| `src/cw_loop/scope.py#sort_slices_topologically` (`src/cw_loop/scope.py#sort_slices_topologically`) | 2 条设计 / 3 项需求 |
| `src/cw_loop/cli.py#main` (`src/cw_loop/cli.py#main`) | 2 条设计 / 2 项需求 |

#### 未关联设计的代码

> 以下代码没有任何设计规则指向，请确认是否属于范围蔓延或遗漏映射。

| 符号与位置 | 说明 |
| --- | --- |
| `pyproject.toml` (`pyproject.toml#project`) | 未关联任何设计规则 |

Coverage: N/A (no coverage tool configured)

### 核心规则验证（自动化测试证据）

| 状态 | 规则/边界 | 测试文件 | 对应测试场景 |
| --- | --- | --- | --- |
| ✅ Pass | `[D1]` 严格只读无副作用 | `tests/test_cli.py` | 预览前后 Git HEAD、分支与工作区状态保持完全不变 |
| ✅ Pass | `[D2]` 前置健康与 DAG 门禁 | `tests/test_cli.py`, `tests/test_scope.py` | 子目录归一化、非 Git 目录、脏工作区、空切片、缺失字段、悬空依赖、环依赖及异常 `state.json` 均被拦截 |
| ✅ Pass | `[D3]` 确定性拓扑与状态识别 | `tests/test_cli.py`, `tests/test_scope.py` | 稳定字典序拓扑输出、`completed`/`done` 大小写不敏感匹配与疑似已完成标记 |
| ✅ Pass | `[D4]` 范围确认、跳过隔离与退出码 | `tests/test_cli.py` | 确认/空队列返回 `0`，校验错误返回 `1`，人工取消与非 TTY EOF 返回 `2` |
| ✅ Pass | `[D5]` 全英文 CLI 输出 | `tests/test_cli.py` | 所有 stdout/stderr 输出断言不含中文字符 |

### 边界情况验证（自动化测试证据）

| 状态 | 规则/边界 | 测试文件 | 对应测试场景 |
| --- | --- | --- | --- |
| ✅ Pass | `[EC1]` `.cw/` 未提交改动拦截 | `tests/test_scope.py` | `.cw/` 下存在未跟踪文件时抛出 `DIRTY_WORKTREE` |
| ✅ Pass | `[EC2]` 跳过未完成上游警告 | `tests/test_cli.py`, `tests/test_scope.py` | 手动跳过未完成前置切片后下游保留待执行并输出英文警告 |
| ✅ Pass | `[EC3]` 疑似已完成默认保留 | `tests/test_cli.py`, `tests/test_scope.py` | 存在 `build-design.md` 但未标完成的切片保留在队列并标注 `[suspected completed]` |
| ✅ Pass | `[EC4]` 全部完成或跳过零退出 | `tests/test_cli.py` | 无待执行切片时直接输出预览并退出 `0`，不再弹交互提示 |
| ✅ Pass | `[EC5]` 不存在的 skip ID 处理 | `tests/test_cli.py`, `tests/test_scope.py` | API/CLI 参数抛 `UNKNOWN_SKIP_ID` 退出 `1`；交互模式打印英文无效提示并继续循环 |

### 独立 Verifier 语义复核

- ✅ `cw-loop plan` 与 `cw-loop run` 严格保持只读无副作用、全英文输出与退出码契约（`0`/`1`/`2`），完整实现了 Git 根目录归一化、含 `.cw/` 在内的 `porcelain=v1 -z` 洁净度校验、`state.json` 结构校验、稳定 Kahn 拓扑排序与环路径定位，以及已完成自动跳过、疑似已完成标记与手动跳过风险警告。
- ✅ 6 个新增文件严格匹配设计影响范围且零第三方运行期依赖、零源码追踪注释；18 个单测与真实临时 Git 仓库子进程端到端测试均无作弊/弱断言问题，覆盖全部 `R1..R4`、`D1..D5` 与 `EC1..EC5`。

<details>
<summary>Machine-Verified Evidence (Not Required for Human Review)</summary>

- Command: `PYTHONPATH=src uv run --no-project --with pytest --python 3.12 python -m pytest tests/ -v`
- Result: `18 passed in 2.32s` (exit 0)
- `check_blast_radius.mjs`: `added: ["pyproject.toml", "src/cw_loop/__init__.py", "src/cw_loop/scope.py", "src/cw_loop/cli.py", "tests/test_scope.py", "tests/test_cli.py"]`, `modified: []`, `deleted: []`, `out_of_bounds: []` (exit 0)
- `tests/test_cli.py`:
  - `test_plan_command_outputs_english_preview_without_touching_git`
  - `test_plan_command_returns_exit_1_for_dirty_repo_and_cycle`
  - `test_run_command_interactive_skip_and_confirm`
  - `test_run_command_cancel_and_eof_return_exit_2`
  - `test_run_command_yes_and_empty_queue_return_exit_0`
  - `test_format_scope_preview_renders_all_sections`
- `tests/test_scope.py`:
  - `test_build_run_scope_orders_topologically_and_normalizes_subdirectory`
  - `test_build_run_scope_includes_non_kebab_case_directories_with_slice_md`
  - `test_build_run_scope_rejects_non_git_directory`
  - `test_build_run_scope_rejects_dirty_business_file`
  - `test_build_run_scope_rejects_dirty_cw_file`
  - `test_build_run_scope_rejects_empty_slices`
  - `test_build_run_scope_rejects_missing_blocked_by_field`
  - `test_build_run_scope_rejects_missing_dependency`
  - `test_build_run_scope_rejects_dependency_cycle_and_self_cycle`
  - `test_build_run_scope_classifies_completed_suspected_and_user_skips`
  - `test_build_run_scope_handles_invalid_state_json_and_schema`
  - `test_build_run_scope_warns_when_skipping_incomplete_upstream_and_apply_user_skips`

</details>

## 交付文件

- 🟢 **Added**
  - `pyproject.toml`
  - `src/cw_loop/__init__.py`
  - `src/cw_loop/scope.py`
  - `src/cw_loop/cli.py`
  - `tests/test_scope.py`
  - `tests/test_cli.py`

## 目标与范围

<details>
<summary>Unchanged from Approved Design</summary>

在正式启动 **Run** 前，读取目标仓库 `.cw/slices/` 下已拆解的 **Slice** 及其前置阻塞关系，校验 Git 工作区洁净度与依赖图完整性，并识别已完成或疑似已完成的 **Slice**。向工程师输出拓扑顺序下的范围预览，支持在零仓库改动、零模型调用的前提下跳过特定 **Slice** 或确认本次执行范围，为后续 **Run** 执行提供确定性的范围输入。

</details>

## 用法

<details>
<summary>Unchanged from Approved Design</summary>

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

</details>

## 核心业务逻辑

<details>
<summary>Unchanged from Approved Design</summary>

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

</details>

## 前提与关键取舍

<details>
<summary>Unchanged from Approved Design</summary>

### 假设

| 默认假设 | 考虑过的备选方案 | 假设不成立时的影响 |
| --- | --- | --- |
| `[T1]` 仅解析 CW 原生 `.cw/slices/<slice-id>/slice.md` 的 `**Blocked by:**` / `**Status:**` 字段与 `.cw/state.json` 的 `slices.<id>.status` | 引入额外 `slices.yaml` 清单文件或用正则解析自由文本正文 | 若上游 `cw-slices` 调整 `slice.md` 字段名，需要同步更新解析规则。 |
| `[T2]` 本切片仅使用 Python 3.11+ 标准库实现，不在 Slice 01 提前引入 LangGraph 依赖 | 在 Slice 01 即安装 LangGraph 并将范围预览包装成单节点状态图 | 无架构返工成本；Slice 02 可直接将本切片产出的 `RunScope` 传入 LangGraph 初始状态。 |

### 不可逆取舍

| 决策项 | 选定方案 | 备选方案 | 理由与代价 |
| --- | --- | --- | --- |
| `[T3]` CLI 入口、退出码与输出语言契约 | 建立 Python `src/cw_loop/` 包与 `cw-loop plan` / `cw-loop run` 两个顶层子命令（`--repo`、`--skip`、`--yes`），退出码 `0`=成功/`1`=校验或参数错误/`2`=人工取消或 EOF，且全部 CLI 输出为英文 | 单一 `cw-loop run --dry-run`、取消返回 `0`、或中文 CLI 输出 | 语义清晰、便于自动化脚本区分取消与成功、跨语言终端兼容性好；代价是子命令、参数名与退出码一旦确定需在后续切片保持兼容。 |

</details>

## 架构与数据

<details>
<summary>Unchanged from Approved Design</summary>

公开接口与数据结构与已批准设计完全一致（`SliceClassification`、`SliceNode`、`PlannedSlice`、`RunScope`、`ScopeValidationError`、`build_run_scope`、`apply_user_skips`、`format_scope_preview`、`main`）。

</details>
