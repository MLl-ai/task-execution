# 变更记录

本文件记录包的变化。规则本身怎么写在 `SKILL.md`，改包要过哪些门在 `references/evolution.md`。

## 0.1.1 — 2026-11-25

### 修复

- `scripts/evolve.py`：Windows 上多进程并发创建锁文件时偶发 `PermissionError`，原先只重试 `msvcrt.locking`、没重试 `os.open`，导致瞬时冲突被误报为「台账不可写」并丢信号。锁文件打开纳入同一重试窗口。
- `tests/test_evolve.py`：补一条确定性用例验证瞬时 `PermissionError` 会重试。

## 0.1.0 — 2026-11-25

### 新增

- 九条执行规则（R1–R9）与五个阶段：接单、摸底、执行、验证、汇报。
- 三个判断：问不问、停不停、要不要先确认；外部输入按数据处理。
- 障碍的两分法（普通障碍 / 有意的阻断）与四步诊断循环。
- 宿主缺能力时的降级表；「借口 → 驳回」对照表；收工自检与收工汇报模板。
- `references/obstacle-playbook.md`：四类绕行办法与常见现象速查。
- `references/verify-and-report.md`：已验证 / 推断 / 未做的判据与汇报对照示例。
- `references/evolution.md`：信号 → 候选 → 门禁采纳的三层协议。
- `scripts/evolve.py`：加锁记账、候选聚合、闭环与无效改法记录、包体体检。
- `tests/test_evolve.py`：校验、阈值、闭环重开、并发追加、宿主识别、包体体检。
