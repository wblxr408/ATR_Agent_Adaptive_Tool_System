# 0.2.0 安全修复与证据（2026-10-22）

后续0.3.0已新增显式受信本机后端与 Codex/Claude Code 接入，见 [本机说明](native-clients.md)。以下 Docker 隔离条目仅适用于 Docker 后端；不得套用于 NativeSandbox。本机模式不运行模型自拟任意命令，审批不作为 MCP 工具开放；它执行已受信代码，仍具有宿主用户的潜在权限。

本次范围为实现审查发现的 R1—R6，以及恶意/被注入 Agent 下的可信身份、总预算、具体授权、独立验收和退出状态。保留单用户 Python/SQLite/Docker 架构，不进行成本收益实验或付费供应商调用。

## 六项问题的处理

| 问题 | 修复控制点 | 本次行为证据 |
|---|---|---|
| R1 JSON 键泄漏 | storage.Redactor.data 处理键和值，碰撞键加编号，保留全部值 | 已知秘密作为嵌套/碰撞键，公开 JSON 和分页结果均脱敏 |
| R2 工作区误用128文件上限 | 独立 max_workspace_files，快照与提交使用 workspace_limit | 128新增第129个文件；真实容器中已有129文件再新增 |
| R3 历史版本误回退 | Registry.rollback 事务核对目标健康状态及 expected_active | 当前健康 v3、固定失败 v2，v3 保持选中 |
| R4 关闭执行队列 | 接收时登记所有运行；关闭持久取消并终结排队 Future，等待活动调用及管理入口 | 活动/排队调用关闭、同步调用并发关闭、重开后的持久 cancelled 状态 |
| R5 envelope 丢账单 | AdapterResponse 分离输出错误和费用，记录费用后返回 adapter_contract | 缺 choices、空 choices、异常 message，均保留9输入/4输出 Token、账单ID及预留 |
| R6 null 路径误通过 | 独立 BehaviorRule 对非空路径始终求值，缺失路径失败 | 根 null + required_field + expected null 拒绝 Review |

审查原始报告 [implementation-review-2026-10-22.md](implementation-review-2026-10-22.md) 保留发现时状态；本页为后续修复结果，不将原先源码判断冒充原先已经运行的证据。

## 新的可信控制层

ControlPlane 只供宿主调用，AgentAdapter 的五接口不含签发与审批。TaskContext 凭证走宿主对象或工作区外文件，控制数据库只保存摘要，已知凭证进入统一脱敏。任务身份随机生成，不能自行选新 root_task_id 获取额度；期限、调用与创建计数持久保存。后代、Review 案例、Agent 读取及路由共享根限额。

操作许可绑定固定目标、输入、权限、环境、业务键及独立规则。相同键不能重新批准另一个请求；复用许可不会重放业务效果。任务与持久全局费用预留在同一事务核对；预算计数与凭证标记不随日志过期，重启不自动提高已存总额度。操作者显式 set-total-budget 才能改变总上限。

任务 read_paths 与逐文件 create/update/delete 权限在快照、读取和发布三个位置执行。归一化后检查读取范围；Agent 不能读或取消其他根任务的运行/Artifact。宏观 workspace_write 不会授予任务未指定文件的操作权。

独立 TrustedCase 绑定完整代码与环境；Manifest checks 只是建议，不能自行准入。每个根操作还检查可信输出与完整 expected_changes；输出结构正确或程序退出码为0不足以发布。撤销任务、操作或程序后，排队运行和未发布变更重新核对授权。版本回退采用条件更新，权限不足的 Review 不修改已有健康状态。

直接代理调用固定完整输入。工作流另需在根 BehaviorRule.adapter_calls 中列出能力、完整输入和允许次数；不得根据前序工具输出自行扩大数据外传权限。单步适配器的已批准请求可自动生成对应精确额度；网络 Review 的可信案例需显式填写 adapter_calls。例如：

```json
{
  "checks": [{"expected_path": "evidence.fact_status", "expected": "unknown"}],
  "adapter_calls": [{"capability": "research", "inputs": {"urls": ["https://www.sqlite.org/fts5.html"]}, "max_calls": 1}]
}
```

配置了模型路由时，authorize_route/approve-route 另行绑定发送文本和意图；同一批准路由不重复调用模型，未完成或中断的路由保持 DEFER。只有本地规则检索时不需要发送文本的许可。

## 安全基线与适用性

依据用户 Basic Memory main 的 `main/engineering/security/a2abreak/a2-abreak-多-agent-安全基线与-11-项方案索引`，基线 **v1.0**，来源核对日2026-10-08；适用条目的 **“工程解决方案”“验收办法”** 已读取。它们是本地工程方案，不能表述为本项目受所有 A2A 漏洞影响或官方漏洞已被完全修复。

| 编号/标题 | ATR 控制点及验收 |
|---|---|
| A2AB-01 技能声明验证与委派准入 | approve_program、trusted_acceptance、tool_review；自拟检查拒绝，宿主反例拒绝，修改代码失去原批准 |
| A2AB-06 并发状态版本与审批绑定 | operation_authority、版本条件回退、Review 状态核对、发布事务；改参数/状态与撤销不沿用旧许可 |
| A2AB-08 结构化授权请求与权限不放大 | ResourceScope、scoped_policy、固定操作、根出口额度和模型路由许可；拒绝越界读写、跨任务读取、参数替换与工作流扩大外传 |
| A2AB-10 委派环路检测与全链预算 | task_authority、Ledger、后代上下文；伪造身份、换操作、重启、日志清理和工作流展开不补回额度 |
| A2AB-11 中断任务租约与有界资源回收 | 固定任务期限、Cancellation、关闭接收与 Future 终结；到期拒绝、同步/异步退出及持久取消 |

其余项目已评估：02 无 Agent Card/远程密钥身份；03 无多租户共享上下文服务（本次任务归属检查不是租户安全认证）；04 无 SSE；05 无产物分块流，现有对象一致性不证明语义真实；07 无 Webhook；09 无多跳主体/凭证交换。对应协议专用验收不适用，不能据此推导单 Agent 没有恶意行为风险。

## 本次验证

本次行为目标的测试位于 test_review_repairs.py、test_trusted_control.py、test_host_cli.py、test_security_docker.py。新缺陷先观察失败，再实现通过；后补边界包括程序中途撤销、日志清理补回额度、工作流未批准外传、路由未批准文本以及重开工具环境。执行器/供应商替身只证明控制层行为，不冒充真实隔离或实际供应商收费。

最终针对性检查：37项控制/CLI用例通过，3项真实 Docker 用例通过。Ruff、mypy（20个源文件）、10份数据 Schema及固定五接口生成、OpenSpec strict、git diff --check、0.2.0 wheel/sdist 构建通过。工作流根许可撤销后的后续出口同样在提交供应商之前拒绝。

当前目标命令（不运行历史套件或成本收益实验）：

```powershell
uv run --offline pytest tests/test_review_repairs.py tests/test_trusted_control.py tests/test_host_cli.py -q
$env:ATR_TEST_DOCKER='1'
$env:ATR_TEST_IMAGE='atr-python-validation:0.1'
uv run --offline pytest tests/test_security_docker.py -q
uv run --offline ruff check atr tests scripts
uv run --offline mypy atr
uv run --offline python scripts/export_schemas.py
openspec.cmd validate implement-atr-runtime --strict
uv build --offline
```

本次真实容器使用本机已有 atr-python-validation:0.1（python:3.12-slim 基础，无 git/ripgrep/pytest），并沿用生产 DockerSandbox 的挂载、用户和隔离标志。正式 Dockerfile 的完整构建此前因 Debian 软件源停滞未成功，不将该替代镜像结果扩写为完整部署成功。未运行历史42项、23项和4项用例；旧0.1任意根ID调用夹具不代表0.2接口契约，历史结果不作为本次通过证据。

## 保留的实际边界

独立验收覆盖有限业务规则，不证明程序无后门；untrusted 标记不保证主 Agent 永不服从提示注入。外部在途副作用不可撤回，多文件最终提交不是文件系统事务，临时挂载没有文件系统级总磁盘配额，自定义宿主代理必须可信并合作取消。真实供应商账单、正式镜像完整依赖和经济收益均未验证。

---

## A2ABreak v2.0（18 项基线升级与验证矩阵）

依据用户 Basic Memory `main` 项目的 `main/engineering/security/a2abreak/a2-abreak-多-agent-安全基线与-11-项方案索引`（**基线 v2.0**，核对日期 **2026-12-21**，含全部 18 项方案的“工程解决方案”与“验收办法”），ATR 新增确定性安全包 `atr/security/`、Windows 作业对象限制器 `atr/runtime/windows_job.py`，并加固了 `atr/recovery.py` 与 `atr/model_cooperation.py`。所有新增 SQLite 表（`admitted_releases`、`security_state`、`provenance_nodes`、`provenance_edges`、`security_events`、`audit_heads`、`checkpoint_security`）均通过 `CREATE TABLE IF NOT EXISTS` 幂等初始化，不改动旧表兼容契约。

### 18 项控制适用性与实施映射（11 Direct / 6 Partial / 1 Conditional）

| 编号 | 控制项 | 适用性 | ATR 强制控制点与模块 | 本地验证状态与边界说明 |
|---|---|---|---|---|
| A2AB-01 | 技能声明验证与委派准入 | Direct | `atr/security/supply_chain.py`（`ReleaseManifest`、`ReleaseRegistry`）、`atr/control/authority.py`、`atr/model_cooperation.py` | 已通过 `tests/test_security_v2.py` 验收入库、签名摘要固定、防回滚、撤权与过期拒绝 |
| A2AB-02 | Agent Card 可信密钥与身份绑定 | Conditional | `atr/security/supply_chain.py`（`ReleaseRegistry` 发布者归属与防篡改固定） | 本地发布者归属与防回滚已验证；**远程 A2A Agent Card 发现与跨网密钥轮换未实现（条件项）** |
| A2AB-03 | 上下文归属与跨租户隔离 | Direct | `atr/security/ifc.py`（`SecurityLabel`、`SinkPolicy`）、`atr/control/authority.py`、`atr/service.py` | 本地任务归属、跨任务读取隔离与标签出口拦截已验证；无多租户远程向量库 |
| A2AB-04 | 长连接撤权与事件出口鉴权 | Partial | `atr/control/authority.py`、`atr/security/policy_guard.py`（`KillSwitch`）、`atr/security/projection.py` | 本地撤权与出站投影已验证；**MCP 为 stdio，无远程 SSE 长连接与断线续传协议** |
| A2AB-05 | 产物分块校验与断流恢复 | Partial | `atr/storage.py`（SHA-256 内容寻址与完整性校验）、`atr/security/ifc.py` | 本地对象完整性与污点保留已验证；**无远程分块流重组协议** |
| A2AB-06 | 并发状态版本与审批绑定 | Direct | `atr/control/authority.py`、`atr/recovery.py`、`atr/security/policy_guard.py`（`PolicyGuard`、`Trigger`/`Decision`） | 并发操作绑定、版本单调与策略拦截器已验证 |
| A2AB-07 | Webhook 归属验证与受控出站 | Partial | `atr/adapters.py`、`atr/security/ifc.py`（`external_egress` 阻断）、`atr/security/projection.py` | 本地模型/检索出站与敏感数据外发拦截已验证；**无远程 Webhook 回调注册与投递服务** |
| A2AB-08 | 结构化授权请求与权限不放大 | Direct | `atr/security/policy_guard.py`（`intersect_capabilities`）、`atr/security/ifc.py`、`atr/control/authority.py` | 读/写路径、适配器、工具操作、预算、调用次数与 TTL 单调收窄已验证（任意扩大均拒绝） |
| A2AB-09 | 多跳主体溯源与凭据防转用 | Partial | `atr/security/audit_chain.py`（`root_task_id`/`chain_id`/`span_id`/`parent_span_id`）、`atr/control/authority.py` | 本地多跳因果链路与主体记录已验证；**无联邦 STS 或跨组织 A2A 凭据交换** |
| A2AB-10 | 委派环路检测与全链预算 | Direct | `atr/security/policy_guard.py`（`KillSwitch`、`ProgressBreaker`）、`atr/model_cooperation.py`、`atr/accounting.py` | 全局/作用域持久急停（跨重启保留）、单调代际失效与扇出/节点/无进展熔断已验证 |
| A2AB-11 | 中断任务租约与有界资源回收 | Direct | `atr/recovery.py`（`ResumeSecuritySnapshot`、`verify_resume`、`borrow(pin=False)` 读优化） | 6 维恢复漂移（policy/authority/release/quarantine/stopped/expired）零副作用拒绝与合法恢复已验证 |
| A2AB-12 | 控制面与数据面隔离及跨代理信息流控制 | Direct | `atr/security/ifc.py`（`IntegrityLevel`、`ConfidentialityLevel`、`join_labels`、`check_sink`、`declassify_projection`） | 3 阶段污点传播、阻止非信任数据操控特权/写入/晋升、阻止机密外发与显式降密放行已验证 |
| A2AB-13 | 提示注入跨代理传染防护与通信拓扑隔离 | Partial | `atr/security/ifc.py`、`atr/security/provenance.py`（源隔离与传递隔离）、`atr/model_cooperation.py` | 本地污点传播拦截与受污染谱系隔离已验证；无任意 P2P 多代理消息总线 |
| A2AB-14 | 共享长期记忆、知识库与经验检索防投毒 | Direct | `atr/security/provenance.py`（`TrustTier`、`ProvenanceStore.admit_write`/`promote`/`impact_radius`/`quarantine_source`） | Anti-MINJA 查询通道写拒绝、Anti-MemoryGraft 未审核经验禁止自动晋升、递归传递隔离与健康分支保活已验证 |
| A2AB-15 | 工具生态与跨协议供应链及混淆代理防护 | Direct | `atr/security/supply_chain.py`（ETDI 固定、`validate_namespace`、`screen_metadata`）、`atr/model_cooperation.py` | 防 Rug Pull、保留 `native.*` 命名空间、UTS #39 混淆/双向/零宽字符拦截及 MCPTox 提示注入拦截已验证 |
| A2AB-16 | 执行沙箱、运行时策略拦截与防多智能体资产泄露 | Direct | `atr/runtime/windows_job.py`（`WindowsJob`/`JobLimits`/`attach_windows_job`）、`atr/security/supply_chain.py`（`audit_pure_python_ast`）、`atr/security/projection.py`（`EnhancedRedactor`/`project_public_response`） | 真实 Windows 宿主机 Job Object 内存/CPU/进程数限制、纯 Python AST 准入（阻断危险模块/内建/dunder 且放行 `atr/native_tools.py`）、JWT/API Key/PEM 脱敏与 Anti-MASLeak 投影已验证 |
| A2AB-17 | 拜占庭容错、共识完整性与防多代理共谋隐蔽信道 | Partial | `atr/security/projection.py`（`canonicalize_blind_review`）、`atr/evolution.py` | 盲审剥离 CoT/推理/建议结论/隐藏字符并规范键序已验证；**无分布式拜占庭共识协议** |
| A2AB-18 | 多跳因果审计、防篡改溯源与联合事件响应恢复 | Direct | `atr/security/audit_chain.py`（`AuditChain`）、`atr/security/projection.py`（`ExecutionEvidence`/`reconcile_output_claims`）、`atr/security/provenance.py` | 独立 SHA-256 哈希链审计（检出篡改、删行与锚点不匹配）及执行宣称与真实证据对账已验证 |

### 运行时在线生效控制点与宿主可调用安全库 API 区分

为避免将静态工具库能力混同为运行时自动拦截，明确区分两类组件：

- **运行时在线强制生效（已接入 `Runtime` / `NativeSession` / `TaskRecovery` / `Cooperation` / `Catalog` 热路径）**：
  - `EnhancedRedactor`（`Runtime.__init__` 全链统一脱敏，覆盖 JWT、云/AI/VCS Token、PEM、URL 凭据与敏感键）
  - `KillSwitch`（在 `Runtime.execute`、`Runtime._perform_run`、工作区提交事务内、`Runtime._workflow` 每步、`Runtime._adapter` 出口前、`Runtime.route`、`NativeSession.run`（含 release 维度）、`NativeSession.route_skill`/`resolve_skill`、`Cooperation.assist` 与 `TaskRecovery.verify_resume` 在线核查）
  - `AuditChain`（在 `Runtime.execute` 拒止路径与 `Runtime._perform_run` 终态提交事务内原子追加 SHA-256 哈希链事件，零额外 fsync 开销）
  - `SecurityLabel` / `SinkPolicy`（在 `Runtime._workflow` 沿 `$step` 边传播完整度与机密级标签，阻断机密读/密钥输出流入 `Runtime._adapter` 的 `external_egress`，阻断外部非信任输出直接驱动 `workspace_write`）
  - `ProgressBreaker`（在 `Runtime._workflow` 内在线限制单步扇出、总展开节点数与重复无进展状态循环）
  - `audit_bundle_files` / `screen_metadata` / `validate_namespace`（在 `atr/native.py::_register`、多文件纯 Python 候选入库 `atr/model_cooperation.py` 与 `Catalog.pin` 在线校验）
  - `WindowsJob`（在 `NativeSandbox` 冷执行与 `WarmWorkerPool` 温池子进程按 `sys._base_executable` 挂载真实内核 Job Object；温池不设累计 CPU 时间上限，冷执行按单次超时设限）
  - `ResumeSecuritySnapshot` / `verify_resume`（在 `atr/recovery.py` 校验策略、授权、发布摘要、隔离集、急停（含 release 维度）与截止时间）
- **宿主可调用安全库 API（已完成实现与 `tests/test_security_v2.py` 对抗验证，按需由宿主/编排器显式调用）**：
  - `ReleaseManifest` / `ReleaseRegistry`（ETDI 发布固定、防 Rug Pull 与防回滚存储）
  - `PolicyGuard` / `PolicyRule`（可插拔触发点策略拦截器）与 `intersect_capabilities`（跨层权限单调收窄）
  - `ProvenanceStore`（防 MINJA / MemoryGraft 长期记忆准入与递归影响隔离）
  - `project_public_response`（Anti-MASLeak 对外白名单投影）、`canonicalize_blind_review`（A2AB-17 盲审剥离 CoT/隐写规范化）与 `reconcile_output_claims`（A2AB-18 宣称与执行证据对账）

### v2.0 本地验证记录

```powershell
uv run --no-sync pytest tests/test_security_v2.py tests/test_managed_recovery.py tests/test_model_cooperation.py tests/test_trusted_control.py tests/test_review_repairs.py -q
uv run --no-sync ruff check atr/security atr/runtime/windows_job.py atr/recovery.py atr/model_cooperation.py tests/test_security_v2.py
uv run --no-sync mypy atr/security atr/runtime/windows_job.py atr/recovery.py atr/model_cooperation.py
```

- **pytest**：100 passed（含 `tests/test_security_v2.py` 的 50 项 v2.0 对抗与正向用例，以及既有恢复、模型协作、可信控制与修复回归套件）。
- **ruff**：`All checks passed!`
- **mypy**：`Success: no issues found in 10 source files`

### v2.0 诚实安全边界

1. **静态 AST 准入与 Windows Job Object**：`audit_pure_python_ast` 仅验证受限纯 Python 静态结构，不构成通用沙箱证明；`WindowsJob` 在 Windows 宿主机上由内核强制执行内存、CPU 时间、活动进程数与 `KILL_ON_JOB_CLOSE` 生命周期回收（嵌套作业可能拒绝 UI 限制，代码如实记录 `ui_restricted`），但 Job Object 本身不提供文件系统或网络隔离；不可信代码仍须使用容器/微虚机边界。
2. **元数据筛选与脱敏**：`screen_metadata` 与 `EnhancedRedactor` 为确定性模式与结构规则，可拦截已知注入/隐写/凭据家族，但不能保证识别所有语义对抗样本或未知格式机密，因此必须与 IFC 污点标签和最小白名单投影配合使用。
3. **本地哈希链审计与盲审规范化**：`AuditChain` 在给定可信外部锚点时可检测篡改、删除或重排，但单机 SQLite 本身不等同于外部不可变 WORM 存储；`canonicalize_blind_review` 降低共谋信道带宽，但不能从信息论上消除所有隐蔽信道。
4. **未实测的远端 A2A 协议能力**：远程 Agent Card 联邦验证、SSE 长连接撤权、Webhook 回调签名以及联邦 STS 凭据交换当前不在 ATR 本机架构内，对应条件项未通过远程实测，不得据此宣称已覆盖完整跨网络 A2A 协议安全。
