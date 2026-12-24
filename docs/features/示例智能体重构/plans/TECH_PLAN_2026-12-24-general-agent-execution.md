# Sample Agent 通用执行内核调研与技术方案补充

**2026-12-24 · 设计草案 · 未实施**

对照基线为 Sample `dev@b797742` 和相邻 agents_platform `dev-gap@d510a6c`。外部依据为当日可读的官方仓库与文档，OpenClaw、DeerFlow 取 `main`，DeepSeek Harness 取 `master`。这些主线链接会变化。未运行三个外部项目，本文不比较模型效果、吞吐或延迟排名。

## 1. 结论与适用范围

**第一条验收链路建议选“一个问题、一次授权查询、带来源的回答”。** 模型先提出工具请求，Sample 通过 GAP 网关取数，模型再依据结果回答。验收要同时拿到两次模型请求、一次实际工具调用、对应的来源和唯一终态。现有托管入口即使带上网关也可能成功返回纯文本，单看 HTTP 状态会误判进度。

保留 `Runner.execute`、`run_agent` 和普通 Python 工作流。先把一次执行中的模型请求、工具批次和终态区分开，再补长任务的持久化。这样可以复用已有的预算、取消、回执与固定流程校验。下面的接口名、分批策略和交付顺序都是建议，未新增对外协议。

| 已有依据 | 本文如何使用 |
|---|---|
| [10 月 21 日通用 Agent 技术方案](../../../../../docs/features/agent平台演进/tech/2026-10-21-sample-agent-general-agent-technical-design.md#L10)及[评审记录](../../../../../docs/features/agent平台演进/tech/2026-10-21-sample-agent-general-agent-technical-design.md#L768) | 保留独立和平台两种使用方式、业务最终归平台、会话工作区、简单可插拔记忆、沙箱、用户主动续跑及原 M0–M5 编号。基础规划可用 `update_plan`，澄清用 `ask_user`。首版不要求多 Agent 或独立规划模型。 |
| [10 月 28 日修复范围](../../../../../docs/features/agent平台演进/tech/2026-10-28-agents-platform-sample-agent-repair-design.md#L15) | 当轮保留 Sample 内的业务工作流与断连取消，暂缓本地记忆、业务迁出及持久运行。这个范围解释了当前代码与长期目标的差异。 |
| [12 月 GAP 实测](../../../../../agents_platform/docs/features/重构/tests/2026-12-22-adapters-and-runners-tests.md#L351) | 托管聊天真流、同步报告分别有通过记录，报告使用了隔离配置。统一 MCP 为 `BLOCKED`。聊天和报告需要分别验收。 |

**状态由谁负责。** 独立运行由 Sample 的会话服务持有任务和工作区。托管运行由 GAP 持有会话、任务、授权、调度和正式结果，Sample 持有本次执行及可查询的原生回执。现有 V3 平台仍遵循冻结快照。跨仓相对链接按 CoAssist 同级目录布局解析。

## 2. 先分清三条实际执行路径

| 入口 | 模型与执行 | 本次需要保留或补齐的约束 |
|---|---|---|
| [原生 Profile](../../../../flowagent/app.py#L72) 的 CLI、`/runs` | 模型和 MCP 来自本地配置。固定工作流、普通 chat、自主路径共用 Runner | 固定流程输出须经业务校验。未注册、禁用或缺依赖时的自主路径与已开始执行后的失败兜底分开处理。 |
| [execution-v1](../../../../flowagent/adapters/platform/context.py#L55) | 快照组装预授权模型、固定工具、按版本加载的 Skill 和允许读取的记忆。输入映射到 chat、固定群分析或会商 | [模型包装层](../../../../flowagent/core/model_context.py#L46) 已注入系统提示和预召回记忆。固定群任务缺授权不能伪装为普通聊天成功。当前没有独立的固定知识查询路由。 |
| [GAP 聊天](../../../../../agents_platform/src/gap/adapters/flowagent/adapter.py#L120) 的 `/runs[/stream]` | 平台下发模型连接、历史、剩余时间、关联号和可选 gateway。[托管上下文](../../../../flowagent/app.py#L134) 仅 1 次模型、0 次 MCP，[chat](../../../../flowagent/workflows/chat.py#L56) 传空工具 | [ManagedTextModel](../../../../flowagent/clients/model.py#L55) 直接拒绝非空工具。需要同步补齐模型协议、工具执行、回执和输出策略。改预算本身无法接通。 |

### 2.1 当前循环实际做了什么

[Runner](../../../../flowagent/core/runner.py#L175) 归一化输入并登记活动 ID，按注册表和预检结果选择路径。普通 chat 和自主路径都会进入 [run_agent](../../../../flowagent/core/agent.py#L137)。它在循环前取一次工具目录，每轮预占模型额度、校验上下文字节数、收完模型流，对部分可恢复错误重试一次。收到工具请求后先校验调用 ID、名称、终端工具独占和 JSON 对象格式，再逐个执行、记录证据、按 ID 追加工具消息。无工具时返回正文。终端工具直接产生 RunResult。

[现有 Budget](../../../../flowagent/core/context.py#L136) 已将自主路径上限与总量取小，[回执](../../../../flowagent/adapters/platform/receipts.py#L49) 已读取请求级证据。原草案评审中 F08/F09 的旧描述应重新对照实参和实际请求验证。当前 `history` 有冲突时[显式顶层优先](../../../../flowagent/core/input.py#L27)，原测试计划 CTX-01 要求拒绝冲突。旧接口保持现状，新协议只提供一个历史来源。

### 2.2 最小复核，2026-12-24

使用 Python 3.13、[FakeModel / FakeTools](../../../../tests/native_helpers.py#L24)、实际 Runner 和进程内 HTTP。前四项以 `fallback_owner=caller` 排除本地直连。每次工具调用分配不同 ID，工具名 `read`，参数 `key` 声明为整数，工具固定返回相同结果，模型脚本最后给出 `ok`。第五项用托管聊天测试信封和模拟模型响应。未连真实模型、工具或数据库。

| 输入 | 当前观察 | 暴露的边界 |
|---|---|---|
| chat 连续两轮读 7 | 3 次模型、2 次工具，completed | 普通 chat 关闭重复拦截 |
| 未注册流程连续两轮读 7 | 2 次模型、1 次工具，DUPLICATE_TOOL_CALL | 自主路径按名称和参数拦截，无法区分数据已变化 |
| chat 传 `key="text"` | 到达模拟工具 1 次，completed | [整批校验](../../../../flowagent/core/agent.py#L312) 未验证完整输入 Schema。真实下游可能另行拒绝 |
| 同轮读 7 和 8，剩余工具额度 1 | 已调用第一个，随后 TOOL_BUDGET_EXCEEDED | 逐次预占能防超额，不能阻止已知额度不足的半批执行 |
| 托管 `/runs` 附 `gateway.tools=["read"]` | HTTP 200、completed，模型收到 0 个工具，MCP 尝试 0 次 | 请求成功不能证明有工具能力 |

## 3. 三个项目怎样执行同一类任务

以“查两份资料，比较差异并注明出处”为例。以下是源码机制推演，未用同一模型跑分。

### 3.1 OpenClaw 把会话排队和单次循环分开

1. [Gateway 的 Agent loop](https://docs.openclaw.ai/concepts/agent-loop) 受理后返回 runId。等待者超时可以再查同一任务。[会话队列](https://docs.openclaw.ai/concepts/queue) 对同一会话串行处理，区分修正当前任务、下一轮跟进、合并和打断。跨会话并发另受全局容量限制。
2. [当前内建运行时](https://github.com/openclaw/openclaw/blob/main/contributing/agent-runtime-architecture.md) 的外层处理模型选择、尝试、会话记录和压缩。内层 [runLoop](https://github.com/openclaw/openclaw/blob/main/packages/agent-core/src/agent-loop.ts#L197-L329) 在可接收输入的位置合入新消息，消费模型流，合并流中已执行和尾部尚未执行的工具，再决定继续、接收跟进或结束。
3. [executeToolCalls](https://github.com/openclaw/openclaw/blob/main/packages/agent-core/src/agent-loop.ts#L435-L565) 会考虑整批串行配置、单个工具的顺序要求和待处理输入。执行完成顺序与回填顺序可以不同。流中已执行的调用 ID 不会在尾帧重复派发。
4. [裁剪](https://docs.openclaw.ai/concepts/session-pruning) 影响本次模型看到的旧工具结果，[压缩](https://docs.openclaw.ai/concepts/compaction) 形成可追溯的摘要检查点。[重启恢复](https://docs.openclaw.ai/gateway/restart-recovery) 请求模型核对当前状态后继续，仍有重复外部动作的风险。

**对 Sample 的取舍。** 用会话入口决定并发，用 Agent 循环决定下一步。先保留同会话忙时明确拒绝的约定。首版等整轮工具参数收齐才执行，暂缓流中提前执行和消息插队，减少重复派发和取消竞争。

### 3.2 DeerFlow 把单次执行、状态保存和订阅分开

1. [Lead Agent 装配](https://github.com/bytedance/deer-flow/blob/main/backend/packages/harness/deerflow/agents/lead_agent/agent.py#L1388-L1488) 先过滤授权范围，再选立即暴露和按需发现的工具，校验中间件补入的工具，最后以 `create_agent` 构图。[Worker](https://github.com/bytedance/deer-flow/blob/main/backend/packages/harness/deerflow/runtime/runs/worker.py#L1742-L1853) 消费图的异步事件流。主模型提出工具请求，工具结果追加回图状态，再进入下一轮。模型、工具和中间件的基本分工也可在 [v2.2.0 代码](https://github.com/bytedance/deer-flow/blob/v2.2.0/backend/packages/harness/deerflow/agents/lead_agent/agent.py#L1237-L1314) 核对。
2. [循环检测](https://github.com/bytedance/deer-flow/blob/main/backend/packages/harness/deerflow/agents/middlewares/loop_detection_middleware.py#L1-L47) 结合工具、参数和结果摘要识别停滞。相同文件修改后再次读取可以产生新信息。警告要等工具结果全部配齐后再加入，避免把提示插在请求和结果之间。
3. [流订阅](https://github.com/bytedance/deer-flow/blob/main/backend/app/gateway/services.py#L3563-L3692) 支持从 Last-Event-ID 续读，创建者按断开策略处理，旁观者离开不取消执行。[运行时约束](https://github.com/bytedance/deer-flow/blob/main/backend/packages/harness/deerflow/runtime/AGENTS.md#L15-L66) 区分回放、检查点和运行状态，只有持有有效执行权的 Worker 可以提交终态。事件缺失时重新读取状态。
4. [子任务契约](https://github.com/bytedance/deer-flow/blob/main/backend/packages/harness/deerflow/subagents/AGENTS.md#L1-L46) 将进程内等待的 `task` 和可持久化、按租约认领的 `batch_task` 分开。[批量续接](https://github.com/bytedance/deer-flow/blob/main/backend/docs/BATCH_CONTINUATION.md#L33-L59) 有独立准入条件。对租约已过期且成功认领的普通遗留运行，[管理器](https://github.com/bytedance/deer-flow/blob/main/backend/packages/harness/deerflow/runtime/runs/manager.py#L2766-L2869) 可以将其收敛为错误，检查点本身不保证外部动作可以重做。

**对 Sample 的取舍。** 两份资料是同一任务下的两个工具请求，通常没有创建两个子 Agent 的必要。把授权、上下文控制、停滞检测和结果处理做成明确的调用阶段。需要持久化扇出、跨进程汇合或长时间审批时，再评估图运行时与现有 GAP 调度的成本。

### 3.3 DeepSeek Harness 把模型尝试与工具动作分开

这里对应官方 [deepseek-ai/deepseek-harness](https://github.com/deepseek-ai/deepseek-harness)。[Python SDK](https://github.com/deepseek-ai/deepseek-harness/blob/master/python/sdk/README.md) 使用 `deepseek_harness` 作为导入名，通过标准输入输出上的 JSON-RPC 驱动 dsh 子进程。直接采用 SDK 会引入另一套执行进程、会话与取消管理。

1. [ReactLoopAgent](https://github.com/deepseek-ai/deepseek-harness/blob/master/packages/core/agent-loop/src/agent.ts#L298-L585) 从收件箱取输入。一个用户回合包含多个步骤，一步内可以有多次模型尝试。每步捕获工具视图，组装提示并派生请求。可恢复错误在本步重试，避免重复接收用户消息。有效模型消息形成后，工具批次交给独立执行器。
2. [执行时序](https://github.com/deepseek-ai/deepseek-harness/blob/master/docs/agent-lifecycle.md) 与[工具管线](https://github.com/deepseek-ai/deepseek-harness/blob/master/docs/tool-execution-pipeline.md) 把调用准备、审批、不可放宽的规则检查、工具执行和结果处理分开。允许并行的任务进入有限并发池，独占调用隔开前后两组，按模型原顺序提交结果。审批通过后仍须满足强制规则。
3. [上下文压缩](https://github.com/deepseek-ai/deepseek-harness/blob/master/docs/subsystems/compaction.md) 可在步骤前根据压力触发，或在模型明确报告窗口超限后恢复。先尝试裁减工具结果，必要时再摘要。只有请求所见内容发生有效替换才允许恢复重试。
4. [会话恢复](https://github.com/deepseek-ai/deepseek-harness/blob/master/packages/core/session/README.md) 区分 `TOOL_NOT_STARTED` 与 `TOOL_OUTCOME_UNKNOWN`。[持久层](https://github.com/deepseek-ai/deepseek-harness/blob/master/docs/subsystems/persistence.md#crash-recovery-preserves-an-interrupted-turn) 保留中断前的记录，恢复者取得写权限后补齐缺失的工具结果、步骤结束和回合中断。实时显示的增量与已持久化的完整消息有不同保证。

**对 Sample 的取舍。** 先在现有 Python 循环引入步骤、尝试、工具派发和结果确认四类记录。沿用现有工具四态，在执行记录中另记是否已派发。避免一开始就引入完整事件溯源、插件总线或第二套运行时。

### 3.4 同一问题下的机制选择

| 决策 | OpenClaw | DeerFlow | DeepSeek Harness | Sample 建议 |
|---|---|---|---|---|
| 任务执行中新来一条“只看本月” | 可在检查点接收修正或排队 | 由运行准入和图状态管理输入 | 区分下一步与下一回合输入 | 首版保持原任务输入稳定，忙时返回活动 ID。用户显式取消后再提交 |
| 同轮提出两次查询和一次写入 | 有顺序约束时可整批串行 | 工具权限和执行规则由图和中间件控制 | 并发安全的调用成组，独占调用隔离 | 首版只开放已授权的只读查询。后续写操作独占，禁止隐式重试 |
| 请求很长 | 裁旧工具结果和持久压缩分工 | 上下文预算与摘要由中间件负责 | 步前预防和明确溢出恢复分开 | 保留最近完整工具对，先裁剪再摘要，所有请求共用总预算 |
| 用户掉线或进程退出 | 分清等待、取消与重启续接 | 分清订阅、租约、检查点和终态 | 从持久记录补齐中断步骤和未决工具 | 断线重订阅、取消、主动续跑使用不同操作，未知写入先核对 |

## 4. 建议的执行模型

### 4.1 保留一个执行入口

```mermaid
flowchart TD
  A["独立会话服务或 GAP Worker"] --> B["校验身份、会话、幂等键与剩余预算"]
  B --> C["Runner.execute"]
  C --> D{"选择执行方式"}
  D -->|纯文本| T["单次模型调用，实时增量"]
  D -->|固定任务| W["固定工作流与业务校验"]
  D -->|工具型聊天| E["装配上下文，冻结本步工具目录"]
  E --> F["预占额度，调用模型，收齐响应"]
  F --> G{"模型结果"}
  G -->|可恢复且未发布| R["同一步有限重试"]
  R --> F
  G -->|有工具| H["校验整批，检查授权、停滞与预算"]
  H --> I["记录派发，执行工具，记录结果"]
  I -->|按调用顺序回填| E
  I -->|独占终端工具| J["校验终态"]
  G -->|最终正文| J
  T --> J
  W --> J
  J --> K["提交唯一终态并发布公开事件"]
```

图中省略失败出口。所有外部调用和终态提交前都要检查取消、剩余时间和执行权。固定业务可复用模型循环，但不能在工作流已失败后自动切换自主规划并重跑。独立模式沿用一次无工具的本地兜底，托管模式只由平台决定接管。取消、身份拒绝、总超时和结果不明的写操作都不得触发重新执行。

### 4.2 让每一种编号只回答一个问题

| 标识 | 含义与约束 |
|---|---|
| `session_id` | 受可信身份和运行环境约束的会话。独立模式同会话最多一个活动任务，平台模式复用平台准入 |
| `run_id`、`previous_run_id` | 一次受理和上一次关联执行。重新订阅复用原 ID，澄清回复和显式续跑使用新 ID |
| `correlation_id`、`native_id` | GAP 的 Run 与 Sample 执行的对应关系。当前同号并发被拒、结束后可复用，不能作为永久幂等凭证 |
| `step_no`、`attempt_no` | 某一轮决策和该轮模型发送次数。模型重试只增加 attempt，工具结果回填后才开启下一步 |
| `tool_call_id`、`operation_id` | 前者配对模型消息和结果。后者标识可核对的业务动作，由可信执行侧生成和持久化，跨续跑保留，不能依赖模型生成 ID 实现写幂等 |
| `seq` | 当前运行内的公开事件序号。重连从上次确认位置读取，不能用作授权或业务幂等键 |

### 4.3 执行一轮的具体顺序

1. **组装上下文。** 规则、冻结系统提示、允许读取的记忆、可见 Skill 的名称和用途、工作区摘要、完整历史轮次、本次输入及已配对工具结果。平台历史只引入一次。预召回已注入时不重复查询，Skill 正文按需加载，不能扩权。
2. **固定本步输入。** 保存本步可见工具及 Schema 版本，重试使用同一组选择。派发前再次验证权限，撤权即时生效，新增权限到下一次允许刷新时再进入模型上下文。
3. **执行模型尝试。** 在剩余时间内预占额度。没有已公开正文、没有本次尝试的工具派发时，才允许针对可恢复错误重试一次。解析流必须有明确结束信号，截断或缺失参数禁止派发。请求超限仅在实际缩减输入后重试，共享同一步重试上限。
4. **一次校验整批。** 检查 ID 唯一、工具名称、Schema、授权、终端工具独占、互相依赖和总额度。额度不足整批零派发。参数可纠正时按原 ID 回填逐项错误，明确其他项未执行。ID 无法配对时停止，不能拼接孤立工具消息。
5. **执行与回填。** 初期全部串行。后续只对明确只读、无数据依赖且允许并发的调用启用有界并发。独占项前后等待，结果始终按原调用顺序配对。网络完成顺序只影响进度显示。批次准入不提供跨服务事务，运行中仍可能部分成功。
6. **判断进展。** 对普通读取，在同一运行内按工具版本、归一化参数和结果内容或资源版本识别重复。忽略时间戳等无关波动。建议相同无进展结果连续两次后提示调整，第三次同样请求在派发前停止，显式轮询工具采用独立间隔与上限。提示在整批回填后加入。写操作始终用动作记录和外部回执判断能否继续。
7. **给出结果。** 有工具的模型轮只公开进度，普通终态校验后才发正文。独占 `ask_user` 返回 `needs_input` 和续接引用。无新工具、正文有效、业务条件满足才允许完成。预算耗尽或停滞时返回有依据的未完成状态，不能替用户补造结论。

### 4.4 不让重试和压缩扩大预算

- 入口把剩余时长转换为本进程的单调时钟截止点，每个阶段计算 `max(0, min(总剩余, 主阶段剩余, 单次上限))`。等待者超时不延长执行时限。重试、摘要、修复、工具发现和清理都受总时限约束。
- 区分模型总额、工具总额、MCP 子额度和实际尝试数。未缓存的 Skill 加载计工具总额，远端 MCP 同时占两项。整批在同一锁内核对并预占，未派发且已确定不会执行的项目释放预占，已派发或结果未知的项目保留消耗。不在锁内等网络。
- 每次请求统计最终消息、工具 Schema 和附加输入。依据连接实际的输入限制和模型窗口，预留输出与协议开销，保留 UTF-8 字节硬限制。模型 tokenizer 未核实时只能标记估算，不能把 131072 字节当成 128k token。纯文本托管现状仍由上游控制输入。
- 先将大结果换为有范围的预览和可核验引用，再压缩较旧的完整轮次，保留原任务、最新约束、未决操作、引用 ID 和最近工具对。摘要消耗同一模型总额，预留下一次回答的额度。摘要失败按完整轮次裁剪，仍不适配则返回 `CONTEXT_LIMIT_EXCEEDED`。
- 计划展示、澄清、审批各有不同用途。计划不能授权工具，用户补充参数不能替代审批。审批若后续启用，绑定运行、工具、完整参数和版本，变更后重新核验。

## 5. GAP 工具执行如何接通

### 5.1 先补三处协议差异

| 位置 | 当前事实 | 建议变更 |
|---|---|---|
| [GAP 适配器](../../../../../agents_platform/src/gap/adapters/flowagent/adapter.py#L120) 与 [Sample HTTP](../../../../flowagent/adapters/http.py#L89) | GAP 可同时传 `gateway` 和 `model_connection`。Sample 按托管文本解析，未把 gateway 装配进工具目录 | 增加显式版本和能力协商。无工具请求沿用旧纯文本路径。声明必须调用工具时，未协商、协议不支持或目录为空要在发模型请求前报告不可用 |
| [托管模型](../../../../flowagent/clients/model.py#L40) 与 [三个文本协议](../../../../flowagent/clients/text_protocols/__init__.py#L8) | 只有文本请求和文本结束语义，工具能力不能从协议名称推断 | 独立声明模型的工具请求、流式参数合并、调用 ID、结果回填和停止原因支持情况。建议先以一条已验证支持工具的 OpenAI 兼容连接打通，再逐个验证 Claude 和 Gemini |
| [GAP 结果映射](../../../../../agents_platform/src/gap/adapters/flowagent/adapter.py#L39) 与 [Sample 事件](../../../../flowagent/adapters/http.py#L199) | 当前托管聊天只认可 completed、workflow 且正文非空。工具未知状态可能降为普通 finished。原生 SSE 序列化整个 data，含内部 `_result` | 工具型 chat 仍走注册的 chat 工作流。状态、工具证据和澄清能力单独协商。公开事件按允许字段序列化，私有对象只留进程内。旧客户端不能把 needs_input、unknown 或降级当作正式成功 |

特别注意 `ctx.managed_chat` 目前同时控制单次文本执行、增量发布和部分错误处理。新路径应分别确定模型协议、是否允许工具、正文何时公开、谁负责兜底、谁负责取消与回执。不能仅删除 `managed_chat` 判断或把模型额度从 1 改成 2。

**建议在既有接口上补齐四项信息。** 字段只用于解释设计，双方协商前不进入线上请求。

| 边界 | 建议携带的最少信息 | 为什么需要 |
|---|---|---|
| 运行装配 → Runner | 纯文本或工具循环、实时或校验后发布、兜底归属、是否跟踪托管退出 | [终态发布](../../../../flowagent/core/runner.py#L237) 依赖 managed_chat 跳过正文分块。保留旧标记却改走普通循环可能没有正文增量。清掉它并沿用零兜底时间，又会在[错误处理](../../../../flowagent/core/runner.py#L441)中把其他错误误报成超时 |
| 模型协议 → Agent | 已完成的正文、完整调用 ID 和参数、标准与原始停止原因、实际模型和用量 | [文本协议](../../../../flowagent/clients/text_protocols/types.py#L13) 将工具调用视为非文本结束。工具模式需要独立解析和逐项契约测试，不能把文本结束标记直接当作可执行调用 |
| Agent → 工具执行器 | 别名、规范参数、步骤及调用关联 ID、当前预算与取消信号 | 现有 [Tools.call](../../../../flowagent/core/contracts.py#L294) 只收名称和参数。建议新增独立调用上下文并为旧实现保留适配，避免把关联字段放进模型生成的业务参数 |
| 工具执行器 → 结果记录 | 已派发与否、工具四态、错误码、受控来源引用、实际尝试数 | [现有调用记录](../../../../flowagent/core/context.py#L380) 在拿到结果后才记录。若需要重启核对，须在派发前留下可持久化的动作标识。无回执时不能根据模型文本推断调用成功 |

### 5.2 最小跨仓调用过程

1. GAP 按发布配置和连接实测能力选择运行时。托管执行保留 `correlation_id`、`remaining_ms`、`model_connection`，通过可信平台通道交付 `gateway={url, token, tools}`。增加可协商的执行版本、主阶段预算和必需能力。网关连接与模型连接独立，均不进入模型可见输入。
2. [聊天授权](../../../../../agents_platform/src/gap/mcp_gateway/policy.py#L16) 当前冻结平台已开放的只读工具，签发时绑定 Run 和执行代次。`gateway.tools` 是别名列表。Sample 经 [MCP 网关](../../../../../agents_platform/src/gap/mcp_gateway/router.py#L8) 获取 `tools/list`，取授权别名、实际目录、模型和运行时可支持集合的交集。禁止回落到本地 profile 工具。现有 [McpSession](../../../../flowagent/clients/mcp.py#L142) 会加服务前缀，需保持网关原别名到模型名称的一一映射。
3. 模型看到本步授权的工具描述和 Schema。在获得完整调用后，Sample 生成本次调用关联标识，发送 `tools/call` 时置于 `params._meta["gap/toolCallId"]`，不混进业务参数。[网关](../../../../../agents_platform/src/gap/mcp_gateway/gateway.py#L9) 在执行前后复核授权并写调用记录。此关联标识用于对账，不能据此宣称外部操作恰好执行一次。
4. [MCP 协议](../../../../../agents_platform/src/gap/protocol.py#L206) 会返回 `structuredContent` 与 `isError`。处理 HTTP 错误、JSON-RPC 错误和结果内错误三层语义。工具未获准时不派发。模型只获取有界结果和来源，待本轮全部返回后才开始下一步。
5. 工具型聊天只实时发已脱敏进度。模型先写草稿、再请求工具时，草稿不进入用户正文。最终校验完成再分块发布一次。纯文本路径保留现有实时增量。两条路径分别测首个进度和首个正式正文的耗时。
6. GAP 对照 Run、原生执行号、工具别名、调用关联 ID、调用状态、所需来源与正式回答。必须取数的任务没有成功工具证据时拒绝正式成功。可直接回答的普通问题允许零工具。平台端最终写入和兜底仍只有一个所有者。

**报告单独验收。** [同步报告分支](../../../../../agents_platform/src/gap/adapters/flowagent/adapter.py#L257) 以普通 `chat` 载荷提交，当前未附托管连接。直接发往只收请求级模型连接的配置会被拒绝。需要独立的正确绑定或另行协商统一信封。报告授权和聊天授权分别验证，不得借用聊天令牌。

### 5.3 一条预期执行轨迹

请求“查指定快照的最新值，注明来源”。工具端给出仅此轮可知的标识 `fixture-83`。下表为待实现的验收样本，未声称真实运行。

| 顺序 | 执行动作 | 可核对证据 |
|---|---|---|
| 1 | 平台受理，Sample 开始 | 一个平台 Run 对应一个原生 ID。模型连接和工具凭据只在各自客户端内可见 |
| 2 | 第一步模型请求只产生一项只读查询，可能带草稿 | 模型请求累计 1，正式正文 0 字符，工具参数完整 |
| 3 | 网关校验、查询、记录结果 | 调用记录 1 条，关联 ID 匹配，状态成功，来源可核对 |
| 4 | 第二步模型收到匹配的工具调用和结果，回答含标识与来源 | 模型请求累计 2，MCP 实际尝试累计 1，无额外兜底 |
| 5 | 校验并提交，读回同一终态 | 正文增量拼接与正式回复一致，平台记录来源 agent。重订阅和查询均不增加外部调用 |

## 6. 断线、取消和重启

| 事件 | 原有入口兼容期 | 目标行为 |
|---|---|---|
| 浏览器与 GAP 断开 | 由平台当前订阅逻辑决定 | 浏览器只订阅平台事件，断开不取消 Worker。重连从平台取回原 Run |
| GAP 与 Sample 的 HTTP/SSE 断开 | [Runner.stream 的 finally](../../../../flowagent/core/runner.py#L115) 会取消未完任务。旧托管断连测试必须保留 | 经版本协商的新模式由任务服务持有执行，流只订阅。GAP 查原任务，不二次 POST。旧绑定迁移完成后统一由任务服务管理 |
| 独立会话客户端离开 | 当前原生流依赖消费者 | 按原方案以 `POST /sessions/{id}/runs` 受理，`GET /runs/{id}` 查状态，`GET /runs/{id}/events?after_seq=N` 续读。缺帧时提示重查 |
| 显式取消 | [当前关联查询](../../../../flowagent/adapters/http.py#L44) 只在本进程保留最近 256 条结束回执，运行中的同号请求返回 409 | 先停止新派发并关闭本地任务，确认退出后才释放执行权。取消已受理、执行已退出和外部动作已撤销是三个事实 |
| 进程重启 | 本地字典不具备跨重启恢复保证 | 独立模式把遗留 running 标为 interrupted。旧协议返回明确失败和可续跑诊断。托管模式由 GAP 核验租约、回执和未决工具。用户主动续跑创建新 ID |
| 澄清后回答 | 现有业务 continuation 继续受原规则约束 | 用户答复创建关联 Run，核对身份、原问题、工作区和当前授权。审批或续接不可覆盖身份与额度 |

独立模式沿用原方案的 `runs / run_events / messages`，网络请求期间不持有数据库写事务。新运行先按作用域、幂等键和输入摘要认领，同键同输入复用，同键不同输入拒绝。运行记录与最终业务结果分开，保留 partial、degraded、needs_input 的原含义。终态和最后一条公开事件一起提交，再向订阅者通知。慢订阅者不能占住运行锁。

工具记录最少包括运行、步骤、调用 ID、受控操作 ID、参数摘要、派发状态、结果状态及受控结果引用。派发前先持久化“可能发出”的记录，再调用外部系统。恢复时按下表处理。

| 已有证据 | 处理 |
|---|---|
| 只有模型提议，没有派发记录，且执行路径保证先记后发 | 标记未开始。后续执行仍需重新授权 |
| 已记派发，没有确定结果 | 标记 unknown。对写操作先查外部凭据或业务状态。不能证明结果时停止并转人工核对 |
| 有确认结果 | 复用受授权的结果引用，核实版本和时效，避免重复写入 |
| 旧执行代次在接管后迟到 | 允许追加审计信息，禁止覆盖新代次终态或重新发布正文 |

不保存隐藏推理、连接凭据或完整敏感工具参数到公开事件。大结果仅保留有访问控制的引用。恢复时发现权限收紧，先收窄可见内容再构造模型输入。

## 7. 按原计划拆分改动

保留[原方案第 11–12 节](../../../../../docs/features/agent平台演进/tech/2026-10-21-sample-agent-general-agent-technical-design.md#L593) 的项目分期。下表只补执行路径。旧方案的平台文件名基于 10 月分支，实施时以实际分支为准。

| 阶段 | 改动落点 | 完成条件 |
|---|---|---|
| M0 校准现有行为 | `core/agent.py`、`core/context.py`、`core/runner.py`、`adapters/http.py`、`tests/` | 为五个观察补回归。公开事件不带内部对象。整批准入和逐调用计数一致，撤权与取消后不派发。旧纯文本及固定工作流回归通过 |
| M1 首个通用工具闭环 | `workflows/chat.py`、`app.py`、`clients/model.py`、`clients/text_protocols/`、`clients/mcp.py`、GAP `src/gap/adapters/flowagent/`、`mcp_gateway/` | 先打通一条只读链路，再按模型协议扩面。工具与平台记录一一匹配。原定搜索、文件、沙箱与产物仍需各自通过验收 |
| M2 连续使用 | 原定 `runtime/service.py`、`sessions.py`、`store.py`、`context_builder.py`、`memory/`、`skills/` | 独立会话拥有任务，平台会话只读入一次。断线、重启、澄清、记忆切换各自通过。单次执行固定一个记忆后端和作用域，外部故障不静默换库或双写 |
| M3–M4 业务归位 | 平台业务服务、正式结果存储和 Sample 业务调用适配 | 先验证平台的正式统计、会商审批、知识引用、权限与结果持久化，再按业务逐个切换。旧固定工作流保留至对应回退路径验证完毕 |
| M5 真实验收 | 相同模型配置、工具数据、测试身份、独立验收环境和发布制品 | 验证真实模型发起调用、真实网关取数、回执持久化、重连和取消。记录旧新结果及回退证据 |

**回退策略。** 先让平台与运行时识别能力版本，再对单个测试绑定启用。发生重复外发、越权、正文先于校验发布、取消未退出即再次提交或证据对不上时，关闭新绑定的准入。已有任务继续按原协议查询或明确取消。已派发且结果不明的任务禁止自动改投旧入口。普通纯文本可继续走原绑定，依赖工具的请求应明确提示能力缺失。

## 8. 补充验收矩阵

与[通用 Agent 测试计划](../../../../../docs/features/agent平台演进/tests/2026-10-21-sample-agent-general-agent-test-plan.md#L118) 配合使用。下列编号为本专题增量，全部按目标行为列出。第 2.2 节是当前观察，不是下表的通过记录。旧协议和协商后新协议的断连预期分开执行。

| 编号 | 场景与操作 | 必须观察到 | 状态 |
|---|---|---|---|
| EX-01 | 无 gateway，分别调用三种既有纯文本协议并暂停尾帧 | 只发一次模型请求，暂停时首段已到客户端，放行后唯一终态。无工具凭据进入正文 | NOT_RUN |
| EX-02 | 指定必须取数的任务，模型不支持工具、别名缺失或无授权，各测一次 | 发模型前明确拒绝，零工具调用，不能计为成功。旧绑定由平台先拒绝不支持的请求 | NOT_RUN |
| EX-03 | 用只读网关返回每轮随机标识和来源，分别测同步与流式 | 满足第 5.3 节的计数、来源、终态和持久化断言。读取同一回执不重发 | NOT_RUN |
| EX-04 | 模型分片给出草稿和参数，末帧重复完整调用。再测尾帧缺失、ID 碰撞 | 完整调用仅一次。截断与碰撞均零派发。草稿、内部对象与令牌不出现在公开流中 | NOT_RUN |
| EX-05 | 两项调用的第二项分别传错类型、未知工具、混合终端工具。另测额度只剩一次 | 每种均整批零执行。可恢复错误逐 ID 回填，额度耗尽时无第二次决策越界 | NOT_RUN |
| EX-06 | 对同一资源连续读取，分别保持结果和修改资源版本 | 无进展时有限停止，版本有变化允许重读。警告不能拆散工具对。普通与自主路径规则一致 | NOT_RUN |
| EX-07 | 让后一个独立只读请求先返回，再模拟独占操作 | 启用并发后结果仍按模型次序，独占操作与其他项不重叠。首版串行模式先验证零重叠 | NOT_RUN |
| EX-08 | 限制输入窗口，塞入大结果并触发一次摘要失败，再模拟模型明确超限 | 引用、未决动作及最近完整工具对保留。输入未缩减禁止原样重试。额度和截止时间不重置 | NOT_RUN |
| EX-09 | 取工具目录后撤销授予，再测工具返回前撤销和租约过期 | 不新增未授权调用。迟到内容不得进入正式回复。既有尝试可审计，不向其他后端重发 | NOT_RUN |
| EX-10 | 分别断开浏览器、旧托管服务流与新持久化订阅，再用过期序号重连 | 行为符合第 6 节。事件缺失重查，旧入口取消回收，新订阅复用任务，均无额外模型调用 | NOT_RUN |
| EX-11 | 取消与完成分别先到，另测远端操作忽略本地取消 | 终态唯一，已接受取消后无新模型和工具。ACK 不等同于退出，远端结果未确认则保持 unknown | NOT_RUN |
| EX-12 | 在派发前、记录派发后和确认结果后分别终止测试进程，重启并由用户续跑 | 原运行 interrupted，旧协议显式失败。新 ID 关联原 ID，按第 6 节核对，未知写操作零自动重放 | NOT_RUN |
| EX-13 | 相同幂等键重复受理、改变输入后重提，再由不同身份提交相同会话键 | 同输入复用、异输入冲突、身份隔离。并发会话准入和工具实际调用数可核对 | NOT_RUN |
| EX-14 | 分别执行普通聊天、必需工具聊天、同步报告，另测澄清和固定业务失败 | 绑定、授权和结果分别核对。澄清不计业务成功，平台接管至多一次，不重新规划失败的固定流程 | NOT_RUN |

执行时先做替身与协议测试，再做本地 TCP 断流、重启和隔离数据库回读，最后做真实模型与网关验证。每次记录两仓提交、运行环境、模型连接版本、工具清单摘要、输入数据版本、运行与调用 ID、状态、实际调用数和脱敏证据位置。缺少条件标 BLOCKED，未执行标 NOT_RUN。不能用替身通过替代真实工具验收。

**现有测试入口。** [托管文本](../../../../tests/test_managed_text_chat.py#L70) 覆盖尾帧暂停时的首段交付，[关联回执](../../../../tests/test_gap_receipt.py#L14) 覆盖同号竞争和断连清理。两者可作为兼容基线。[既有 L02](../../../../tests/test_native_live.py#L183) 检查 V3 平台的 Skill、工具版本和回执，GAP 的 EX-03 则须从当前工作台入口发起并读取 GAP 自己的调用记录，不能直接复用 L02 的成功结论。

**比较改造收益。** 用“纯文本、一次取数、两项独立取数、重复读取、结果超长、取消、重连”七类固定任务，对照当前分支和候选版本。固定模型参数、提示、数据、并发及总预算。分别记录正式成功率、首次进度、首次正式正文、总耗时、模型与工具次数、token、重复外发数、未知结果数和取消至确认退出的耗时。报告样本量及失败样本，分开统计直接完成和兜底。尚无同条件数据支持更换执行框架或提高默认并发。
