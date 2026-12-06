"""安装验收（M1-4）：构建 wheel、干净环境安装、子包齐全与三入口可用。

标记 installation：默认离线回归不执行；阶段验收显式运行：
    python -m pytest tests/test_native_installation.py -m installation -ra

构建 wheel/sdist，在普通独立 venv 安装全部依赖，从源码外验证三入口。
"""
from __future__ import annotations

import sys
import zipfile
from pathlib import Path

import pytest

from tests.native_installation_helpers import run_command as _run

pytestmark = pytest.mark.installation

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _entry_run(installed_wheel: dict, cmd: list[str], cwd: Path):
    """依靠真实安装解析模块，不向子进程注入源码路径。"""
    return _run(cmd, cwd=cwd)


def test_supported_python_compiles_all_package_sources() -> None:
    """每个矩阵解释器必须编译全部源码，不再条件跳过。"""
    script = (
        "import pathlib,sys\n"
        "root=pathlib.Path(sys.argv[1]); paths=sorted(root.rglob('*.py'))\n"
        "assert paths and (root/'adapters'/'http.py') in paths\n"
        "for path in paths: compile(path.read_bytes(), str(path), 'exec')\n"
        "print('PY311-COMPILED', len(paths))\n"
    )
    result = _run([sys.executable, "-c", script, str(PROJECT_ROOT / "flowagent")], cwd=PROJECT_ROOT)
    assert result.returncode == 0, result.stderr
    assert "PY311-COMPILED" in result.stdout


def test_wheel_contains_all_subpackages(installed_wheel) -> None:
    """wheel 内必须包含 V3 内核全部子包，且不含 tests/docs/benchmarks。"""
    wheel = installed_wheel["wheel"]
    names = zipfile.ZipFile(wheel).namelist()
    for required in (
        "flowagent/__init__.py", "flowagent/core/__init__.py",
        "flowagent/core/contracts.py", "flowagent/clients/__init__.py",
        "flowagent/workflows/__init__.py", "flowagent/adapters/__init__.py",
        "flowagent/app.py",
    ):
        assert required in names, f"wheel missing {required}"
    assert not any(name.startswith(("tests/", "benchmarks/", "docs/")) for name in names)
    # 最终制品：不得含旧执行模块（M4-1）。
    old_modules = (
        "flowagent/engine.py", "flowagent/nodes.py", "flowagent/state.py",
        "flowagent/postgres.py", "flowagent/execution_service.py",
        "flowagent/agent_runtime.py", "flowagent/model_response.py",
        "flowagent/mcp_edge_client.py", "flowagent/skill_runtime.py",
        "flowagent/local_tools.py", "flowagent/group_analysis.py",
        "flowagent/function_stage.py", "flowagent/managed_config.py",
        "flowagent/managed_config_v3.py", "flowagent/execution_authorization.py",
    )
    leftover = [name for name in old_modules if name in names]
    assert not leftover, f"wheel 仍含旧执行模块：{leftover}"
    assert not any(name.startswith("flowagent/execution/") for name in names)
    with zipfile.ZipFile(installed_wheel['rebuilt_wheel']) as rebuilt:
        # sdist 再构建必须保留同一运行模块清单。
        assert {n for n in names if n.startswith('flowagent/')} == {
            n for n in rebuilt.namelist() if n.startswith('flowagent/')}


def test_installed_dependencies_are_isolated(installed_wheel, tmp_path) -> None:
    """防止安装验收通过父解释器或 PYTHONPATH 偷借依赖。"""
    script = (
        "import os,site,sys,flowagent,json; "
        "print(json.dumps({'prefix':sys.prefix,'module':flowagent.__file__,"
        "'path':os.environ.get('PYTHONPATH'),'user_site':site.ENABLE_USER_SITE}))"
    )
    result = _entry_run(installed_wheel, [str(installed_wheel['python']), '-c', script], tmp_path)
    assert result.returncode == 0, result.stderr
    import json

    data = json.loads(result.stdout)
    assert Path(data['prefix']).resolve() != Path(sys.prefix).resolve(), 'borrowed parent interpreter'
    assert data['path'] is None, 'PYTHONPATH must not substitute for installation'
    assert data['user_site'] is False
    assert Path(data['module']).resolve().is_relative_to(Path(data['prefix']).resolve())


def test_python_entrypoint_from_outside_source(installed_wheel, tmp_path) -> None:
    """Python 入口：源码目录外 import 内核并跑一次完整执行（假模型）。"""
    script = tmp_path / "entry.py"
    script.write_text(
        "import asyncio\n"
        "from flowagent.core.contracts import RunInput, ModelEvent\n"
        "from flowagent.core.context import RunContext, default_budget\n"
        "from flowagent.core.runner import Runner\n"
        "\n"
        "class M:\n"
        "    async def stream(self, messages, tools, limits):\n"
        "        yield ModelEvent(kind='completed', text='ok', tool_calls=[], finish_reason='stop')\n"
        "\n"
        "async def main():\n"
        "    r = Runner(workflows={}, context_factory=lambda: RunContext(model=M(), budget=default_budget()))\n"
        "    result = await r.run(RunInput(workflow='chat', inputs={'message': 'hi'}))\n"
        "    assert result.status.value == 'completed' and result.reply == 'ok'\n"
        "    print('PYTHON-ENTRY-OK')\n"
        "\n"
        "asyncio.run(main())\n",
        encoding="utf-8",
    )
    run = _entry_run(installed_wheel, [str(installed_wheel["python"]), str(script)], tmp_path)
    assert run.returncode == 0, run.stderr[-2000:]
    assert "PYTHON-ENTRY-OK" in run.stdout


def test_cli_entrypoint_from_outside_source(installed_wheel, tmp_path) -> None:
    """CLI 入口：flowagent --version 与 run 子命令可用（服务不真实启动）。"""
    version = _entry_run(installed_wheel, [str(installed_wheel["flowagent"]), "--version"], tmp_path)
    assert version.returncode == 0, version.stderr[-1000:]
    # 从独立环境读取版本，校验安装元数据、运行时和 CLI 一致。
    metadata = _entry_run(
        installed_wheel,
        [str(installed_wheel["python"]), "-c",
         "from importlib.metadata import version; from flowagent import __version__; "
         "assert version('flowagent') == __version__; print(__version__)"],
        tmp_path,
    )
    assert metadata.returncode == 0, metadata.stderr[-1000:]
    assert version.stdout.strip() == f"flowagent {metadata.stdout.strip()}"

    help_run = _entry_run(installed_wheel, [str(installed_wheel["python"]), "-m", "flowagent", "run", "--help"], tmp_path)
    assert help_run.returncode == 0
    assert "--config" in help_run.stdout

    help_serve = _entry_run(installed_wheel, [str(installed_wheel["python"]), "-m", "flowagent", "serve", "--help"], tmp_path)
    assert help_serve.returncode == 0


def test_http_entrypoint_from_outside_source(installed_wheel, tmp_path) -> None:
    """HTTP 入口：安装后的包可构建应用并响应 /health（不触发模型）。"""
    profile = tmp_path / "config.json"
    profile.write_text(
        '{"version": 1, "default_profile": "default", "profiles": {"default": {'
        '"model": {"base_url": "http://127.0.0.1:9/v1", "api_key": "k", "name": "m"},'
        '"workflows": {"chat": {"enabled": true}}, "limits": {"model_calls": 4}}}}',
        encoding="utf-8",
    )
    script = tmp_path / "http_entry.py"
    script.write_text(
        "from fastapi.testclient import TestClient\n"
        "from flowagent.adapters.http import build_http_app\n"
        f"app = build_http_app({{'config_path': r'{profile}', 'profile_name': 'default'}})\n"
        "client = TestClient(app)\n"
        "r = client.get('/health')\n"
        "assert r.status_code == 200 and r.json()['ok'] is True\n"
        "print('HTTP-ENTRY-OK')\n",
        encoding="utf-8",
    )
    run = _entry_run(installed_wheel, [str(installed_wheel["python"]), str(script)], tmp_path)
    assert run.returncode == 0, run.stderr[-2000:]
    assert "HTTP-ENTRY-OK" in run.stdout
