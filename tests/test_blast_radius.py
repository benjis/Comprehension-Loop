from __future__ import annotations

from cw_loop.blast_radius import (
    BlastRadiusConflict,
    BuildSchedule,
    parse_blast_radius,
    partition_build_waves,
)


def test_parse_blast_radius_chinese_and_english_sections_with_description_separators() -> None:
    chinese_design = """# 05: 并发调度

## 架构与数据

### 影响范围

- 🟢 **新增**
  - `src/cw_loop/blast_radius.py` — 实现 **Blast Radius** 解析（含 `threading.Lock`、`run_loop`）
- 🟡 **修改**
  - `tests/test_checkpoint.py`、`tests/test_runner.py` — 同步 `run_loop` 签名
  - `./src/cw_loop/runner.py` - 使用 `ThreadPoolExecutor` 重构调度
  - `.cw/state.json` — 自动忽略状态文件
  - `.cw/slices/loop-05/design.md` — 自动忽略当前 slice 自身产物
- 🔴 **删除**
  - `src/cw_loop/legacy.py` — 移除旧函数 `old_helper`

<details>
<summary>Agent Guardrails</summary>
- `src/should_ignore.py`
</details>
"""
    parsed_zh = parse_blast_radius(chinese_design, slice_id="loop-05")
    assert parsed_zh == frozenset(
        {
            "src/cw_loop/blast_radius.py",
            "tests/test_checkpoint.py",
            "tests/test_runner.py",
            "src/cw_loop/runner.py",
            "src/cw_loop/legacy.py",
        }
    )

    english_design = """# Feature

## Architecture & Data

### Blast Radius

- 🟢 **Added**
  - src/pkg/new_module.py — adds `HelperClass`
- 🟡 **Modified**
  - src/pkg/dir/ — directory boundary

## Next Section
- `src/outside.py`
"""
    parsed_en = parse_blast_radius(english_design)
    assert parsed_en == frozenset({"src/pkg/new_module.py", "src/pkg/dir"})


def test_parse_blast_radius_returns_none_when_missing_or_empty() -> None:
    assert parse_blast_radius("# Design without blast radius\n") is None
    assert parse_blast_radius("### Blast Radius\n\nNone — greenfield.\n") is None
    assert parse_blast_radius("### 影响范围\n\n无 — 全新模块。\n") is None
    assert parse_blast_radius("### 影响范围\n- 🟡 **修改**\n  - `.cw/state.json`\n") is None
    assert (
        parse_blast_radius(
            "### 影响范围\n- 🟡 **修改**\n  - `.cw/slices/slice-a/design.md`\n",
            slice_id="slice-a",
        )
        is None
    )


def test_parse_blast_radius_filters_slices_prefix_without_slice_id() -> None:
    markdown = """### Blast Radius
- 🟡 **Modified**
  - `.cw/slices/any-slice/design.md`
  - `src/app.py`
"""
    assert parse_blast_radius(markdown) == frozenset({"src/app.py"})


def test_partition_build_waves_greedy_and_overlap_detection() -> None:
    schedule = partition_build_waves(
        ("slice-a", "slice-b", "slice-c"),
        {
            "slice-a": frozenset({"src/shared.py", "src/a.py"}),
            "slice-b": frozenset({"src/shared.py", "src/b.py"}),
            "slice-c": frozenset({"src/c.py"}),
        },
    )
    assert schedule == BuildSchedule(
        waves=(("slice-a", "slice-c"), ("slice-b",)),
        conflicts=(
            BlastRadiusConflict(
                first_slice_id="slice-a",
                second_slice_id="slice-b",
                overlapping_paths=("src/shared.py",),
            ),
        ),
    )


def test_partition_build_waves_detects_directory_containment() -> None:
    schedule = partition_build_waves(
        ("slice-a", "slice-b"),
        {
            "slice-a": frozenset({"src/core"}),
            "slice-b": frozenset({"src/core/engine.py"}),
        },
    )
    assert schedule.waves == (("slice-a",), ("slice-b",))
    assert len(schedule.conflicts) == 1
    assert schedule.conflicts[0].first_slice_id == "slice-a"
    assert schedule.conflicts[0].second_slice_id == "slice-b"
    assert schedule.conflicts[0].overlapping_paths == ("src/core",)


def test_partition_build_waves_treats_unknown_blast_radius_as_solo_wave() -> None:
    schedule = partition_build_waves(
        ("slice-a", "slice-b", "slice-c"),
        {
            "slice-a": frozenset({"src/a.py"}),
            "slice-b": None,
            "slice-c": frozenset({"src/c.py"}),
        },
    )
    assert schedule.waves == (("slice-a", "slice-c"), ("slice-b",))
    assert len(schedule.conflicts) == 2
    assert all(conflict.overlapping_paths == ("<unknown>",) for conflict in schedule.conflicts)
