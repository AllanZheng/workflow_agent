"""测试基座：仅提供项目根路径；旧引擎/PG 全局 fixture 已随 M4 退役。"""
from pathlib import Path

import pytest


@pytest.fixture
def project_root() -> Path:
    return Path(__file__).resolve().parents[1]


@pytest.fixture(scope='session')
def installed_wheel(tmp_path_factory) -> dict:
    """一次构建供所有制品/进程用例共用，依赖安装仍完全隔离。"""
    from tests.native_installation_helpers import build_installed_environment

    return build_installed_environment(Path(__file__).resolve().parents[1],
                                       tmp_path_factory.mktemp('artifact'))
