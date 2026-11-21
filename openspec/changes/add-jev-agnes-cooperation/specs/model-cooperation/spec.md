# Spec Delta

## Purpose

为本机 Codex 与 Claude Code 提供 Jev 快速判断和 Agnes 复杂处理共存的受控入口，支持临时工具候选编写，同时保留独立准入、宿主身份、可追踪费用和任务结束边界。

## ADDED Requirements

### Requirement: Layered model cooperation
系统 SHALL 优先使用确定性匹配和 Jev 有限候选判断；复杂、不确定或快速层不可用时，在宿主允许的剩余预算内调用 Agnes。明确请求复杂处理或工具编写时 SHALL 直接调用 Agnes。模型输出 MUST NOT 扩大权限。

#### Scenario: Fast reusable decision
- **WHEN** Jev 对宿主候选返回满足策略的有效选择
- **THEN** 返回被选的已有工具与版本，且不调用 Agnes

#### Scenario: Escalation
- **WHEN** Jev 不确定、返回非法候选或服务不可用且任务仍有额度
- **THEN** 至多升级一次到 Agnes，并保留两个阶段的调用记录

### Requirement: Host credentials and shared accounting
模型端点、凭据、模型和额度 SHALL 由宿主配置，MCP 调用者不得覆盖。每个外部请求 MUST 独立消费任务调用数并预留费用；缺失或不完整的账单 SHALL 保留未结算预留。

#### Scenario: Insufficient fallback allowance
- **WHEN** Jev 调用后剩余额度不足以预留 Agnes 请求上界
- **THEN** 不发送 Agnes 请求，返回明确的预算结束状态，保留已发请求的用量

#### Scenario: Private credential
- **WHEN** 操作者导入专用 Agnes 密钥
- **THEN** Windows 上按当前用户 DPAPI 加密保存，仓库、MCP 返回及日志不包含密钥

### Requirement: Task-bound idempotency
系统 SHALL 将业务键绑定到宿主任务和完整协作输入。重复请求 SHALL 返回已有结果或进行中状态；同键改变输入 MUST 被拒绝。中断后的未知外部调用 MUST NOT 自动重发。

#### Scenario: Repeated request
- **WHEN** 客户端重试相同任务内的同一业务键和输入
- **THEN** 不新增模型请求，返回原结果；改输入时返回冲突

### Requirement: Untrusted temporary tool candidates
Agnes SHALL 能编写满足内联纯数据工具契约的 Python 工具候选。候选 MUST 绑定原任务、期限和不可变源码，不自动执行、不自授准入。可信登记仍要求操作员审查和独立行为案例。

#### Scenario: Generated source
- **WHEN** Agnes 返回有效临时工具源码
- **THEN** 返回待验收候选与契约，候选不会进入可执行工具列表

### Requirement: Bounded lifecycle and numeric observation
协作 SHALL 受固定任务期限、单次请求期限、并发限制与取消信号约束。数值观测 SHALL 包含实际模型调用数、用量和失败，且不把正文写入周探针。

#### Scenario: Task ended
- **WHEN** 任务已撤销、到期或正在关闭
- **THEN** 拒绝新请求，不签发新根任务续期，也不再进入复杂层
