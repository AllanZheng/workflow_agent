"""真正隔离的制品构建与安装，供安装和跨进程验收共用。"""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import venv


def run_command(command: list[str], *, cwd: Path, env_extra: dict | None = None) -> subprocess.CompletedProcess:
    """子进程从干净模块路径启动，统一保留可诊断的 UTF-8 输出。"""
    env = dict(os.environ)
    env.pop('PYTHONPATH', None)
    env['PYTHONIOENCODING'] = 'utf-8'
    env['PYTHONUTF8'] = '1'
    env.update(env_extra or {})
    return subprocess.run(command, cwd=cwd, env=env, capture_output=True, text=True,
                          encoding='utf-8', errors='replace', timeout=300, check=False)


def build_installed_environment(project_root: Path, work_dir: Path) -> dict[str, Path]:
    """暂存干净源码，避免旧 build 缓存或可编辑安装掩盖打包缺陷。"""
    def checked(command: list[str], cwd: Path) -> None:
        result = run_command(command, cwd=cwd)
        assert result.returncode == 0, result.stdout[-2000:] + result.stderr[-4000:]

    source = work_dir / 'source'
    source.mkdir(parents=True)
    for name in ('pyproject.toml', 'README.md', 'LICENSE', 'CHANGELOG.md', 'MANIFEST.in', 'requirements.txt'):
        shutil.copy2(project_root / name, source / name)
    for name in ('flowagent', 'services'):
        shutil.copytree(project_root / name, source / name,
                        ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
    distributions = work_dir / 'distributions'
    checked([sys.executable, '-m', 'build', '--outdir', str(distributions)], source)
    wheel = next(distributions.glob('*.whl'))
    sdist = next(distributions.glob('*.tar.gz'))
    unpacked = work_dir / 'sdist'
    unpacked.mkdir()
    with tarfile.open(sdist) as archive:
        # 仅解包本次生成的普通源文件，不允许归档路径逸出工作目录。
        for member in archive.getmembers():
            assert (unpacked / member.name).resolve().is_relative_to(unpacked.resolve())
            assert member.isfile() or member.isdir()
        archive.extractall(unpacked, **({'filter': 'data'} if hasattr(tarfile, 'data_filter') else {}))
    rebuilt = work_dir / 'rebuilt'
    checked([sys.executable, '-m', 'build', '--wheel', '--outdir', str(rebuilt)], next(unpacked.iterdir()))
    environment = work_dir / 'venv'
    venv.EnvBuilder(with_pip=True).create(environment)
    scripts = environment / ('Scripts' if os.name == 'nt' else 'bin')
    python = scripts / ('python.exe' if os.name == 'nt' else 'python')
    command = scripts / ('flowagent.exe' if os.name == 'nt' else 'flowagent')
    checked([str(python), '-m', 'pip', 'install', f'{wheel}[api]'], work_dir)
    return {'python': python, 'flowagent': command, 'wheel': wheel, 'sdist': sdist,
            'rebuilt_wheel': next(rebuilt.glob('*.whl')), 'venv': environment}
