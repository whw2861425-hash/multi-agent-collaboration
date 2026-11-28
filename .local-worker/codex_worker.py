"""Run one account-backed Codex CLI turn under a frozen project policy."""
import argparse
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import queue
import re
import subprocess
import threading
import time

import codex_usage
from codex_usage import cli_environment
import context_manager
import endpoint_access
import endpoint_readiness
import execution_result
import model_registry as registry
import process_identity
import task_timing
import task_workspace


NAME = 'Codex'
MODE = 'codex-mxc-v1'
PROFILE = 'model_desk_executor'
VERSIONS = {'0.171.0-alpha.13.2'}
WINDOW_FLAGS = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
LIMITS = ('enforce_paid_budget', 'enforce_model_call_limit')


def model_row_id(slug):
    if (not isinstance(slug, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,69}', slug)
            or '..' in slug or slug.casefold() == 'auto'):
        raise ValueError('请输入 Codex 账户中可用的明确模型 ID')
    return 'codex-' + slug


def _metadata(executable, args):
    return subprocess.run([executable, *args], stdin=subprocess.DEVNULL, capture_output=True,
                          encoding='utf-8', errors='replace', env=cli_environment(),
                          timeout=5, creationflags=WINDOW_FLAGS)


def _identity():
    if os.name != 'nt':
        raise endpoint_readiness.DiagnosticError('version_unsupported', 'Codex 执行端当前仅支持 Windows MXC')
    try:
        exe = Path(codex_usage.find_codex()).resolve(strict=True)
        stat = exe.stat()
    except (OSError, codex_usage.UsageError):
        raise endpoint_readiness.DiagnosticError('codex_cli_missing', '未找到 Codex CLI') from None
    return str(exe), stat.st_size, stat.st_mtime_ns


@lru_cache(maxsize=8)
def _probe(executable, size, mtime_ns, time_bucket):
    version = _metadata(executable, ['--version'])
    match = re.fullmatch(r'codex-cli (\S+)', version.stdout.strip())
    if version.returncode or not match or match[1] not in VERSIONS:
        raise endpoint_readiness.DiagnosticError('version_unsupported', 'Codex CLI 版本尚未适配')
    login = _metadata(executable, ['login', 'status'])
    lines = (login.stdout + '\n' + login.stderr).splitlines()
    if login.returncode or not any(line.strip() == 'Logged in using ChatGPT' for line in lines):
        raise endpoint_readiness.DiagnosticError('codex_login_required', '需要本机 Codex 的 ChatGPT 登录')
    return match[1]


def installation(*, fresh=False):
    executable, size, mtime_ns = _identity()
    probe = _probe.__wrapped__ if fresh else _probe
    version = probe(executable, size, mtime_ns, int(time.monotonic() // 30))
    return {'executable': executable, 'size': size, 'mtime_ns': mtime_ns, 'version': version}


def availability():
    try:
        info = installation()
        if not _check_mxc(info['executable'], info['mtime_ns'], int(time.monotonic() // 30)):
            raise endpoint_readiness.DiagnosticError('codex_sandbox_unavailable', 'Codex MXC 沙箱未就绪')
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        evidence = endpoint_readiness.runtime(getattr(exc, 'code', 'runtime_unknown'))
        return {'ready': False, 'engine': 'codex', 'name': NAME, 'message': evidence['detail'], 'readiness': evidence}
    return {'ready': True, 'engine': 'codex', 'name': NAME, 'version': info['version'], 'access_mode': 'project',
            'message': 'Codex CLI、ChatGPT 登录与本机 MXC 沙箱探针通过',
            'readiness': endpoint_readiness.runtime('runtime_ready'),
            'capabilities': {'sandbox': 'mxc', 'session_reuse': False, 'billing': 'native-unknown'}}


def authorize(settings):
    if settings.get('paid_allowed') is not True:
        raise ValueError('Codex 使用 ChatGPT 原生额度，需要已有的非本地执行授权')
    if any(settings.get(key) is not False for key in LIMITS):
        raise ValueError('Codex 原生额度及底层调用次数不可逐请求计量，无法执行当前硬上限')


def validate_task(body, settings):
    authorize(settings)
    project = body.get('project')
    if not isinstance(project, str) or not Path(project).is_absolute() or not Path(project).is_dir():
        raise ValueError('Codex 任务必须绑定已存在的项目绝对目录')
    if body.get('test_command') and body.get('kind') == 'chat':
        raise ValueError('Codex 只读任务不能执行指定自测')
    if body.get('continue_task') or body.get('reuse_session') or body.get('request_output_tokens'):
        raise ValueError('Codex 只创建独立会话，暂不支持原会话复用或单请求输出硬上限')


def _literal_relative(root, name, protected):
    target = (root / name).resolve()
    if not target.is_relative_to(root) or target == root:
        raise ValueError('Codex 文件范围越出任务工作目录')
    if any(part.casefold() in {'.model-desk', '.git', '.codex', '.agents', '.env'} or part.casefold().startswith('.env.')
           for part in target.relative_to(root).parts) or any(target.is_relative_to(path) for path in protected):
        raise ValueError('Codex 文件范围触及工作台记录、配置或认证保护路径')
    relative = target.relative_to(root).as_posix()
    if any(char in relative for char in '*?[]:'):
        raise ValueError('Codex 文件范围需要明确的字面文件路径')
    return relative


def _toml_table(values):
    return '{' + ','.join(json.dumps(key, ensure_ascii=False) + '=' +
                          (_toml_table(value) if isinstance(value, dict) else json.dumps(value, ensure_ascii=False))
                          for key, value in values.items()) + '}'


def profile_options(state, record, root, files, readonly):
    policy = endpoint_access.task_policy(state)
    if not policy or policy['schema'] != 3:
        raise ValueError('Codex 任务缺少有效的写入权限快照')
    scope = policy['write_scope']
    protected = [Path(path).resolve() for path in policy['deny_paths']]
    writable_files = [_literal_relative(root, name, protected) for name in files]
    readonly_files = [_literal_relative(root, name, protected) for name in readonly]
    rules = {'.': 'write' if scope == 'workspace' else 'read'}
    if scope == 'declared_files':
        readonly_keys = {os.path.normcase(name) for name in readonly_files}
        declared = {name: 'write' for name in writable_files if os.path.normcase(name) not in readonly_keys}
        for name in declared:
            if not (root / name).is_file():
                raise ValueError('Codex MXC 的逐文件写入需要已有文件：' + name)
        rules.update(declared)
    rules.update(dict.fromkeys(readonly_files, 'read'))
    rules.update(dict.fromkeys(('.model-desk', '.git', '.codex', '.agents', '.env', '.env.*',
                                '**/.model-desk', '**/.git', '**/.codex', '**/.agents', '**/.env', '**/.env.*'), 'deny'))
    if record != root:
        protected.append(record)
    filesystem = {':minimal': 'read', ':workspace_roots': rules, 'glob_scan_max_depth': 5,
                  **dict.fromkeys(map(str, protected), 'deny')}
    return ['-c', 'windows.sandbox="mxc"', '-c', f'permissions.{PROFILE}.filesystem={_toml_table(filesystem)}',
            '-c', f'permissions.{PROFILE}.network.enabled=false']


@lru_cache(maxsize=8)
def _check_mxc(executable, mtime_ns, time_bucket):
    root = Path(__file__).resolve().parent
    contract = endpoint_access.policy_for_dispatch('chat')
    options = profile_options({'kind': 'chat', 'task_policy': contract}, root, root, [], [])
    try:
        sandbox_preflight({'executable': executable}, root, options)
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    return True


def sandbox_preflight(info, root, options):
    probe = subprocess.run([info['executable'], *options, 'sandbox', '--include-managed-config',
                            '--permission-profile', PROFILE, '-C', str(root), '--',
                            'cmd.exe', '/d', '/c', 'echo', 'MODEL_DESK_MXC_OK'],
                           cwd=root, env=cli_environment(), stdin=subprocess.DEVNULL,
                           capture_output=True, encoding='utf-8', errors='replace',
                           timeout=20, creationflags=WINDOW_FLAGS)
    if probe.returncode or probe.stdout.strip() != 'MODEL_DESK_MXC_OK':
        raise endpoint_readiness.DiagnosticError('codex_sandbox_unavailable', 'Codex MXC 沙箱未通过启动核对，未发送任务提示词')


def command(info, record, root, model, options):
    config = ['approval_policy="never"', f'default_permissions="{PROFILE}"',
              'forced_login_method="chatgpt"', 'model_provider="openai"',
              'model_reasoning_effort="medium"', 'service_tier="default"',
              'web_search="disabled"', 'shell_environment_policy.inherit="core"',
              'shell_environment_policy.ignore_default_excludes=false', 'allow_login_shell=false',
              'project_doc_max_bytes=0', 'skills.bundled.enabled=false', 'skills.include_instructions=false',
              *(f'features.{name}=false' for name in ('hooks', 'plugins', 'apps', 'multi_agent',
                                                        'multi_agent_v2', 'skill_mcp_dependency_install')),
              *(f'projects.{json.dumps(str(path), ensure_ascii=False)}.trust_level="untrusted"'
                for path in dict.fromkeys((record, root)))]
    args = [info['executable'], 'exec', '--ignore-user-config', '--strict-config', '--ephemeral',
            '--skip-git-repo-check', '--json', '--color', 'never', '-C', str(root), '--model', model, *options]
    for value in config:
        args.extend(('-c', value))
    return [*args, '-']


class Interrupted(Exception):
    pass


class Turn:
    def __init__(self, args, root):
        self.process = subprocess.Popen(args, cwd=root, env=cli_environment(), stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                        creationflags=WINDOW_FLAGS)
        self.events = queue.SimpleQueue()
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.writer = None
        self.stream_ended = False
        self.reader.start()

    def send(self, prompt):
        self.writer = threading.Thread(target=self._write, args=(prompt,), daemon=True)
        self.writer.start()

    def _read(self):
        try:
            for line in self.process.stdout:
                try:
                    event = json.loads(line)
                except (ValueError, UnicodeError):
                    continue
                if isinstance(event, dict):
                    self.events.put(event)
        finally:
            self.events.put(None)

    def _write(self, prompt):
        try:
            with self.process.stdin as stream:
                stream.write(prompt.encode('utf-8'))
        except OSError:
            pass  # The process / terminal event determines whether the turn ended.

    def receive(self, cancel, deadline):
        while True:
            if cancel() or task_timing.expired(deadline):
                raise Interrupted
            try:
                event = self.events.get(timeout=0.2)
            except queue.Empty:
                continue
            if event is None:
                self.stream_ended = True
                return
            yield event

    def close(self, *, terminal):
        if terminal or self.stream_ended:
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                pass
        # Only stop the tree of the CLI process we created for this task.
        if self.process.poll() is None:
            result = subprocess.run(['taskkill.exe', '/PID', str(self.process.pid), '/T', '/F'],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    timeout=8, creationflags=WINDOW_FLAGS)
            if result.returncode and self.process.poll() is None:
                return False
        self.process.wait(timeout=5)
        self.reader.join(timeout=2)
        if self.writer is not None:
            self.writer.join(timeout=2)
        else:
            self.process.stdin.close()
        closed = not self.reader.is_alive() and (self.writer is None or not self.writer.is_alive())
        if closed:
            self.process.stdout.close()
        return closed


def recovery_guard(state):
    native = state.get('codex') or {}
    if native.get('prompt_attempted') is not False or native.get('cleanup') not in {'closed', 'not_created'}:
        raise ValueError('Codex 原请求或进程收尾未核实，不能重发；请主脑核对原任务')


def _digest(path):
    if not path.is_file():
        return None
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def _prompt(run, state, files, readonly):
    base = (run / 'prompt.txt').read_text(encoding='utf-8')
    scope = (endpoint_access.scope_prompt(state, files, readonly) if state['kind'] == 'edit' else
             '只读咨询。终端仅可查询项目资料，不得改变文件、运行会写入的测试或启动后台任务。')
    sections = [
        context_manager.execution_constraints(), context_manager.RECORD_PROTECTION_NOTE, scope,
        '遵守当前项目适用的 AGENTS.md。协作派发与验收由原主控负责。'
    ]
    if state.get('test_command'):
        sections.append('请在任务工作目录使用原生终端执行这条指定自测：\n' + state['test_command'])
    return context_manager.verify_prompt(context_manager.compose_prompt(base, sections), base)


def run_task(run, state, model):
    import delegation_policy
    import panel_server
    import workflow_settings

    run = Path(run)
    cancel = (run / 'cancelled.flag').exists
    tracker = execution_result.Tracker('codex')
    native = {'prompt_attempted': False, 'cleanup': 'not_created', 'outcome_unknown': False}
    status, error, answer, terminal, turn = 'failed', None, '', None, None
    changed, hashes, before, test_events, calls = [], {}, {}, [], []
    test_result, session, usage = None, None, None
    turn_started = False
    deadline = task_timing.deadline(state.get('timeout'))
    tracker.mark('prepare', 'running')
    try:
        if (state.get('engine') != 'codex' or model.get('provider') != 'codex' or
                model.get('model') != state.get('model') or model_row_id(model.get('model')) != state.get('model_id')):
            raise ValueError('Codex 任务与原生模型身份不匹配')
        if state.get('codex') is not None:
            recovery_guard(state)
        settings = workflow_settings.snapshot()
        panel_server.scope_gate(model, settings, task_id=state['id'], engine='codex')
        validate_task(state, settings)
        if (state.get('source') == 'brain' or state.get('route', {}).get('mode') == 'auto') and not settings.get('enabled'):
            raise ValueError('协作总开关已关闭，排队 Codex 任务未启动')
        record, root = task_workspace.native_roots(run, state)
        files = task_workspace.execution_files(state)
        readonly = task_workspace.execution_files(state, 'readonly_files')
        info = installation(fresh=True)
        if info != state.get('codex_installation') or state.get('codex_tool_mode') != MODE:
            raise ValueError('Codex 安装身份或保护版本已变化，请核对后新建任务')
        options = profile_options(state, record, root, files, readonly)
        protected = [Path(path).resolve() for path in state['task_policy']['deny_paths']]
        if cancel() or task_timing.expired(deadline):
            raise Interrupted
        sandbox_preflight(info, root, options)
        if state['kind'] == 'edit':
            before = {name: _digest(root / _literal_relative(root, name, protected)) for name in files}
        prompt = _prompt(run, state, files, readonly)
        # Persist the send fence before starting the CLI. A crash after this
        # write must never be mistaken for permission to replay the prompt.
        latest = workflow_settings.snapshot()
        panel_server.scope_gate(model, latest, task_id=state['id'], engine='codex')
        authorize(latest)
        if (state.get('source') == 'brain' or state.get('route', {}).get('mode') == 'auto') and not latest.get('enabled'):
            raise ValueError('协作总开关已关闭，排队 Codex 任务未启动')
        if cancel() or task_timing.expired(deadline):
            raise Interrupted
        tracker.mark('prepare', 'completed')
        tracker.mark('execute', 'running')
        native.update(prompt_attempted=True, cleanup='pending', outcome_unknown=True)
        registry.patch_task(run, status='running', phase='Codex 正在执行', worker_pid=os.getpid(),
                            started_at=registry.now(), codex=dict(native), executor_version=info['version'],
                            sandbox_preflight_passed=True,
                            model_calls=None, cost_cny=None, cost_settled_cny=None,
                            billing_source='codex-native-account', execution_evidence=tracker.snapshot())
        try:
            turn = Turn(command(info, record, root, model['model'], options), root)
        except OSError:
            native.update(prompt_attempted=False, cleanup='not_created', outcome_unknown=False)
            raise ValueError('无法启动 Codex CLI，未发送提示词') from None
        registry.patch_task(run, child_pid=turn.process.pid, child_process_identity=process_identity.capture(turn.process.pid))
        if cancel() or task_timing.expired(deadline):
            native.update(prompt_attempted=False, outcome_unknown=False)
            raise Interrupted
        turn.send(prompt)
        for event in turn.receive(cancel, deadline):
            kind = event.get('type')
            if kind == 'thread.started':
                thread = event.get('thread_id')
                if session or not isinstance(thread, str) or not re.fullmatch(r'[0-9a-fA-F-]{36}', thread):
                    raise ValueError('Codex 返回无效或重复的会话身份')
                session = thread
            elif kind == 'turn.started':
                if not session or turn_started:
                    raise ValueError('Codex 返回不匹配的任务轮次')
                turn_started = True
            elif kind == 'item.completed' and turn_started and terminal is None and isinstance(event.get('item'), dict):
                item = event['item']
                if item.get('type') == 'agent_message' and isinstance(item.get('text'), str):
                    answer = context_manager._redact(item['text'])
                elif item.get('type') == 'command_execution':
                    raw = item.get('command')
                    code = item.get('exit_code')
                    calls.append({'title': 'Codex 终端', 'status': 'completed' if code == 0 else 'failed'})
                    if isinstance(raw, str) and raw == state.get('test_command') and type(code) is int:
                        test_events.append({'command_hash': hashlib.sha256(raw.encode()).hexdigest(),
                                            'exit_code': code, 'ok': code == 0, 'tool': 'PowerShell',
                                            'event': 'PostToolUse' if code == 0 else 'PostToolUseFailure'})
            elif kind in {'turn.completed', 'turn.failed'}:
                if terminal is not None:
                    native['outcome_unknown'] = True
                    raise ValueError('Codex 返回多个终态，无法确认原任务结果')
                terminal = kind
                data = event.get('usage')
                if isinstance(data, dict):
                    usage = {key: data[key] for key in ('input_tokens', 'cached_input_tokens', 'output_tokens', 'reasoning_output_tokens')
                             if type(data.get(key)) is int and data[key] >= 0}
        if terminal is None:
            raise ValueError('Codex CLI 结束时未返回任务终态')
        native['outcome_unknown'] = False
        if terminal != 'turn.completed' or not turn_started or not answer.strip():
            raise ValueError('Codex 未返回完整的成功终态和答复')
        tracker.mark('execute', 'completed', source='adapter')
        status = 'completed'
        if state.get('test_command'):
            test_result, blocking = execution_result.native_selftest(state, test_events, 'codex-cli-events')
            if blocking:
                status, error = 'failed', 'Codex 指定自测未通过'
                tracker.fail('verify', 'TEST_FAILED', error, source='adapter_tool')
            elif not test_result['verified']:
                tracker.fail('verify', 'TEST_UNCONFIRMED', '没有匹配指定命令的 Codex 原生自测事件', source='adapter_tool')
            else:
                tracker.mark('verify', 'completed', source='adapter_tool')
    except (Interrupted, OSError, ValueError, subprocess.SubprocessError) as exc:
        error = (str(exc) if isinstance(exc, ValueError) else 'Codex 本地执行进程未完成')
        if isinstance(exc, Interrupted):
            error = '任务已取消' if cancel() else '任务达到设定时限'
        if cancel():
            status = 'cancelled'
        stage = 'execute' if native['prompt_attempted'] else 'prepare'
        code = ('OUTCOME_UNKNOWN' if native['outcome_unknown'] else 'NATIVE_EXECUTION_FAILED') if stage == 'execute' else 'PREPARATION_FAILED'
        tracker.fail(stage, code, error, source='adapter')
    finally:
        if turn is not None:
            try:
                closed = turn.close(terminal=terminal is not None)
            except (OSError, subprocess.SubprocessError):
                closed = False
            native['cleanup'] = 'closed' if closed else 'unknown'
            if closed:
                tracker.mark('session_close', 'completed', source='child_process')
                if status == 'completed' and turn.process.returncode != 0:
                    status, error = 'failed', 'Codex CLI 在报告任务终态后异常退出'
                    tracker.fail('execute', 'NATIVE_EXECUTION_FAILED', error, source='adapter')
            else:
                status = 'failed' if status == 'completed' else status
                tracker.fail('session_close', 'SESSION_CLOSE_UNCONFIRMED', 'Codex CLI 进程收尾未确认', source='child_process')
        elif native['cleanup'] == 'not_created':
            tracker.mark('session_close', 'not_applicable')
        try:
            for name, old in before.items():
                current = _digest(root / _literal_relative(root, name, protected))
                if old != current:
                    changed.append(name)
                    hashes[name] = current
            tracker.mark('artifacts', 'completed' if before else 'not_requested')
        except (OSError, ValueError):
            status, error = 'failed', error or 'Codex 交付文件状态待核对'
            tracker.fail('artifacts', 'ARTIFACT_SCAN_FAILED', 'Codex 交付文件状态待核对')
        if cancel():
            status = 'cancelled'
        if status == 'completed':
            try:
                registry.record_codex_verification(
                    model.get('id'), model.get('model'),
                    task_id=state.get('id'), executor_version=info.get('version', ''))
            except (OSError, ValueError):
                pass
        tracker.mark('record', 'completed')
        phase = {'completed': '执行结束，待独立验收', 'cancelled': '已停止执行', 'failed': 'Codex 执行失败'}[status]
        registry.patch_task(run, status=status, phase=phase, ended_at=registry.now(), error=error,
                            codex=dict(native), codex_session_id=session, answer=answer, usage=usage,
                            changed_files=changed, file_hashes=hashes, tool_calls=calls[-100:],
                            model_calls=None, cost_cny=None, cost_settled_cny=None, billing_source='codex-native-account',
                            test_result=test_result, summary=phase, exit_code=0 if status == 'completed' else 1,
                            execution_evidence=tracker.snapshot())
        try:
            delegation_policy.record_executor(run, {'completed': status == 'completed', 'test': test_result, 'changed_files': changed})
        except (OSError, ValueError):
            tracker.fail('record', 'REVIEW_RECORD_FAILED', 'Codex 执行报告未写入验收记录', source='persistence')
            registry.patch_task(run, review_error='Codex 执行报告未写入验收记录', execution_evidence=tracker.snapshot())
    return 0 if status == 'completed' else 1


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--run-id', required=True)
    args = parser.parse_args()
    run = registry.task_dir(args.run_id)
    with registry.file_lock(run / 'codex-attempt.lock'):
        state = registry.read_task(run)
        if state.get('status') != 'running' or state.get('engine') != 'codex':
            return 1
        native = state.get('codex')
        if not isinstance(native, dict) or native.get('prompt_attempted') is not False:
            return 1
        return run_task(run, state, registry.get_model(state['model_id']))


if __name__ == '__main__':
    raise SystemExit(main())
