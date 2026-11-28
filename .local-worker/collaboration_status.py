"""Read-only startup signal for Codex's existing local CLI workflow.

Uses the same candidate resolver and signal formatter as native brain_preflight.
No service, model, broker capability, session or project record is created.
The explicit project is a calling-host declaration, not host-verified identity.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import time
from types import SimpleNamespace
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import ProxyHandler, build_opener

import brain_gateway
import brain_mcp_server
import brain_transport
import panel_startup
import project_scope
import workflow_settings

# One formatter in the host-neutral main-brain core; DSH already calls this.
build_signal = brain_mcp_server._preflight_signal
RUNTIME_FILE = Path(__file__).resolve().with_name('panel-runtime.json')
PANEL_STATUS_PATH = '/api/collaboration-status'
WORKFLOW_FIELDS = ('readable', 'enabled', 'model_scope', 'paid_allowed')


def public_candidates(settings):
    """Project the shared resolver for local CLI and panel preflight."""
    if settings.get('readable') is not True or settings.get('enabled') is not True:
        candidates = {}
    else:
        candidates = brain_gateway._candidates(None, {})
        settings = candidates.get('workflow')
        if not isinstance(settings, dict):
            raise ValueError('missing workflow snapshot')
    models = [
        {'model_id': row.get('model_id'), 'name': row.get('name'), 'engine': row.get('engine'),
         'dispatch_ready': row.get('dispatch_ready') is True}
        for row in candidates.get('models', []) if isinstance(row, dict)
    ]
    return {
        'workflow': {key: settings.get(key) for key in WORKFLOW_FIELDS},
        'models': models,
        'dispatch_ready_model_ids': candidates.get('dispatch_ready_model_ids', []),
        'scope': candidates.get('scope', {}),
    }


def panel_candidates():
    """Read only the already running panel for this installation, if available."""
    try:
        runtime = json.loads(RUNTIME_FILE.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return None
    url = brain_transport.normalize_base_url(runtime['url'])
    if urlparse(url).hostname != '127.0.0.1':
        raise ValueError('invalid panel runtime host')
    opener = build_opener(ProxyHandler({}), panel_startup.NoRedirect())
    deadline = time.monotonic() + panel_startup.PROBE_BUDGET
    for path in (PANEL_STATUS_PATH, '/api/ready'):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('panel preflight deadline')
        try:
            with opener.open(url + path, timeout=remaining) as response:
                data = json.loads(panel_startup._read_response(response, 256 * 1024, deadline))
        except HTTPError as error:
            error.close()
            if path == PANEL_STATUS_PATH and error.code == 404:
                continue  # Verify the installation before falling back for an older panel.
            raise
        except URLError as error:
            if isinstance(error.reason, ConnectionRefusedError):
                return None
            raise
        if (data.get('service') != 'model-desk'
                or not panel_startup.same_workspace(data.get('workspace'), RUNTIME_FILE.parent.parent)):
            raise ValueError('unverified panel installation')
        if path == '/api/ready':
            if data.get('ready') is not True:
                raise ValueError('unverified panel readiness')
            return None
        candidates = data['candidates']
        if (not isinstance(candidates.get('workflow'), dict)
                or not isinstance(candidates.get('models'), list)
                or not isinstance(candidates.get('dispatch_ready_model_ids'), list)):
            raise ValueError('invalid panel candidate snapshot')
        return candidates


def snapshot(project):
    settings = workflow_settings.snapshot()
    normalized = None
    try:
        normalized = project_scope.normalize_project(project)
    except (ValueError, OSError, TypeError):
        pass  # Missing/ambiguous identity never falls back to cwd or service root.
    context = SimpleNamespace(project=normalized or '未选择', mutations_allowed=bool(normalized))
    candidates = {}
    source = None
    failure = ''
    if settings.get('readable') is True and settings.get('enabled') is True and normalized:
        try:
            candidates = panel_candidates()
            if candidates is None:
                candidates = public_candidates(settings)
                source = 'local'
            else:
                source = 'panel'
            settings = candidates['workflow']
        except Exception:
            # Never print arbitrary registry/adapter exceptions or key material.
            candidates = {}
            failure = '无法完成执行候选预检，请检查模型和执行 Agent 配置'
    signal = build_signal(context, settings, candidates)
    if settings.get('readable') is True and settings.get('enabled') is True:
        if not normalized:
            failure = '缺少可信的当前项目目录，未沿用其他项目'
        if failure:
            signal.update(state='unavailable', text='🔴 协作未就绪｜' + failure)
    source_note = {'panel': '候选来自同一安装的工作台后台。', 'local': '候选仅反映本进程的运行环境。'}
    if source == 'local' and signal['state'] in {'ready', 'no_executor'}:
        signal['text'] += '｜候选来源：本进程预检'
    signal['meaning'] = ('本机 Codex CLI 的项目、开关与执行候选只读预检。'
                         + source_note.get(source, '') + '未建立主脑 broker 会话，未调用模型或测试提供方接口。')
    models = [{'model_id': row.get('model_id'), 'name': row.get('name'),
               'engine': row.get('engine'), 'dispatch_ready': row.get('dispatch_ready') is True}
              for row in candidates.get('models', []) if isinstance(row, dict)]
    return {'host': 'codex', 'project': normalized, 'project_source': 'explicit_calling_project',
            'host_verified': False, 'workflow': {key: settings.get(key) for key in WORKFLOW_FIELDS},
            'candidate_source': source, 'models': models,
            'user_signal': signal, 'preflight_at': datetime.now(timezone.utc).isoformat(),
            'model_called': False, 'task_dispatched': False, 'service_started': False}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project', help='受信调用宿主提供的项目绝对目录；不默认 cwd')
    args = parser.parse_args(argv)
    try:
        payload = snapshot(args.project)
    except Exception:
        payload = {'user_signal': {'state': 'unavailable', 'text': '🔴 协作未就绪｜本机预检无法完成'},
                   'model_called': False, 'task_dispatched': False, 'service_started': False}
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    if hasattr(sys.stdout, 'buffer'):
        sys.stdout.buffer.write((text + '\n').encode('utf-8'))
    else:
        print(text)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
