FROM python:3.12-slim
WORKDIR /mock
# 测试模拟器不进入业务镜像，不能作为真实业务验收证据。
COPY tests/group_analysis_protocol_server.py ./server.py
CMD ["python", "server.py", "--port", "8099"]
