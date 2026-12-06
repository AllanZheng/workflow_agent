# flowagent（sample_agent V3 原生内核）

业务工作流智能体：普通 Python async 工作流为主、少量内核负责模型—工具循环、预算、终态与错误；平台兼容集中在适配层。

## 结构

```text
flowagent/
├─ core/        契约、预算上下文、Agent 循环、Runner（路由/兜底/取消）
├─ clients/     OpenAI 兼容模型客户端（流式聚合）、MCP 客户端（mcp 2.x/1.x）
├─ workflows/   chat / group_analysis（group_rules）/ consultation_stage / knowledge_query
├─ adapters/    http（原生 /runs、/runs/stream、/health）；platform（execution-v1 V3）
├─ app.py       build_runner(profile) / build_app / build_platform_service
├─ config.py    原生 profile 装载（config.json）
└─ cli.py       flowagent run / serve
```

## 独立运行

```bash
pip install .[api]
cp configs/native.example.json config.json   # 按需修改
export MODEL_BASE_URL=... MODEL_API_KEY=... MODEL_NAME=...
flowagent run --config config.json --input '{"workflow":"chat","inputs":{"message":"你好"}}'
flowagent serve --config config.json --port 8080
```

HTTP：`POST /runs`（等待结果）、`POST /runs/stream`（SSE：run.started → … → run.finished）、`GET /health`。

独立群分析通过 `workflow_bindings.group_analysis.fetch_tool` 绑定已配置 MCP 服务中的工具别名；示例为 `im__fetch_group_analysis_input`，需配置 `IM_MCP_URL` 和对应访问权限。未使用的 MCP 服务可从示例中移除。独立执行不自动保存跨请求记忆，聊天历史由调用方传入。

群分析专用配置为 `configs/group-analysis.native.json`，原生请求用 `inputs.analysis_target.conversation_id` 显式指定群。独立 Compose、令牌配置和调用方法见 [群分析运行手册](deploy/group-analysis/README.md)。返回的分类依据可独立复算，partial/needs_input 不代表完整业务成功。

## 平台模式（execution-v1 + V3 快照）

```bash
python run_execution.py   # FRAMEWORK_AUTH_ENABLED=0/1；WORKFLOW_PORT 默认 8080
```

路由：`/execution-v1/respond`、`/execution-v1/respond/stream`、`/execution-v1/reset`、`/execution-v1/cancel`、`/capabilities`、`/capabilities/v2`、`/health`。仅接受 V3 快照；模型每次请求预授权、MCP 执行期固定工具、Skill 正文按固定版本装载。

平台显式下发群分析任务时执行固定工作流；缺少授权工具或预算时返回明确错误，由平台负责托管兜底。取消只能停止本地等待，不能撤销已发出的远程操作。

## 退出码（CLI run）

completed / needs_input / partial = 0；degraded = 2；failed = 1；取消 = 130。调用方应读取结果 `status` 字段。

## 测试

```bash
python scripts/audit_test_partitions.py --output artifacts/partitions.json
python -m pytest tests -m "not live" --basetemp=artifacts/pytest-tmp  # 包含隔离安装与本地进程
python -m pytest tests/test_native_installation.py -m installation -ra  # 制品安装验收
python -m pytest tests/test_native_live.py -m live -ra          # 真实模型/MCP（显式）
```

群分析真实验收使用 `tests/test_group_analysis_live.py`：需显式配置真实模型、IM 和人工标注 manifest；缺环境直接失败，自动通过后仍须人工核对。运行方法与制品指纹说明见 [群分析运行手册](deploy/group-analysis/README.md)。

基准：`benchmarks/run.py --engine baseline-v3|native --suite business|financebench|tau2`（详见 benchmarks/manifests）。

## 说明

- 旧 YAML 引擎（LangGraph/managed_yaml/checkpoint）已在 V3 重构 M4 退役；依赖旧协议的环境继续绑定旧制品。
- 详细设计与测试方案见仓库外 docs/features/agent平台演进。
- `integration/v31-20261206` 整合当前开发线的托管文本协议与 V3.1 原生群分析，包版本为 `0.11.0`。本地验证覆盖非 live 测试、独立安装和模拟容器。真实群业务、人工核验和远端 CI 结果单独记录。
