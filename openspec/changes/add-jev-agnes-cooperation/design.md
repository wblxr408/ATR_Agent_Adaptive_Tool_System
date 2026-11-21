# Design

## Context

见 proposal.md。当前 NativeSession 签发 8 小时任务并只允许内联纯工具，模型费用预算为零；MCP 只有 search/run。Router 的单次模型接口不足以表达双模型逐次记账。研究依据见 docs/rsi-skill-evolution-2026-10-28.md。

## Goals / Non-Goals

**Goals:** Jev 与 Agnes 共存；通过 atr_assist 提供路由、复杂判断和临时工具候选；同一 NativeSession 的宿主身份和账本约束全部阶段；默认部署现有客户端可使用。

**Non-Goals:** 自动信任模型生成的本机源码；重训封闭模型权重；新增镜像、记忆服务或后台观察器；宣称已测出成本收益。

## Decisions

- 沿用 Python/Pydantic/SQLite 和标准库，不添加模型 SDK。HTTPS 复用现有固定主机、TLS、无重定向客户端；本地开放决策器仅允许操作者固定的字面量 loopback HTTP 端点。
- 独立的协作编排器直接使用现有 ControlPlane/Ledger，每个提供方请求都有自己的预留和用量。输入按最小数据发送；不记录模型正文到事件或周探针。未获实际账单时保持 unknown/estimated，不能释放成零。
- 宿主 models.json 只含端点、模型、私有凭据引用、预算和阈值。Windows 凭据使用当前用户 DPAPI；API key 不进入配置、代码或 MCP 参数。配置更新预算通过显式操作员配置命令调用 set_total_budget，普通会话不会自动提高持久上限。
- auto 模式先检索、后 Jev；满足主机策略才返回已有候选。Jev 模糊、非法或不可用时进入一次 Agnes。complex/tool 模式直接 Agnes。缺少 Jev 凭据时明确标记快速层不可用，允许有预算的 Agnes 兜底，不能伪造 Jev 已运行。
- 协作请求以 task+business_key 在 SQLite 原子占位，输入绑定；同键冲突拒绝，进行中/中断请求不重复付费。关闭时设置取消信号，网络 timeout 同时受任务剩余期限限制。
- 工具编写返回 Program 格式的 Python 候选；只接受 global/pure、固定 Python 入口、无网络/工作区/秘密/适配器权限。候选保存在任务绑定的控制存储中并有到期时间，默认未受信。操作员在既有 register 流程提供独立案例；不执行候选做自我证明。
- Agnes 辅助编写用量解码等局部模块。其输出先作为草案，主代理建立行为用例、审查边界后集成。

## Security baseline

沿用 A2ABreak v1.0 的“工程解决方案/验收办法”：A2AB-01 技能声明验证与委派准入用于候选不自授执行；A2AB-03 上下文归属与跨租户隔离用于任务绑定与最小上下文；A2AB-06 并发状态版本与审批绑定用于幂等占位与输入不可变；A2AB-08 结构化授权请求与权限不放大用于固定宿主配置及候选权限；A2AB-10 委派环路检测与全链预算用于有界升级、逐请求预留；A2AB-11 中断任务租约与有界资源回收用于截止、取消和中断不重发。逐项控制点及对应当前变更行为用例在 tasks 完成证据中记录。

索引：C:/Users/wblxr/basic-memory/engineering/security/a2abreak/A2ABreak 多Agent安全基线与11项方案索引.md。沿用研究文档对全部 11 项的适用性评估；02/04/05/07/09 不新增其远端 A2A Card、事件流、分块产物、Webhook 或凭据委派功能。本次不是跨组织 A2A 实现，来源核对不等于产品安全证明。

## Risks / Trade-offs

- [账单缺失] → 保留逐请求费用上界预留，提供既有宿主结算路径和明确状态。
- [模型生成恶意代码] → 不自动执行、不入本机 allowlist，可信登记沿用人工源码审查与独立案例。
- [快速层没有可用凭据] → 明确缺口，使用 Agnes 有界兜底，不把普通模型伪装成 Jev。
- [网络调用无法立即打断] → 使用任务剩余时间和配置请求期限的较小值；返回后重新核对任务授权。

## Migration Plan

新增宿主配置后，显式设置本机模型总额度并重载两端 MCP；无配置时保留原有纯工具行为。撤下 models.json 即停止新增模型调用，已记费用与未知账单不删除。不会重写原有第三方 MCP、hooks 或提前结束周探针。
