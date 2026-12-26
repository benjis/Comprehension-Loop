# 02: 单 Slice 隔离执行与早合入闭环

**Spec:** cw-loop

**Blocked by:** loop-01-scope-gate

**User Stories:** #4, #5, #6, #7

**Risk Hint:** High - 确立 Run Branch 隔离、Rolling Design、无头 Agent 契约及产物早合入的核心骨架

**Status:** ready-for-design

**What to build:** 正式启动 **Run** 后，编排器为本次 **Run** 创建隔离的 **Run Branch**（绝不修改主分支），并按依赖拓扑顺序推进就绪的 **Slice**。仅当某个 **Slice** 的全部前置阻塞依赖都合入 **Run Branch** 后，编排器才基于最新的 **Run Branch** 拉起独立隔离工作区，调用工程师配置好的本地无头 Coding Agent 依次执行 **Rolling Design** 与构建，并在验证通过后将该 **Slice** 的代码改动及 CW 上下文产物尽早合入 **Run Branch**、清理临时工作区。

- [ ] **Run** 启动后创建独立的 **Run Branch**，整个执行过程中仓库主分支的提交历史与工作区保持完全不变。
- [ ] 存在前置依赖的 **Slice** 仅在其所有上游 **Slice** 都已合入 **Run Branch** 后才开始执行 **Rolling Design**，且其隔离工作区能够直接读取到上游最新代码与 CW 竣工产物。
- [ ] 编排器通过工程师配置的无头 Coding Agent 驱动设计与构建，仅依据确定性产物与执行结果推进流转，不依赖特定厂商 SDK 或非结构化对话文本。
- [ ] 每个 **Slice** 构建与校验通过后，其代码变更与该 **Slice** 的设计、竣工及追溯产物一同提交到 **Run Branch**，并回收对应的临时隔离工作区。
