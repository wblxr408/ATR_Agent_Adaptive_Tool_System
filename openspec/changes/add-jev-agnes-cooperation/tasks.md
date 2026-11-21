# Tasks

## 1. Providers and credentials

- [x] 1.1 实现宿主配置、私有凭据和 Jev/Agnes 传输，审查 Agnes 用量解码草案；用本次新增用例验证真实响应映射、非法计数拒绝及密钥不外泄，并补充配置说明。

## 2. Cooperation and candidate lifecycle

- [x] 2.1 实现快速判断、复杂兜底、逐请求费用及调用记账、任务内幂等和期限；新增行为用例验证不确定升级、非法候选拒绝、预算阻断与重复不付费。
- [x] 2.2 实现任务绑定临时工具候选、到期读取和可信登记导出；新增行为用例验证源码保持未受信、权限扩大被拒绝及跨任务不可读取，并说明操作员验收流程。

## 3. Native client delivery

- [x] 3.1 将 atr_assist 接入 NativeSession 和真实 stdio MCP，增加数值观测；新增消费者用例先观察未知工具失败，再验证配置缺失和正常协作输出，更新客户端说明。
- [x] 3.2 配置本机专用 Agnes 凭据和受限额度，发现可用 Jev 配置并记录实际可用性；以真实任务完成 Agnes 复杂处理和工具候选编写，保留数值调用凭据且不伪造快速层完成。

## 4. Integration review

- [x] 4.1 审查权限、幂等、账单和退出边界，完成本次目标 TDD、相关 Ruff/mypy 与 OpenSpec strict 检查，并记录实际结果与未覆盖范围。

## 2026-11-21 实际验收

本机宿主独立保存 Windows DPAPI 凭据引用。Agnes 每个任务额度为 0.15 USD，持久额度为 0.20 USD，单次费用预留上限为 0.05 USD。通过 `NativeSession` 发起两次 `agnes-3.0-flash` 真实请求。`complex` 返回分析，记录 386 输入、354 输出、0 缓存输入 Token。`tool` 产生未受信候选 `proposal_5d2cae0b3aa44866bde7003092dbfcfa`，记录 411 输入、330 输出、256 缓存输入 Token。提供方响应未附可核对的费用，合计 0.10 USD 仍是未结算预留。 [客户端操作说明](../../../docs/native-clients.md) · [Agnes API](https://wiki.agnes-ai.com/en/docs/agnes-30-flash)

真实 stdio 消费者用例覆盖未配置模型的返回、明确选择、低置信度只升级一次、输入变更冲突、非法计数、权限过宽候选拒绝、跨任务隔离、到期后的读取拒绝和宿主导出。凭据反射用例观察到 Authorization 头存在，发送的业务状态和 MCP 返回均已脱敏。并发用例观察到在途重复请求返回 `operation_in_progress`，撤销任务后首个回复被丢弃，Agnes 没有收到升级请求。 [行为用例](../../../tests/test_model_cooperation.py)

真实快层使用本机 Windows CPU 的 `tasksource-decider-nano`，修订版 `2c7c01ffe5aba74dd15968cf38b0fdc83d1f3810`。经真实 stdio MCP，CSV 请求由一次 Jev 调用选中 `native.csv`，端到端 568 ms。判断业务键的复杂请求经过一次 Jev 和一次远端 Agnes，端到端 3,047 ms，Agnes 记录 386 输入、96 输出、0 缓存输入 Token，附加 0.05 USD 待结算预留。两个业务键重复均复用结果。Jev 本机没有提供方收费或 Token 回执，CPU 开销未估价。未发现可用的远端 Jev 凭据。 [本机启动脚本](../../../scripts/serve_jev_local.py) · [模型卡](https://huggingface.co/tasksource/tasksource-decider-nano)

本轮 15 项定向行为测试通过，覆盖模型协作、结算、版本化验收器、Codex 单端评估和配对估价。Ruff、mypy 与本变更的 OpenSpec strict 校验通过。两次实际试验的 Agnes response 都未给出账单金额，保留各自账本中的费用预留。

### A2ABreak v1.0 落地记录

下列条目沿用各自的「工程解决方案」和「验收办法」。部署结构及 02、04、05、07、09 的适用性见本变更设计。 [设计](design.md)

| 条目 | 执行位置与实际验收 |
| --- | --- |
| A2AB-01 技能声明验证与委派准入 | `model_cooperation` 只保存待审候选。stdio 查询返回 `untrusted`，`atr_run` 拒绝未登记候选，导出保留原源码供独立验收。 |
| A2AB-03 上下文归属与跨租户隔离 | 候选和业务键绑定宿主任务，提供方只接收脱敏的最小状态。跨会话读取拒绝，凭据反射用例通过。 |
| A2AB-06 并发状态版本与审批绑定 | SQLite 原子占用业务键并绑定输入。重复请求复用，变更输入拒绝，在途并发观察到一次实际发送。 |
| A2AB-08 结构化授权请求与权限不放大 | 固定宿主提供方和候选范围，发布由宿主控制。MCP 拒绝工作区访问以及候选直接执行。 |
| A2AB-10 委派环路检测与全链预算 | Jev 后最多一次 Agnes，发送前逐次扣调用额度及预留费用。预算不足时第二个提供方未收到请求，实际未知费用原样保留。 |
| A2AB-11 中断任务租约与有界资源回收 | 截止时间限制网络请求，候选到期拒读，撤销任务丢弃在途回复并阻断升级。 |
