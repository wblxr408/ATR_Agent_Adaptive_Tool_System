# ATR · Agent Adaptive Tool Runtime

**[从 Python 迁移和科研报表学习工具](docs/desktop-recipes.md)** 可根据已核准的前后样例学习 API 改动和分组分析，在同项目复用、组合和撤回。三轮同版能力对比的主集正确交付为 7/15、12/15、15/15。另用 NIST 三组实测序列轮换留出，均值和样本标准差均符合约定精度。本轮未测桌面模型非缓存 token。

**[从整数样例造工具、修订和迁移](docs/desktop-formula.md)** 两组原生桌面对照共 16 轮。自动组在固件变化后组合新公式，独立复核后迁移到全部改名的科研表。两组非缓存 token 合计减少 40.41%，首次请求缓存加回后减少 29.32%。双方均完成 2/2，672 个待补值全部正确，完成率与质量持平。范围限整数表格，报告保留误判、修复和逐轮账单。

**[内核自动验收与退化处理](docs/desktop-acceptance.md)** 新验收在常规测试满分、全程省 58.49% token 的交付里发现两处指令开销反增 24.96%，自动暂停复用该组合。修复后在同一账本上比原生少用 5.49% 指令。另起桌面会话复测，首次请求两边均无缓存，首轮非缓存 token 少 26.02%，全程少 27.95%。常规正确率持平，分合同项目查询仍慢 8.1%。

**[桌面首轮与大账本专项复测](docs/desktop-ledger.md)** 16 个原生桌面聊天、32 轮，计入所有尝试和子代理后，全程非缓存 token 合计少 30.06%。最后两对开发题首轮少 62.27%，加回首次请求缓存后少 26.22%。在相同指令预算下，最新四份自动组 SQL 都通过 142.8 万行，原生组最多通过 71.4 万行。原题双方均为 8/8，尚未证明普遍完成率或正确率提高。

ATR 是单用户、本地部署的 Agent 工具运行时，提供受控执行、工具注册与复用、固定版本工作流、生命周期管理和费用记录。

**日常直接使用原生 Codex。** 已接入的机器上，照常提问即可。比如“在当前仓库定位函数 evaluate_roi 的定义和调用，说明改动的影响。”或“分析 observations.csv，按 arm 分组汇总 elapsed_ms 的均值和样本标准差。”匹配时，本机把代码位置或统计结果随本轮请求交给 Codex。无需运行 `atr-desk`、换入口或点名工具。见[原生模式、适用范围和非缓存用量对照](docs/native-codex.md)。

**[首轮成本与自适应回执实测](docs/desktop-first-turn.md)** 新增 20 个原生桌面聊天、42 轮，首轮非缓存 token 合计节省 33.75%，每次成功交付节省 36.70%。首次请求缓存全部加回后，首轮仍节省 18.59%。原生和自动分别通过 10/10 和 10/10，未证实质量提升。各批次版本与运行顺序不同，报告保留反增样本和放大验收。

**[多工具组合与停用单项实测](docs/desktop-workflows.md)** 新增 15 个可见聊天、33 轮。完整组相对原生每次成功交付少用 17.29% 非缓存 token，首次尝试合计少用 13.26%。三组均完成 5/5，质量持平。内核分别记录整项开销和干预轮之后的差额。精度题两次复测的末步符合保留条件，其他组合仍缺少单步证据。

**[上一批原生桌面复杂任务实测](docs/desktop-challenge.md)** 涵盖 22 个聊天、50 轮开发与科研任务。10 对有效对照的非缓存用量下降 17.72%，两组都完成 10/10，质量得分持平。旧版曾反增 87.48% 的单位成功成本，在两次独立的两题复测中分别下降 8.07% 和 39.60%。后一次按首请求全冷估算下降 24.95%。报告保留混组、失败、反增与逐轮用量。

查看[原生自适应闭环及早期四批对照](docs/native-adaptive-loop.md)。同项目实测后，小型跨文件影响分析回到原生处理，配对实验仍可沿用上一轮的统计结果。早期四批非缓存用量合计增加 1.55%。[此前的可见桌面实验](docs/desktop-study.md)另含 15 个聊天、36 轮实测和失败复测。

新机器只安装 Codex 接入时，在本仓库执行一次以下命令，然后在 Codex 审阅新增的 hook 并重载 MCP。只在信任的项目中启用。

```powershell
uv sync --locked --extra integration --extra research
& .\.venv\Scripts\atr-native.exe install-codex
```

若需要自己运行固定工作流、导出或做复用审批，可另用 [ATR Desk](docs/atr-desk.md)。其中宿主直接计算或只交给模型整理的节省率不适用于原生会话。

**也可同时接入 Codex 和 Claude Code，无需镜像。** MCP 复用已受信的 JSON/CSV/文本工具。Claude Code 沿用原有提示。未知生成代码仍需独立审批，本机执行限操作者受信程序，隔离执行可选原有 Docker 后端。

```powershell
uv sync --locked --extra integration --extra research
& .\.venv\Scripts\atr-native.exe install-clients
```

安装保留并备份现有两端配置。重载 MCP 或重开会话后可用。Codex 新 hook 在 `/hooks` 审阅信任。参见[接入、工具输入与扩展](docs/native-clients.md)和[成本收益与盈亏平衡](docs/cost-benefit.md)。单独安装 MCP 不保证减少 token。

0.3.1 增加显式启用的[一周使用量观测](docs/weekly-observation.md)：本地采集真实Token、ATR命中/调用/失败/耗时，与前7天日志比较，到期停止。仅保存数值；缺少账单或任务质量对照时不声称因果节省。

## 能力与边界

| 能力 | 实现 |
|---|---|
| 可信控制层 | 持久任务凭证、固定期限、共享调用/创建/费用限额、持久全局费用上限 |
| 具体授权 | 固定程序或版本、输入、环境和业务键；文件读取与创建/修改/删除分别授权 |
| 独立验收 | 宿主提供程序案例与每操作结果/文件规则，Agent 自拟 checks 不能授予准入 |
| 执行隔离 | 非 root Docker、无网络、只读根、CPU/内存/PID/超时/输出限制 |
| 工具管理 | Candidate、Registry、FTS5、不可变版本、Review、固定依赖与生命周期 |
| 工作流 | 后代共享根权限、预算、截止时间和暂存，完整根调用通过后提交 |
| 费用 | Token、已知/估计/未知金额、调用前预留、真实账单结算及去重 |
| 退出与状态 | 关闭取消活动及排队任务；旧版本失败不会回退无关健康版本 |

宿主程序、配置、签发接口和控制目录必须可信。ATR 不隔离拥有任意宿主 shell 或控制目录写权限的同用户程序。验收只证明满足已配置规则，不能证明任意程序没有后门，也不能保证主 Agent 不受输出中的提示注入影响。执行输出统一标记 untrusted。

## 安装

本机接入需要 Python 3.12–3.14 和 uv。以下隔离执行流程另需 Linux Docker 引擎。

~~~powershell
git clone https://github.com/wblxr408/ATR_Agent_Adaptive_Tool_System.git
cd ATR_Agent_Adaptive_Tool_System
uv sync --python 3.12
docker build -f Dockerfile.sandbox -t atr-sandbox:0.1 .
~~~

正式镜像完整构建此前受 Debian 软件源下载停滞影响，尚无成功记录。当前真实容器验收使用同基础的独立 Python 验证镜像，详见[安全修复与证据](docs/security-hardening.md)。

## 快速开始

以下命令在 PowerShell 7 中运行。工具工作区为 examples/workspace；配置、授权和凭证均在该目录之外。.atr-demo/ 已被 Git 忽略。

~~~powershell
New-Item -ItemType Directory -Force .atr-demo | Out-Null
$atrArgs = @('--workspace', 'examples/workspace', '--config', 'examples/operator.example.json')
uv run atr @atrArgs init

# 仅操作者执行：签发固定期限、64次调用、1美元上限的任务。
uv run atr @atrArgs issue-task examples/host-task.json --output .atr-demo/task.json
$hostArgs = $atrArgs + @('--task-context', '.atr-demo/task.json')

# 仅操作者执行：核对请求和预期结果后，签发固定操作许可。
uv run atr @hostArgs approve-operation examples/direct.json --business-key sum-input-once --acceptance examples/direct.acceptance.json |
  Set-Content -Encoding utf8NoBOM .atr-demo/approved.json

uv run atr @hostArgs execute .atr-demo/approved.json
~~~

结果为 {"sum":7}。重复提交同一批准请求返回同一 run_id。换输入、命令、版本、根任务或自行生成操作 ID 都不会取得新授权。请求模板不能直接执行；先经过宿主审批。签发、审批和凭证文件不能交给模型自主操作。

## 创建并复用工具

Manifest checks 只是建议；以下独立案例从操作者持有文件读取，不从程序自动复制。

~~~powershell
uv run atr @atrArgs approve-program examples/sum.program.json --acceptance examples/sum.acceptance.json
uv run atr @hostArgs create examples/sum.create.json
uv run atr @hostArgs review project.sum --version v1
uv run atr @hostArgs approve-operation examples/tool.execute.json --business-key sum-18 --acceptance examples/tool.acceptance.json |
  Set-Content -Encoding utf8NoBOM .atr-demo/tool-approved.json
uv run atr @hostArgs execute .atr-demo/tool-approved.json
~~~

结果为 {"sum":18}。工作流文件 workflow.program.json、workflow.create.json、workflow.acceptance.json、workflow.execute.json 和 workflow-operation.acceptance.json 采用同样的批准、创建、Review、批准操作、执行顺序，先注册其依赖 project.sum@v1。

Candidate 捕获与检索继续保留。0.2 的目标由宿主许可固定，检索结果不会自动替换批准请求，也不会自行执行新工具 Review。

## Python 与 Agent 接入

宿主通过 Python 对象绑定凭证，凭证不进入模型参数：

~~~python
from pathlib import Path
from atr.agent_adapter import AgentAdapter
from atr.control.authority import BehaviorRule, ResourceScope
from atr.models import Check, ExecuteRequest, Permissions
from atr.service import Runtime

with Runtime(workspace=Path("examples/workspace"), project_key="repo:demo") as rt:
    task = rt.control.issue_task(scope=ResourceScope(read_paths=["input.json"]))
    request = ExecuteRequest(
        root_task_id=task.root_task_id,
        argv=["python", "-c", "import json; print(json.dumps({'sum':sum(json.load(open('input.json'))['numbers'])}))"],
        permissions=Permissions(file_read=["workspace"]),
    )
    approved = rt.control.authorize_operation(
        task, request, business_key="sum-input",
        rule=BehaviorRule(checks=[Check(expected={"sum": 7})]),
    )
    agent = AgentAdapter(rt, context=task)
    print(agent.call("execute", approved.model_dump(mode="json")))
~~~

固定接口是 read、execute、tool_create、tool_review、tool_delete。模型 Schema 没有任务签发、授权或验收写入接口，也不要求模型填写根任务；宿主适配器注入根身份并拒绝替换。工具的注册、Review、恢复、回滚、归档与删除分别需要任务 tool_actions 授权。

~~~powershell
uv run atr definitions
uv run atr @hostArgs serve
~~~

JSONL 服务每行发送 {"id":1,"name":"execute","arguments":{...已批准请求...}}。后台执行设置 background=true，通过 read 查询运行或 execute 的 cancel action 取消。Agent 只能读取或取消自己任务的运行与 Artifact。

## 路径、验收与费用

ResourceScope.read_paths 支持精确文件或以 / 结尾的目录子树；write_paths 逐个指定文件的 create/update/delete，没有通配写权限。它们与全局 Policy 取交集，敏感路径、控制目录和符号链接继续排除。

BehaviorRule.checks 检查完整输出或 expected_path，支持 JSON/文本。expected_changes 指定完整文件变更及期望 UTF-8 内容，删除用 null；额外、缺失或错误内容拒绝提交。二进制交付使用 Artifact，当前可信文件效果规则只支持 UTF-8 文件。

代理输入也被操作许可固定，包括接收者、URL 或传出内容。主机白名单不能代替操作者对数据与用途的判断。外部服务已经发生的副作用不能由本地验收撤销。

工作流必须在根 BehaviorRule.adapter_calls 中显式列出代理能力、完整输入和次数，前序输出不能自行扩大外传范围。配置模型路由时，还需宿主用 authorize_route/approve-route 绑定具体文本；本地规则检索不发送文本。

费用在调用前原子核对任务和全局上限。未知/估计账单保持预留，日志过期与重启不会补回已耗额度。max_total_cost 默认50美元，重开配置不会自动提高已存上限；操作者可显式用 set-total-budget AMOUNT 调整。cost 报告 Token、金额与预留，record-cost 和 settle-cost 接收真实宿主账单。

## 管理与开发

| 操作者命令 | 用途 |
|---|---|
| issue-task / approve-operation / approve-program | 签发身份、操作和独立验收 |
| revoke-task / revoke-operation / revoke-program | 撤销后续执行和未发布的本地变更 |
| status / tools / runs / search | 状态与检索 |
| cost / metrics / events --export | 费用、指标及显式事件导出 |
| maintenance / disable / switch | 生命周期、暂停和取消 |
| recover RUN_ID | 原进程停止后标记效果不确定、释放写锁，保持原操作不重放 |

~~~powershell
uv run ruff check atr tests scripts
uv run mypy atr
uv run python scripts/export_schemas.py
uv build
~~~

本次行为命令和实际结果见[安全修复与证据](docs/security-hardening.md)。历史42项、23项及4项用例有各自时间和范围，不能当作0.2.0的当前验证。未运行成本收益实验、付费模型调用或真实供应商账单验收。

- [运行、授权与迁移](docs/runtime.md)
- [安全控制、六项修复及证据](docs/security-hardening.md)
- [设计计划](docs/plan.md) 与 [OpenSpec 任务](openspec/changes/implement-atr-runtime/tasks.md)
- [固定五接口 Schema](atr/schemas/interfaces.json)
