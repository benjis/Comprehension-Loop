# 05: 并发调度、Blast Radius 串行降级与日志隔离

**Spec:** cw-loop

**Blocked by:** loop-03-design-interrupt-and-resume

**User Stories:** #11, #12

**Risk Hint:** High - 引入多工作区并发调度、Blast Radius 冲突判定与并发批次审批排队

**Status:** ready-for-design

**What to build:** 当依赖图中同时存在多个无前置阻塞的就绪 **Slice** 时，编排器在各自独立的隔离工作区中并行推进它们。同一批并发 **Slice** 完成设计后，编排器自动比对各自声明的 **Blast Radius**：若文件边界无交集则继续并行构建，若存在交集则自动降级为串行依次构建并早合入 **Run Branch**。并发执行期间，各 **Slice** 的原始过程输出彼此隔离落盘，主终端仅呈现简洁进度，并在当前并发批次全部定格后再有序弹出待审批的 **Interrupt**，防止后台输出冲乱交互界面。

- [ ] 多个无依赖且 **Blast Radius** 互不重叠的 **Slice** 能够在各自隔离工作区中并行完成设计与构建，并全部成功合入 **Run Branch**。
- [ ] 当同一批并发 **Slice** 的 **Blast Radius** 存在文件交集时，编排器自动将重叠的 **Slice** 降级为串行依次构建与早合入，避免并发写入同一文件边界。
- [ ] 并发推进期间，每个 **Slice** 的原始过程输出各自独立保存，主终端仅展示简洁状态进展，不混杂子进程刷屏输出。
- [ ] 当同一并发批次中有多个 **Slice** 同时到达 **Interrupt** 时，编排器等待该批次所有并发活动定格后再逐一有序呈现审批交互，不出现输入提示被并发日志打断的情况。
