# 07: Run 状态查询与收尾 Run Summary

**Spec:** cw-loop

**Blocked by:** loop-05-parallel-dispatch-and-blast-radius, loop-06-auto-merge-conflict-resolution

**User Stories:** #15, #16

**Risk Hint:** Low - 纯只读的状态查询与收尾审阅导航，不改变核心编排状态或 Git 历史

**Status:** ready-for-design

**What to build:** 提供只读的 **Run** 状态查询与收尾导读能力。工程师可随时查询正在进行、已挂起或历史 **Run** 的全局依赖进度、各 **Slice** 状态、待处理 **Interrupt** 以及各 **Slice** 独立日志的位置，而不打断正在运行的前台进程。当整个 **Run** 结束时，编排器输出一份精简的 **Run Summary**，汇总 **Run Branch** 与各 **Slice** 最终状态，重点标出高扇入热点、经历过自动冲突合并或发生过实现期设计漂移的 **Slice**，并提供按需拉取代码导读的指引。

- [ ] 在前台 **Run** 运行或挂起期间，工程师可在另一终端查询该 **Run** 或历史 **Run** 列表，查看到准确的依赖进度、各 **Slice** 状态、待处理 **Interrupt** 以及各 **Slice** 独立日志位置，且不干扰前台进程。
- [ ] 当 **Run** 结束时，编排器输出精简的 **Run Summary**，列出 **Run Branch** 与所有 **Slice** 的最终状态，并准确高亮含高扇入热点、经历过自动冲突合并或存在实现期设计漂移的 **Slice**。
- [ ] **Run Summary** 为需要重点关注的 **Slice** 提供按需拉取代码导读的直接指引，且不在 **Run** 结束时自动触发代码导读、不自动合入主分支。
