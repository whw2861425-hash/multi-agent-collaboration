# -*- coding: utf-8 -*-
"""一键安装 DSH 主脑插件：前置检查 -> prepare -> install(联网) -> check。

所有官方 CLI 调用都交给 dsh_brain_desktop（同仓库安装器），本脚本只做编排：
- 安装期间要求 DSH 已完全退出（desktop_stopped 会自己核查）；
- 面板必须已就绪且提供 /api/ready 与 /api/host-account；
- 已有收据的旧目录绝不改动或覆盖：新安装写全新目录，旧目录原样留作证据。
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from uuid import uuid4

HERE = Path(__file__).resolve().parent
WORKBENCH = HERE.parent
sys.path.insert(0, str(HERE))

import dsh_brain_desktop as brain  # noqa: E402
from powershell_runtime import find_pwsh  # noqa: E402


def panel_ready(url='http://127.0.0.1:8765', timeout=3.0):
    import urllib.request
    try:
        with urllib.request.urlopen(url.rstrip('/') + '/api/ready', timeout=timeout) as r:
            payload = json.loads(r.read().decode('utf-8'))
        return payload.get('service') == 'model-desk' and payload.get('ready') is True, payload
    except OSError as error:
        return False, {'error': type(error).__name__}


def dsh_processes(executable):
    """Return live PIDs of the DSH desktop executable (identity check only)."""
    if os.name != 'nt':
        return []
    command = ("$ErrorActionPreference='Stop'; "
               "@(Get-CimInstance Win32_Process | Where-Object { "
               "$_.ExecutablePath -eq $env:MD_EXE } | "
               "Select-Object -ExpandProperty ProcessId) | ConvertTo-Json -Compress")
    result = subprocess.run([find_pwsh(), '-NoProfile', '-NonInteractive', '-Command', command],
                            env=dict(os.environ, MD_EXE=str(executable)), shell=False,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20,
                            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    if result.returncode:
        raise brain.SetupError('无法确认 DSH 进程已退出')
    text = result.stdout.decode('utf-8', 'replace').strip()
    if not text or text == 'null':
        return []
    value = json.loads(text)
    return [value] if isinstance(value, int) else [int(v) for v in value]


EXE_NAME = 'DeepSeek Harness.exe'


def _process_paths():
    if os.name != 'nt':
        return []
    command = ("$ErrorActionPreference='Stop'; "
               "@(Get-CimInstance Win32_Process -Filter \"Name = '$env:MD_NAME'\" | "
               "Select-Object -ExpandProperty ExecutablePath) | ConvertTo-Json -Compress")
    result = subprocess.run([find_pwsh(), '-NoProfile', '-NonInteractive', '-Command', command],
                            env=dict(os.environ, MD_NAME=EXE_NAME), shell=False,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20,
                            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    text = result.stdout.decode('utf-8', 'replace').strip()
    if not text or text == 'null':
        return []
    value = json.loads(text)
    paths = [value] if isinstance(value, str) else list(value)
    return [Path(item) for item in paths if item]


def dsh_executable():
    """Locate the DSH desktop executable without scanning whole drives."""
    override = os.environ.get('DSH_EXE')
    if override and Path(override).is_file():
        return Path(override)
    for path in _process_paths():
        if path.is_file():
            return path
    home = Path.home()
    candidates = [Path('D:/deepseek harness') / EXE_NAME,
                  home / 'AppData' / 'Local' / 'Programs' / 'DeepSeek Harness' / EXE_NAME,
                  Path(os.environ.get('ProgramFiles', 'C:/Program Files')) / 'DeepSeek Harness' / EXE_NAME]
    for base in (home / 'AppData' / 'Local' / 'Programs', Path('D:/'), Path('E:/')):
        if base.is_dir():
            try:
                candidates.extend(sorted(base.glob('*arness*/' + EXE_NAME))[:2])
            except OSError:
                pass
    for path in candidates:
        if path.is_file():
            return path
    return None


def launcher():
    for item in sorted(WORKBENCH.glob('*.cmd')):
        if '工作台' in item.name:
            return item
    return None


def ensure_panel(port=8765):
    ok, payload = panel_ready('http://127.0.0.1:%d' % port)
    if ok:
        return True, payload
    target = launcher()
    if target is None:
        return False, {'error': '找不到启动脚本'}
    subprocess.Popen(['cmd', '/c', str(target), '-NoBrowser'], cwd=str(WORKBENCH),
                     creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    deadline = time.time() + 90
    while time.time() < deadline:
        ok, payload = panel_ready('http://127.0.0.1:%d' % port)
        if ok:
            return True, payload
        time.sleep(1.5)
    return False, {'error': '等待面板就绪超时'}


def fresh_directory():
    root = Path(os.environ.get('LOCALAPPDATA', Path.home())) / 'ToolConfigs' / 'ModelDesk'
    stem = 'dsh-brain-%s' % time.strftime('%Y%m%d-%H%M%S')
    return root / (stem + '-' + uuid4().hex[:8])


def main(argv=None):
    try:
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
        sys.stderr.reconfigure(encoding='utf-8', errors='replace')
    except (AttributeError, OSError):
        pass
    parser = argparse.ArgumentParser(description='安装 DSH 桌面主脑插件（模型工作台主脑）')
    parser.add_argument('--directory', help='输出目录（默认在 ToolConfigs/ModelDesk 下新建）')
    parser.add_argument('--panel-url', default='http://127.0.0.1:8765')
    parser.add_argument('--dry-run', action='store_true', help='只做前置检查，不写任何文件')
    args = parser.parse_args(argv)

    exe = dsh_executable()
    if exe is None:
        print('未找到 DeepSeek Harness.exe；请确认 DSH desktop 已安装。')
        return 2
    try:
        pids = dsh_processes(exe)
    except (brain.SetupError, OSError, subprocess.SubprocessError, ValueError):
        print('无法确认 DSH 进程已退出；安装尚未开始。')
        return 3
    print('DSH 可执行文件：%s' % exe)
    print('DSH 运行中进程：%s' % (pids or '无'))
    ok, payload = ensure_panel(int(args.panel_url.rsplit(':', 1)[-1]))
    print('模型工作台：%s' % ('就绪' if ok else '未就绪 %s' % payload))

    if args.dry_run:
        blocked = bool(pids)
        print('前置检查：%s' % ('未通过（先完全退出 DSH）' if blocked else '通过'))
        return 0 if (ok and not blocked) else 3
    if pids:
        print('安装期间 DSH 必须完全退出（它会锁住 profile 与插件包）。请退出后重跑。')
        return 3
    if not ok:
        print('模型工作台未就绪，无法做安装预检。')
        return 3

    directory = Path(args.directory).expanduser() if args.directory else fresh_directory()
    if directory.exists():
        print('输出目录已存在，拒绝覆盖：%s' % directory)
        return 4
    python = str(HERE / 'venv' / 'Scripts' / 'python.exe')
    home = str(Path(os.path.expanduser('~')) / '.dsh')
    print('准备目录：%s' % directory)
    try:
        if not args.directory:
            directory.parent.mkdir(parents=True, exist_ok=True)
        prepared = brain.prepare(str(directory), str(WORKBENCH), python, str(exe), home, args.panel_url)
        print('prepare：%s' % json.dumps(prepared, ensure_ascii=False))
        checked = brain.check(str(directory))
        print('check：%s' % json.dumps(checked, ensure_ascii=False))
        if not checked.get('ready'):
            print('预检未通过，未安装任何东西。')
            return 5
        installed = brain.install(str(directory), online=True)
        final = brain.check(str(directory))
    except brain.SetupError as error:
        print('安装未完成：%s' % error)
        if directory.is_dir():
            print('保留安装记录：%s' % directory)
        return 6
    except OSError:
        print('安装目录或本机文件无法访问：%s' % directory)
        return 6
    print('install：%s' % json.dumps(installed, ensure_ascii=False))
    print('最终状态：%s' % json.dumps(final, ensure_ascii=False))
    if not final.get('installed'):
        print('安装未确认，请把上面的输出发给维护者。')
        return 7
    print('完成：重启 DeepSeek Harness 后，主脑插件即生效。')
    return 0


if __name__ == '__main__':
    sys.exit(main())
