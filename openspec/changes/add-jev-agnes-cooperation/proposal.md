# Proposal

## Why

现有本机 MCP 仅支持已登记工具，无法将 Jev 的快速判断与 Agnes 的复杂判断、兜底和临时工具编写衔接。需要在同一个宿主任务和预算内提供可实际调用的协作入口。

## What Changes

- 增加 Jev System One 与 Agnes OpenAI 兼容适配器，以及受控的快速判断到复杂处理升级。
- 增加 MCP `atr_assist`，支持自动判断、复杂分析与临时 Python 工具候选编写；请求绑定业务键以防重复收费。
- 生成代码保存为未受信候选，沿用操作员审查、独立案例和可信登记边界。
- 增加宿主模型配置与私有凭据管理；调用、失败、用量与未知账单统一计入现有控制账本。
- 以 Agnes 编写有限的辅助模块，主代理审查并完成最小行为 TDD、集成及文档。

## Capabilities

### New Capabilities

- `model-cooperation`: 双层模型协作、任务内幂等、共享预算和临时工具候选管理。

### Modified Capabilities

无。

## Impact

涉及本机会话、MCP、提供方传输与凭据、候选存储和配置 CLI。沿用 Python、SQLite、Pydantic、现有 HTTPS 客户端及控制账本；不增加镜像、默认守护进程或自动记忆服务。模型生成源码不会自动成为可信本机代码。
