"""Antigravity native ACP adapter for fresh chat and isolated edit tasks."""
import argparse
from base64 import b64encode
from contextlib import contextmanager
from datetime import datetime
from functools import lru_cache
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile

import context_manager
import delegation_policy
import endpoint_access
import endpoint_readiness
import execution_result
import model_registry as registry
import project_scope
import record_protection
import runtime_paths
import task_workspace
import workflow_settings


HERE = Path(__file__).resolve().parent
RUNTIME = HERE / 'agent-runtime'
VERSION = '1.5.17'
CLI_SHA512 = ('7b468fb7b83f0dbd5be39afebc5ce71570de4d1020e248cf1d2461d338f5d0f6e'
              'b689500e0f68a36d26179be6632f74a2d96a34f37d6ef20f62b28b87d7c55b2')
CATALOG = 'antigravity-catalog.json'
ATTEMPT = 'antigravity-prompt-attempted.flag'
EVENTS = 'antigravity-native-events.jsonl'
GUARD = 'antigravity-native-guard.cjs'
# Allow for uncertainty when comparing the OS process time with the recorded end time.
PID_REUSE_CLOCK_TOLERANCE_SECONDS = 60.0
THOUGHT_DEFAULT = 'default'
THOUGHT_PATTERN = re.compile(r'[a-zA-Z0-9._-]{1,64}')
THOUGHT_LABELS = {
    'default': '原生默认',
    'low': '低',
    'medium': '中',
    'high': '高',
    'xhigh': '超高',
    'max': '最高',
    'off': '关闭',
    'none': '关闭',
}
REASON_MESSAGES = {
    'model_unavailable': 'Antigravity 当前会话未列出指定模型，发送前已停止',
    'model_mismatch': 'Antigravity ACP 回执中的模型与任务快照不一致，发送前已停止',
    'thought_level_unsupported': 'Antigravity 运行时不支持设置思考强度，发送前已停止',
    'thought_level_unavailable': 'Antigravity 当前模型不支持请求的思考强度，发送前已停止',
    'thought_level_unverified': 'Antigravity ACP 未返回可核实的思考强度回执，发送前已停止',
    'thought_level_mismatch': 'Antigravity ACP 回执中的思考强度与任务请求不一致，发送前已停止',
}


@lru_cache(maxsize=4)
def _release_hash(executable, size, modified_ns):
    with Path(executable).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha512').hexdigest()


def installation():
    executable = runtime_paths.agy_executable()
    if executable is None or not executable.is_file():
        raise endpoint_readiness.DiagnosticError('agy_cli_missing', '未找到 Antigravity CLI')
    executable = executable.resolve()
    stamp = executable.stat()
    if _release_hash(str(executable), stamp.st_size, stamp.st_mtime_ns) != CLI_SHA512:
        raise endpoint_readiness.DiagnosticError('version_unsupported', 'Antigravity CLI 未匹配已核验发行文件')
    node = runtime_paths.node_executable()
    if node is None or not node.is_file():
        raise endpoint_readiness.DiagnosticError('node_missing', '未找到 Node.js')
    acpx = runtime_paths.acpx_runtime()
    if not acpx.is_file() or runtime_paths.acpx_version() != '0.19.5':
        raise endpoint_readiness.DiagnosticError('dependency_missing', 'Antigravity 需要固定版本 acpx 0.19.5')
    if not all((RUNTIME / name).is_file() for name in (GUARD, 'run-antigravity.mjs')):
        raise endpoint_readiness.DiagnosticError('native_tools_unavailable', 'Antigravity 原生保护文件不完整')
    return {'executable': str(executable), 'node': str(node.resolve()), 'acpx': str(acpx), 'version': VERSION}


def _catalog_file():
    return Path(registry.HERE) / CATALOG


def catalog():
    file = _catalog_file()
    if not file.is_file():
        return {'models': [], 'status': 'missing'}
    raw = json.loads(file.read_text(encoding='utf-8'))
    if raw.get('release') != CLI_SHA512 or raw.get('status') not in ('ready', 'agy_auth_required'):
        return {'models': [], 'status': 'missing'}
    return {'models': _native_models(raw.get('models')), 'status': raw['status']}


def normalize_thought_level(value):
    if value is None or value == '' or value == THOUGHT_DEFAULT:
        return THOUGHT_DEFAULT
    if not isinstance(value, str) or '..' in value or not THOUGHT_PATTERN.fullmatch(value):
        raise ValueError('Antigravity 思考强度格式无效')
    return value


def _normalize_thought_catalog(raw):
    if not isinstance(raw, dict):
        return {'status': 'unknown', 'configurable': False, 'config_id': 'thought_level',
                'default_value': None, 'options': [], 'levels': []}
    options = []
    seen = set()
    raw_options = raw.get('options') if isinstance(raw.get('options'), list) else None
    if raw_options is not None:
        for opt in raw_options:
            if isinstance(opt, str):
                val, name = opt, opt
            elif isinstance(opt, dict):
                val, name = opt.get('value'), opt.get('name')
            else:
                continue
            if (isinstance(val, str) and val != THOUGHT_DEFAULT and '..' not in val
                    and THOUGHT_PATTERN.fullmatch(val) and val not in seen):
                seen.add(val)
                label = name[:80] if isinstance(name, str) and name else val
                options.append({'value': val, 'name': label})
    elif isinstance(raw.get('levels'), list):
        for val in raw['levels']:
            if (isinstance(val, str) and val != THOUGHT_DEFAULT and '..' not in val
                    and THOUGHT_PATTERN.fullmatch(val) and val not in seen):
                seen.add(val)
                options.append({'value': val, 'name': val})
    levels = [opt['value'] for opt in options]
    raw_default = raw.get('default_value')
    default_value = (raw_default if isinstance(raw_default, str) and '..' not in raw_default
                     and THOUGHT_PATTERN.fullmatch(raw_default) and raw_default != THOUGHT_DEFAULT else None)
    raw_id = raw.get('config_id')
    config_id = (raw_id if isinstance(raw_id, str) and '..' not in raw_id
                 and THOUGHT_PATTERN.fullmatch(raw_id) else 'thought_level')
    if levels:
        status = 'supported'
    elif raw.get('status') == 'unconfigurable':
        status = 'unconfigurable'
    else:
        status = 'unknown'
    return {
        'status': status,
        'configurable': bool(levels),
        'config_id': config_id,
        'default_value': default_value,
        'options': options,
        'levels': levels,
    }


def thought_label(value):
    if not value or value == THOUGHT_DEFAULT:
        return THOUGHT_LABELS[THOUGHT_DEFAULT]
    cn = THOUGHT_LABELS.get(value)
    return f'{cn} / {value}' if cn else str(value)


def _native_models(items):
    if not isinstance(items, list):
        raise ValueError('Antigravity 原生模型目录无效')
    models = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        ident, label = item.get('modelId'), item.get('name')
        if isinstance(ident, str) and re.fullmatch(r'[a-zA-Z0-9._-]{1,128}', ident):
            models[ident] = {
                'modelId': ident,
                'name': label[:100] if isinstance(label, str) and label else ident,
                'thought_level': _normalize_thought_catalog(item.get('thought_level')),
            }
    return list(models.values())


def model_row_id(model_id):
    if not isinstance(model_id, str) or not re.fullmatch(r'[a-zA-Z0-9._-]{1,128}', model_id) or '..' in model_id:
        raise ValueError('Antigravity 原生模型标识无效')
    return 'antigravity-' + hashlib.sha256(model_id.encode()).hexdigest()[:12]


def catalog_model(model_id):
    if not isinstance(model_id, str) or not model_id:
        return None
    return next((row for row in catalog()['models'] if row['modelId'] == model_id), None)


def validate_thought_level(model_id, value, *, entry=None):
    normalized = normalize_thought_level(value)
    if normalized == THOUGHT_DEFAULT:
        return THOUGHT_DEFAULT
    row = entry if entry is not None else catalog_model(model_id)
    if row is None:
        raise ValueError('请先读取 Antigravity 模型目录并确认该模型支持的思考强度，或选择“原生默认”')
    info = _normalize_thought_catalog(row.get('thought_level'))
    if info['status'] == 'unknown':
        raise ValueError('尚未读取该模型支持的思考强度；请刷新 Antigravity 原生模型目录，或选择“原生默认”')
    if info['status'] == 'unconfigurable' or not info['levels']:
        raise ValueError('当前目录未提供该模型可配置的思考强度；请使用“原生默认”')
    if normalized not in info['levels']:
        raise ValueError('模型 %s 不支持思考强度 %s；当前目录支持：%s' % (model_id, normalized, '、'.join(info['levels'])))
    return normalized


def model_thought_view(row, *, entry=None):
    raw_saved = (row or {}).get('thought_level')
    valid_syntax = True
    try:
        requested = normalize_thought_level(raw_saved)
    except ValueError:
        requested = str(raw_saved)
        valid_syntax = False
    if entry is None:
        try:
            entry = catalog_model((row or {}).get('model'))
        except (OSError, ValueError):
            entry = None
    info = _normalize_thought_catalog(entry.get('thought_level') if isinstance(entry, dict) else None)
    valid_for_catalog = valid_syntax and (requested == THOUGHT_DEFAULT or requested in info['levels'])
    if requested == THOUGHT_DEFAULT:
        if info['default_value']:
            label = f"原生默认（目录观测：{thought_label(info['default_value'])}）"
        else:
            label = '原生默认'
    else:
        label = thought_label(requested)
        if not valid_for_catalog:
            label += '（目录未确认）'
    if info['status'] == 'supported':
        note = ('支持档位来自 Antigravity 隔离空会话真实目录；'
                + (f"目录探测时的档位：{thought_label(info['default_value'])}。" if info['default_value'] else ''))
    elif info['status'] == 'unconfigurable':
        note = '当前目录返回该模型不可配置思考强度，仅可使用“原生默认”。'
    else:
        note = '尚未读取该模型支持的思考强度；请刷新 Antigravity 原生模型目录，或保持“原生默认”。'
    return {
        'requested': requested,
        'is_default': requested == THOUGHT_DEFAULT,
        'catalog_status': info['status'],
        'configurable': info['configurable'],
        'config_id': info['config_id'],
        'default_value': info['default_value'],
        'options': info['options'],
        'levels': info['levels'],
        'valid_for_catalog': valid_for_catalog,
        'label': label,
        'note': note,
    }


def task_thought_level(state):
    if isinstance(state, dict) and 'antigravity_thought_level' in state:
        return normalize_thought_level(state.get('antigravity_thought_level'))
    native = state.get('antigravity') if isinstance(state, dict) and isinstance(state.get('antigravity'), dict) else None
    if native and isinstance(native.get('thought_level'), dict) and 'requested' in native['thought_level']:
        return normalize_thought_level(native['thought_level'].get('requested'))
    return THOUGHT_DEFAULT


def availability():
    report = {'engine': 'antigravity', 'name': 'Antigravity', 'ready': False, 'version': None}
    try:
        install = installation()
        report.update(executable=install['executable'], version=install['version'])
        saved = catalog()
        report['models'] = saved['models']
        if saved['status'] == 'agy_auth_required':
            code = 'agy_auth_required'
        elif saved['models']:
            code = 'runtime_ready'
            report['ready'] = True
        else:
            code = 'catalog_stale'
    except (OSError, ValueError, TypeError, AttributeError) as error:
        code = getattr(error, 'code', 'runtime_unknown')
    report['readiness'] = endpoint_readiness.runtime(code)
    report['message'] = report['readiness']['detail']
    return report


def authorize(settings):
    if settings.get('paid_allowed') is not True:
        raise ValueError('未授权使用 Antigravity 原生账户额度')
    if any(settings.get(key) is not False for key in ('enforce_paid_budget', 'enforce_model_call_limit')):
        raise ValueError('Antigravity 原生额度无法执行金额或请求数硬上限')


def validate_task(body, settings):
    kind = body.get('kind', 'chat')
    if kind not in ('chat', 'edit'):
        raise ValueError('Antigravity 仅接收只读或隔离编辑任务')
    if kind == 'edit':
        files = body.get('files', [])
        if not isinstance(files, list) or any(not isinstance(name, str) for name in files):
            raise ValueError('Antigravity 编辑文件需使用路径列表')
        record_protection.validate_files(files, body.get('project'))
    if any(body.get(key) for key in ('test_command', 'reuse_session', 'continue_task', 'request_output_tokens')):
        raise ValueError('Antigravity 只使用新会话，不接受终端自测、旧会话或逐请求输出上限')
    authorize(settings)


def validate_workspace(plan):
    if not plan or plan.get('eligible') is not True:
        raise ValueError('Antigravity 编辑需要隔离 Git 工作区：' + ((plan or {}).get('reason') or '工作区不可用'))


def recovery_guard(state):
    proof = state.get('antigravity') or {}
    if proof.get('prompt_attempted') is not False or proof.get('cleanup') not in ('closed', 'not_created'):
        raise ValueError('Antigravity 原请求或会话状态无法证明安全，禁止重发')
    if (registry.task_dir(state['id']) / ATTEMPT).exists():
        raise ValueError('Antigravity 原请求已进入发送流程，禁止重发')


def _environment(node, temp):
    keys = ('SystemRoot', 'WINDIR', 'ComSpec', 'SystemDrive', 'OS', 'PATHEXT',
            'USERPROFILE', 'LOCALAPPDATA', 'APPDATA', 'HOMEDRIVE', 'HOMEPATH',
            'PROCESSOR_ARCHITECTURE', 'NUMBER_OF_PROCESSORS')
    env = {key: os.environ[key] for key in keys if key in os.environ}
    system_dir = Path(env.get('SystemRoot', r'C:\Windows')) / 'System32'
    env.update(PATH=os.pathsep.join((str(Path(node).parent), str(system_dir))),
               TEMP=str(temp), TMP=str(temp), AGY_CLI_DISABLE_AUTO_UPDATE='true')
    return env


def _drive(job, temp, on_event):
    job_file = temp / 'antigravity-job.json'
    job_file.write_text(json.dumps(job, ensure_ascii=False), encoding='utf-8')
    command = [job['node'], str(RUNTIME / 'run-antigravity.mjs'), str(job_file)]
    with subprocess.Popen(command, cwd=job['cwd'], env=_environment(job['node'], temp),
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          text=True, encoding='utf-8', errors='replace',
                          creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)) as process:
        for line in process.stdout:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict):
                on_event(event)
        return process.wait()


def _job(temp, install, action, identity, timeout, *, kind='chat', work=None):
    if work is None:
        work = temp / 'work'
        work.mkdir()
    profile = temp / 'gemini'
    config = profile / 'antigravity-cli'
    config.mkdir(parents=True)
    deny = ['mcp(*)', 'read_url(*)', 'execute_url(*)', 'unsandboxed(*)']
    if kind != 'edit':
        deny.extend(['command(*)', 'write_file(*)'])
    (config / 'settings.json').write_text(json.dumps({
        'toolPermission': 'strict',
        'allowNonWorkspaceAccess': False,
        'enableTerminalSandbox': True,
        'useG1Credits': False,
        'permissions': {'deny': deny},
    }), encoding='utf-8')
    return {**install, 'action': action, 'kind': kind, 'cwd': str(work), 'timeout': timeout,
            'session_key': 'modeldesk-agy-' + identity, 'state_dir': str(temp / 'sessions'),
            'native_log': str(temp / 'native.log'), 'profile': str(profile)}


@contextmanager
def _temporary_profile(prefix, preserve=None):
    temp = Path(tempfile.mkdtemp(prefix=prefix)).resolve()
    try:
        yield temp
    finally:
        if preserve is not None and preserve():
            return
        # agy transcripts can exceed MAX_PATH even when the profile root fits.
        root = str(temp)
        if os.name == 'nt':
            root = '\\\\?\\UNC\\' + root[2:] if root.startswith('\\\\') else '\\\\?\\' + root
        shutil.rmtree(root)


def refresh_catalog():
    install = installation()
    with _temporary_profile('modeldesk-agy-catalog-') as temp:
        job = _job(temp, install, 'catalog', 'catalog', 45)
        job['cancel_file'] = str(temp / 'unused-cancel.flag')
        events = []
        code = _drive(job, temp, events.append)
    if any(event.get('code') == 'agy_auth_required' for event in events):
        registry.write_json(_catalog_file(), {'release': CLI_SHA512, 'status': 'agy_auth_required', 'models': []})
        raise endpoint_readiness.DiagnosticError('agy_auth_required', '请先登录 Antigravity CLI')
    models = _native_models(next((event['models'] for event in events if event.get('type') == 'catalog'), None))
    if code or not models or not any(event.get('state') == 'closed' for event in events):
        raise ValueError('Antigravity 原生模型目录或会话关闭未确认')
    registry.write_json(_catalog_file(), {'release': CLI_SHA512, 'status': 'ready', 'models': models})
    return {'models': models, 'status': 'ready'}


def _context_files(state, work):
    paths = state.get('readonly_files') or state.get('files') or []
    if not paths:
        return []
    root = Path(state['project']).resolve(strict=True)
    files = []
    for name in paths:
        original = Path(name)
        candidate = original if original.is_absolute() else root / original
        source = candidate.resolve(strict=True)
        if source != candidate or not source.is_relative_to(root) or not source.is_file():
            raise ValueError('Antigravity 只读上下文必须是项目内的普通文件')
        relative = source.relative_to(root)
        if (record_protection.is_record_path(source, root)
                or any(context_manager.is_sensitive_path(part)
                       or context_manager.is_excluded_dir(part)
                       or part.casefold() in {'.agents', '.gemini', 'agents.md'} for part in relative.parts)):
            raise ValueError('Antigravity 只读上下文包含受保护文件')
        target = work / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        files.append(os.path.normcase(str(target.resolve())))
    return files


def _edit_workspace(run, state):
    plan = state.get('workspace')
    validate_workspace(plan)
    if plan.get('created') is not True:
        raise ValueError('Antigravity 编辑工作区尚未由控制器建立')
    original, work = task_workspace.native_roots(run, state)
    if work.is_relative_to(original):
        raise ValueError('Antigravity 编辑工作区必须在原项目之外')
    # Workspace hook/MCP declarations can execute before the tool guard.
    for name in ('.agents', '.gemini', '.antigravity', '.mcp.json'):
        entry = work / name
        try:
            info = entry.lstat()
        except FileNotFoundError:
            continue
        if (name != '.agents' or not stat.S_ISDIR(info.st_mode)
                or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise ValueError('Antigravity 工作区包含未受控的原生配置：' + name)
        for config in ('hooks.json', 'mcp_config.json', 'plugins'):
            if os.path.lexists(entry / config):
                raise ValueError('Antigravity 工作区包含未受控的原生配置：.agents/' + config)
    contract = endpoint_access.task_policy(state)
    if contract is None:
        raise ValueError('Antigravity 编辑任务缺少写入范围快照')
    writable = task_workspace.execution_files(state) if contract['write_scope'] == 'declared_files' else None
    if writable is not None and not writable:
        raise ValueError('Antigravity 限定文件的编辑任务缺少可写文件')
    record_protection.validate_files(writable, work)
    return work, {
        'record_project': str(original),
        'deny_paths': contract.get('deny_paths', []),
        'readonly': task_workspace.execution_files(state, 'readonly_files'),
        'writable': writable,
    }


def _configure_guard(profile):
    config = profile / 'config'
    config.mkdir()
    guard = config / GUARD
    shutil.copyfile(RUNTIME / GUARD, guard)
    # Only pass an ASCII representation of the absolute path to the native
    # shell. Paths can include shell expansion characters on Windows.
    encoded = b64encode(str(guard).encode('utf-8')).decode('ascii')
    command = f'node -e "require(Buffer.from(\'{encoded}\', \'base64\').toString()).runHook(process.argv[1])"'
    hooks = {'modeldesk-protection': {
        'PreToolUse': [{'matcher': '*', 'hooks': [{'command': command + ' tool'}]}],
        'PreInvocation': [{'command': command + ' pre'}],
        'PostInvocation': [{'command': command + ' post'}],
    }}
    (config / 'hooks.json').write_text(json.dumps(hooks), encoding='utf-8')
    return hashlib.sha256(guard.read_bytes()).hexdigest()


def _recovery_path(path, directory=False):
    info = path.lstat()
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    if (not expected(info.st_mode) or
            getattr(info, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0)):
        raise ValueError('Antigravity 恢复只能使用原专用目录中的普通文件')
    return path


def _parse_aware_timestamp(value):
    if not isinstance(value, str) or not value or value != value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            return None
        stamp = parsed.timestamp()
    except (ValueError, OverflowError, OSError):
        return None
    return stamp if math.isfinite(stamp) and stamp > 0 else None


def _trusted_end_timestamp(state):
    ended = _parse_aware_timestamp(state.get('ended_at'))
    if ended is None:
        return None
    for field in ('created_at', 'started_at'):
        raw = state.get(field)
        if raw is not None:
            earlier = _parse_aware_timestamp(raw)
            if earlier is None or ended < earlier:
                return None
    return ended


def _pid_absent_or_reused(psutil, pid, ended_ts):
    """Prove a recorded PID either exited or was reassigned after task end."""
    try:
        process = psutil.Process(pid)
    except psutil.ZombieProcess:
        return False
    except psutil.NoSuchProcess:
        return True
    except (psutil.Error, OSError):
        return False
    if ended_ts is None:
        return False
    try:
        created = process.create_time()
    except psutil.ZombieProcess:
        return False
    except psutil.NoSuchProcess:
        return True
    except (psutil.Error, OSError, AttributeError, TypeError, ValueError):
        return False
    if type(created) not in (int, float) or not math.isfinite(created) or created <= 0:
        return False
    return created > ended_ts + PID_REUSE_CLOCK_TOLERANCE_SECONDS


def _finalize_job(run, state, recovery_dir):
    """Bind the original, isolated job, ACP store and recorded native process."""
    import psutil

    temp_root = Path(tempfile.gettempdir()).resolve(strict=True)
    profile_root = Path(recovery_dir)
    if profile_root.parent != temp_root or not profile_root.name.startswith('modeldesk-agy-task-'):
        raise ValueError('Antigravity 恢复目录必须是本机临时目录中的原任务专用目录')
    _recovery_path(profile_root, directory=True)
    saved = registry.read_json(_recovery_path(profile_root / 'antigravity-job.json'))
    key = 'modeldesk-agy-' + state['id']
    profile = _recovery_path(profile_root / 'gemini', directory=True)
    store = _recovery_path(profile_root / 'sessions', directory=True)
    sessions = _recovery_path(store / 'sessions', directory=True)
    record = registry.read_json(_recovery_path(sessions / (key + '.json')))
    kind = state['kind']
    work = (task_workspace.native_roots(run, state)[1] if kind == 'edit'
            else _recovery_path(profile_root / 'work', directory=True))
    install = installation()
    log = _recovery_path(profile_root / 'native.log')
    session_id = state['antigravity'].get('session_id')
    argv = [install['executable'], 'acp', '--disable-telemetry', '--sandbox', '--log-file', str(log),
            '--gemini-dir', str(profile), '--app-data-dir', 'antigravity-cli']
    if (saved.get('action') != 'task' or saved.get('kind') != kind or saved.get('session_key') != key
            or saved.get('cwd') != str(work) or saved.get('profile') != str(profile)
            or saved.get('state_dir') != str(store) or saved.get('attempt_file') != str(run / ATTEMPT)
            or saved.get('executable') != install['executable'] or record.get('acpx_record_id') != key
            or record.get('cwd') != str(work) or record.get('agent_argv') != argv
            or not isinstance(session_id, str) or not session_id
            or (record.get('agent_session_id') or record.get('acp_session_id')) != session_id):
        raise ValueError('Antigravity 原任务、专用目录与 ACP 会话身份不一致')
    _recovery_path(run / ATTEMPT)
    with _recovery_path(run / EVENTS).open(encoding='utf-8') as stream:
        events = [json.loads(line) for line in stream if line.strip()]
    event_sessions = {event.get('id') for event in events if event.get('type') == 'session'}
    native_pids = {event.get('pid') for event in events if event.get('type') == 'process'}
    launcher = state.get('launcher_pid')
    if (event_sessions != {session_id} or not native_pids or type(launcher) is not int or launcher <= 0
            or any(type(pid) is not int or pid <= 0 for pid in native_pids)
            or (not record.get('closed') and record.get('pid') not in native_pids)):
        raise ValueError('Antigravity 原会话的进程证据不完整')
    ended_ts = _trusted_end_timestamp(state)
    for pid in sorted(native_pids | {launcher}):
        if not _pid_absent_or_reused(psutil, pid, ended_ts):
            raise ValueError('Antigravity 原会话仍可能存活；等待原进程完成收尾')
    return {**install, 'action': 'finalize', 'kind': kind, 'cwd': str(work), 'timeout': 30,
            'session_key': key, 'expected_session_id': session_id, 'state_dir': str(store),
            'native_log': str(log), 'profile': str(profile)}


def finalize_session(task_id, project, recovery_dir):
    """Prove closure of one failed session without sending any new prompt."""
    project = project_scope.normalize_project(project)
    run = registry.task_dir(task_id, project)
    if run.resolve() != Path(project) / '.model-desk/runs' / task_id:
        raise ValueError('Antigravity 任务记录不属于声明的项目')
    with registry.file_lock(run / 'finalize.lock'):
        state = registry.read_task(run)
        native = state.get('antigravity') or {}
        if (state.get('id') != task_id or state.get('project') != project or state.get('kind') not in ('chat', 'edit')
                or state.get('engine') != 'antigravity' or state.get('status') not in ('failed', 'cancelled')
                or native.get('prompt_attempted') is not True or native.get('cleanup') != 'unknown'):
            raise ValueError('只核对项目内已结束且原生会话关闭未知的 Antigravity 任务')
        job = _finalize_job(run, state, recovery_dir)
        events = []
        with _temporary_profile('modeldesk-agy-finalize-') as temp:
            code = _drive(job, temp, events.append)
        receipt = {'type': 'finalize', 'session_key': job['session_key'],
                   'session_id': job['expected_session_id'], 'state': 'closed'}
        if (code != 0 or events.count(receipt) != 1
                or any(event.get('type') in ('prompt_attempted', 'error') for event in events)):
            raise ValueError('Antigravity 没有返回原会话的有效关闭回执；继续保留资源')
        evidence = {'source': 'acpx_backend_session_close', 'at': registry.now()}
        registry.patch_task(run, antigravity={**native, 'cleanup': 'closed', 'cleanup_recovery': evidence})
    return {'task_id': task_id, 'cleanup': 'closed', 'model_called': False}


def run_task(run, state, model):
    return _run_task(Path(run), state, model)


def _run_task(run, state, model):
    import panel_server
    tracker = execution_result.Tracker('antigravity')
    requested_thought = THOUGHT_DEFAULT
    native = {
        'prompt_attempted': False,
        'outcome_unknown': False,
        'cleanup': 'not_created',
        'thought_level': {
            'requested': THOUGHT_DEFAULT,
            'applied': None,
            'verified': False,
            'model': (model or {}).get('model'),
            'source': 'pending',
            'available_levels': [],
        },
    }
    output = []
    result = {}
    terminal = 'failed'
    task_kind = state.get('kind', 'chat')
    work = None

    def on_event(event):
        nonlocal result
        kind = event.get('type')
        if kind == 'output' and isinstance(event.get('text'), str):
            output.append(event['text'])
            event = {'type': 'output'}
        elif kind == 'session':
            native['session_id'] = event.get('id')
            registry.patch_task(run, antigravity_session_id=event.get('id'))
        elif kind == 'thought_level':
            receipt = {
                'requested': requested_thought,
                'applied': event.get('applied') if isinstance(event.get('applied'), str) and event.get('applied') else None,
                'verified': bool(event.get('verified')),
                'model': event.get('model') if isinstance(event.get('model'), str) and event.get('model') else model.get('model'),
                'source': event.get('source') if isinstance(event.get('source'), str) and event.get('source') else 'unknown',
                'available_levels': [
                    val for val in (event.get('available_levels') or [])
                    if isinstance(val, str) and '..' not in val and THOUGHT_PATTERN.fullmatch(val)
                ],
            }
            native['thought_level'] = receipt
            registry.patch_task(run, antigravity_thought_level=requested_thought,
                                antigravity_thought_receipt=dict(receipt),
                                antigravity=dict(native))
        elif kind == 'prompt_attempted':
            native.update(prompt_attempted=True, outcome_unknown=True)
            tracker.mark('execute', 'running', '向当前 ACP 会话发送任务')
            registry.patch_task(run, phase='Antigravity 执行中', antigravity=dict(native),
                                execution_evidence=tracker.snapshot())
        elif kind in ('result', 'error'):
            result = event
        elif kind == 'protection':
            native['protection_verified'] = (
                event.get('source') == record_protection.SOURCE and event.get('scope') == 'global'
                and bool(native.get('session_id')) and event.get('session_id') == native['session_id']
                and event.get('revision') == job['revision']
                and event.get('paired_invocations') is True)
        elif kind == 'cleanup':
            native['cleanup'] = event.get('state', 'unknown')
        with (run / EVENTS).open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(event, ensure_ascii=False) + '\n')

    try:
        if (run / 'cancelled.flag').exists():
            terminal = 'cancelled'
        else:
            if (state.get('engine') not in (None, 'antigravity')
                    or model.get('provider') not in (None, 'antigravity')
                    or (state.get('model') and model.get('model') != state.get('model'))
                    or (state.get('model_id') and model.get('id') and model.get('id') != state.get('model_id'))):
                raise ValueError('Antigravity 任务与原生模型身份不匹配')
            requested_thought = task_thought_level(state)
            native['thought_level'] = {
                'requested': requested_thought,
                'applied': None,
                'verified': False,
                'model': model.get('model'),
                'source': 'pending',
                'available_levels': [],
            }
            settings = workflow_settings.snapshot()
            panel_server.scope_gate(model, settings, task_id=state['id'], engine='antigravity')
            validate_task(state, settings)
            work, edit_policy = _edit_workspace(run, state) if task_kind == 'edit' else (None, {})
            ready = availability()
            if not ready['ready']:
                raise ValueError(ready['message'])
            install = installation()
            with _temporary_profile(
                    'modeldesk-agy-task-',
                    preserve=lambda: (native.get('cleanup') == 'unknown'
                                      and native.get('prompt_attempted') is True)) as temp:
                job = _job(temp, install, 'task', state['id'], state['timeout'], kind=task_kind, work=work)
                job.update(edit_policy)
                job['files'] = _context_files(state, Path(job['cwd'])) if task_kind == 'chat' else []
                job['revision'] = _configure_guard(Path(job['profile']))
                job.update(model=model['model'], thought_level=requested_thought,
                           cancel_file=str(run / 'cancelled.flag'),
                           prompt_file=str(run / 'prompt.txt'), attempt_file=str(run / ATTEMPT),
                           guard_evidence=str(temp / 'guard-events.jsonl'))
                tracker.mark('prepare', 'completed', '已准备隔离目录与原生保护')
                native['cleanup'] = 'unknown'
                registry.patch_task(run, antigravity_thought_level=requested_thought,
                                    antigravity_thought_receipt=dict(native['thought_level']),
                                    antigravity=dict(native), execution_evidence=tracker.snapshot())
                code = _drive(job, temp, on_event)
                native['prompt_attempted'] |= (run / ATTEMPT).exists()
                if native.get('cleanup') == 'unknown' and native['prompt_attempted']:
                    native['recovery_dir'] = str(temp)
                    registry.patch_task(run, antigravity=dict(native))
            native['prompt_attempted'] |= (run / ATTEMPT).exists()
            native['outcome_unknown'] = bool(native['prompt_attempted'] and result.get('outcome_unknown', True))
            thought_receipt = native.get('thought_level') or {}
            thought_ok = (
                requested_thought == THOUGHT_DEFAULT
                or (
                    thought_receipt.get('verified') is True
                    and thought_receipt.get('applied') == requested_thought
                    and thought_receipt.get('model') == model['model']
                    and thought_receipt.get('source') == 'acp_set_config_option'
                )
            )
            if result.get('status') == 'cancelled':
                terminal = 'cancelled'
                native['outcome_unknown'] = native['prompt_attempted']
            elif (code == 0 and result.get('status') == 'completed' and native['cleanup'] == 'closed'
                  and native.get('protection_verified') is True and thought_ok):
                terminal = 'completed'
            elif code == 0 and result.get('status') == 'completed' and not thought_ok:
                result = {'reason': 'thought_level_unverified'}
    except (OSError, ValueError, RuntimeError) as error:
        result = {'reason': str(error)}
        native['prompt_attempted'] |= (run / ATTEMPT).exists()
        native['outcome_unknown'] = native['prompt_attempted']
    if (run / 'cancelled.flag').exists():
        terminal = 'cancelled'
        native['outcome_unknown'] = native['prompt_attempted']

    if terminal == 'completed':
        tracker.mark('execute', 'completed', 'Antigravity 任务完成')
    elif terminal == 'cancelled':
        tracker.mark('execute', 'cancelled', '取消已记录，原请求结果未知' if native['outcome_unknown']
                     else '发送前已取消')
    else:
        issue = ('TOOL_PERMISSION_DENIED' if result.get('reason') == 'tool_denied'
                 else 'OUTCOME_UNKNOWN' if native['outcome_unknown'] else 'STARTUP_FAILED')
        tracker.fail('execute', issue,
                     'Antigravity 未取得可验收的结果', source='adapter')
    tracker.mark('session_close', 'completed' if native['cleanup'] == 'closed' else
                 'not_applicable' if native['cleanup'] == 'not_created' else 'failed',
                 'Antigravity 专用会话收尾')
    changed = []
    if work is not None and native['prompt_attempted']:
        try:
            status = task_workspace._git(work, 'status', '--porcelain', '-z', '--no-renames', '--untracked-files=all')
            changed = [row[3:] for row in status.stdout.split('\0') if row] if not status.returncode else None
        except (OSError, subprocess.TimeoutExpired):
            changed = None
    answer = context_manager._redact(''.join(output))
    try:
        if answer:
            (run / 'answer.txt').write_text(answer, encoding='utf-8')
    except OSError:
        tracker.fail('record', 'RECORD_WRITE_FAILED', '答复文件未能写入', source='persistence', category='recording')
    phase = {'completed': '执行完成', 'cancelled': '已取消', 'failed': 'Antigravity 执行失败'}[terminal]
    raw_error = result.get('reason') or result.get('code') or ''
    error_text = f'{REASON_MESSAGES[raw_error]}（{raw_error}）' if raw_error in REASON_MESSAGES else raw_error
    registry.patch_task(run, status=terminal, phase=phase, ended_at=registry.now(), changed_files=changed,
                        antigravity=native, answer=answer, exit_code=0 if terminal == 'completed' else 1,
                        antigravity_tool_mode='workspace-acp-v1' if task_kind == 'edit' else 'readonly-acp-v1',
                        antigravity_thought_level=requested_thought,
                        antigravity_thought_receipt=dict(native.get('thought_level') or {}),
                        summary='Antigravity 原生账户费用未知',
                        error=error_text,
                        execution_evidence=tracker.snapshot())
    try:
        delegation_policy.record_executor(run, {'completed': terminal == 'completed', 'changed_files': changed})
    except (OSError, ValueError, RuntimeError):
        tracker.fail('record', 'REVIEW_RECORD_FAILED', '执行报告未能写入验收记录', source='persistence')
        registry.patch_task(run, review_error='Antigravity 执行报告未能写入验收记录', execution_evidence=tracker.snapshot())
    return 0 if terminal == 'completed' else 1


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--run-id', required=True)
    parser.add_argument('--finalize-session', action='store_true')
    parser.add_argument('--project')
    parser.add_argument('--recovery-dir')
    args = parser.parse_args()
    if args.finalize_session:
        if not args.project or not args.recovery_dir or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', args.run_id):
            parser.error('核对原会话需要有效的任务 ID、项目绝对目录和原任务专用临时目录')
        print(json.dumps(finalize_session(args.run_id, args.project, args.recovery_dir), ensure_ascii=True))
        return 0
    if args.project or args.recovery_dir:
        parser.error('--project 和 --recovery-dir 只用于 --finalize-session')
    run = registry.task_dir(args.run_id)
    state = registry.read_task(run)
    return run_task(run, state, registry.get_model(state['model_id']))


if __name__ == '__main__':
    raise SystemExit(main())
