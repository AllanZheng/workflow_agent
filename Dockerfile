FROM python:3.12-slim AS builder

WORKDIR /build
COPY pyproject.toml requirements.txt MANIFEST.in README.md CHANGELOG.md LICENSE ./
COPY flowagent ./flowagent
# 构建可安装 wheel 及完整 API 依赖，运行镜像不再从源码导入。
RUN pip wheel --wheel-dir /wheels ".[api]"

FROM python:3.12-slim

WORKDIR /app
COPY --from=builder /wheels /wheels
RUN pip install --no-index --find-links=/wheels "flowagent[api]"

ENV PYTHONIOENCODING=utf-8
EXPOSE 8080
# 原生 HTTP 入口（config.json 由挂载提供）：flowagent serve --config /app/config.json
CMD ["flowagent", "serve", "--config", "/app/config.json", "--host", "0.0.0.0", "--port", "8080"]
