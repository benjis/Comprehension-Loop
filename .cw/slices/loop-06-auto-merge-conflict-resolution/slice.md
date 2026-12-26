# 06: 编排器驱动的自动合并冲突解决与重验

**Spec:** cw-loop

**Blocked by:** loop-03-design-interrupt-and-resume

**User Stories:** #14

**Risk Hint:** High - 涉及自动代码冲突合并、强制重验与失败回退，直接关系 Run Branch 正确性

**Status:** ready-for-design

**What to build:** 当已完成的 **Slice** 尝试早合入 **Run Branch** 发生代码合并冲突时，编排器不直接将底层冲突抛给人类，而是在该 **Slice** 的隔离工作区中汇总冲突双方的设计与竣工上下文，驱动无头 Coding Agent 自动解决冲突。冲突解决后，编排器强制重新运行该 **Slice** 的测试与确定性校验，全部通过才允许提交合入；若自动解决或重验失败，则干净回退合并现场并触发人工 **Interrupt** 升级处理。

- [ ] 当 **Slice** 合入 **Run Branch** 发生真实代码冲突时，编排器向无头 Coding Agent 提供冲突双方的设计与竣工上下文以自动完成冲突合并。
- [ ] 冲突解决后，编排器强制重跑该 **Slice** 的测试与确定性校验，仅当全部验证通过时才将合并结果提交到 **Run Branch**。
- [ ] 若自动解冲突失败或重验未通过，编排器干净回退本次合并操作（不留下半成品冲突状态到 **Run Branch**），并触发人工 **Interrupt** 交由工程师决策。
