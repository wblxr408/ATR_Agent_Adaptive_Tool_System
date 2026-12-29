# Codex / Claude Code 本机接入

0.3.0 提供不依赖 Docker 镜像的真实 stdio MCP 与 UserPromptSubmit hook。Python 3.12–3.14，安装 integration extra；本机当前验证环境为 Windows / Python 3.12，其他系统尚未实际验证。

```powershell
uv sync --locked --extra integration
uv run --extra integration atr-native install-clients
```

安装时会注册并独立验收内置工具，然后修改用户配置。已有其他 MCP、hook 和偏好保留；修改前的原文件保存在同目录 `文件名.atr-backup-时间`，其中可能包含原配置凭证，不应提交或分享。重复安装不会重复追加 ATR 入口。Python 使用安装时解释器绝对路径，控制目录默认 `%LOCALAPPDATA%/atr/native`（非 Windows 为 `~/.local/share/atr/native`）。不要移动/删除该 Python 环境；变更路径后重新安装。

修改文件：Codex 的 `~/.codex/config.toml`、`~/.codex/hooks.json`，Claude Code 的 `~/.claude.json`、`~/.claude/settings.json`。两端需重载 MCP 或重开会话。Codex 新增或改变的非托管 hook 必须通过 `/hooks` 审阅信任；安装器不伪造信任记录，也不启用全局信任绕过。[Codex MCP](https://learn.chatgpt.com/docs/extend/mcp?surface=cli)、[Codex hooks](https://learn.chatgpt.com/docs/hooks)、[Claude MCP](https://code.claude.com/docs/en/mcp)、[Claude hooks](https://code.claude.com/docs/en/hooks)

## 实际使用

日常对话见[原生 Codex 自动接入](native-codex.md)。只更新 Codex 可运行一次 `atr-native install-codex`，写入 Codex 的 MCP、提交前 hook 和四项[反馈事件](native-adaptive-loop.md)，保留匹配的旧定义，不写 Claude 或信任记录。日常直接向 Codex 提需求。hook 可在提交前对用户指定的工作区输入做有界预计算，MCP 本身没有全局工作区文件授权。

Codex 安装器默认只展示 `atr_execute`、`atr_inspect` 和 `atr_discover`。内联去重示例为 `atr_execute(operation="native.text", inputs={"operation":"unique_lines","text":"乙\n甲\n乙"}, business_key="lines-1")`。另有显式授权的 [ATR Desk](atr-desk.md) 工作流入口。

下文的 `atr_search`、`atr_run`、`atr_skills` 和 `atr_assist` 适用于不带 `--desk` 的完整接口。保留原接口的客户端可继续使用原启动参数。固定发布包单独使用 `atr_run`。

受控技能发现、双层路由和 Pi Harness 工作流的试点配置及验收记录见 [ATR 技能与工作流试点](managed-workflow-pilot.md)。

用自然语言提出数据处理请求即可；命中提示后 Agent 可调用 `atr_search(query)` 获取输入约定，再调用 `atr_run(tool_id, inputs, business_key)`。business_key 对同一预期操作保持固定，重试返回原 run_id；相同键更改目标或输入会拒绝。模型不提供根任务身份、凭证、宿主命令或审批。

| 工具 | 操作 | 示例输入 |
|---|---|---|
| native.json | select / format / keys | `{"operation":"select","value":{"rows":[3,7]},"path":["rows",1]}` |
| native.csv | parse / write | `{"operation":"parse","text":"name,note\n甲,你好\n"}` |
| native.text | unique_lines / sort_lines / count | `{"operation":"unique_lines","text":"b\na\nb\n"}` |

结果是 `{"tool":"native.…","value":…}`，MCP 外层带 status、run_id 和 output_trust。CSV parse 保留字符串，拒绝重复表头和行宽不一致；write 通过 fields 与 rows 控制列顺序和转义。JSON path 用字符串键与非负整数下标数组，空数组选择整个值；不存在的路径返回失败。内联输入上限128 KiB，输出仍受运行时限制，大内容可能抵消成本收益。

## 操作者扩展

MCP 不开放信任审批。操作者审核完整源码后，用包含 program、cases、call_rule 的 JSON 文件登记：

```powershell
uv run --extra integration atr-native register examples/native-sum.operator.json
```

登记意味着信任代码以当前用户权限运行。限定 global、pure、固定 `python /tool/main.py` 入口、标准库，不授予工作区、网络、秘密或适配器权限；这些声明不能把恶意本机代码变成安全代码。不同输入的业务语义应由操作者设计独立案例和适用的 call_rule；示例固定 sum=10 只是展示拒绝机制，不代表任意求和都可通过。程序变化需要增加版本；撤销/改验收必须由操作者处理，不能从模型文本中批准。

每个服务进程使用宿主签发的任务上下文，固定 8 小时和 512 次调用上限。两个客户端共用持久成本账本。默认只开放纯工具，模型额度为 0。连接重启产生新的宿主任务和幂等键作用域。只有宿主可以签发任务上下文。

### 可选模型协作

`atr_assist(query, business_key, mode)` 在同一个宿主任务内判断后续动作。`auto` 先查受信工具，精确命中直接返回，其他请求交给 Jev 判断。未达到阈值时只转一次 Agnes。`complex` 直接请求分析，`tool` 直接请求临时 Program。模型结果带 `output_trust: untrusted`，只有独立验收后的工具登记可授予执行资格。以 `mode="candidate"` 和 `candidate_id` 调用同一入口可读取当前任务未到期的候选。重复业务键复用结果，更改输入会拒绝。

操作者用以下入口查看模型和额度、配置私有凭据，以及将待审 Program 导出到新文件。替换凭据路径和候选 ID 后使用。模型凭据由当前 Windows 用户的 DPAPI 保护，配置状态只返回就绪状态和额度。

```powershell
uv run --locked --extra integration python -m atr.model_config status
uv run --locked --extra integration python -m atr.model_config configure --provider agnes --endpoint https://api.agnes-ai.cn/v1/chat/completions --model agnes-3.0-flash --credential-file C:/private/agnes-credential.json --task-budget 0.15 --total-budget 0.20 --max-call-cost 0.05
uv run --locked --extra integration python -m atr.model_config export-candidate proposal_… --output pending-program.json
```

同一任务的模型调用与工具调用共用调用上限。模型每次发送前预留该请求的上界。无法确认美元金额时，账本保留未结算预留；Token 只用于观察与估价。导出文件含未受信源码，登记前需审阅并自行编写独立验收用例和调用规则。变更配置后重连 MCP 以读取新配置。

本机 Jev 可选用 `scripts/serve_jev_local.py`，在独立 Python 环境安装 CPU PyTorch 和 Transformers 5.17.0 后运行。将 `--model-dir` 指向已审查的本地模型快照。进程只监听 `127.0.0.1`，停止它之后 `auto` 仍可按当前额度请求 Agnes。Choice 概率按本地阈值判断，远程 Jev 使用其接口返回的置信度。 [开源模型卡](https://huggingface.co/tasksource/tasksource-decider-nano)

```powershell
python scripts/serve_jev_local.py --model-dir D:/models/tasksource-decider-nano --port 8765
uv run --locked --extra integration python -m atr.model_config configure --provider jev --endpoint http://127.0.0.1:8765/judge --model tasksource-decider-nano --task-budget 0.15 --total-budget 0.20 --max-call-cost 0
```

内置工具首次使用真实独立例子验收；每次调用仍验证 schema 与工具标识。这不是对任意输入都重新计算业务正确性的证明。自定义工具的 call_rule 由操作者提供，并在运行时检查。

## 安全与理论边界

见 [成本收益](cost-benefit.md) 与 [安全修复](security-hardening.md)。继续引用 A2AB v1.0“工程解决方案/验收办法”：A2AB-01 技能声明验证与委派准入（明确允许 bundle 与独立案例）；A2AB-06 并发状态版本与审批绑定（固定版本和输入）；A2AB-08 结构化授权请求与权限不放大（纯输入、无自由 argv）；A2AB-10 委派环路检测与全链预算（可信身份、调用额度、零费用能力）；A2AB-11 中断任务租约与有界资源回收（期限、超时、取消、Windows Job/进程组清理）。02/03/04/05/07/09 不具备其 Agent Card、多租户、SSE、分块流、Webhook、多跳凭据条件，沿用全11项评估。它们是本地工程方案，不能宣称无镜像后仍有 Docker 隔离保证。

## 撤下接入

在各客户端 MCP 配置中删除 atr 项。在 UserPromptSubmit 及 Codex 的 PostModelRequest、Stop、Interrupt、SubagentStart 中只移除本安装对应的 `-m atr.hook --home` 命令，保留其他 handler。若曾启用用户级桌面规则，用原解释器运行 `atr-native disable-desktop`。完整回退可参考安装器保留的对应备份，保留之后的其他用户修改。停止客户端 ATR 服务后才处理控制目录，无需停止 Docker 或其他 MCP 服务。

## 本次交付证据

2026-10-22：新增12项本机接入消费者用例通过，覆盖意图检索、JSON/CSV/文本变换、业务键幂等、未知工具和非法输入拒绝、hook 匹配与空结果、配置保留和幂等安装、真实 stdio MCP 输出、自定义独立验收、未受信 bundle 拒绝、超时/取消、验收失败保留原工具、双客户端首次并发准入、到期关闭。首次检索用例观察到空结果失败；错误验收、并发准入和租约关闭同样先观察失败再修复。

已实际安装到本机两端用户配置；以这些配置中的真实 command/args 从项目外临时目录分别发起 MCP 调用，两端均正确解析中文且带引号逗号的 CSV。另直接运行配置中的两条 hook 命令，均返回对应已验收工具提示。这证明配置命令可工作，不代表运行中的客户端已热加载，也不代替 Codex 的 /hooks 信任。

本次只执行 test_native_integration.py 的请求行为目标，不运行历史回归套件、Docker 或收益实验；没有付费模型调用。Ruff、mypy（26个源文件）、OpenSpec strict、git diff --check 及0.3.0 wheel/sdist构建通过。集成依赖已用 uv.lock 固定，SDK2.2安装在本项目解释器内；没有借用 Basic Memory 的环境运行 ATR。
