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

原有 compose.group-analysis.yml 和 publish_group_analysis.py 属旧平台受管协议；不能用它们发布当前原生 profile。smoke_real_im.py 现在只核对配置的真实 MCP 固定取数，不代表模型报告通过。
