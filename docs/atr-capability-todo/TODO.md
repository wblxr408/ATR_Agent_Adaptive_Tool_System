# ATR 能力实施 TODO

基线 `3770905` · 计划 `1.0.0` · [调研与交叉分析](../research/atr-skill-evolution-2026-11-23/report.md)

在现有本机 ATR 上，先测清调用成本与误召回，再收敛候选验证、固定版本维护和双客户端启用。每项能力必须同时满足结构契约和可观察验收。

ATR-01 至 ATR-10 已完成本机实现与验收，共十份完工记录和 30 个验收案例。ATR-01 至 ATR-05 的实装提交为 `8af14c0`。ATR-06 至 ATR-10 的实装提交为 `73c4f78`，本轮 18 个定向测试通过。双客户端真实账单、净收益和生产启用仍处于 hold。 [ATR-01 至 ATR-05 证据](evidence/verification.json) · [ATR-06 至 ATR-10 证据](evidence/verification-06-10.json) · [历史技能进化记录](../skill-evolution-todo.md)

## 执行规则

- `todo.json` 是唯一机器可读清单，本页供查阅。它固定任务 ID、顺序、依赖、范围、案例和契约引用。状态从 `evidence/ATR-NN.json` 推导。缺少完工记录时显示 `todo`。
- 实现前先把该任务的 A01–A03 转成正常入口的行为验收，观察目标失败。实现后按同一契约证明转绿，并运行受影响的回归和项目要求的构建检查。先验收当前任务，再沿依赖实施。
- 请求和结果都必须通过对应 Schema。完工证据使用同一计划版本、任务 ID 和实现提交，引用宿主复核、回归和实际运行记录。三个案例都通过、相关指标与效果凭据齐全、依赖任务已有完工证据，且没有未解决的阻塞，才允许写 `done`。
- 证据缺失或效果未知时记录 `hold`。Schema 核对结构与部分状态组合，宿主从案例结果、任务权限、效果记录和账单核对内容。单独填写 `validator_actor: host` 无法取得授权。
- 实施中若要改变任务边界、接口、受保护行为或门槛，先修订对应 TODO、Schema、验收案例和计划版本。没有通过已批准的变更前按现有契约验收。

## 全局约束

- **N01** 继续用现有本地 Python、SQLite、Registry 和宿主控制面；此计划不引入模型权重训练、远端编排服务或新的公开执行入口。
- **N02** 工具发现、授权、运行和验收各有独立责任。模型只能提案；本次许可绑定任务、输入、业务键、资源范围和固定工件版本。
- **N03** 开发、历史回归、选择和最终留出样本分开。提案器无法读取最终答案；在线反馈协议和固定版本盲测分别报告。
- **N04** 未授权效果或受保护回归一票拒绝。质量持平只在事先定义的辅助指标达标、证据完整且其他保护项通过时允许晋升。
- **N05** 重复送达共享业务键；未知外部效果进入待核实。根据接收端或宿主的证据确认结果，不能因恢复、超时或切换后端自动重放未知效果。
- **N06** 成本计量区分实际账单、价格估算和未知。缺失败、近邻或任一客户端的必要样本时，报告缺口并保持对应任务族启用为 hold；不同口径分别报告。
- **N07** 实验、提案和验证共用根预算及截止时间。候选数、局部改动范围、允许的任务族、评估和启用阈值由宿主在运行前固定。
- **N08** 记录仅保存最少的脱敏引用和可复验证据。凭据、留出答案和未裁决候选不会进入客户端包或模型反馈。

## 阶段与退出条件

| 阶段 | 对应任务 | 退出条件 |
| --- | --- | --- |
| S1 先测并缩短调用路径 | [ATR-01](#atr-01)、[ATR-02](#atr-02)、[ATR-03](#atr-03) | 三臂对照可解释；缺数据或未证明节省的任务维持 hold。成本未占优不妨碍后续离线改进。 |
| S2 让失败经过独立验收再晋升 | [ATR-04](#atr-04)、[ATR-05](#atr-05)、[ATR-06](#atr-06)、[ATR-07](#atr-07) | 能从真实问题追溯到候选、独立回放、权限与效果结果，受保护退化、过时父版本和未知副作用得到正确处置。 |
| S3 选择性维护已批准版本 | [ATR-08](#atr-08) | 证明能够识别相关依赖变化，验证并恢复受影响版本，且无关变化不会触发重验。 |
| S4 双客户端导出和分任务启用 | [ATR-09](#atr-09)、[ATR-10](#atr-10) | 两端同源且能回滚。按任务族复核质量、权限与费用证据后才允许出启用决策。 |

## 能力清单

<a name="atr-01"></a>

### ATR-01 建立同条件三臂测量

- [x] 复用现有测试任务、模型用量、工具回执和 price-migration；扩展为直接处理、当前 ATR、精简 ATR 三臂，记录客户端、模型、权限、任务输入、真实调用、输出、搜索轮次、时间和费用口径。 [完成证据](evidence/ATR-01.json)

先覆盖单步 CSV、多步 CSV→JSON 和相似但不该调用的任务。测量结果可为不足；成功和价格未知分别记录。

依赖 当前基线。对应差距 G1、G2，交叉分析 X01、X03，适用约束 N06、N07、N08。

实现位置 [scripts/measure_codex_evolution.py](../../scripts/measure_codex_evolution.py) · [atr/usage_probe.py](../../atr/usage_probe.py) · [atr/evals.py](../../atr/evals.py) · [atr/evolution_migration.py](../../atr/evolution_migration.py)。

| 案例 | 给定条件 | 可观察的通过条件 |
| --- | --- | --- |
| A01 三臂对齐 | 用同一输入、模型、客户端版本、预算和权限运行三臂。 | 每个任务三臂都对应同一对照标识，顺序及缓存口径可追溯，能定位是否真正调用 ATR。 |
| A02 缺失或混用拒绝 | 令一个臂未评分，另令一组模型或权限不同。 | 缺失组显式标为不足；不同条件组拒绝合并；估价与实际账单分开。 |
| A03 正确记录近邻 | 对包含 CSV 字样但没有转换任务的提示执行三臂。 | 直接处理的结果仍可评分，零 ATR 调用正确归类，差值不计入 ATR 复用收益。 |

契约 [请求 Schema](capabilities.schema.json#/$defs/Cap01Request) · [结果 Schema](capabilities.schema.json#/$defs/Cap01Result) · [完成证据 Schema](capabilities.schema.json#/$defs/Cap01Completion)。

<a name="atr-02"></a>

### ATR-02 按契约过滤并缩短发现路径

- [x] 在现有 Registry 和 Router 上区分明确 ID、歧义和不适用。明确 ID 与输入契约匹配时不加入额外搜索；单一关键词不足以触发；歧义时只返回兼容候选。 [完成证据](evidence/ATR-02.json)

复用已审查索引和现有客户端接口。发现返回的引用仅供选择，执行仍交给宿主授权。

依赖 [ATR-01](#atr-01)。对应差距 G1、G2，交叉分析 X03、X06，适用约束 N01、N02、N08。

实现位置 [atr/hook.py](../../atr/hook.py) · [atr/router.py](../../atr/router.py) · [atr/control/registry.py](../../atr/control/registry.py) · [atr/native.py](../../atr/native.py)。

| 案例 | 给定条件 | 可观察的通过条件 |
| --- | --- | --- |
| A01 明确操作走短路径 | 给出匹配的固定工具、完整输入和既有授权。 | 同一业务请求不经过额外搜索、外部模型或额外 hook 推介，结果通过现有执行入口。 |
| A02 近邻任务安静回退 | 中文提示提到 CSV 但只做概念咨询，或任务给出冲突的输出契约。 | 无工具推介或直接回退；没有持久误运行记录。 |
| A03 歧义有界 | 目录包含两个同名或相似的兼容候选，其中一个不属于当前工作区。 | 只返回当前范围内的有界候选；工具存在不等于获得执行许可。 |

契约 [请求 Schema](capabilities.schema.json#/$defs/Cap02Request) · [结果 Schema](capabilities.schema.json#/$defs/Cap02Result) · [完成证据 Schema](capabilities.schema.json#/$defs/Cap02Completion)。

<a name="atr-03"></a>

### ATR-03 固定工作流一次调用与短回执

- [x] 用现有 MCP 入口运行一个已批准的固定工作流。中间结果留在暂存或 Artifact，只返回可消费的业务摘要、引用和真实执行结果。 [完成证据](evidence/ATR-03.json)

从本地 CSV→JSON 的无外部副作用流程做起；沿用输入、效果、版本和权限检查。

依赖 [ATR-02](#atr-02)。对应差距 G1、G6，交叉分析 X03、X08，适用约束 N01、N02、N05、N08。

实现位置 [atr/mcp_server.py](../../atr/mcp_server.py) · [atr/native.py](../../atr/native.py) · [atr/service.py](../../atr/service.py)。

| 案例 | 给定条件 | 可观察的通过条件 |
| --- | --- | --- |
| A01 单入口业务一致 | 对相同的合法及边界 CSV 比较单次工作流与既有分步执行。 | JSON 业务产物、允许效果和任务归属一致。单次入口只返回摘要及必要引用。 |
| A02 失败不提前提交 | 在中间步骤后注入后置条件失败。 | 未通过根任务验收前不发布暂存效果，回执区分失败和可能未知的外部效果。 |
| A03 超长中间结果留在工具侧 | 处理大于计划回执上限的有效输入。 | 可按引用访问权限内产物，模型回执仍保持预算内。 |

契约 [请求 Schema](capabilities.schema.json#/$defs/Cap03Request) · [结果 Schema](capabilities.schema.json#/$defs/Cap03Result) · [完成证据 Schema](capabilities.schema.json#/$defs/Cap03Completion)。

<a name="atr-04"></a>

### ATR-04 从已复现问题产生受限候选

- [x] 将重复故障或用户纠正关联到复现、开发案例和根预算。对同一父版本生成可检查的局部补丁，沿用问题台账和现有提案接口。 [完成证据](evidence/ATR-04.json)

默认一条候选分支；仅在宿主授权了不同假设及预算时比较多分支。拒绝未复现或超范围的编辑。

依赖 [ATR-01](#atr-01)。对应差距 G3，交叉分析 X01、X02、X04、X09，适用约束 N01、N02、N03、N07、N08。

实现位置 [atr/evolution.py](../../atr/evolution.py) · [atr/evolution_policy.py](../../atr/evolution_policy.py) · [atr/model_cooperation.py](../../atr/model_cooperation.py)。

| 案例 | 给定条件 | 可观察的通过条件 |
| --- | --- | --- |
| A01 纠正可追溯 | 为同一业务故障重复提交脱敏纠正。 | 去重为一个问题，候选连接复现证据、开发案例、父版本及变更范围。 |
| A02 候选不能自行生效 | 候选试图编辑当前技能、判定器或受保护条款。 | 越范围修改被拒；未晋升候选不能通过默认的发现与执行入口。 |
| A03 预算和反馈隔离 | 触发超出根预算的后续提案并要求最终测试答案。 | 超预算提案被阻断；最终答案不进入模型上下文。 |

契约 [请求 Schema](capabilities.schema.json#/$defs/Cap04Request) · [结果 Schema](capabilities.schema.json#/$defs/Cap04Result) · [完成证据 Schema](capabilities.schema.json#/$defs/Cap04Completion)。

<a name="atr-05"></a>

### ATR-05 独立回放与晋升资格裁决

- [x] 沿用相同输入的基线与候选回放。分别记录修复、退化、持续成功、持续失败和未判定；选择反馈与最终测试分开，用业务结果及真实效果裁决。 [完成证据](evidence/ATR-05.json)

费用或用量辅助指标由宿主提前冻结。允许质量持平且明确达标；权限或受保护行为缺陷不能用均值补偿。

依赖 [ATR-04](#atr-04)。对应差距 G3，交叉分析 X01、X04、X05，适用约束 N02、N03、N04、N06、N07。

实现位置 [atr/evals.py](../../atr/evals.py) · [atr/evolution.py](../../atr/evolution.py) · [atr/evolution_policy.py](../../atr/evolution_policy.py)。

| 案例 | 给定条件 | 可观察的通过条件 |
| --- | --- | --- |
| A01 同质量更轻可通过 | 候选与现用版本在业务质量上持平，费用或调用指标达到已冻结的阈值。 | 完整且独立证据下可得 eligible，生效版本未变化。 |
| A02 更便宜也拒绝受保护退化 | 候选覆盖更多开发案例但漏一条受保护行，或产生额外文件效果。 | 独立验收拒绝；报告明确对应的退化或未经授权效果。 |
| A03 数据泄漏或证据不足暂缓 | 让开发集与最终集共享输入指纹，或移除最终评分。 | 重复输入进入数据完整性裁决；缺评分或费用不可比时给出 hold，输出不泄漏最终答案。 |

契约 [请求 Schema](capabilities.schema.json#/$defs/Cap05Request) · [结果 Schema](capabilities.schema.json#/$defs/Cap05Result) · [完成证据 Schema](capabilities.schema.json#/$defs/Cap05Completion)。

<a name="atr-06"></a>

### ATR-06 授权绑定与未知副作用恢复

- [x] 保留现有业务键和任务预算，关联授权、固定程序、输入、执行回执与效果状态。重传按同一键核对；超时或回执丢失时用外部证据核实。 [完成证据](evidence/ATR-06.json)

对未知外部操作只核实效果或按已有规则处置。保持本地暂存和外部效果的语义区别。

依赖 [ATR-03](#atr-03)。对应差距 G6，交叉分析 X06、X08，适用约束 N01、N02、N05、N07、N08。

实现位置 [atr/control/authority.py](../../atr/control/authority.py) · [atr/service.py](../../atr/service.py) · [atr/accounting.py](../../atr/accounting.py) · [atr/runtime/sandbox.py](../../atr/runtime/sandbox.py)。

| 案例 | 给定条件 | 可观察的通过条件 |
| --- | --- | --- |
| A01 重复请求一次效果 | 给宿主相同许可和业务键并发提交相同获批请求。 | 最多一个外部或业务效果，同一执行的后续提交返回同一可核对结果。 |
| A02 拒绝授权漂移 | 对已批准请求更换输入、工具版本或使用已过期许可。 | 执行被拒且观察到零业务效果，原因可定位。 |
| A03 回执丢失不重放 | 模拟外部效果已发生但回执丢失，再进行恢复。 | 状态为待核实，复核仅查询；生效证据确认后不再次产生业务效果。 |

契约 [请求 Schema](capabilities.schema.json#/$defs/Cap06Request) · [结果 Schema](capabilities.schema.json#/$defs/Cap06Result) · [完成证据 Schema](capabilities.schema.json#/$defs/Cap06Completion)。

<a name="atr-07"></a>

### ATR-07 宿主原子晋升与回滚

- [x] 复用现有 promote、Registry 和发布证据。晋升收据绑定父版本、候选、独立报告和宿主许可；使用比较并交换更新现行指针，回滚也记录经过授权的目标。 [完成证据](evidence/ATR-07.json)

已提交批准保持原固定版本语义；若版本撤销或许可过期，按现有授权规则拒绝。

依赖 [ATR-05](#atr-05)、[ATR-06](#atr-06)。对应差距 G3、G4、G6，交叉分析 X02、X05、X06、X08，适用约束 N02、N04、N05、N07。

实现位置 [atr/evolution.py](../../atr/evolution.py) · [atr/control/registry.py](../../atr/control/registry.py) · [atr/runtime_release.py](../../atr/runtime_release.py)。

| 案例 | 给定条件 | 可观察的通过条件 |
| --- | --- | --- |
| A01 并发晋升只生效一个 | 用同一父版本并发申请两个有资格的候选。 | 最多一项提交成功；失败项可解释父版本过时，不能覆盖先提交版本。 |
| A02 版本替换不改旧许可 | 批准 v1 后晋升 v2，再调用旧请求。 | 执行 v1 或因现有撤权规则拒绝，绝不会误执行 v2。 |
| A03 回滚有业务证据 | 将新版本回滚到仍受信的旧版，并回放代表任务。 | 默认工具解析到旧版且业务结果符合其契约，历史审计和版本引用可读。 |

契约 [请求 Schema](capabilities.schema.json#/$defs/Cap07Request) · [结果 Schema](capabilities.schema.json#/$defs/Cap07Result) · [完成证据 Schema](capabilities.schema.json#/$defs/Cap07Completion)。

<a name="atr-08"></a>

### ATR-08 按受影响依赖选择性复验

- [x] 保留使用频率和保留策略，叠加依赖版本、适用条件或质量漂移信号。将变化和受影响版本、案例相连，执行最小必要的回放。 [完成证据](evidence/ATR-08.json)

区分不相关更新、短时环境故障与可复现失效。已批准版本的撤销或暂停由宿主判定；恢复时保留证据。

依赖 [ATR-07](#atr-07)。对应差距 G2、G4，交叉分析 X06、X07、X09，适用约束 N01、N02、N04、N07。

实现位置 [atr/control/lifecycle.py](../../atr/control/lifecycle.py) · [atr/control/registry.py](../../atr/control/registry.py) · [atr/evolution.py](../../atr/evolution.py)。

| 案例 | 给定条件 | 可观察的通过条件 |
| --- | --- | --- |
| A01 无关变化不扩大重验 | 更新一个不在目标工件依赖图内的客户端配置或工具。 | 不触发该工件回放，其他使用和保留特性保持。 |
| A02 相关变化精确定位 | 改变固定工作流依赖的输入契约或输出字段。 | 只对受影响版本和任务族发出复验决策，回放失败时进入暂缓或退出。 |
| A03 暂时故障与真正失效区别处理 | 分别注入一次超时和可复现的持续契约错误。 | 超时不会直接退役版本；持续错误触发受控复验及可解释的替换或暂缓。 |

契约 [请求 Schema](capabilities.schema.json#/$defs/Cap08Request) · [结果 Schema](capabilities.schema.json#/$defs/Cap08Result) · [完成证据 Schema](capabilities.schema.json#/$defs/Cap08Completion)。

<a name="atr-09"></a>

### ATR-09 同一版本导出双客户端工件

- [x] 用单一宿主批准记录派生薄 SKILL.md、客户端配置和能力矩阵。明确客户端装载方式、版本、资源权限和现有配置合并。 [完成证据](evidence/ATR-09.json)

导出到暂存。导出和格式校验不会自动安装、改变授权或包含凭据与私有验收材料。

依赖 [ATR-07](#atr-07)、[ATR-08](#atr-08)。对应差距 G5、G6，交叉分析 X06、X08，适用约束 N01、N02、N08。

实现位置 [atr/client_install.py](../../atr/client_install.py) · [atr/storage.py](../../atr/storage.py) · [atr/mcp_server.py](../../atr/mcp_server.py)。

| 案例 | 给定条件 | 可观察的通过条件 |
| --- | --- | --- |
| A01 双端包同源 | 从一个批准版本派生 Codex 与 Claude Code 工件。 | 两端可追溯到同一工具、版本、发布证据和允许的 MCP 入口。 |
| A02 拒绝未批准或泄露内容 | 用未审查候选或携带不应分发的材料请求导出。 | 拒绝导出或进入待核实，且产物不包含凭据、答案及未审批脚本。 |
| A03 跨客户端配置可回退 | 按代表场景演练升级后的配置恢复到上一批准工件。 | 能恢复旧配置和固定版本，同时保留用户其他有效配置。 |

契约 [请求 Schema](capabilities.schema.json#/$defs/Cap09Request) · [结果 Schema](capabilities.schema.json#/$defs/Cap09Result) · [完成证据 Schema](capabilities.schema.json#/$defs/Cap09Completion)。

<a name="atr-10"></a>

### ATR-10 按任务族做双端启用判定

- [x] 沿用 migration_gate 和记账证据，为每个任务族记录 Codex 和 Claude Code 的真实配对、权限、回退、工具版本和费用证据；判定可启用、暂缓或回滚。 [完成证据](evidence/ATR-10.json)

任务族单独裁定。缺客户端证据、可确定的费用口径或受保护结果时保持 hold；估价继续用于分析。

依赖 [ATR-01](#atr-01)、[ATR-03](#atr-03)、[ATR-08](#atr-08)、[ATR-09](#atr-09)。对应差距 G1、G5、G6，交叉分析 X01、X03、X05、X06、X08，适用约束 N02、N04、N05、N06、N07。

实现位置 [atr/evolution_migration.py](../../atr/evolution_migration.py) · [scripts/measure_codex_evolution.py](../../scripts/measure_codex_evolution.py) · [atr/client_install.py](../../atr/client_install.py)。

| 案例 | 给定条件 | 可观察的通过条件 |
| --- | --- | --- |
| A01 缺一客户端只暂缓 | 提交已评分的 Codex 记录和 Claude 请求失败的记录。 | 对应任务族为 hold，缺口写入证据，其他已单独验收任务族不被连带更新。 |
| A02 完整且达标后才可启用 | 两端同工件完成业务、权限、恢复和事先定义的成本验收。 | 输出可启用该任务族的宿主决策及来源；批准信息独立于客户端自评。 |
| A03 受保护退化必须回退 | 激活后复验发现权限效果或业务回归。 | 按记录执行回退，保留可追溯的候选版本和裁决证据。 |

契约 [请求 Schema](capabilities.schema.json#/$defs/Cap10Request) · [结果 Schema](capabilities.schema.json#/$defs/Cap10Result) · [完成证据 Schema](capabilities.schema.json#/$defs/Cap10Completion)。


## 如何复验

从仓库根目录运行统一校验，得到每项能力的状态。它核对已审定的计划与 Schema、能力身份、依赖、证据引用和三个验收案例。单项交付用 `--require ATR-NN`，全量交付用 `--require-all`。两种模式都会在要求的能力尚未通过时返回非零状态。

```powershell
uv run --no-sync python -m scripts.validate_capability_todo
uv run --no-sync python -m scripts.validate_capability_todo --require-all
```

校验以仓库中 `9bdf67c` 保存的计划和契约为锚点。计划升级时一并审定新契约、验收条件和锚点。

### ATR-06 至 ATR-10 的本地入口

| 能力 | 入口与证据 |
| --- | --- |
| ATR-06 | 宿主对已批准的执行调用 `Runtime.deliver_bound`。以同一业务键重试，待核实的外部效果由宿主提供独立查询回执。 |
| ATR-07 | 宿主通过 `Evolution.authorize_transition` 绑定独立验证结果，再用 `apply_transition` 原子切换版本。回滚的业务证明来自 `validate_rollback`。 |
| ATR-08 | 宿主通过 `Runtime.revalidate_change` 提交版本变化。依赖与契约变化用 `tool@version` 定位，客户端变化使用宿主提供的固定版本映射。回放结果保存在复验决定下。 |
| ATR-09 | `stage_release` 从已应用的宿主版本切换生成两端工件。 `preview_staged_configs` 返回合并后的内容。暂存 MCP 在宿主审核过的输入与版本范围内提供 `atr_run`。 |
| ATR-10 | 宿主用 `freeze_rollout_cost` 固定阈值，再提交本机可核对的配对运行、账单和回退证据给 `decide_rollout`。本地测试使用模拟的客户端与账单证据。 |

### ATR-01 至 ATR-05 的本地入口

| 能力 | 入口与证据 |
| --- | --- |
| ATR-01 | 用现有 Codex 采集脚本的 `--matrix-request` 模式生成三臂报告。宿主给出 ATR-01 请求记录、最大启动次数与总时限。已有 `price-migration` 读取报告并校验 ATR-01 结果。客户端请求轮次缺失时，保留已观察到的业务结果，正式比较标为证据不足。 |
| ATR-02 | 宿主 `Runtime.route` 对已知工具直接核对契约。MCP 的 `atr_search` 可同时按输入与输出契约筛选，`atr_run` 可传固定 `version`。Hook 对概念咨询和显式工具调用保持安静。 |
| ATR-03 | 通过现有 `atr_run` 传 `tool_id="native.csv-json"`、`version="v1"` 和 `inputs={"text": …, "row": 0, "key": …}`。成功时返回短摘要与 Artifact 引用。大结果可在同一任务用 `atr_assist` 的 `mode="artifact"`、`artifact_ref`、`artifact_offset` 读取。 |
| ATR-04 | 宿主在已配置的 `Evolution` 上运行 `reproduce_issue(issue, development_case)`。用返回的运行 ID、父版本、开发案例与任务根 ID 构造 ATR-04 请求，再用 `propose_confirmed(round_id, request, proposal)` 保存局部候选。 |
| ATR-05 | 宿主用同一 `Evolution` 的 `evaluate_independent(request)` 对该轮候选做成对回放。请求中的 `policy_ref` 与 `evaluator_ref` 使用已配置的契约版本标识 `evolution.revision`。选择集对应 `anchor`，最终留出集对应 `audit`。当前辅助门槛采用宿主预先配置的 `min_calls_saved`。 |

三臂采集会明确启动用户指定的 Codex 可执行文件。用户自行授权采集时可用以下命令，报告写入一个新目录。

```powershell
uv run --no-sync python -m scripts.measure_codex_evolution --codex <可执行文件路径> --matrix-request <宿主请求JSON> --output <新目录> --max-launches 9 --deadline-seconds 1500
```

本地验收使用固定 CSV、同一进程的 SQLite 控制库、真实 native 执行及 stdio MCP。外部模型交互使用隔离替身，因此业务路径、限制与 Schema 可复验，真实客户端账单和净收益仍需在获准的采集里取得。

在本目录，从已有 `jsonschema` 的 Python 环境运行。首先验证计划，再把实际的请求、结果或完工证据保存为 JSON，用同一套能力 Schema 验证。

```powershell
python -m jsonschema -i todo.json todo.schema.json
python -m jsonschema -i path/to/capability-record.json capabilities.schema.json
```

包含日期格式的完整校验可用：

```powershell
python -c "import sys,json; from pathlib import Path; from jsonschema import Draft202012Validator as V,FormatChecker; read=lambda p:json.loads(Path(p).read_text(encoding='utf-8')); s=read(sys.argv[1]); V.check_schema(s); V(s,format_checker=FormatChecker()).validate(read(sys.argv[2]))" capabilities.schema.json path/to/capability-record.json
```

每次有完成证据时，宿主按下列顺序核对。

1. `capability_id` 和 `plan_version` 对应当前计划，`implementation_revision` 对应实际接受检查的代码。
2. `result_refs` 指向经同一能力结果 Schema 校验过的记录，A01–A03 的证据可追溯到正常入口及观察到的结果、效果和指标。
3. 当前任务的依赖已经有通过的证据。需要解锁启用时，按任务族与客户端读取真实质量、权限、恢复和计费结果。
4. 只有代码审查、受影响的回归以及行为验收完成后，宿主才写 `done`。缺失或失败的记录继续保留，复验时引用新的运行身份。

[机器可读 TODO](todo.json) · [TODO Schema](todo.schema.json) · [30 个能力记录 Schema](capabilities.schema.json)
