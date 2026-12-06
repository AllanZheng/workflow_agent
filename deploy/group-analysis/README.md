# 群分析独立运行（V3 原生内核）

本目录的 compose.native.yml 可单独运行，不需要 agents_platform、Admin、Edge、Skill 或数据库。流程使用真实模型与已有 IM 的只读接口。包版本仍为 0.11.0；0.12.0 升版待真实业务验收。

## 配置

安装 `pip install ".[api,dev]"`。复制 `configs/group-analysis.native.json`，通过环境提供：

| 变量 | 用途 |
| --- | --- |
| MODEL_BASE_URL / MODEL_API_KEY / MODEL_NAME | OpenAI 兼容模型 |
| IM_BASE_URL | IM REST 根地址 |
| IM_TOOLS_MCP_TOKEN | 有效 IM Bearer；MCP 同时用它校验入站并访问 IM |
| IM_MCP_HEADERS_JSON | `{"Authorization":"Bearer <同一个 IM 令牌>"}` |
| IM_MCP_URL | 主机 CLI 访问 MCP 的地址，例如 http://127.0.0.1:8091/mcp/；Compose 内已设服务地址 |
| CONFIG_FILE | 可选原生 profile 绝对路径，Compose 默认挂载仓库中的示例 |

固定取数上限可设置 IM_TOOLS_MAX_ANALYSIS_MESSAGES=1000、IM_TOOLS_MAX_ANALYSIS_CHARS=120000；时间窗口最多 31 天。原生调用显式传群 ID，不做群名解析。

## 启动与调用

在仓库根运行：

```powershell
docker compose -f deploy/group-analysis/compose.native.yml up -d --build
flowagent run --config configs/group-analysis.native.json --input-file request.json
```

request.json 示例（42 替换为当前 IM 令牌可读的真实群）：

```json
{"workflow":"group_analysis","inputs":{"message":"分析本群2026年11月20日到2026年11月21日，按风险类、建议类统计","analysis_target":{"conversation_id":42}}}
```

HTTP 使用 POST /runs、POST /runs/stream，发送同样 JSON；GET /health 只证明进程配置可用。SSE 读取唯一 run.finished 的 RunResult；续接时传顶层 continuation，并重新携带 analysis_target。

结果包含 received_refs、assignments、failed_refs，以及既有统计/覆盖/引用。CLI partial/needs_input 也退出 0，业务验收必须检查 status；HTTP 200 不能替代业务成功。

## 验证

```powershell
python -m pytest tests -m "not live" --basetemp=artifacts/pytest-tmp
python scripts/smoke_native_container.py --compose-file deploy/group-analysis/compose.native.yml --config configs/group-analysis.native.json --output artifacts/container
```

容器脚本只在专用随机项目连接测试协议模拟器，结束后清理该项目；它不代表真实业务验收。真实验收使用 scripts/group_analysis_acceptance.py 与人工标注 manifest，自动通过后还需要同次运行的人审核对。

## 真实业务验收

复制 `tests/group_analysis_acceptance.example.json`，用实际群、过去的固定窗口和人工标注替换全部内容，再删除 `example` 标记。正向窗口恰好 30 条有效文本，风险类/建议类两类，至少 3 条关键风险；另指定同群空窗口。窗口必须带时区且精确到分钟。工具只读取 IM，不生成或发送群消息。

设置 MODEL_BASE_URL、MODEL_API_KEY、MODEL_NAME、IM_BASE_URL、IM_TOOLS_MCP_TOKEN，以及 GROUP_ANALYSIS_ACCEPTANCE_MANIFEST 指向真实 manifest，然后运行：

```powershell
python -m pytest tests/test_group_analysis_live.py -m live -ra --basetemp=artifacts/live-tmp
python scripts/group_analysis_acceptance.py --finalize artifacts/live-business --review artifacts/live-business/review.json
```

先创建 artifacts 目录。每个用例启动自己的 native/MCP 进程；IM 故障用例仅替换子进程令牌，源数据读取保持有效身份。HTTP 正向 3 次、CLI/SSE 各一次，再检查空窗、partial、IM 鉴权失败及 MCP 不可达。缺配置或示例 manifest 不能换成 skip。

首次执行会在验收根目录冻结 manifest.json 和摘要；同一 run_id 不允许改动人工分类或关键风险标注。复跑只读取本次尝试追加的日志，旧 snapshot 不参与判定；预检失败也会撤销该 case 的旧 PASS。

自动通过后，finalize 会写出 review-template.json；复制为 review.json，核对报告后填写 reviewer、reviewed_at（带时区）、verdict、notes，保留 run_id、git_commit、wheel/source/manifest SHA 与 case_report_sha256。重新 finalize 按冻结标注复算封存证据，不重跑模型。仅缺人审为 pending_manual；无效人审、明确 verdict=fail 或失败的自动用例均为 failed，review_state 可区分具体原因。

单个用例也可直接调用（服务应专用于该 case，并把原生/MCP stderr 保存到 case 目录）：

```powershell
python scripts/group_analysis_acceptance.py --config configs/group-analysis.native.json --manifest artifacts/actual-manifest.json --wheel dist/flowagent-0.11.0-py3-none-any.whl --entry http --base-url http://127.0.0.1:8080 --expect complete --receipts artifacts/run/http-1 --output artifacts/run/http-1
```

--wheel 必须是实际运行的制品，工具会比较运行代码指纹；CLI 可另传 --flowagent 指定安装入口。空窗用 --expect empty，截断用 --expect partial；失败用 --expect unavailable，目录名 im-unauthorized/mcp-unreachable 分别绑定对应原因，--cause 必须与之匹配。归一化回执与日志快照封存后再计算哈希，后续关闭日志不会使人审绑定失效。外部执行或验收失败退出 1，配置错误退出 2。

手动 GitHub 工作流 `group-analysis-live.yml` 从 secrets 读取 MODEL_*、IM_BASE_URL、IM_TOOLS_MCP_TOKEN、GROUP_ANALYSIS_ACCEPTANCE_MANIFEST_JSON。选择能访问这些实际端点的 runner；自动通过只表示等待人工核对。本期保留 0.11.0，真实业务与远端矩阵通过后再升 0.12.0。

原有 compose.group-analysis.yml 和 publish_group_analysis.py 属旧平台受管协议；不能用它们发布当前原生 profile。smoke_real_im.py 现在只核对配置的真实 MCP 固定取数，不代表模型报告通过。
