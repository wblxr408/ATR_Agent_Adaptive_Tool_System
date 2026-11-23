# ATR 工具自进化调研与改进路线

调研日 2026-11-23 · ATR 基线 `3770905` · 10 篇论文、10 个开源项目、10 份大厂资料

**优先把 ATR 的调用路径做短，并测出哪些任务值得交给 ATR。** 现有项目已经有独立验收、候选版本、配对回放与宿主晋升。此轮最值得投入的是找到当前多花的输入 Token 出在哪里，并验证精简路径能否保住业务结果、降低误调用。在确认收益的任务族上，再扩展技能更新和分发。 [现有配对与实现记录](../../../docs/skill-evolution-todo.md)

## 当前证据

2026-11-21 的 Codex 配对中，直接处理和 ATR 均通过 3/3。实际调用 ATR 的两组案例，估算每次净节省为负。低频近邻两端均未调用 ATR，不能把差值归给 ATR。这是 API 等价价目估算，尚缺实际应付金额及 Claude Code 的可评分配对。 [原始项目记录](../../../docs/skill-evolution-todo.md)

| 任务族 | 直接处理 / ATR 输入 Token | 直接处理 / ATR 延迟 | 估算每次净节省 |
| --- | ---: | ---: | ---: |
| 单步 CSV | 24,655 / 49,745 | 27.03 / 39.49 秒 | −0.035116 USD |
| 多步 CSV→JSON | 23,611 / 72,678 | 36.28 / 37.04 秒 | −0.133386 USD |
| 低频近邻 | 24,661 / 23,801 | 26.34 / 22.27 秒 | 0.008600 USD（均未调用 ATR） |

## 可以解决的不足

| 差距 | 当前依据 | 建议的改善 |
| --- | --- | --- |
| G1 客户端复用开销偏高 | 2026-11-21 的三组 Codex 配对两端各通过 3/3；单步与多步的估算净节省分别为 −0.035116 和 −0.133386 USD，近邻两端均未调用 ATR。现有证据仍无法定位固定工具定义、hook、额外搜索轮次和返回结果各贡献了多少开销。 [2026-11-21 发布与 Codex 配对](../../../docs/skill-evolution-todo.md) · [客户端用量、调用与业务结果](../../../scripts/measure_codex_evolution.py) · [hint](../../../atr/hook.py) | 把成本分解到调用路径；在条件明确时省去搜索与重复上下文。 |
| G2 适用性和误召回 | 本机 hook 对三类内置工具查关键词，常规 Router 会接受唯一兼容检索结果。兼容性已有输入、输出及副作用过滤，仍缺按真实任务区分意图、明确近邻反例和测量误召回的证据。 [hint 的 keywords 与短提示](../../../atr/hook.py) · [Router.route](../../../atr/router.py) · [Registry.compatible 和 search](../../../atr/control/registry.py) | 先按确定性输入与操作条件过滤，给不确定请求留回退路径，并报告错误建议与因之产生的实际误调用。 |
| G3 晋升证据的覆盖与成本 | 现有 CSV 试点已经有独立锚集、配对回放、问题台账、分支及受控晋升。需要验证案例跨任务族、真实双端和版本变化是否仍然有效，并把多轮修复的完整费用计入。 [EvolutionContract、evaluate、promote](../../../atr/evolution.py) · [ReplayPair、decide_replay](../../../atr/evals.py) · [E01–E15 及 2026-11-21 发布与 Codex 配对](../../../docs/skill-evolution-todo.md) | 在现有机制上增加独立的时间留出、客户端留出和按实际业务效果评分，避免把修复样例当作泛化。 |
| G4 依赖和客户端变化触发复验 | 生命周期已按有效调用和时间处理晋升、归档与清理，也有锁定依赖和运行时发布门。现有材料尚未证明专门针对每个工件受依赖与客户端变化影响的选择性重验策略。 [Lifecycle.tick](../../../atr/control/lifecycle.py) · [Registry._dependencies、rollback](../../../atr/control/registry.py) · [stage_runtime_release](../../../atr/runtime_release.py) | 按受影响实例回放、暂停与复验，降低环境变化后仍强行复用或全量重验的代价。 |
| G5 跨客户端工件与效果一致性 | 当前已具备 Codex、Claude Code 双端本机接入；现有试点记录仍缺 Claude Code 的可评分业务对照和真实账单。需要从同一批准工件派生两端行为，并声明客户端支持差异。 [客户端接入与工具格式](../../../docs/native-clients.md) · [Claude 客户端观察与 Codex 实测](../../../docs/skill-evolution-todo.md) · [双端安装与配置](../../../atr/client_install.py) | 减少双模板和版本漂移，将客户端能力差异、实际成功率与实收费用写入启用判据。 |
| G6 授权事件与业务效果核对 | ATR 已有宿主身份、可信规则、根预算及已批准操作幂等控制。多步骤中途失败或外部结果未知时，需要继续区分已验证状态、本地可能回滚的改动和已经发生的外部效果。 [BehaviorRule 与受信操作](../../../atr/control/authority.py) · [工作流执行、暂存及恢复](../../../atr/service.py) · [授权、取消与恢复说明](../../../docs/runtime.md) | 将许可、执行和效果证据逐步关联；支持安全回退和至少一次传输下的单次业务效果核对。 |

## 技术组织

```mermaid
flowchart LR
    A["Codex / Claude Code"] --> B["本地发现：明确 ID、契约过滤"]
    B -->|不适用| D["直接处理"]
    B -->|适用| C["宿主授权与固定版本执行"]
    C --> E["简短结果、工件引用和效果记录"]
    E --> F["脱敏失败或用户纠正"]
    F --> G["离线候选补丁"]
    G --> H["独立配对回放：修复、退化、权限、成本"]
    H -->|宿主裁决通过| J["注册版本、灰度、回退"]
    J --> B
    K["依赖、接口或客户端变化"] --> H
```

| 责任 | ATR 所在位置 | 组织方式 |
| --- | --- | --- |
| 工具发现与调用 | [hook](../../../atr/hook.py) · [Router](../../../atr/router.py) · [Registry](../../../atr/control/registry.py) · [MCP 包装](../../../atr/mcp_server.py) | 规则先按意图、输入和权限范围筛候选，明确 ID 可少一次发现请求。检索输出只提示可用版本。 |
| 授权、执行与记录 | [authority](../../../atr/control/authority.py) · [service](../../../atr/service.py) · [accounting](../../../atr/accounting.py) | 根任务绑定工件版本、输入、资源和业务键。明确区分发现、授权、执行结束、结果与效果验证。 |
| 候选与验收 | [evolution](../../../atr/evolution.py) · [evals](../../../atr/evals.py) | 从可复现失败出发，冻结现用版本和候选版本，按相同案例分别回放。历史成功案例保护现有行为，时间留出样本检验迁移。 |
| 维护与发布 | [lifecycle](../../../atr/control/lifecycle.py) · [runtime release](../../../atr/runtime_release.py) · [client install](../../../atr/client_install.py) | 维护受影响的版本和依赖，把同一已批准工件导出给不同客户端。保留原先可用的退路。 |

成本实验建议使用三臂配对。A 是直接处理，B 是现有 ATR，C 是精简 ATR。同任务族、同业务输入、同模型、同权限、同客户端版本；打乱运行顺序，记录缓存因素及输入输出分项，对应核查最终业务产物、效果和调用路径。主指标是任务完成及受保护行为，成本与延迟用于比较通过质量门的路径。若暂时只能用价目估算，绝对金额分别标注估价和未知部分。净节省需扣除候选生成、独立回放和后续维护费用。 [SkillsBench](https://arxiv.org/html/2602.12670) · [现有费用口径](../../../docs/cost-benefit.md)

## 实施顺序与退出条件

### S1 先测清成本与误召回

以本机 CSV、CSV→JSON 和近邻任务建立三臂配对：直接完成、当前 ATR、精简 ATR。精简路径优先用明确工具 ID 和固定工作流；hook 遇到参数不全或近邻任务保持安静。记录模型回合、工具搜索、缓存输入、输出、用户或主 Agent 触发方式和最终效果。

完成条件是在固定客户端、模型、权限和任务输入下同时报告候选召回、误调用、业务质量、端到端延迟及完整费用。对每个任务族算置信区间或披露小样本的不确定性，成本不占优的路径维持 hold。

对应差距为 G1、G2。参考 [P05](#p05)、[P08](#p08)、[R02](#r02)、[R04](#r04)、[R05](#r05)、[I02](#i02)、[I08](#i08)。

### S2 把真实失败接入现有晋升门

宿主接收可复现失败与人工纠正，按失败类别建立开发、保护、选择与最终留出集。提案仅产出局部版本，宿主在隔离的固定输入上成对回放，通过权限及效果门后再比较修复、退化和成本。运行与账本继续用同一根身份。

完成条件是证明可重复修复且历史受保护案例无退化，评估集版本和运行可回溯；重复送达或中断恢复不重复提交副作用。遇到不确定账单或未知效果时不自动重放。

对应差距为 G3、G6。参考 [P01](#p01)、[P02](#p02)、[P03](#p03)、[P04](#p04)、[P06](#p06)、[P07](#p07)、[R01](#r01)、[R06](#r06)、[R08](#r08)、[R09](#r09)、[R10](#r10)、[I03](#i03)、[I04](#i04)、[I05](#i05)、[I06](#i06)、[I07](#i07)、[I09](#i09)。依赖 S1 的证据。

### S3 用契约和依赖变化触发生命周期维护

用现有 Registry 与 Lifecycle 存适用条件、依赖版本、客户端版本和最近通过的验收；仅在相关契约改变或持续出现本该成功的错误时，把对应版本标为待复验。回放后复活、替换或保留归档。

完成条件是回放验证三个分支：无关版本变化不触发重验，有关变化触发且隔离受影响任务，合约恢复后回到可用版本。分别报告误停、维护时间和重验成本。

对应差距为 G2、G4。参考 [P08](#p08)、[P09](#p09)、[P10](#p10)、[R02](#r02)、[R06](#r06)、[R09](#r09)。依赖 S2 的证据。

### S4 从同一批准工件生成双客户端包

以 Python 和 SQLite 中的 ATR 注册工件为源，导出薄 SKILL.md 与适用的 MCP 配置。客户端只携带发现和调用信息，权限、执行版本、结果校验仍位于宿主。显式试点并按能力矩阵启用。

完成条件是同一工件在真实 Codex 与 Claude Code 完成受保护回放、升级、回退和权限核对。扩大启用前获得对应任务族的质量与完整成本证据。

对应差距为 G5、G6。参考 [R03](#r03)、[R04](#r04)、[R05](#r05)、[R07](#r07)、[I01](#i01)、[I07](#i07)、[I09](#i09)、[I10](#i10)。依赖 S1、S2、S3 的证据。


## 30 项的交叉与冲突

30 项可以归入六个有交叉的工程问题。未发现两项来源在同一任务、模型、预算、生成协议和验收口径下报告直接互相否定的结果。对 ATR 真正需要取舍的是同一阶段是否重复建设，以及谁能编辑、晋升和执行何种版本。

| 同一个问题 | 对应来源 | 哪些机制可合并 |
| --- | --- | --- |
| C1 技能适用性、发现与上下文开销（6 项） | [P02](#p02)、[P08](#p08)、[R04](#r04)、[R05](#r05)、[I02](#i02)、[I08](#i08) | 都在减少模型看见、检索或调用的内容。P02/P08 提供适用知识，R05 给出低成本候选选择，R04 是协议载体，I02/I08 分别启用延迟展开和服务端组合。 只建设一条本地发现链。已有工具 ID 且输入满足契约时走短路，模糊请求才展开少量候选，固定流程由运行时组合。 |
| C2 从经验生成或修订技能候选（6 项） | [P01](#p01)、[P03](#p03)、[P06](#p06)、[P07](#p07)、[R01](#r01)、[I06](#i06) | 共同使用任务反馈产生下一版工件。P01/P03 提取可执行程序，P06/P07 优化文本和编辑额度，R01 提供编辑入口，I06 探索多分支候选。 复用现有 Proposal、问题台账和编辑预算。首轮只引入受限补丁，有明确不同修复假设时才允许分支。 |
| C3 从可复现失败到独立验收（6 项） | [P04](#p04)、[P05](#p05)、[R10](#r10)、[I03](#i03)、[I04](#i04)、[I05](#i05) | 对应同一条证据链的不同环节。I04 收集真实纠正，I05 编排修复回合，P04/P05 负责配对，I03 区分能力与回归，R10 记录断言和结果。 在 ATR 的宿主验收上统一任务 ID、结果、效果、判定器版本和费用。能力、回归与最终留出集分开维护。 |
| C4 版本、漂移与技能维护（4 项） | [P09](#p09)、[P10](#p10)、[R02](#r02)、[R07](#r07) | P09 给出生命周期管理思路，P10 侧重环境变化导致的失效；R02 处理来源和会话装载，R07 处理工件固定版本的寻址。 保持一个 Registry 和 Lifecycle。索引刷新供后续发现，固定的执行引用绑定版本；只对相关依赖变化或漂移信号触发重验。 |
| C5 客户端发现格式和分发（3 项） | [R03](#r03)、[I01](#i01)、[I10](#i10) | R03 与 I01 围绕同一个 Agent Skills 格式，I10 用插件包分发技能和 MCP 配置。三个来源是格式、加载实践与分发层。 保留一份 ATR 工件记录，生成一个标准 SKILL.md，再按两端实际支持范围生成插件或本地安装配置。 |
| C6 授权、隔离、恢复与副作用（5 项） | [R06](#r06)、[R08](#r08)、[R09](#r09)、[I07](#i07)、[I09](#i09) | 都在约束运行，但位置不同。I09 收集确认，I07 做每次执行前的授权决策，R08 管理隔离与超时，R06 和 R09 分别提供状态持久化与活动启动去重参考。 统一写入根任务身份、权限、固定版本、业务键和效果状态，保留当前本地宿主；对未知外部效果进入待核实。 |

这张表按每项资料的主要用途排入一组，合计 30 项。Agent Skills 规范、Anthropic 技能加载实践与 Agent Plugins 包属于同一套分层设计。MCP Python SDK、Anthropic 工具搜索与 Cloudflare Code Mode 也有共同接口基础。把这样的资料用于设计时，分别取所需层次的机制，评价效果时看独立试验与适用条件。

### 需要明确取舍的九个问题

#### X01 自动生成的技能会变差，还是会变好？

SkillsBench 的诊断条件让 Agent 先自编技能，再用生成包做任务。所读版本的三个配置均低于无技能对照。SkillGen 和 SkillOpt 使用跨案例轨迹、候选筛选和单独的最终留出集，衡量的是经过筛选的技能，SkillGen 仍观察到通过门槛后在留出样本退化。 [P04](#p04) · [P05](#p05) · [P06](#p06)

原文任务、生成协议、筛选和使用方式都不同。这些结果无法互相推翻，也无法给出 ATR 上的收益。

**ATR 取舍**　给自生成工件只发候选身份。用直接处理、当前批准技能、经过独立筛选的候选做同一输入下的对照；记录调用是否实际发生。

**怎么验收**　固定客户端、模型、数据和预算，报告配对修复、退化、未召回、缺失任务和净费用。

#### X02 同一技能可否由 Agent 自己修改和启用？

Voyager 在其游戏循环中由自验证确认后写入库，SkillWeaver 调试通过的 API 进入技能库，Hermes 的部分编辑直接操作技能目录。ATR 的晋升绑定独立验收和宿主授权。 [P01](#p01) · [P03](#p03) · [R01](#r01) · [P04](#p04) · [I07](#i07) · [ATR 晋升入口](../../../atr/evolution.py)

若 Agent 写入的路径就是 ATR 当前生效版本的来源，编辑可先于独立验收生效，破坏固定版本与宿主晋升。

**ATR 取舍**　借鉴提案、执行反馈及局部编辑体验，把写入限定在候选路径；模型检查仅作为开发反馈，生效指针由宿主事务更新。

**怎么验收**　让 Agent 写入可解析但错误的候选，确认已生效版本及权限均不变，独立验收拒绝后仍由原版本处理。

#### X03 按需搜索与一次执行怎样选？

Anthropic 通过延迟加载降低大目录前缀开销，但明确指出少量精简工具时可能不划算。Cloudflare 用 search/execute 两个入口和服务端代码组合，报告的是超大 OpenAPI 工具面。ATR 已有短固定入口和本地工作流。 [R04](#r04) · [R05](#r05) · [I02](#i02) · [I08](#i08)

若对明确固定操作依次套本地检索、模型检索、结构展开和服务端组合，会增加访问环节。把两种大工具集优化叠起来无法推出更低成本。

**ATR 取舍**　已知 ID 且输入满足契约时直接走授权执行。只有歧义时查候选，固定多步采用单次工作流执行。把 Cloudflare 的受控组合当作设计参考。

**怎么验收**　对显式 ID、先搜后跑和一键工作流逐项计入模型轮次、工具定义、输出、回退和延迟。

#### X04 在线学习能否和最终盲测混用？

AWM 设有从较早测试任务归纳工作流的在线协议。SkillOpt 的选择集用于接受补丁，最终报告用独立测试集；SkillGen 也检查留出迁移。真实纠正可作为改进反馈。 [P02](#p02) · [P04](#p04) · [P06](#p06) · [I03](#i03) · [I04](#i04) · [ATR 独立锚集](../../../docs/skill-evolution-todo.md#e02-建立案例池并自检验收器)

如果将最终验收样本或答案回流给提案器，再用同一批样本报告泛化，独立性即消失。按时间滚动的在线协议需要单独解释。

**ATR 取舍**　把在线纠正先转为开发案例；宿主保管选择与最终留出。需要度量持续学习时，用按时间排列的先预测后学习协议，另报告固定版本盲测。

**怎么验收**　给案例标记首次暴露与首次使用时间，确认同一输入及近重复样本没有同时出现在提案与最终测试中。

#### X05 质量持平但费用下降，能否晋升？

SkillOpt 论文默认选择门要求分数严格提高，平手拒绝。ATR 的 CSV 试点契约允许主指标持平且辅助指标达标。SkillAdam 调节改动幅度，AlphaEvolve 可比较多候选。 [P06](#p06) · [P07](#p07) · [I06](#i06) · [ATR 试点验收标准](../../../docs/skill-evolution-todo.md#e01-冻结试点和通过标准)

照搬 SkillOpt 默认单分门，会拒绝通过所有质量保护但达到预设成本改进的候选。反过来，允许平均分或费用补偿受保护退化会违反 ATR 契约。

**ATR 取舍**　宿主先核对权限、业务结果、效果和受保护回归，再比较预先定义的成本或延迟阈值。有绝对安全或结果错误的一票拒绝。

**怎么验收**　保留两条独立用例：质量持平且达到成本阈值可以过门，存在受保护退化即使更便宜也拒绝。

#### X06 技能来源刷新会不会改到已批准的执行？

OpenClaw 的来源和快照可随环境或配置刷新，插件可更新，ADK 工件可以按版本加载。历史运行有权依据当时审核的固定版本解释。 [P10](#p10) · [R02](#r02) · [R07](#r07) · [I10](#i10) · [ATR 运行与授权](../../../docs/runtime.md)

若批准后通过工具名称或最新版本重新解析执行，索引更新便可能切换到未经本次许可的内容。

**ATR 取舍**　刷新只影响后续候选列表。运行时显式绑定已批准版本，遇撤权或确认过期时由宿主拒绝；新版本依赖变更先重验。

**怎么验收**　批准 v1 后发布 v2，再跑同一授权，核对只执行许可明确绑定的 v1 或按既有撤权规则拒绝。

#### X07 按使用频率决定保留，还是按运行质量决定维护？

SkillForge 用使用情况和表现调整技能状态，When Agent Skills Go Stale 区分持续成功但成本上升和真正失败，Skill-V 用结果反例修订已生效的适用边界。 [P08](#p08) · [P09](#p09) · [P10](#p10) · [R02](#r02)

只看使用次数会遗漏高频但已经变慢或碰到错误环境的技能。每次任何版本变化都全量回放也会浪费维护预算。

**ATR 取舍**　保留现有用量计数作为归档信号，增加与技能实际依赖相关的版本变化、契约失配和持续质量下降；按影响选择回放范围。

**怎么验收**　模拟无关升级、相关字段变化和短时超时，记录误停、复验成本及业务结果恢复情况。

#### X08 格式、授权、隔离、恢复是不是重复检查？

Agent Skills 和插件定义怎么发现、安装与分发；确认和策略定义谁能发起具体动作；沙盒控制执行边界；检查点保存运行状态，活动启动去重处理重复请求。 [R03](#r03) · [R06](#r06) · [R08](#r08) · [R09](#r09) · [I01](#i01) · [I07](#i07) · [I09](#i09) · [I10](#i10)

各层检查不同事实。若用插件格式、人工确认、容器存活或检查点恢复代替业务效果验收，可能放行错误结果或重复外部副作用。

**ATR 取舍**　保留一套宿主策略并在各层记录不同证据。外部服务结果未知时停在待核实，向支持幂等的接收端绑定业务键。

**怎么验收**　分别测试有效格式但未获授权、获得授权但结果错误、传输重复、外部效果已发生但回执丢失四类独立情境。

#### X09 技能更新需不需要一并训练模型？

SkillOpt 和 SkillAdam 从轨迹优化外部技能文本，目标模型可保持固定；SkillForge 的基准实验将强化学习与技能库状态转移一起做。AlphaEvolve 还展示了在可自动评分任务上对程序开展候选搜索。 [P06](#p06) · [P07](#p07) · [P09](#p09) · [I06](#i06)

两种路线优化的变量和资源不同。把 SkillForge 的整体收益当作状态机单独贡献，或把它变成 ATR 的本地升级前置条件，都超出原证据。

**ATR 取舍**　现阶段提取状态转移和复验思想，继续用既有模型 API。若未来有可训练模型和可用数据，再单独提出训练对照。

**怎么验收**　用同模型同预算回放比较现用策略和新状态信号，单列维护收益。未来若做训练，再分出固定技能与联合训练的对照。


### 可以合并成四条建设线

1. 用现有 Router、Registry 和 MCP 形成一条发现到执行的链。目录变大或遇到歧义时增加搜索，固定小工具走短路径。
2. 用现有 Evolution 把纠正、候选、配对回放和晋升串起来。候选生成方法可以替换，宿主验收、盲测边界和同一根预算始终有明确归属。
3. 以不可变工件作为版本与分发依据。目录和会话可刷新，运行绑定批准版本；环境变化时只复验实际受影响的版本。
4. 按授权、隔离、恢复和业务效果各自的责任补齐记录。已有工具满足相同职责时复用一个入口。

## 调研范围

用英文主题词检索 arXiv、出版或会议页、GitHub 和厂商站点，选入有可审查机制且能对应本仓库的代表性资料；涵盖早期经典、2026 年最新工作与业界实践。GitHub 项目在 2026-11-23 直接用 GitHub API 核对星数和许可证，以同日仓库提交固定源码；行业记录来自发布者本人。记录与历史资料交叉阅读，30 项是定向样本。

检索围绕四组问题展开：`executable skill acquisition / workflow memory`、`self-evolving agent skills / verified promotion`、`skill staleness / lifecycle maintenance`、`MCP tool discovery / structured evals / durable execution`。论文保留能区分关键机制或限制的代表工作。GitHub 样本同时覆盖直接技能系统与评测、持久执行等支撑组件；对每个仓库读至明确核心符号。行业资料包括工程报告、参考实现和动态实施指南。

## 论文（10 项）

| 编号 | 来源 | 主题 | ATR 差距 |
| --- | --- | --- | --- |
| [P01](#p01) | Voyager: An Open-Ended Embodied Agent with Large Language Models | 技能演化 | G3 |
| [P02](#p02) | Agent Workflow Memory | 任务路由 | G2 |
| [P03](#p03) | SkillWeaver: Web Agents can Self-Improve by Discovering and Honing Skills | 技能演化 | G3 |
| [P04](#p04) | SkillGen: Verified Inference-Time Agent Skill Synthesis | 评测与反馈 | G3 |
| [P05](#p05) | SkillsBench: Benchmarking How Well Agent Skills Work Across Diverse Tasks | 评测与反馈 | G1 |
| [P06](#p06) | SkillOpt: Executive Strategy for Self-Evolving Agent Skills | 技能演化 | G3 |
| [P07](#p07) | SkillAdam: Stable and Efficient Skill Evolution for Agents | 技能演化 | G3 |
| [P08](#p08) | Skill-V: Verifiable Self-Evolving Skill Library for Interactive Agents | 任务路由 | G2 |
| [P09](#p09) | SkillForge: Co-Evolving Skills and Agents via Dynamic Skill Lifecycles | 版本维护 | G4 |
| [P10](#p10) | When Agent Skills Go Stale: Runtime Behavior and Selective Maintenance in Evolving Environments | 版本维护 | G4 |

<a name="p01"></a>

### P01 · Voyager: An Open-Ended Embodied Agent with Large Language Models

2024 · TMLR（期刊，2023 年首发预印本） · 引用键 `wang2024voyager`。经典先例。

**实现**　根据环境状态安排逐步变难的任务。把通过环境反馈、执行错误修正和自评的 JavaScript 行为保存为技能，用描述向量召回，并把简单技能组成复杂技能。

**限制**　跨存档迁移发生在 Minecraft，环境反馈和动作原语都相对统一。自评通过也无法证明在更复杂的外部副作用下可安全复用。

**ATR 应用**　从同一操作族的成功样本提炼最小步骤；只在离线数据集里生成边界和组合案例。沿用 ATR 的独立验收。 [atr/evolution.py](../../../atr/evolution.py)（G3）

**怎么验收**　提交同功能不同命名的输入、异常输入及超范围输入，逐项比较业务结果、回退和效果边界。

[论文全文（§2.1–2.3、§3.4）](https://arxiv.org/html/2305.16291) · [发表或会议记录（TMLR，2024 年 3 月）](https://openreview.net/forum?id=ehfRiF0R3a)

<a name="p02"></a>

### P02 · Agent Workflow Memory

2025 · ICML 2025（会议） · 引用键 `wang2025awm`。经典先例。

**实现**　从历史轨迹归纳可重复的自然语言工作流，把适用的步骤提示给后续任务；支持事先从训练数据提取，也支持执行时从已解决任务归纳。

**限制**　验证集中在网页任务；自然语言步骤需要模型二次解释，流程复用的收益不能直接换算为本地 MCP 的成本收益。

**ATR 应用**　在既有清单上保存工作流的输入条件、起始状态和典型反例；先按工作流结构与输入契约缩小候选范围。 [atr/control/registry.py](../../../atr/control/registry.py)（G2）

**怎么验收**　在同一业务意图的不同表述及同名但不适用任务上，报告检索覆盖、误调用和放弃机会。

[论文全文（§3–5；正式版 PMLR 267）](https://arxiv.org/html/2409.07429) · [发表或会议记录（ICML 2025，PMLR 267:63897–63911）](https://proceedings.mlr.press/v267/wang25bx.html)

<a name="p03"></a>

### P03 · SkillWeaver: Web Agents can Self-Improve by Discovering and Honing Skills

2025 · arXiv（采用 v1 全文） · 引用键 `zheng2025skillweaver`。接近 ATR 的可执行技能。

**实现**　先探索和提议技能，再把操作轨迹合成为可调用 API；用生成的测试和调试反复打磨，存入技能库供后续任务调用。

**限制**　附录报告缺少真实测试输入、判定条件难写、模型选错 API 或参数。网页区域和可写状态的迁移需要重新验证。

**ATR 应用**　将环境反馈拆为业务断言、参数错误和工具执行错误。生成案例先放开发池，晋升使用独立案例。 [atr/evolution.py](../../../atr/evolution.py)（G3）

**怎么验收**　让一个能返回合法 JSON 但遗漏行的候选与正确版本回放同样输入，核对晋升结果及首个偏差步骤。

[论文全文（§2、§4、附录 D.2）](https://arxiv.org/html/2504.07079v1)

<a name="p04"></a>

### P04 · SkillGen: Verified Inference-Time Agent Skill Synthesis

2026 · NeurIPS 2026 官方 Poster 名单（arXiv 采用 v1 全文） · 引用键 `ma2026skillgen`。接近 ATR 的晋升验证。

**实现**　对比成功与失败轨迹归纳技能，在相同案例上比较有无技能的结果，把修复和退化都计入迭代选择。

**限制**　通过选择门的技能仍可能在独立留出集上退化；候选生成和成对回放需要额外模型预算。

**ATR 应用**　保留 ATR 已有修复／退化配对，新增配置与时间隔离的留出集，并记录每轮评估增加的完整成本。 [atr/evals.py](../../../atr/evals.py)（G3）

**怎么验收**　同一任务输入、模型和预算下报告修复、退化、持续失败和持续成功四格；留出集保持独立。

[论文全文（§3.2–3.3、附录 C.5/C.9）](https://arxiv.org/html/2605.10999v1) · [发表或会议记录（官方名单的 Poster 148850）](https://neurips.cc/Downloads/2026)

<a name="p05"></a>

### P05 · SkillsBench: Benchmarking How Well Agent Skills Work Across Diverse Tasks

2026 · NeurIPS 2026 官方 Poster 名单（arXiv 采用截至检索日的 HTML 版本） · 引用键 `skillsbench2026`。主流技能评测基准。

**实现**　用具体任务、人工整理技能和确定性判定器，在匹配的有／无技能条件下比较模型与执行框架。所读版本为 87 题、8 个领域，主汇总为 18 个配置。

**限制**　任务与框架间收益差异明显，紧凑技能更有优势，试验范围内自行生成的技能也难替代筛选过的技能。样本和版本变化会影响汇总。

**ATR 应用**　在同一客户端内做无 ATR、当前 ATR、精简 ATR 的配对；报告客户端之间的差异，并给输出与工具说明单独计 Token。 [scripts/measure_codex_evolution.py](../../../scripts/measure_codex_evolution.py)（G1）

**怎么验收**　覆盖单步、多步和近邻任务，计算成功率差、成本差、延迟分位数和不确定区间，同时披露缺失运行。

[论文全文（§3–6；§5.1 的最新汇总）](https://arxiv.org/html/2602.12670) · [发表或会议记录（官方名单的 Poster 139353）](https://neurips.cc/Downloads/2026)

<a name="p06"></a>

### P06 · SkillOpt: Executive Strategy for Self-Evolving Agent Skills

2026 · NeurIPS 2026 官方 Poster 名单（arXiv v2） · 引用键 `yang2026skillopt`。开源的文本优化方法。

**实现**　固定任务模型，通过轨迹反思提出增删替换的小补丁；留出选择集筛选补丁，被拒补丁进入反馈缓冲，逐轮导出最佳文本技能。

**限制**　依赖可评分轨迹和可用的留出数据；额外优化收益需要靠复用摊薄。优化一个技能的设定不能证明跨技能库治理效果。

**ATR 应用**　利用现有补丁限额与问题台账，在线运行只产生候选信号；离线用可复现错误启动小补丁，并保存拒绝原因。 [atr/evolution.py](../../../atr/evolution.py)（G3）

**怎么验收**　对同一修复预算比较受限小补丁和整段重写，记录复现率、退化次数及每次净修复的消耗。

[论文全文（§3.2–3.6、附录 B）](https://arxiv.org/html/2605.23904v2) · [发表或会议记录（官方名单的 Poster 151264）](https://neurips.cc/Downloads/2026)

<a name="p07"></a>

### P07 · SkillAdam: Stable and Efficient Skill Evolution for Agents

2026 · arXiv（v1） · 引用键 `skilladam2026`。ATR 已有试点直接参考。

**实现**　从成败轨迹产生文本改动方向，用历史方向信号和每轮更新预算调节技能改写，再通过技能执行循环观察改动效果。

**限制**　作者验证的是其实验配置中的技能优化。更新历史不能代替独立验收，低频任务可用于调节预算的可复现失败较少。

**ATR 应用**　复用现有 E08/编辑预算与同预算试验，把历史改动信号只用于决定下一轮改多少，并设置停止条件。 [atr/evolution_policy.py](../../../atr/evolution_policy.py)（G3）

**怎么验收**　在等模型预算、等回放样本下对比固定额度与自适应额度，报告通过的实际修复和拒绝次数。

[论文全文（§3–5）](https://arxiv.org/html/2609.08944v1)

<a name="p08"></a>

### P08 · Skill-V: Verifiable Self-Evolving Skill Library for Interactive Agents

2026 · arXiv（采用所读 HTML 版） · 引用键 `skillv2026`。最接近 ATR 适用性契约。

**实现**　将技能表示为语义约束、可复用步骤与可执行评估规则。结果和规则判断不一致时修订边界，在历史回放中验证保护语义与退化，并先过滤不适用工具。

**限制**　作者讨论了离散文本指标向视觉或连续控制迁移的困难。现有规则表达力也会限制发现哪类偏差。

**ATR 应用**　先对 CSV/JSON 工具增加正例、硬反例与可观察后置条件，语义过滤只改候选资格，权限仍由宿主执行入口判定。 [atr/control/registry.py](../../../atr/control/registry.py)（G2）

**怎么验收**　添加 CSV 仅被提及、自然语言咨询及业务要求冲突的用例，验证拒绝或直跑；再用真实 CSV 转换保护召回。

[论文全文（§3.2–3.4、附录 A、表 7）](https://arxiv.org/html/2610.11781)

<a name="p09"></a>

### P09 · SkillForge: Co-Evolving Skills and Agents via Dynamic Skill Lifecycles

2026 · NeurIPS 2026 官方 Poster 名单（arXiv v2） · 引用键 `skillforge2026`。生命周期前沿预印本。

**实现**　在强化学习过程中让技能处于试用、活跃、稳定和退役状态，基于使用和表现调节技能库，并让模型策略与技能库共同演化。

**限制**　试验依赖训练和环境奖励；其状态转移和强化学习效果不能直接移植到仅以模型 API 交互的本地 ATR。

**ATR 应用**　保留现有状态定义，增加可解释的质量、有效复用、依赖变更和维护成本信号，用于判断何时暂停或退役。 [atr/control/lifecycle.py](../../../atr/control/lifecycle.py)（G4）

**怎么验收**　在历史运行回放中比较频率规则与频率加质量规则，统计误下架、维护成本和正确任务的保留情况。

[论文全文（摘要、§3、附录训练设置）](https://arxiv.org/html/2610.09832v2) · [发表或会议记录（官方名单的 Poster 151649）](https://neurips.cc/Downloads/2026)

<a name="p10"></a>

### P10 · When Agent Skills Go Stale: Runtime Behavior and Selective Maintenance in Evolving Environments

2026 · arXiv（v1，2026-11-17） · 引用键 `staleskills2026`。11 月最新的维护研究。

**实现**　对环境变化前后的同一任务配对，在两个模型、四种设置中比较保留步骤和缓存具体值两类技能；用无需模型调用的检查定位冲突，再修订、验证，必要时重建。

**限制**　结论受研究构造的环境变化、技能集合与可观测指标约束。线上短时间异常可能来自客户端、依赖或一时故障。

**ATR 应用**　对客户端、工具契约和依赖版本变化标记待复验，只回放受影响任务族；已故障而无可用版本时走已有回退。 [atr/control/lifecycle.py](../../../atr/control/lifecycle.py)（G4）

**怎么验收**　设置旧版仍有效、依赖改变导致真实失配、暂时超时三类情境，分别检验继续使用、暂停复验和短时回退。

[论文全文（§3–5；环境演变、运行响应、维护对照）](https://arxiv.org/html/2611.22525v1)

## GitHub 开源项目（10 项）

| 编号 | 来源 | 主题 | ATR 差距 |
| --- | --- | --- | --- |
| [R01](#r01) | NousResearch/hermes-agent · 265,575 ★ | 技能演化 | G3 |
| [R02](#r02) | openclaw/openclaw · 395,080 ★ | 可移植工件 | G2 |
| [R03](#r03) | agentskills/agentskills · 27,551 ★ | 可移植工件 | G5 |
| [R04](#r04) | modelcontextprotocol/python-sdk · 24,947 ★ | 可移植工件 | G1 |
| [R05](#r05) | openai/codex · 136,207 ★ | 任务路由 | G2 |
| [R06](#r06) | langchain-ai/langgraph · 45,305 ★ | 版本维护 | G6 |
| [R07](#r07) | google/adk-python · 22,321 ★ | 可移植工件 | G5 |
| [R08](#r08) | e2b-dev/E2B · 14,978 ★ | 受控执行 | G6 |
| [R09](#r09) | temporalio/temporal · 24,566 ★ | 受控执行 | G6 |
| [R10](#r10) | promptfoo/promptfoo · 27,581 ★ | 评测与反馈 | G3 |

<a name="r01"></a>

### R01 · NousResearch/hermes-agent

265,575 ★ · MIT · 源码提交 `8da31006f3bc`。大众使用的可管理个人技能库。

**实现**　用 SKILL.md 和可选脚本、资源目录表达程序性记忆；技能管理工具支持 Agent 提出并进行创建或编辑，并接入后台编辑保护与扫描组件。

**限制**　它的编辑与发布信任模型不同于 ATR。目录变更或扫描成功只提供部分证据，技能的业务正确和权限仍需独立判断。

**ATR 应用**　保留可编辑技能打包的使用体验，把实际编辑接入 ATR 的 Proposal、父版本与独立验收，未发布候选留在隔离位置。 [atr/evolution.py](../../../atr/evolution.py)（G3）

**怎么验收**　同一补丁先作为候选可见；错误结果或越范围效果被拒；宿主批准特定版本后客户端才可调用。

[GitHub 仓库（主仓库与许可证声明）](https://github.com/NousResearch/hermes-agent) · [GitHub API（stargazers_count 与 license.spdx_id，核对日期 2026-11-23）](https://api.github.com/repos/NousResearch/hermes-agent) · [固定版本源码（skill_manage）](https://github.com/NousResearch/hermes-agent/blob/8da31006f3bcf70d0df05fb2b5a334eec4db2e07/tools/skill_manager_tool.py#L791-L850)

<a name="r02"></a>

### R02 · openclaw/openclaw

395,080 ★ · MIT · 源码提交 `4ff5ebdd239a`。大规模开源个人 Agent 的技能装载实现。

**实现**　按运行工作区、配置和来源装载技能，官方文档规定来源优先级并说明会话快照行为。

**限制**　来源优先级与发现成功解决可见性问题，需另外核验旧会话快照、版本变更及技能内容的真实行为。

**ATR 应用**　把技能的工作区、来源和允许版本作为检索判据；对同名技能显示来源，只提供与当前上下文匹配的不可变版本。 [atr/control/registry.py](../../../atr/control/registry.py)（G2）

**怎么验收**　构造两个工作区同名技能及旧会话，确认召回记录命中正确工作区与版本，权限仍由执行许可判断。

[GitHub 仓库（主仓库与许可证声明）](https://github.com/openclaw/openclaw) · [GitHub API（stargazers_count 与 license.spdx_id，核对日期 2026-11-23）](https://api.github.com/repos/openclaw/openclaw) · [固定版本源码（loadLocalSkillTiers / prepareWorkspaceSkillEntries）](https://github.com/openclaw/openclaw/blob/4ff5ebdd239abfe2fd6f1e2f2906ef2956581dae/src/skills/loading/workspace-skill-loader.ts#L82-L150) · [固定版本源码（prepareWorkspaceSkillEntries 与提示入口）](https://github.com/openclaw/openclaw/blob/4ff5ebdd239abfe2fd6f1e2f2906ef2956581dae/src/skills/loading/workspace-skill-loader.ts#L379-L410) · [官方文档（技能来源优先级与会话快照说明）](https://github.com/openclaw/openclaw/blob/4ff5ebdd239abfe2fd6f1e2f2906ef2956581dae/docs/tools/skills.md)

<a name="r03"></a>

### R03 · agentskills/agentskills

27,551 ★ · Apache-2.0 · 源码提交 `83021e2be457`。开放技能规范及参考实现。

**实现**　参考校验器解析 frontmatter、核对字段限制与目录命名；提示生成器只取名称、描述和位置生成发现列表。

**限制**　格式校验不会执行脚本或证明结果；上游格式也无法表达 ATR 的完整授权、固定依赖和业务验收。

**ATR 应用**　将公共技能格式作为出口，由批准工件生成发现元数据，并把 ATR 自身权限与验收保留在登记记录。 [atr/client_install.py](../../../atr/client_install.py)（G5）

**怎么验收**　同一工件导出重复结果一致；不合规元数据拒绝；格式有效但输出错误的工件仍被宿主验收拒绝。

[GitHub 仓库（主仓库与许可证声明）](https://github.com/agentskills/agentskills) · [GitHub API（stargazers_count 与 license.spdx_id，核对日期 2026-11-23）](https://api.github.com/repos/agentskills/agentskills) · [固定版本源码（validate、to_prompt）](https://github.com/agentskills/agentskills/blob/83021e2be457a9b6679148719c1f6074f0ad975e/skills-ref/src/skills_ref/validator.py#L101-L167) · [固定版本源码（to_prompt）](https://github.com/agentskills/agentskills/blob/83021e2be457a9b6679148719c1f6074f0ad975e/skills-ref/src/skills_ref/prompt.py#L9-L54)

<a name="r04"></a>

### R04 · modelcontextprotocol/python-sdk

24,947 ★ · MIT · 源码提交 `77001c96f950`。ATR 生态对应的 MCP 官方 Python SDK。

**实现**　MCPServer 通过工具管理器列出名称、描述、输入输出 Schema 和 annotations，执行调用经同一工具管理器分发。

**限制**　源码锚点为该日上游快照，可能与 ATR 固定依赖的 2.2 API 不同。协议结构约束不能代替宿主授权和业务判断。

**ATR 应用**　保持现有 SDK 兼容入口，将发现信息压到必要字段并让固定工具显式约束返回；中间数据用 Artifact，不扩大入口数量。 [atr/mcp_server.py](../../../atr/mcp_server.py)（G1）

**怎么验收**　用两端实际支持的协议检查输出的可消费性，并测量每次调用带入的工具描述、返回内容和客户端上下文。

[GitHub 仓库（主仓库与许可证声明）](https://github.com/modelcontextprotocol/python-sdk) · [GitHub API（stargazers_count 与 license.spdx_id，核对日期 2026-11-23）](https://api.github.com/repos/modelcontextprotocol/python-sdk) · [固定版本源码（MCPServer.list_tools / call_tool）](https://github.com/modelcontextprotocol/python-sdk/blob/77001c96f9507be0f4d009b83210a384a5e08bda/src/mcp/server/mcpserver/server.py#L516-L548)

<a name="r05"></a>

### R05 · openai/codex

136,207 ★ · Apache-2.0 · 源码提交 `2c77888b21ff`。已接入 ATR 的开源 Agent 客户端实现。

**实现**　技能扩展定义供低成本检索的标题、描述、来源与依赖等元数据，并有字段 BM25、字符级和最近使用选择器；提示模块输出短定位信息。

**限制**　源码包含多种选择策略，当前部署的默认策略和能力需按客户端版本单独核对；选择器也无法独立证明业务适用性。

**ATR 应用**　先以现有 SQLite FTS5 加字段权重和双语短词，测与关键词规则的差异；保留精确 ID 和低置信度直接处理路径。 [atr/router.py](../../../atr/router.py)（G2）

**怎么验收**　用同名不同功能、中文同义句和含 CSV 字样的咨询比较召回、有效调用与上下文量，不使用模型路由的样本单列。

[GitHub 仓库（主仓库与许可证声明）](https://github.com/openai/codex) · [GitHub API（stargazers_count 与 license.spdx_id，核对日期 2026-11-23）](https://api.github.com/repos/openai/codex) · [固定版本源码（SkillSelectionDocument / CheapSkillSelection）](https://github.com/openai/codex/blob/2c77888b21ff592880f2a62cde607ba6772f0292/codex-rs/ext/skills/src/dynamic_skill_selector.rs#L24-L109) · [固定版本源码（技能提示和资源定位协议）](https://github.com/openai/codex/blob/2c77888b21ff592880f2a62cde607ba6772f0292/codex-rs/ext/skills/src/catalog_prompt.rs)

<a name="r06"></a>

### R06 · langchain-ai/langgraph

45,305 ★ · MIT · 源码提交 `c6335a4255dc`。主流 Agent 持久工作流实现。

**实现**　定义状态快照与父节点、代码运行阶段等元数据，把快照取回及节点的待处理写入分开存储，可追查单个运行分支。

**限制**　流程状态持久化无法单独决定外部效果是否已发生。ATR 的 SQLite 和暂存可以复用这一设计思路。

**ATR 应用**　给每步效果记录增加父运行、固定工件版本和待提交状态。未知效果进入人工核实或受控补偿路径。 [atr/service.py](../../../atr/service.py)（G6）

**怎么验收**　完成工作流中部终止并恢复的案例，确认已确认节点无二次效果，只有可安全重试的节点重新执行。

[GitHub 仓库（主仓库与许可证声明）](https://github.com/langchain-ai/langgraph) · [GitHub API（stargazers_count 与 license.spdx_id，核对日期 2026-11-23）](https://api.github.com/repos/langchain-ai/langgraph) · [固定版本源码（BaseCheckpointSaver.get_tuple / put_writes）](https://github.com/langchain-ai/langgraph/blob/c6335a4255dc1d8abc25a7677f9c072c7ab27b9c/libs/checkpoint/langgraph/checkpoint/base/__init__.py#L240-L350)

<a name="r07"></a>

### R07 · google/adk-python

22,321 ★ · Apache-2.0 · 源码提交 `4d9e2c75f923`。Google 官方 Agent 工件接口参考。

**实现**　示例实现把工件数据和版本元数据存于同一条目，按用户、应用、会话等作用域组合键，支持通过具体版本定位。

**限制**　本次核对的是内存实现，源码说明用于测试和开发。跨进程持久化和租约需要 ATR 自己用现有存储保证。

**ATR 应用**　由宿主发布某个工件版本并给两端同一引用，运行证据可追溯到工件版本、依赖和客户端；继续从 SQLite 做持久记录。 [atr/storage.py](../../../atr/storage.py)（G5）

**怎么验收**　并行发布两个版本后，两端读取各自固定的预期内容；低权限会话无法通过另一作用域加载数据。

[GitHub 仓库（主仓库与许可证声明）](https://github.com/google/adk-python) · [GitHub API（stargazers_count 与 license.spdx_id，核对日期 2026-11-23）](https://api.github.com/repos/google/adk-python) · [固定版本源码（InMemoryArtifactService.save_artifact / load_artifact）](https://github.com/google/adk-python/blob/4d9e2c75f92305b335f8e66f8b4a8ea99f13017f/src/google/adk/artifacts/in_memory_artifact_service.py#L112-L216)

<a name="r08"></a>

### R08 · e2b-dev/E2B

14,978 ★ · Apache-2.0 · 源码提交 `08c4eeba6d08`。常用的隔离执行环境及客户端。

**实现**　同步 SDK 在创建隔离运行时绑定模板、超时和可选网络访问；生命周期配置决定到期终止或暂停，并提供恢复接口。

**限制**　这里只读 SDK，未独立测试云端隔离。远程执行增加数据传输与费用，ATR 本地执行可借鉴生命周期契约。

**ATR 应用**　把隔离后端的权限、终止和可恢复状态明确区分，保留本机固定受信代码的现有执行路径。 [atr/runtime/sandbox.py](../../../atr/runtime/sandbox.py)（G6）

**怎么验收**　核对超时、撤权、恢复竞争和工作目录效果；未知结果不会在切换后端时再次提交。

[GitHub 仓库（主仓库与许可证声明）](https://github.com/e2b-dev/E2B) · [GitHub API（stargazers_count 与 license.spdx_id，核对日期 2026-11-23）](https://api.github.com/repos/e2b-dev/E2B) · [固定版本源码（Sandbox.create / connect）](https://github.com/e2b-dev/E2B/blob/08c4eeba6d08413779ec3fa5e7ac0edf3f608b33/packages/python-sdk/e2b/sandbox_sync/main.py#L167-L247)

<a name="r09"></a>

### R09 · temporalio/temporal

24,566 ★ · MIT · 源码提交 `cd6689897924`。通用持久执行引擎的幂等实现。

**实现**　Activity 启动处理器用已持久化状态与请求 ID 判断重复启动；相同请求可返回已有活动状态。适合参考恢复与重试语义。

**限制**　服务内部去重范围是活动启动；第三方副作用要依赖业务键和接收端幂等或事后查证。引入完整服务的运维成本高。

**ATR 应用**　沿用 ATR 的业务键，明确区分已确认重复、已拒绝和效果不确定。对支持幂等的外部操作保存接收端关联凭据。 [atr/service.py](../../../atr/service.py)（G6）

**怎么验收**　模拟重复传输与结果丢失，验证同一业务键不会再次写入；另测外部效果未知时是否进入待核实状态。

[GitHub 仓库（主仓库与许可证声明）](https://github.com/temporalio/temporal) · [GitHub API（stargazers_count 与 license.spdx_id，核对日期 2026-11-23）](https://api.github.com/repos/temporalio/temporal) · [固定版本源码（recordActivityTaskStarted）](https://github.com/temporalio/temporal/blob/cd668989792406a24b72672dbbfd1e98a66e3853/service/history/api/recordactivitytaskstarted/api.go#L104-L172)

<a name="r10"></a>

### R10 · promptfoo/promptfoo

27,581 ★ · MIT · 源码提交 `a7eee9df7f4d`。常用的 LLM 评测与断言框架。

**实现**　断言执行器按用例组织 provider 响应、断言结果和评分，并可关联追踪信息；评估运行时把结果存储与执行拆开。

**限制**　通用断言按配置工作，模型断言可能波动，文本正确也不能证明工具效果。高权限环节需要 ATR 自己检查状态。

**ATR 应用**　为每个候选记录契约版本、用例判定器和状态证据；CLI 可导出标准结果，先用现有 Python 判定器。 [atr/evals.py](../../../atr/evals.py)（G3）

**怎么验收**　同一份固定评估数据中，格式正确的错结果、意外文件效果、正常输出和无判定的环境失败应分别落到对应结果类别。

[GitHub 仓库（主仓库与许可证声明）](https://github.com/promptfoo/promptfoo) · [GitHub API（stargazers_count 与 license.spdx_id，核对日期 2026-11-23）](https://api.github.com/repos/promptfoo/promptfoo) · [固定版本源码（runAssertion / runAssertions）](https://github.com/promptfoo/promptfoo/blob/a7eee9df7f4da0b4a92b3ea147f12832a866f138/src/assertions/index.ts#L685-L797) · [固定版本源码（EvaluationRecord 与 EvaluatorResultWriter）](https://github.com/promptfoo/promptfoo/blob/a7eee9df7f4da0b4a92b3ea147f12832a866f138/src/evaluator/runtime.ts)

## 厂商技术报告与实现（10 项）

| 编号 | 来源 | 主题 | ATR 差距 |
| --- | --- | --- | --- |
| [I01](#i01) | Equipping agents with Agent Skills | 可移植工件 | G5 |
| [I02](#i02) | Introducing advanced tool use for Claude | 任务路由 | G1 |
| [I03](#i03) | Demystifying evals for AI agents | 评测与反馈 | G3 |
| [I04](#i04) | Building self-improving tax agents with Codex | 评测与反馈 | G3 |
| [I05](#i05) | Build iterative repair loops with Codex | 技能演化 | G3 |
| [I06](#i06) | AlphaEvolve: A Gemini-powered coding agent for designing advanced algorithms | 技能演化 | G3 |
| [I07](#i07) | Policy in Amazon Bedrock AgentCore: Core concepts | 受控执行 | G6 |
| [I08](#i08) | Code Mode: give agents an entire API in 1,000 tokens | 任务路由 | G1 |
| [I09](#i09) | ADK: Action confirmations | 受控执行 | G6 |
| [I10](#i10) | Agent Plugins 1.0 in VS Code, Copilot CLI, and the Copilot app | 可移植工件 | G5 |

<a name="i01"></a>

### I01 · Equipping agents with Agent Skills

Anthropic · 2025 · 工程文章与示例。主流 Agent Skills 产品形态。

**实现**　把 skill 组织成 SKILL.md、脚本与引用资源。客户端先看 name/description，命中再读主体，需要时再读对应附件。

**限制**　安装目录的描述仍会进入上下文；技能内容和引用文件需要来源审查与相应执行边界。

**ATR 应用**　导出经过批准的短 SKILL.md 和版本化 ATR 引用；保留脚本与资料的延迟读取能力。 [atr/client_install.py](../../../atr/client_install.py)（G5）

**怎么验收**　在两个客户端对同一批准版本触发并调用，比较误召回和读取字符数，并确认导入不影响工具执行许可。

[官方报告（The anatomy of a skill、Skills and context engineering）](https://www.anthropic.com/research/equipping-agents-for-the-real-world-with-agent-skills)

<a name="i02"></a>

### I02 · Introducing advanced tool use for Claude

Anthropic · 2025 · 工程文章与 API 示例。直接针对工具上下文成本。

**实现**　defer_loading 延迟注入工具定义，工具检索返回匹配引用；还支持程序组合调用，并让普通模型上下文只接收必要结果。

**限制**　额外检索有延迟；原文指出小工具集或本身短小的定义收益有限。厂商内部的大工具集对照不能当作 ATR 结果。

**ATR 应用**　对已知稳定操作用短提示和一次受控调用；模糊请求才读契约，工作流的中间数据留在运行时。 [atr/native.py](../../../atr/native.py)（G1）

**怎么验收**　将显式 ID、先搜后跑和一次工作流调用做配对，比较输入 Token、模型轮次、延迟与业务成功。

[官方报告（Tool Search Tool；Programmatic Tool Calling；Tool Use Examples）](https://www.anthropic.com/research/advanced-tool-use)

<a name="i03"></a>

### I03 · Demystifying evals for AI agents

Anthropic · 2026 · 工程报告。主流 Agent 评测工程报告。

**实现**　用代码、模型与人工评分，保留任务轨迹和环境结果，并给能力探索与回归检查分别设口径；重复试验区分能成功一次和持续成功。

**限制**　模型评分有非确定性，需要人工校准；人工复核昂贵，单次完成也不足以量化稳定性。

**ATR 应用**　继续以产物和效果评分，加上重复运行的任务成功、环境故障和未评分类别。 [atr/evals.py](../../../atr/evals.py)（G3）

**怎么验收**　固定判定器和种子策略，在相同测试矩阵中输出任务失败、缺失样本与重复运行分布。

[官方报告（Graders；Capability vs. regression evals；pass@k and pass^k）](https://www.anthropic.com/research/demystifying-evals-for-ai-agents)

<a name="i04"></a>

### I04 · Building self-improving tax agents with Codex

OpenAI 与 Thrive Holdings · 2026 · 行业案例与技术实现。可测的行业自改进实例。

**实现**　由业务人员的实际纠正发现边界，从产品轨迹还原并固定为评测，再把可测的问题交给 Codex 修复和验证。

**限制**　案例依赖专业人员与真实流程数据。相同做法在本地使用需要最少留存和脱敏的证据，案例中的结果不适用于 ATR 成本外推。

**ATR 应用**　给 issue 增加人工纠正、复现用输入和期望结果的关联；可泛化后纳入后续版本的验收。 [atr/evolution.py](../../../atr/evolution.py)（G3）

**怎么验收**　一条同类纠正应去重为一个根因，修复候选能通过原错误和独立近邻案例，脱敏后仍可复现。

[官方报告（Our approach: a three-part loop；Rental property example）](https://openai.com/index/building-self-improving-tax-agents-with-codex/)

<a name="i05"></a>

### I05 · Build iterative repair loops with Codex

OpenAI · 2026 · Cookbook 参考实现。可直接对照的修复样例。

**实现**　把失败输出反馈给 Codex 反复修补，通过宿主的验证程序和有限的循环控制判断何时结束。

**限制**　检测范围取决于外部验证器；重复修复有成本，示例循环不能证明长期技能库和权限治理。

**ATR 应用**　让修复轮次消费同一根预算，只传回必要的失败分类和局部证据，验证程序由宿主持有。 [atr/evolution_policy.py](../../../atr/evolution_policy.py)（G3）

**怎么验收**　候选报称通过而外部判定失败时继续进入受限修复或停止；达到轮次或费用上限时保持现有可用版本。

[官方参考实现（参考实现的修复循环与验证输出）](https://developers.openai.com/cookbook/examples/codex/build_iterative_repair_loops_with_codex)

<a name="i06"></a>

### I06 · AlphaEvolve: A Gemini-powered coding agent for designing advanced algorithms

Google DeepMind · 2025 · 工程报告与技术论文。著名程序进化系统。

**实现**　让快慢模型提出程序，自动评分后保留有潜力的方案并用于进一步搜索；适于可编程验证的算法。

**限制**　需要可自动评估的目标和大量候选预算；开放研究任务与文件副作用不能仅用一个性能分数筛选。

**ATR 应用**　沿用现有候选分支档案，仅在同一问题确有不同假设时保留少量候选。先通过业务和权限门，再比较费用及延迟。 [atr/evolution.py](../../../atr/evolution.py)（G3）

**怎么验收**　同预算比较单路径与多个候选，报告可验收修复数、退化和成本；无净收益时维持单路径。

[官方报告（Designing better algorithms；链接的 AlphaEvolve 技术报告）](https://deepmind.google/blog/alphaevolve-a-gemini-powered-coding-agent-for-designing-advanced-algorithms/)

<a name="i07"></a>

### I07 · Policy in Amazon Bedrock AgentCore: Core concepts

AWS · 2026 · 官方实施指南（动态文档）。生产级工具授权范式。

**实现**　Gateway 对每次工具调用执行外部授权，按身份、动作、资源及条件判断。策略具备独立验证能力。

**限制**　控制只覆盖经过网关的请求；云身份与服务依赖不直接适合本地单用户运行。授权与业务正确性需要分别判定。

**ATR 应用**　在 ATR 已有授权和审计中显式区分搜索可见、执行许可、独立业务验收三次决定。 [atr/control/authority.py](../../../atr/control/authority.py)（G6）

**怎么验收**　同一输入先更换身份或操作许可，再更换业务期望，确认拒绝原因不同且无未授权效果。

[官方文档（Gateway、Cedar Policy、Cedar Schema、Policy engine）](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/policy-core-concepts.html)

<a name="i08"></a>

### I08 · Code Mode: give agents an entire API in 1,000 tokens

Cloudflare · 2026 · 工程文章和开源实现入口。大规模工具接口的减负实现。

**实现**　将大规模 OpenAPI 折叠为检索及执行入口。服务端隔离环境承载查询与组合，只把匹配接口或汇总结果送回模型。

**限制**　文章的 Token 对比用于超大 API 定义；迁移到少数纯工具的额外抽象可能成本更高。其云隔离机制也不同于本地 ATR。

**ATR 应用**　复用固定工作流入口，将 CSV→JSON 的两步折叠在一次经过授权的调用内，返回短结果与可选 Artifact 引用。 [atr/service.py](../../../atr/service.py)（G1）

**怎么验收**　比较现有两步调用与固定工作流的完整模型轮次、客户端上下文、输出一致性和回退费用。

[官方报告（Server-side Code Mode；Code Mode SDK）](https://blog.cloudflare.com/code-mode-mcp/)

<a name="i09"></a>

### I09 · ADK: Action confirmations

Google · 2026 · 官方实施指南（动态文档）。工具级确认的现成实现。

**实现**　工具可以要求基本确认或带结构化 payload 的确认，宿主接收确认请求后可继续对应调用。

**限制**　确认只代表该次交互的许可，需要另有宿主身份、版本、结果和副作用验证；暂停与恢复也要处理任务过期。

**ATR 应用**　需要人工确认的操作沿用宿主能力，把确认与任务、参数和不可变工件版本绑定。 [atr/control/authority.py](../../../atr/control/authority.py)（G6）

**怎么验收**　让审批后输入改变、审批重放和任务到期分别进入拒绝或幂等路径；已批准的同一动作只产生一次业务效果。

[官方文档（Simple confirmation；Advanced confirmation；Resuming after confirmation）](https://adk.dev/tools-custom/confirmation/)

<a name="i10"></a>

### I10 · Agent Plugins 1.0 in VS Code, Copilot CLI, and the Copilot app

GitHub / Microsoft（与多家厂商共同维护标准） · 2026 · 产品发布及兼容实现。跨供应商正式插件标准。

**实现**　用开放插件包统一分发 Agent Skills 与 MCP 配置，客户端提供安装、更新和组织治理配置。

**限制**　各客户端支持面和信任配置可不同。共同包格式无法替代 ATR 运行时的权限裁决或版本证据。

**ATR 应用**　等两端版本兼容得到验证后，从同一批准技能清单派生文件和 MCP 配置，并维护每端能力矩阵。 [atr/client_install.py](../../../atr/client_install.py)（G5）

**怎么验收**　用同一工件清单安装、升级和回退，核对两端安装项、有效版本、审批和行为结果。

[官方报告（What you can do；Building or migrating a plugin；Govern plugins）](https://github.blog/changelog/2026-08-12-agent-plugins-1-0-in-vs-code-copilot-cli-and-the-copilot-app/)

## 验证与证据边界

研究数据和规则见 [sources.json](sources.json) 与 [sources.schema.json](sources.schema.json)。每类恰好 10 条且各编号一次。每条必填实现、局限、原始来源、可解决的 ATR 差距、对应模块和验收方法。仓库条目要求 GitHub API、正式仓库和含完整提交 ID 的代码证据。星数须严格大于 10,000。

本次 30 条均通过。交叉核对确认三类主条目、六项差距和四阶段路线可互相追溯；7 种故意缺项或不合规的样本均被拒绝。

交叉复核已纳入 Schema 1.1.0。六个问题组必须完整覆盖现有 30 个来源，逐项核对每个来源在主分组中只出现一次。九条对照分别记录原始证据、冲突发生条件、ATR 取舍和建议验收。

从本目录用已经安装 `jsonschema` 的 Python 复验时，可运行：

```powershell
python -c "import json,jsonschema; from pathlib import Path; read=lambda n:json.loads(Path(n).read_text(encoding='utf-8')); s=read('sources.schema.json'); v=jsonschema.Draft202012Validator; v.check_schema(s); v(s,format_checker=jsonschema.FormatChecker()).validate(read('sources.json')); print('通过 10 / 10 / 10 条')"
```

- 来源覆盖是完成此任务所需的定向样本。星数是核对当天的 GitHub API 值；仓库代表影响力，工程相关性另由可读源码和对应 ATR 差距支撑。
- 论文记录区分正式发表、官方会议海报名单和本报告读到的预印本版本。论文贡献与厂商数字只对应原实验条件。
- 上游源码做了只读核对。方案是基于证据的 ATR 适配建议；未跑上游基准、未改运行时、未开展新的付费试验。
- 当前 ATR 实测为有限配对，API 等价估算不等于实收金额。Claude Code 尚无同口径可评分配对。粗略净成本无法用于承诺节约。
- JSON Schema 保证字段和数量满足结构约定；原始出处、方法描述及可落地性通过另行逐项人工核查。
