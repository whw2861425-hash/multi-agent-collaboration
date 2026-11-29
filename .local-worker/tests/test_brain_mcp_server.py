"""Real JSON-RPC stdio MCP handshake tests plus a full mock protocol loop.

The MCP server runs in a separate process over real stdio.  In the loop test the
brain MCP talks real HTTP to the real panel Handler on an ephemeral loopback
port with a temporary project registry.  Only executor submission is mocked; no
provider, desktop message, account or native host is touched.
"""
import contextlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import io
import json
import os
from pathlib import Path
import queue
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
import brain_gateway
import brain_requests
import brain_mcp_server as brain
import delegation_policy as policy
import model_registry as registry
import panel_server as panel

SERVER = str(HERE / 'brain_mcp_server.py')


class CountingHandler(BaseHTTPRequestHandler):
    hits = []

    def log_message(self, *_):
        pass

    def do_GET(self):
        type(self).hits.append(('GET', self.path))
        self._json(503, {'error': 'not used by listing tests'})

    def do_POST(self):
        type(self).hits.append(('POST', self.path))
        self._json(503, {'error': 'not used by listing tests'})

    def _json(self, code, data):
        raw = json.dumps(data).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class StdioClient:
    """Minimal real JSON-RPC 2.0 client over the MCP process's stdio."""

    def __init__(self, args=(), timeout=15, *, cwd=None, env=None, registry_home=None, command=None):
        if command is None:
            command = [sys.executable, SERVER, *args]
            if registry_home is not None:
                # Test-only bootstrap redirects local switch reads into the same
                # temporary fixture as the mock broker, never the live settings.
                code=('import sys;from pathlib import Path;sys.path.insert(0,sys.argv[1]);'
                      'import model_registry as r;r.HERE=Path(sys.argv[2]);'
                      'r.REGISTRY=r.HERE/"models.json";r.RUNS=r.HERE/"runs";'
                      'import brain_mcp_server as b;b.main(sys.argv[3:])')
                command=[sys.executable,'-c',code,str(HERE),str(registry_home),*args]
        self.proc = subprocess.Popen(
            command, cwd=str(cwd or HERE), env=env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding='utf-8', errors='replace', bufsize=1)
        self.messages = queue.Queue()
        self.stderr = []
        self.timeout = timeout
        self.next_id = 1
        self.tool_responses = []
        threading.Thread(target=self._read_stdout, daemon=True).start()
        threading.Thread(target=self._read_stderr, daemon=True).start()

    def _read_stdout(self):
        try:
            for line in self.proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    self.messages.put(json.loads(line))
                except ValueError:
                    continue
        finally:
            self.messages.put(None)

    def _read_stderr(self):
        try:
            for line in self.proc.stderr:
                self.stderr.append(line.rstrip())
        except (OSError, ValueError):
            pass

    def send(self, message):
        self.proc.stdin.write(json.dumps(message, ensure_ascii=False) + '\n')
        self.proc.stdin.flush()

    def notify(self, method, params=None):
        message = {'jsonrpc': '2.0', 'method': method}
        if params is not None:
            message['params'] = params
        self.send(message)

    def request(self, method, params=None):
        request_id = self.next_id
        self.next_id += 1
        self.send({'jsonrpc': '2.0', 'id': request_id, 'method': method,
                   'params': params if params is not None else {}})
        while True:
            try:
                message = self.messages.get(timeout=self.timeout)
            except queue.Empty:
                raise AssertionError('MCP stdio timeout; stderr=%r' % self.stderr[-5:])
            if message is None:
                raise AssertionError('MCP server exited; stderr=%r' % self.stderr[-10:])
            if message.get('id') == request_id:
                return message

    def initialize(self):
        result = self.request('initialize', {
            'protocolVersion': '2024-11-05',
            'capabilities': {},
            'clientInfo': {'name': 'brain-stdio-test', 'version': '1'},
        })
        self.notify('notifications/initialized')
        return result

    def list_tools(self):
        return self.request('tools/list')['result']['tools']

    def call(self, name, arguments=None):
        response = self.request('tools/call', {'name': name, 'arguments': arguments or {}})
        if 'error' in response:
            raise AssertionError('JSON-RPC error: %r' % response['error'])
        result = response['result']
        # SDK input-schema validation can reject a call before our handler and
        # returns its own plain-text error. Our results always have public data.
        if 'structuredContent' in result or not result.get('isError'):
            visible_payload(result)
        self.tool_responses.append({'name': name, 'result': result})
        return result

    def close(self):
        try:
            self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=4)
        except subprocess.TimeoutExpired:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=4)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=4)
        for stream in (self.proc.stdout, self.proc.stderr):
            try:
                stream.close()
            except OSError:
                pass


def payload(result):
    return result.get('structuredContent') or {}


def text(result):
    return ' '.join(part.get('text', '') for part in result.get('content') or [])


def visible_payload(result):
    """Require complete JSON in the text path, not just structuredContent."""
    blocks = result.get('content') or []
    if len(blocks) != 2 or blocks[-1].get('type') != 'text':
        raise AssertionError('Expected summary plus public JSON text block')
    data = json.loads(blocks[-1]['text'])
    if data != payload(result):
        raise AssertionError('Model-visible text differs from structured content')
    return data


def assert_native_projection(case, responses):
    """Opt-in installed DSH client renderer check; no profile or model calls."""
    executable = os.environ.get('MODEL_DESK_TEST_DSH_EXE')
    if not executable:
        return
    archive_entry = (Path(executable).resolve().parent / 'resources' / 'app.asar' /
                     'dsh/node_modules/@deepseek-ai/dsh-mcp-client/lib/index.js')
    script = Path(__file__).with_name('test_brain_text_projection.cjs')
    with tempfile.TemporaryDirectory() as folder:
        fixture = Path(folder) / 'responses.json'
        fixture.write_text(json.dumps(responses, ensure_ascii=False), encoding='utf-8')
        result = subprocess.run([executable, '--expose-internals', str(script),
                                 archive_entry.as_uri(), str(fixture)],
            env=dict(os.environ, ELECTRON_RUN_AS_NODE='1'),
            capture_output=True, timeout=30,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        case.assertEqual(result.returncode, 0,
                         'Installed DSH projection check failed: ' + result.stderr.decode('utf-8', 'replace'))
        proof = json.loads(result.stdout)
        case.assertEqual(proof['verified'], len(responses))
        case.assertFalse(proof['model_called'])


class ResultTextTests(unittest.TestCase):
    def test_rework_strict_validation_accepts_declared_instructions_only(self):
        arguments = {'request_id': 'strict-rework', 'parent_task_id': 'fixture-task',
                     'instructions': '整改补充：避免复述原提示词的措辞陷阱。'}
        with mock.patch.object(brain, '_call', return_value={'task': {'task_id': 'fixture-child'}}) as call, \
             mock.patch.object(brain, 'probe_available', return_value=False):
            accepted = brain._run(brain.TOOL_REWORK, arguments)
            self.assertFalse(accepted.isError)
            call.assert_called_once_with('rework', arguments)
            with self.assertRaises(ValueError):
                brain._run(brain.TOOL_REWORK, {**arguments, 'surprise': 'not declared'})

    def test_complete_compact_json_and_structured_content_are_equal(self):
        data = {'context': {'project': 'E:/测试/项目'}, 'task': {'accepted': False},
                'answer': '第一行\n第二行\t"JSON"', 'empty': None}
        result = brain._ok(data, '摘要').model_dump(mode='json', exclude_none=True)
        self.assertEqual(visible_payload(result), data)
        self.assertEqual(result['content'][1]['text'],
                         json.dumps(data, ensure_ascii=False, separators=(',', ':')))

    def test_unknown_outcome_reference_survives_text_only_clients(self):
        result = brain._error('结果未知', outcome='unknown',
                              request_reference={'request_id': 'fixture-id'}).model_dump(mode='json')
        self.assertTrue(result['isError'])
        self.assertEqual(visible_payload(result)['outcome'], 'unknown')
        self.assertIn('fixture-id', text(result))

    def test_delivery_answer_is_not_silently_cut_by_the_text_mirror(self):
        data = {'answer': '证据' * 10000, 'answer_truncated': True,
                'accepted': False, 'delivery_state': 'executor_completed_unaccepted'}
        result = brain._ok(data, '交付').model_dump(mode='json')
        self.assertEqual(visible_payload(result), data)


class PreflightTests(unittest.TestCase):
    def test_short_review_level_is_forwarded_for_shared_brain_tools(self):
        params = {'model_id': 'fixture', 'kind': 'chat', 'thinking_level': 'off'}
        with mock.patch.object(brain, '_call', return_value={'task': {'task_id': 'fixture-task'}}) as call, \
             mock.patch.object(brain, 'probe_available', return_value=False):
            brain._run(brain.TOOL_PREVIEW, params)
            call.assert_called_once_with('route_preview', params)
            call.reset_mock()
            task = {**params, 'request_id': 'fixture-request', 'prompt': 'Review', 'acceptance': ['Answer']}
            brain._run(brain.TOOL_DISPATCH, task)
            call.assert_called_once_with('dispatch', task)

    def test_readiness_signal_needs_switch_binding_and_consistent_dispatch_candidate(self):
        with tempfile.TemporaryDirectory() as folder:
            context = brain.brain_context.build_context(folder, 'dsh', 'fixture',
                operator_session='fixture-chat', session_binding='user_bound')
            workflow = {'readable': True, 'enabled': True, 'model_scope': 'local_only'}
            candidates = {'dispatch_ready_model_ids': ['home'], 'models': [
                {'model_id': 'home', 'name': 'Qwen\n不应变成新行', 'dispatch_ready': True}]}
            signal = brain._preflight_signal(context, workflow, candidates)
            self.assertEqual(signal['state'], 'ready')
            self.assertTrue(signal['text'].startswith('🟢 多 Agent 协作已就绪'))
            self.assertNotIn('\n', signal['text'])
            self.assertIn(context.project, signal['text'])
            self.assertEqual(brain._preflight_signal(context, {**workflow, 'readable': False}, candidates)['state'], 'unavailable')
            self.assertEqual(brain._preflight_signal(context, {**workflow, 'enabled': False}, candidates)['state'], 'disabled')
            self.assertEqual(brain._preflight_signal(context, workflow, {'models': candidates['models']})['state'], 'no_executor')
            unknown = brain.brain_context.build_context(folder, 'dsh', 'fixture')
            self.assertEqual(brain._preflight_signal(unknown, workflow, candidates)['state'], 'unavailable')
            self.assertEqual(list(Path(folder).iterdir()), [])

    def test_explicit_native_preflight_can_bootstrap_and_return_disabled_switch_honestly(self):
        with tempfile.TemporaryDirectory() as folder:
            context = brain.brain_context.build_context(folder, 'dsh', 'fixture',
                operator_session='fixture-chat', session_binding='user_bound')
            candidates = {'workflow': {'readable': True, 'enabled': False}, 'models': []}
            with mock.patch.object(brain, '_CONTEXT', context), \
                 mock.patch.object(brain, '_ALLOW_SERVICE_START', True), \
                 mock.patch.object(brain, '_connected', return_value=False), \
                 mock.patch.object(brain, '_connect') as connect, \
                 mock.patch.object(brain, '_call', return_value=candidates), \
                 mock.patch('panel_service.ensure_service') as start:
                result = brain._run('brain_preflight', {})
            data = result.structuredContent
            self.assertFalse(data['dispatch_allowed_by_switch'])
            self.assertFalse(data['task_dispatched'])
            self.assertFalse(data['model_called'])
            self.assertEqual(data['user_signal']['state'], 'disabled')
            self.assertIn('协作已关闭', data['user_signal']['text'])
            self.assertEqual(list(Path(folder).iterdir()), [])
            start.assert_called_once()
            connect.assert_called_once()

    def test_ordinary_preflight_does_not_start_service(self):
        with tempfile.TemporaryDirectory() as folder:
            context = brain.brain_context.build_context(folder, 'other-host', 'fixture')
            with mock.patch.object(brain, '_CONTEXT', context), \
                 mock.patch.object(brain, '_ALLOW_SERVICE_START', False), \
                 mock.patch.object(brain, '_connected', return_value=False), \
                 mock.patch.object(brain, '_connect'), \
                 mock.patch.object(brain, '_call', return_value={'workflow': {'enabled': True, 'readable': True}}), \
                 mock.patch('panel_service.ensure_service') as start:
                brain._run('brain_preflight', {})
            start.assert_not_called()

    def test_old_backend_without_workflow_snapshot_is_not_inferred_enabled(self):
        with mock.patch.object(brain, '_connected', return_value=True), \
             mock.patch.object(brain, '_call', return_value={'models': []}), \
             self.assertRaisesRegex(ValueError, '缺少预检状态'):
            brain._run('brain_preflight', {})


class StdioProtocolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.project = Path(self.tmp.name) / 'project'
        self.project.mkdir()
        self.clients = []

    def tearDown(self):
        for client in self.clients:
            client.close()
        self.tmp.cleanup()

    def start(self, panel_url, extra=()):
        args = ['--project', str(self.project), '--host', 'test-host',
                '--owner', 'main-a', '--role', 'brain',
                '--session-binding', 'user_bound', '--session-id', 's-a',
                '--panel-url', panel_url, *extra]
        client = StdioClient(args)
        self.clients.append(client)
        return client

    def test_initialize_and_listing_do_no_io_and_expose_fixed_tools(self):
        CountingHandler.hits = []
        server = ThreadingHTTPServer(('127.0.0.1', 0), CountingHandler)
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            client = self.start('http://127.0.0.1:%d' % server.server_address[1])
            initialized = client.initialize()
            self.assertEqual(initialized['result']['serverInfo']['name'], 'model-desk-brain')
            tools = {tool['name']: tool for tool in client.list_tools()}
            self.assertEqual(set(tools), set(brain.TOOLS))
            self.assertEqual(len(tools), 17)
            self.assertTrue(tools['brain_request_status']['annotations']['readOnlyHint'])
            for name, tool in tools.items():
                self.assertFalse(tool['inputSchema'].get('additionalProperties', True),
                                 name)
                for forbidden in ('project', 'owner', 'role', 'actor', 'engine', 'session'):
                    self.assertNotIn(forbidden, tool['inputSchema']['properties'], (name, forbidden))
            self.assertEqual(CountingHandler.hits, [])
            described = client.call('brain_describe')
            self.assertFalse(payload(described)['connected'])
            self.assertEqual(payload(described)['context']['owner']['id'], 'main-a')
            self.assertEqual(CountingHandler.hits, [])
            refused = client.call('brain_candidates')
            self.assertTrue(refused['isError'])
            self.assertIn('brain_connect', text(refused))
            self.assertEqual(CountingHandler.hits, [])
            extra = client.call('brain_dispatch', {
                'request_id': 'x', 'prompt': 'p', 'acceptance': ['a'], 'project': '/tmp/x'})
            self.assertTrue(extra['isError'])
            self.assertIn('project', text(extra))
            self.assertEqual(CountingHandler.hits, [])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_connect_to_missing_service_is_clear_and_never_starts_one(self):
        probe = socket.socket()
        probe.bind(('127.0.0.1', 0))
        port = probe.getsockname()[1]
        probe.close()
        client = self.start('http://127.0.0.1:%d' % port)
        client.initialize()
        result = client.call('brain_connect')
        self.assertTrue(result['isError'])
        self.assertIn('未自动启动服务', text(result))

    def test_invalid_launch_context_fails_closed_without_protocol_output(self):
        for args in (
            ['--project', 'relative', '--host', 'h', '--owner', 'o', '--role', 'brain'],
            ['--project', str(self.project), '--host', 'h', '--owner', 'o', '--role', 'brain',
             '--session-binding', 'host_verified'],
        ):
            process = subprocess.run([sys.executable, SERVER, *args], cwd=str(HERE),
                                     stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                     encoding='utf-8', errors='replace', timeout=30)
            self.assertNotEqual(process.returncode, 0)
            self.assertTrue(process.stderr.strip())
            self.assertEqual(process.stdout.strip(), '')


class EndToEndLoopTests(unittest.TestCase):
    def test_request_lookup_over_stdio_http_for_both_hosts_after_receipt_loss(self):
        responses = []
        for host in ('codex', 'dsh'):
            with self.subTest(host=host):
                client = StdioClient([
                    '--project',str(self.project),'--host',host,'--owner','main-a',
                    '--role','brain','--session-binding','user_bound','--session-id','s-a',
                    '--panel-url','http://127.0.0.1:%d'%self.server.server_address[1]],
                    registry_home=registry.HERE)
                try:
                    client.initialize()
                    self.assertFalse(client.call('brain_connect')['isError'])
                    req = 'stdio-lost-' + host
                    with mock.patch.object(brain_requests, 'complete', side_effect=OSError('fixture disk full')):
                        lost = client.call('brain_dispatch', {'request_id':req,'prompt':'Mock only',
                            'kind':'edit','files':['a.py'],'acceptance':['criterion']})
                    self.assertTrue(lost['isError'])
                    self.assertEqual(payload(lost)['outcome'], 'unknown')
                    submitted = list(self.submitted)
                    found = client.call('brain_request_status', {'request_id':req})
                    data = visible_payload(found)
                    self.assertFalse(found['isError'])
                    self.assertEqual(data['request_state'], 'task_found')
                    self.assertEqual(data['task']['task_id'], submitted[-1])
                    self.assertEqual(data['journal_state'], 'unknown')
                    self.assertEqual(self.submitted, submitted)
                    self.assertFalse(data['safe_to_redispatch'])
                    responses.append({'name':'brain_request_status','result':found})
                finally:
                    client.close()
        assert_native_projection(self, responses)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.saved = registry.HERE, registry.REGISTRY, registry.RUNS
        registry.HERE = Path(self.tmp.name)
        registry.REGISTRY = registry.HERE / 'models.json'
        registry.RUNS = registry.HERE / 'runs'
        registry.write_json(registry.HERE / 'workflow.json', {'enabled': True})
        self.project = registry.HERE / 'project'
        self.project.mkdir()
        registry.write_json(registry.REGISTRY, {'default_model': 'mock', 'models': [{
            'id': 'mock', 'name': 'Mock', 'provider': 'local', 'model': 'mock',
            'enabled': True, 'max_input_tokens': 32768, 'max_output_tokens': 4096,
            'preferred_tasks': [], 'max_task_complexity': 'simple',
        }]})
        brain_gateway._CAPABILITIES.clear()
        self.submitted = []
        self.patches = [
            mock.patch.object(panel.dsh_worker, 'availability',
                              return_value={'ready': True, 'message': ''}),
            mock.patch.object(panel.EXECUTOR, 'submit',
                              side_effect=lambda fn, task_id: self.submitted.append(task_id)),
        ]
        for patch in self.patches:
            patch.start()
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), panel.Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.client = StdioClient([
            '--project', str(self.project), '--host', 'test-host', '--owner', 'main-a',
            '--role', 'brain', '--session-binding', 'user_bound', '--session-id', 's-a',
            '--panel-url', 'http://127.0.0.1:%d' % self.server.server_address[1],
        ])
        self.client.initialize()

    def tearDown(self):
        self.client.close()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        for patch in reversed(self.patches):
            patch.stop()
        brain_gateway._CAPABILITIES.clear()
        registry.HERE, registry.REGISTRY, registry.RUNS = self.saved
        self.tmp.cleanup()

    def complete(self, task_id, answer='mock deliverable'):
        run = registry.task_dir(task_id, str(self.project))
        registry.patch_task(run, status='completed', phase='已完成', ended_at=registry.now())
        (run / 'answer.txt').write_text(answer, encoding='utf-8')
        policy.record_executor(run, {'completed': True, 'changed_files': ['a.py'],
                                     'test': {'exit_code': 0, 'output': 'ok'}})
        import task_finalization
        task_finalization.settle(run)
        return run

    def evidence(self):
        return [{'id': 'c1', 'status': 'pass',
                 'evidence': [{'source': 'reviewer_test', 'detail': 'reran the test',
                               'exit_code': 0}]}]

    def test_new_chat_can_read_history_but_cannot_review_or_rework(self):
        self.client.call('brain_connect')
        dispatched=self.client.call('brain_dispatch',{
            'request_id':'history-1','prompt':'Fixture','kind':'edit',
            'model_id':'mock','files':['a.py'],'acceptance':['criterion one']})
        task_id=payload(dispatched)['task']['task_id']
        run=self.complete(task_id)
        before={name:(run/name).read_bytes() for name in ('task.json','review.json')}
        other=StdioClient(['--project',str(self.project),'--host','different-host','--owner','new-brain',
                          '--role','brain','--session-binding','user_bound','--session-id','new-chat',
                          '--panel-url','http://127.0.0.1:%d'%self.server.server_address[1]])
        try:
            other.initialize()
            self.assertFalse(other.call('brain_connect')['isError'])
            for name in ('brain_status','brain_delivery'):
                result=other.call(name,{'task_id':task_id})
                self.assertFalse(result['isError'])
                self.assertEqual(visible_payload(result)['access']['mode'],'project_read_only')
                self.assertEqual(payload(result)['owner'],'main-a')
            self.assertTrue(other.call('brain_review',{'task_id':task_id,'request_id':'foreign-review',
                                                     'action':'block','notes':'must reject'})['isError'])
            self.assertTrue(other.call('brain_rework',{'parent_task_id':task_id,'request_id':'foreign-rework'})['isError'])
        finally:
            other.close()
        self.assertEqual(self.submitted,[task_id])
        for name,data in before.items():
            self.assertEqual((run/name).read_bytes(),data)

    def test_attention_task_status_error_is_visible_without_dispatch_or_review(self):
        self.client.call('brain_connect')
        dispatched = self.client.call('brain_dispatch', {
            'request_id': 'attention-status', 'prompt': 'Fixture only', 'kind': 'edit',
            'model_id': 'mock', 'files': ['a.py'], 'acceptance': ['criterion one']})
        task_id = payload(dispatched)['task']['task_id']
        run = registry.task_dir(task_id, str(self.project))
        for state in ('failed', 'cancelled', 'recovery_pending'):
            error = 'fixture error: ' + state
            registry.patch_task(run, status=state, error=error)
            before = (run / 'task.json').read_bytes()
            for tool in ('brain_status', 'brain_delivery'):
                result = self.client.call(tool, {'task_id': task_id})
                self.assertFalse(result['isError'], text(result))
                self.assertEqual(visible_payload(result)['execution_error'], error)
                self.assertEqual(visible_payload(result), payload(result))
                if tool == 'brain_status':
                    self.assertEqual(payload(result)['error'], error)
                else:
                    self.assertFalse(payload(result)['accepted'])
            self.assertEqual((run / 'task.json').read_bytes(), before)
        self.assertEqual(self.submitted, [task_id])
        assert_native_projection(self, self.client.tool_responses)

    def test_full_mock_loop_connect_preview_dispatch_deliver_return_rework_accept(self):
        described = self.client.call('brain_describe')
        self.assertEqual(visible_payload(described)['context']['role'], 'brain')
        connected = self.client.call('brain_connect')
        self.assertFalse(connected['isError'])
        self.assertTrue(payload(connected)['connected'])
        preflight = visible_payload(self.client.call('brain_preflight'))
        self.assertTrue(preflight['workflow']['enabled'])
        self.assertEqual(preflight['context']['project'], str(self.project))
        self.assertEqual(self.submitted, [])
        self.assertNotIn('capability', json.dumps(payload(connected)).lower())

        candidates = payload(self.client.call('brain_candidates'))
        self.assertEqual(candidates['models'][0]['model_id'], 'mock')
        self.assertEqual(candidates['models'][0]['engine'], 'dsh')

        preview = payload(self.client.call('brain_route_preview', {
            'model_id': 'mock', 'prompt': 'work', 'kind': 'edit',
            'files': ['a.py'], 'acceptance': ['criterion one']}))
        self.assertEqual(preview['preview']['engine'], 'dsh')
        self.assertEqual(self.submitted, [])

        dispatched = self.client.call('brain_dispatch', {
            'request_id': 'loop-dispatch', 'prompt': 'Do the work', 'kind': 'edit',
            'model_id': 'mock', 'files': ['a.py'], 'acceptance': ['criterion one']})
        self.assertFalse(dispatched['isError'])
        task_id = payload(dispatched)['task']['task_id']
        self.assertEqual(self.submitted, [task_id])
        duplicate = self.client.call('brain_dispatch', {
            'request_id': 'loop-dispatch', 'prompt': 'Do the work', 'kind': 'edit',
            'model_id': 'mock', 'files': ['a.py'], 'acceptance': ['criterion one']})
        self.assertEqual(payload(duplicate)['task']['task_id'], task_id)
        self.assertEqual(self.submitted, [task_id])

        request = visible_payload(self.client.call('brain_request_status', {'request_id':'loop-dispatch'}))
        mapped = visible_payload(self.client.call('brain_project_map', {}))
        self.assertEqual(mapped['project'], str(self.project))
        self.assertTrue(mapped['read_only'])
        self.assertEqual(request['request_state'], 'completed')
        self.assertEqual(request['task']['task_id'], task_id)
        self.assertEqual(self.submitted, [task_id])

        status = payload(self.client.call('brain_status', {'task_id': task_id}))
        self.assertEqual(status['status'], 'queued')
        self.assertEqual(self.submitted, [task_id])
        registry.patch_task(registry.task_dir(task_id, str(self.project)), status='running',
                            phase='执行中', started_at=registry.now())
        running = payload(self.client.call('brain_status', {'task_id': task_id}))
        self.assertEqual(running['status'], 'running')
        self.assertEqual(self.submitted, [task_id])

        self.complete(task_id, 'defective deliverable')
        delivery = payload(self.client.call('brain_delivery', {'task_id': task_id}))
        self.assertEqual(delivery['delivery_state'], 'executor_completed_unaccepted')
        self.assertFalse(delivery['accepted'])
        self.assertIn('defective deliverable', delivery['answer'])

        returned = self.client.call('brain_review', {
            'request_id': 'loop-return', 'task_id': task_id, 'action': 'return',
            'failed_criteria': ['c1'], 'problems': 'observed defective result',
            'boundaries': 'a.py only'})
        self.assertFalse(returned['isError'], text(returned))
        self.assertEqual(payload(returned)['receipt']['summary']['state'], policy.RETURNED)

        rework_note = '整改补充：避免复述原提示词的措辞陷阱，仅修改 a.py。'
        rework = self.client.call('brain_rework', {
            'request_id': 'loop-rework', 'parent_task_id': task_id,
            'instructions': rework_note})
        self.assertFalse(rework['isError'], text(rework))
        child_id = payload(rework)['task']['task_id']
        self.assertNotEqual(child_id, task_id)
        self.assertEqual(self.submitted, [task_id, child_id])
        # Declared instructions pass the local strict validation and reach the
        # child prompt as an explicit override block.
        child_prompt = (registry.task_dir(child_id, str(self.project)) / 'prompt.txt').read_text(encoding='utf-8')
        self.assertIn(rework_note, child_prompt)
        # The idempotent repeat must repeat the identical instructions too:
        # they are part of the strict rework journal payload, so omitting them
        # is a different request, not a reuse of the original one.
        same = self.client.call('brain_rework', {
            'request_id': 'loop-rework', 'parent_task_id': task_id,
            'instructions': rework_note})
        self.assertFalse(same['isError'], text(same))
        self.assertTrue(payload(same)['reused'])
        self.assertEqual(payload(same)['task']['task_id'], child_id)
        self.assertEqual(self.submitted, [task_id, child_id])
        second_slot = self.client.call('brain_rework', {
            'request_id': 'loop-rework-2', 'parent_task_id': task_id})
        self.assertTrue(second_slot['isError'])
        self.assertEqual(self.submitted, [task_id, child_id])

        self.complete(child_id, 'corrected deliverable')
        accepted = self.client.call('brain_review', {
            'request_id': 'loop-accept', 'task_id': child_id, 'action': 'accept',
            'criteria': self.evidence()})
        self.assertFalse(accepted['isError'], text(accepted))
        self.assertEqual(payload(accepted)['receipt']['summary']['state'], policy.ACCEPTED)
        repeat = self.client.call('brain_review', {
            'request_id': 'loop-accept', 'task_id': child_id, 'action': 'accept',
            'criteria': self.evidence()})
        self.assertTrue(payload(repeat)['reused'])
        final = payload(self.client.call('brain_delivery', {'task_id': child_id}))
        self.assertTrue(final['accepted'])
        self.assertEqual(final['delivery_state'], 'accepted')
        # No dispatch happened on status/delivery/review reads beyond the two rounds.
        self.assertEqual(len(self.submitted), 2)
        self.assertTrue(self.client.call('brain_integrate',{
            'request_id':'loop-no-isolated-result','task_ids':[task_id],
            'checks':[[sys.executable,'-c','raise AssertionError("must not run")']]})['isError'])
        self.assertTrue(self.client.call('brain_accept_integration', {
            'request_id': 'loop-no-integration-accept', 'name': 'missing-integration',
            'criteria': self.evidence()})['isError'])
        self.assertTrue(self.client.call('brain_finalize',{
            'request_id':'loop-already-settled','task_id':task_id})['isError'])
        self.assertTrue(self.client.call('brain_reconcile_integration',{
            'request_id':'loop-no-queue-recovery','name':'missing-integration'})['isError'])
        # Controller capability/panel token never leak into the protocol payload.
        everything = json.dumps([payload(dispatch) for dispatch in
                                 (connected, preview, dispatched, status, delivery, returned,
                                  rework, accepted, final)], ensure_ascii=False)
        self.assertNotIn('X-Brain-Capability', everything)
        self.assertNotIn('panel_token', everything.lower())
        # Check BOTH representations against the private in-memory capability.
        # The actual DSH renderer is exercised when explicitly configured.
        results = json.dumps(self.client.tool_responses, ensure_ascii=False)
        for capability in brain_gateway._CAPABILITIES:
            self.assertNotIn(capability, results)
        # The plan approval/resume protocol has its own real stdio/HTTP suite;
        # this fixture covers the pre-existing single-task loop.
        self.assertEqual({entry['name'] for entry in self.client.tool_responses}, set(brain.TOOLS)-{'brain_plan'})
        assert_native_projection(self, self.client.tool_responses)


ANTIGRAVITY_PREPARER = HERE.parent / 'integrations' / 'antigravity' / 'prepare_modeldesk.py'


def _load_antigravity_preparer():
    spec = importlib.util.spec_from_file_location('antigravity_prepare_modeldesk', ANTIGRAVITY_PREPARER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class AntigravityEntryTests(unittest.TestCase):
    def setUp(self):
        self.preparer = _load_antigravity_preparer()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(os.path.realpath(self.tmp.name))
        self.clients = []

    def tearDown(self):
        for client in self.clients:
            client.close()
        self.tmp.cleanup()

    def _track(self, client):
        self.clients.append(client)
        return client

    def test_prepare_supports_spaces_prints_stdout_only_and_writes_explicit_output_exclusively(self):
        wb = self.root / 'My Workbench 1'
        server_file = wb / '.local-worker' / 'brain_mcp_server.py'
        server_file.parent.mkdir(parents=True)
        server_file.write_text('# fixture\n', encoding='utf-8')
        py_exe = wb / '.local-worker' / 'venv dir' / 'Scripts' / 'python.exe'
        py_exe.parent.mkdir(parents=True)
        py_exe.write_text('fixture\n', encoding='utf-8')
        proj = self.root / 'My Project App'
        agents_dir = proj / '.agents'
        agents_dir.mkdir(parents=True)
        out_file = agents_dir / 'mcp_config.json'

        before = {path.relative_to(self.root) for path in self.root.rglob('*')}
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = self.preparer.main([
                '--workbench', str(wb),
                '--python', str(py_exe),
                '--project', str(proj),
            ])
        self.assertEqual(code, 0)
        after = {path.relative_to(self.root) for path in self.root.rglob('*')}
        self.assertEqual(after, before)

        cfg = json.loads(stdout.getvalue())
        self.assertEqual(set(cfg.keys()), {'mcpServers'})
        entry = cfg['mcpServers']['model_desk_brain']
        self.assertEqual(entry['command'], os.path.normpath(str(py_exe)))
        args = entry['args']
        self.assertEqual(args[0], str(server_file.resolve(strict=True)))
        self.assertIn('--project', args)
        self.assertEqual(args[args.index('--project') + 1], os.path.realpath(str(proj)))
        self.assertEqual(args[args.index('--host') + 1], 'antigravity')
        self.assertEqual(args[args.index('--role') + 1], 'brain')
        self.assertEqual(args[args.index('--session-binding') + 1], 'unknown')
        self.assertNotIn('--session-id', args)
        self.assertNotIn('--allow-service-start', args)

        stdout_file = io.StringIO()
        with contextlib.redirect_stdout(stdout_file):
            code = self.preparer.main([
                '--workbench', str(wb),
                '--python', str(py_exe),
                '--project', str(proj),
                '--owner', 'agy-owner',
                '--session-binding', 'user_bound',
                '--session-id', 'agy-session-1',
                '--panel-url', 'http://[::1]:8765',
                '--output', str(out_file),
            ])
        self.assertEqual(code, 0)
        after_write = {path.relative_to(self.root) for path in self.root.rglob('*')}
        self.assertEqual(after_write - before, {out_file.relative_to(self.root)})
        summary = json.loads(stdout_file.getvalue())
        self.assertTrue(summary['ok'])
        self.assertTrue(summary['mutations_allowed'])
        self.assertEqual(summary['session_binding'], 'user_bound')

        raw = out_file.read_bytes()
        self.assertTrue(raw.endswith(b'\n'))
        self.assertNotIn(b'\r\n', raw)
        written = json.loads(raw.decode('utf-8'))
        w_args = written['mcpServers']['model_desk_brain']['args']
        self.assertEqual(w_args[w_args.index('--session-binding') + 1], 'user_bound')
        self.assertEqual(w_args[w_args.index('--session-id') + 1], 'agy-session-1')
        self.assertEqual(w_args[w_args.index('--panel-url') + 1], 'http://[::1]:8765')

        stderr_overwrite = io.StringIO()
        with contextlib.redirect_stderr(stderr_overwrite):
            code = self.preparer.main([
                '--workbench', str(wb),
                '--python', str(py_exe),
                '--project', str(proj),
                '--output', str(out_file),
            ])
        self.assertEqual(code, 3)
        self.assertIn('拒绝覆盖', stderr_overwrite.getvalue())
        self.assertEqual(out_file.read_bytes(), raw)

    def test_prepare_rejects_invalid_paths_bindings_and_protected_targets(self):
        wb = self.root / 'workbench'
        (wb / '.local-worker').mkdir(parents=True)
        (wb / '.local-worker' / 'brain_mcp_server.py').write_text('# fixture\n', encoding='utf-8')
        empty_wb = self.root / 'empty_wb'
        empty_wb.mkdir()
        py_exe = self.root / 'python.exe'
        py_exe.write_text('fixture\n', encoding='utf-8')
        proj = self.root / 'project'
        proj.mkdir()
        records_proj = proj / '.model-desk' / 'inner'
        records_proj.mkdir(parents=True)
        gemini_dir = self.root / '.gemini' / 'antigravity-cli'
        gemini_dir.mkdir(parents=True)
        antigravity_dir = self.root / '.antigravity'
        antigravity_dir.mkdir()

        base = {'workbench': str(wb), 'python': str(py_exe), 'project': str(proj)}
        bad_cases = [
            {'workbench': 'relative_wb'},
            {'workbench': str(self.root / 'missing_wb')},
            {'workbench': str(empty_wb)},
            {'python': 'python.exe'},
            {'python': str(self.root / 'missing.exe')},
            {'python': str(proj)},
            {'project': 'relative_project'},
            {'project': str(self.root / 'missing_proj')},
            {'project': str(py_exe)},
            {'project': 'http://127.0.0.1/proj'},
            {'project': str(records_proj)},
            {'session_binding': 'host_verified', 'session_id': 's1'},
            {'session_binding': 'user_bound'},
            {'session_binding': 'user_bound', 'session_id': 'bad session'},
            {'session_binding': 'unknown', 'session_id': 's1'},
            {'panel_url': 'https://127.0.0.1:8765'},
            {'panel_url': 'http://example.com:8765'},
            {'panel_url': 'http://127.0.0.1:0'},
            {'panel_url': 'http://127.0.0.1:8765/api'},
            {'panel_url': 'http://u:p@127.0.0.1:8765'},
            {'server_name': 'bad name'},
            {'owner': 'bad owner'},
            {'timeout': 0},
            {'timeout': True},
            {'output': 'relative.json'},
            {'output': str(self.root / 'missing_parent' / 'mcp_config.json')},
            {'output': str(records_proj / 'mcp_config.json')},
            {'output': str(gemini_dir / 'mcp_config.json')},
            {'output': str(antigravity_dir / 'mcp_config.json')},
        ]
        if os.name == 'nt':
            bad_cases.append({'project': r'\drive-relative-project'})
        for overrides in bad_cases:
            params = {**base, **overrides}
            with self.subTest(overrides=overrides), self.assertRaises(self.preparer.ConfigError):
                self.preparer.generate(**params)

        partial_out = self.root / 'partial_mcp_config.json'
        with mock.patch.object(self.preparer.os, 'fdopen', side_effect=OSError('fixture write failure')):
            with self.assertRaises(OSError):
                self.preparer.generate(**base, output=str(partial_out))
        self.assertFalse(partial_out.exists())

        alias = self.root / 'gemini_alias'
        try:
            alias.symlink_to(gemini_dir, target_is_directory=True)
        except OSError:
            alias = None
        if alias is not None:
            with self.assertRaises(self.preparer.ConfigError):
                self.preparer.generate(**base, output=str(alias / 'mcp_config.json'))
            self.assertEqual(list(gemini_dir.iterdir()), [])

    def test_generated_config_zero_io_handshake_unknown_and_user_bound_loop(self):
        spaced_project = self.root / 'my antigravity project'
        spaced_project.mkdir()
        other_project = self.root / 'other antigravity project'
        other_project.mkdir()
        unrelated_cwd = self.root / 'unrelated cwd'
        unrelated_cwd.mkdir()

        # 1. Exact generated [command, *args] vector does zero HTTP I/O on initialize/list/describe.
        CountingHandler.hits = []
        counting_server = ThreadingHTTPServer(('127.0.0.1', 0), CountingHandler)
        counting_server.daemon_threads = True
        counting_thread = threading.Thread(target=counting_server.serve_forever, daemon=True)
        counting_thread.start()
        try:
            counting_url = 'http://127.0.0.1:%d' % counting_server.server_address[1]
            zero_cfg = self.preparer.build_config(
                workbench=str(HERE.parent),
                python=sys.executable,
                project=str(spaced_project),
                panel_url=counting_url,
            )
            zero_entry = zero_cfg['mcpServers']['model_desk_brain']
            direct = self._track(StdioClient(
                command=[zero_entry['command'], *zero_entry['args']],
                cwd=unrelated_cwd,
            ))
            initialized = direct.initialize()
            self.assertEqual(initialized['result']['serverInfo']['name'], 'model-desk-brain')
            tools = {tool['name'] for tool in direct.list_tools()}
            self.assertEqual(tools, set(brain.TOOLS))
            self.assertNotIn('brain_wait', tools)
            self.assertNotIn('brain_wakeup_probe', tools)
            described = visible_payload(direct.call('brain_describe'))
            self.assertFalse(described['connected'])
            self.assertEqual(described['context']['host']['id'], 'antigravity')
            self.assertEqual(described['context']['role'], 'brain')
            self.assertEqual(described['context']['project'], str(spaced_project))
            self.assertEqual(described['context']['session']['binding'], 'unknown')
            self.assertEqual(described['context']['session']['native']['state'], 'unknown')
            self.assertFalse(described['context']['mutations_allowed'])
            self.assertFalse(described['wakeup']['probe_available'])
            self.assertIsNone(described['wakeup']['wait_tool'])
            self.assertEqual(CountingHandler.hits, [])
            direct.close()
        finally:
            counting_server.shutdown()
            counting_server.server_close()
            counting_thread.join(timeout=5)

        # 2. Missing service refuses preflight clearly and never auto-starts.
        probe = socket.socket()
        probe.bind(('127.0.0.1', 0))
        unused_port = probe.getsockname()[1]
        probe.close()
        missing_cfg = self.preparer.build_config(
            workbench=str(HERE.parent),
            python=sys.executable,
            project=str(spaced_project),
            panel_url='http://127.0.0.1:%d' % unused_port,
        )
        missing_entry = missing_cfg['mcpServers']['model_desk_brain']
        missing_client = self._track(StdioClient(
            command=[missing_entry['command'], *missing_entry['args']],
            cwd=unrelated_cwd,
        ))
        missing_client.initialize()
        preflight_missing = missing_client.call('brain_preflight')
        self.assertTrue(preflight_missing['isError'])
        self.assertIn('未自动启动服务', text(preflight_missing))
        missing_client.close()

        # 3. Real mock panel HTTP loop: unknown refuses mutations; user_bound enforces project & session.
        saved = registry.HERE, registry.REGISTRY, registry.RUNS
        registry_home = self.root / 'mock_registry'
        registry_home.mkdir()
        registry.HERE = registry_home
        registry.REGISTRY = registry_home / 'models.json'
        registry.RUNS = registry_home / 'runs'
        registry.write_json(registry_home / 'workflow.json', {'enabled': True})
        registry.write_json(registry.REGISTRY, {'default_model': 'mock', 'models': [{
            'id': 'mock', 'name': 'Mock', 'provider': 'local', 'model': 'mock',
            'enabled': True, 'max_input_tokens': 32768, 'max_output_tokens': 4096,
            'preferred_tasks': [], 'max_task_complexity': 'simple',
        }]})
        brain_gateway._CAPABILITIES.clear()
        submitted = []
        patches = [
            mock.patch.object(panel.dsh_worker, 'availability',
                              return_value={'ready': True, 'message': ''}),
            mock.patch.object(panel.EXECUTOR, 'submit',
                              side_effect=lambda fn, task_id: submitted.append(task_id)),
        ]
        for patch in patches:
            patch.start()
        panel_server = ThreadingHTTPServer(('127.0.0.1', 0), panel.Handler)
        panel_server.daemon_threads = True
        panel_thread = threading.Thread(target=panel_server.serve_forever, daemon=True)
        panel_thread.start()
        try:
            panel_url = 'http://127.0.0.1:%d' % panel_server.server_address[1]

            # 3a. Default unknown binding: preflight reports real candidates + unavailable signal; mutations refused.
            unknown_cfg = self.preparer.build_config(
                workbench=str(HERE.parent),
                python=sys.executable,
                project=str(spaced_project),
                panel_url=panel_url,
            )
            unknown_args = unknown_cfg['mcpServers']['model_desk_brain']['args'][1:]
            unknown_client = self._track(StdioClient(
                unknown_args, cwd=unrelated_cwd, registry_home=registry_home,
            ))
            unknown_client.initialize()
            u_pre = visible_payload(unknown_client.call('brain_preflight'))
            self.assertTrue(u_pre['connected'])
            self.assertFalse(u_pre['model_called'])
            self.assertFalse(u_pre['task_dispatched'])
            self.assertEqual(u_pre['context']['project'], str(spaced_project))
            self.assertEqual(u_pre['candidates']['models'][0]['model_id'], 'mock')
            self.assertEqual(u_pre['user_signal']['state'], 'unavailable')
            self.assertIn('当前会话未取得派发权限', u_pre['user_signal']['text'])
            self.assertIn(str(spaced_project)[:100], u_pre['user_signal']['text'])
            u_preview = unknown_client.call('brain_route_preview', {
                'model_id': 'mock', 'prompt': 'read only check', 'kind': 'chat',
            })
            self.assertFalse(u_preview['isError'], text(u_preview))
            u_dispatch = unknown_client.call('brain_dispatch', {
                'request_id': 'agy-unknown-dispatch',
                'prompt': 'must be refused',
                'kind': 'edit',
                'files': ['a.py'],
                'acceptance': ['criterion'],
            })
            self.assertTrue(u_dispatch['isError'])
            self.assertIn('责任归属', text(u_dispatch))
            self.assertEqual(submitted, [])
            unknown_client.close()

            # 3b. Explicit user_bound binding: shared preflight signal + dispatch/delivery/review loop.
            bound_cfg = self.preparer.build_config(
                workbench=str(HERE.parent),
                python=sys.executable,
                project=str(spaced_project),
                owner='agy-owner',
                session_binding='user_bound',
                session_id='agy-chat-1',
                panel_url=panel_url,
            )
            bound_args = bound_cfg['mcpServers']['model_desk_brain']['args'][1:]
            bound_client = self._track(StdioClient(
                bound_args, cwd=unrelated_cwd, registry_home=registry_home,
            ))
            bound_client.initialize()
            b_pre = visible_payload(bound_client.call('brain_preflight'))
            self.assertEqual(b_pre['context']['project'], str(spaced_project))
            self.assertEqual(b_pre['user_signal']['state'], 'ready')
            self.assertEqual(b_pre['user_signal']['show_on'], 'first_user_response_after_preflight')
            self.assertTrue(b_pre['user_signal']['text'].startswith('🟢 多 Agent 协作已就绪'))
            self.assertIn('Mock', b_pre['user_signal']['text'])
            self.assertIn(str(spaced_project)[:100], b_pre['user_signal']['text'])
            self.assertFalse(b_pre['model_called'])
            self.assertFalse(b_pre['task_dispatched'])

            dispatched = bound_client.call('brain_dispatch', {
                'request_id': 'agy-loop-1',
                'prompt': 'Implement fixture',
                'kind': 'edit',
                'model_id': 'mock',
                'files': ['a.py'],
                'acceptance': ['criterion one'],
            })
            self.assertFalse(dispatched['isError'], text(dispatched))
            task_id = payload(dispatched)['task']['task_id']
            self.assertEqual(submitted, [task_id])

            run = registry.task_dir(task_id, str(spaced_project))
            registry.patch_task(run, status='completed', phase='已完成', ended_at=registry.now())
            (run / 'answer.txt').write_text('antigravity mock deliverable', encoding='utf-8')
            policy.record_executor(run, {'completed': True, 'changed_files': ['a.py'],
                                         'test': {'exit_code': 0, 'output': 'ok'}})
            import task_finalization
            task_finalization.settle(run)

            delivery = visible_payload(bound_client.call('brain_delivery', {'task_id': task_id}))
            self.assertFalse(delivery['accepted'])
            self.assertEqual(delivery['delivery_state'], 'executor_completed_unaccepted')

            # Different user_bound session in same project: read-only history allowed, mutations refused.
            peer_cfg = self.preparer.build_config(
                workbench=str(HERE.parent),
                python=sys.executable,
                project=str(spaced_project),
                owner='agy-owner',
                session_binding='user_bound',
                session_id='agy-chat-2',
                panel_url=panel_url,
            )
            peer_client = self._track(StdioClient(
                peer_cfg['mcpServers']['model_desk_brain']['args'][1:],
                cwd=unrelated_cwd,
                registry_home=registry_home,
            ))
            peer_client.initialize()
            self.assertFalse(peer_client.call('brain_connect')['isError'])
            peer_status = peer_client.call('brain_status', {'task_id': task_id})
            self.assertFalse(peer_status['isError'])
            self.assertEqual(visible_payload(peer_status)['access']['mode'], 'project_read_only')
            self.assertTrue(peer_client.call('brain_review', {
                'request_id': 'agy-peer-review',
                'task_id': task_id,
                'action': 'block',
                'notes': 'must be rejected across sessions',
            })['isError'])
            peer_client.close()

            # Different project: even read status is refused.
            foreign_cfg = self.preparer.build_config(
                workbench=str(HERE.parent),
                python=sys.executable,
                project=str(other_project),
                owner='agy-owner',
                session_binding='user_bound',
                session_id='agy-chat-1',
                panel_url=panel_url,
            )
            foreign_client = self._track(StdioClient(
                foreign_cfg['mcpServers']['model_desk_brain']['args'][1:],
                cwd=unrelated_cwd,
                registry_home=registry_home,
            ))
            foreign_client.initialize()
            self.assertFalse(foreign_client.call('brain_connect')['isError'])
            self.assertTrue(foreign_client.call('brain_status', {'task_id': task_id})['isError'])
            foreign_client.close()

            # Original responsibility accepts with independent evidence.
            accepted = bound_client.call('brain_review', {
                'request_id': 'agy-accept-1',
                'task_id': task_id,
                'action': 'accept',
                'criteria': [{'id': 'c1', 'status': 'pass',
                              'evidence': [{'source': 'reviewer_test', 'detail': 'reran check',
                                            'exit_code': 0}]}],
            })
            self.assertFalse(accepted['isError'], text(accepted))
            self.assertEqual(payload(accepted)['receipt']['summary']['state'], policy.ACCEPTED)
            bound_client.close()
        finally:
            panel_server.shutdown()
            panel_server.server_close()
            panel_thread.join(timeout=5)
            for patch in reversed(patches):
                patch.stop()
            brain_gateway._CAPABILITIES.clear()
            registry.HERE, registry.REGISTRY, registry.RUNS = saved

    def test_prepare_plugin_output_generates_workspace_plugin_with_spaces_and_exclusivity(self):
        wb = self.root / 'My Workbench 2'
        server_file = wb / '.local-worker' / 'brain_mcp_server.py'
        server_file.parent.mkdir(parents=True)
        server_file.write_text('# fixture\n', encoding='utf-8')
        py_exe = wb / '.local-worker' / 'venv dir' / 'Scripts' / 'python.exe'
        py_exe.parent.mkdir(parents=True)
        py_exe.write_text('fixture\n', encoding='utf-8')
        proj = self.root / 'My Antigravity App'
        plugins_dir = proj / '.agents' / 'plugins'
        plugins_dir.mkdir(parents=True)
        plugin_dir = plugins_dir / 'model-desk-brain'

        before = {path.relative_to(self.root) for path in self.root.rglob('*')}
        stdout_default = io.StringIO()
        with contextlib.redirect_stdout(stdout_default):
            code = self.preparer.main([
                '--workbench', str(wb),
                '--python', str(py_exe),
                '--project', str(proj),
                '--plugin-output', str(plugin_dir),
            ])
        self.assertEqual(code, 0)
        after = {path.relative_to(self.root) for path in self.root.rglob('*')}
        self.assertEqual(after - before, {
            plugin_dir.relative_to(self.root),
            (plugin_dir / 'plugin.json').relative_to(self.root),
            (plugin_dir / 'mcp_config.json').relative_to(self.root),
            (plugin_dir / 'assets').relative_to(self.root),
            (plugin_dir / 'assets' / 'logo.svg').relative_to(self.root),
            (plugin_dir / 'skills').relative_to(self.root),
            (plugin_dir / 'skills' / 'model-desk-brain').relative_to(self.root),
            (plugin_dir / 'skills' / 'model-desk-brain' / 'SKILL.md').relative_to(self.root),
            (plugin_dir / 'README.md').relative_to(self.root),
        })

        summary = json.loads(stdout_default.getvalue())
        self.assertTrue(summary['ok'])
        self.assertIsNone(summary['output'])
        self.assertEqual(summary['plugin_output'], str(plugin_dir))
        self.assertEqual(summary['plugin_name'], 'model-desk-brain')
        self.assertEqual(summary['host'], 'antigravity')
        self.assertEqual(summary['session_binding'], 'unknown')
        self.assertFalse(summary['mutations_allowed'])
        self.assertEqual(summary['files']['plugin_json'], str(plugin_dir / 'plugin.json'))
        self.assertEqual(summary['files']['mcp_config'], str(plugin_dir / 'mcp_config.json'))
        self.assertEqual(summary['files']['logo_svg'], str(plugin_dir / 'assets' / 'logo.svg'))
        self.assertEqual(summary['files']['skill_md'], str(plugin_dir / 'skills' / 'model-desk-brain' / 'SKILL.md'))
        self.assertEqual(summary['files']['readme_md'], str(plugin_dir / 'README.md'))
        self.assertEqual(
            summary['bytes']['total'],
            summary['bytes']['plugin_json']
            + summary['bytes']['mcp_config']
            + summary['bytes']['logo_svg']
            + summary['bytes']['skill_md']
            + summary['bytes']['readme_md'],
        )

        manifest_raw = (plugin_dir / 'plugin.json').read_bytes()
        config_raw = (plugin_dir / 'mcp_config.json').read_bytes()
        for raw in (manifest_raw, config_raw):
            self.assertTrue(raw.endswith(b'\n'))
            self.assertNotIn(b'\r\n', raw)

        manifest = json.loads(manifest_raw.decode('utf-8'))
        self.assertEqual(manifest['name'], 'model-desk-brain')
        self.assertEqual(manifest['version'], self.preparer.PLUGIN_VERSION)
        self.assertTrue(isinstance(manifest['description'], str) and manifest['description'].strip())

        written_cfg = json.loads(config_raw.decode('utf-8'))
        expected_cfg = self.preparer.build_config(
            workbench=str(wb),
            python=str(py_exe),
            project=str(proj),
        )
        self.assertEqual(written_cfg, expected_cfg)
        entry = written_cfg['mcpServers']['model_desk_brain']
        self.assertEqual(entry['command'], os.path.normpath(str(py_exe)))
        args = entry['args']
        self.assertEqual(args[0], str(server_file.resolve(strict=True)))
        self.assertEqual(args[args.index('--project') + 1], os.path.realpath(str(proj)))
        self.assertEqual(args[args.index('--host') + 1], 'antigravity')
        self.assertEqual(args[args.index('--role') + 1], 'brain')
        self.assertEqual(args[args.index('--session-binding') + 1], 'unknown')
        self.assertNotIn('--session-id', args)
        self.assertNotIn('--allow-service-start', args)

        # Existing plugin directory is refused (exit code 3) and untouched.
        stderr_exists = io.StringIO()
        with contextlib.redirect_stderr(stderr_exists):
            code = self.preparer.main([
                '--workbench', str(wb),
                '--python', str(py_exe),
                '--project', str(proj),
                '--plugin-output', str(plugin_dir),
            ])
        self.assertEqual(code, 3)
        self.assertIn('拒绝覆盖', stderr_exists.getvalue())
        self.assertEqual((plugin_dir / 'plugin.json').read_bytes(), manifest_raw)
        self.assertEqual((plugin_dir / 'mcp_config.json').read_bytes(), config_raw)

        # Existing file at --plugin-output is also refused (exit code 3) and untouched.
        existing_file = plugins_dir / 'occupied-entry'
        existing_file.write_bytes(b'keep-me\n')
        stderr_file = io.StringIO()
        with contextlib.redirect_stderr(stderr_file):
            code = self.preparer.main([
                '--workbench', str(wb),
                '--python', str(py_exe),
                '--project', str(proj),
                '--plugin-output', str(existing_file),
            ])
        self.assertEqual(code, 3)
        self.assertIn('拒绝覆盖', stderr_file.getvalue())
        self.assertEqual(existing_file.read_bytes(), b'keep-me\n')

        # Explicit user_bound + custom --plugin-name writes a separate new plugin dir.
        bound_dir = plugins_dir / 'custom-model-desk'
        stdout_bound = io.StringIO()
        with contextlib.redirect_stdout(stdout_bound):
            code = self.preparer.main([
                '--workbench', str(wb),
                '--python', str(py_exe),
                '--project', str(proj),
                '--owner', 'agy-plugin-owner',
                '--session-binding', 'user_bound',
                '--session-id', 'agy-plugin-session-1',
                '--panel-url', 'http://localhost:8765',
                '--plugin-name', 'custom-model-desk',
                '--plugin-output', str(bound_dir),
            ])
        self.assertEqual(code, 0)
        bound_summary = json.loads(stdout_bound.getvalue())
        self.assertTrue(bound_summary['ok'])
        self.assertTrue(bound_summary['mutations_allowed'])
        self.assertEqual(bound_summary['session_binding'], 'user_bound')
        self.assertEqual(bound_summary['plugin_name'], 'custom-model-desk')
        bound_manifest = json.loads((bound_dir / 'plugin.json').read_text(encoding='utf-8'))
        self.assertEqual(bound_manifest['name'], 'custom-model-desk')
        bound_cfg = json.loads((bound_dir / 'mcp_config.json').read_text(encoding='utf-8'))
        b_args = bound_cfg['mcpServers']['model_desk_brain']['args']
        self.assertEqual(b_args[b_args.index('--owner') + 1], 'agy-plugin-owner')
        self.assertEqual(b_args[b_args.index('--session-binding') + 1], 'user_bound')
        self.assertEqual(b_args[b_args.index('--session-id') + 1], 'agy-plugin-session-1')
        self.assertEqual(b_args[b_args.index('--panel-url') + 1], 'http://localhost:8765')

    def test_prepare_plugin_output_rejects_invalid_targets_conflicts_and_rolls_back_partial_writes(self):
        wb = self.root / 'workbench'
        (wb / '.local-worker').mkdir(parents=True)
        (wb / '.local-worker' / 'brain_mcp_server.py').write_text('# fixture\n', encoding='utf-8')
        py_exe = self.root / 'python.exe'
        py_exe.write_text('fixture\n', encoding='utf-8')
        proj = self.root / 'project'
        plugins_dir = proj / '.agents' / 'plugins'
        plugins_dir.mkdir(parents=True)
        records_dir = proj / '.model-desk' / 'plugins'
        records_dir.mkdir(parents=True)
        gemini_dir = self.root / '.gemini' / 'antigravity' / 'plugins'
        gemini_dir.mkdir(parents=True)
        antigravity_dir = self.root / '.antigravity' / 'plugins'
        antigravity_dir.mkdir(parents=True)

        base = {'workbench': str(wb), 'python': str(py_exe), 'project': str(proj)}
        bad_cases = [
            {'output': str(proj / '.agents' / 'mcp_config.json'),
             'plugin_output': str(plugins_dir / 'model-desk-brain')},
            {'plugin_output': '.agents/plugins/model-desk-brain'},
            {'plugin_output': 'file:///C:/plugins/model-desk-brain'},
            {'plugin_output': str(self.root / 'missing_parent' / 'model-desk-brain')},
            {'plugin_output': str(py_exe / 'model-desk-brain')},
            {'plugin_output': str(plugins_dir / '..' / 'escaped')},
            {'plugin_output': str(records_dir / 'model-desk-brain')},
            {'plugin_output': str(gemini_dir / 'model-desk-brain')},
            {'plugin_output': str(antigravity_dir / 'model-desk-brain')},
            {'plugin_output': str(self.root / '.gemini')},
            {'plugin_output': str(self.root / '.antigravity')},
            {'plugin_output': str(self.root / '.model-desk')},
            {'plugin_output': str(plugins_dir / 'bad-name'), 'plugin_name': 'Bad Name'},
            {'plugin_output': str(plugins_dir / 'bad-name'), 'plugin_name': '-leading-dash'},
            {'plugin_output': str(plugins_dir / 'bad-name'), 'plugin_name': 'not_a_slug'},
            {'plugin_name': 'custom-without-plugin-output'},
            {'plugin_output': str(plugins_dir / 'hv'), 'session_binding': 'host_verified', 'session_id': 's1'},
            {'plugin_output': str(plugins_dir / 'ub'), 'session_binding': 'user_bound'},
        ]
        if os.name == 'nt':
            bad_cases.append({'plugin_output': r'\plugins\model-desk-brain'})
        for overrides in bad_cases:
            params = {**base, **overrides}
            with self.subTest(overrides=overrides), self.assertRaises(self.preparer.ConfigError):
                self.preparer.generate(**params)
        self.assertEqual(list(plugins_dir.iterdir()), [])
        self.assertEqual(list(gemini_dir.iterdir()), [])
        self.assertEqual(list(antigravity_dir.iterdir()), [])

        # CLI mutual exclusivity returns exit code 2 and creates nothing.
        stderr_conflict = io.StringIO()
        with contextlib.redirect_stderr(stderr_conflict):
            code = self.preparer.main([
                '--workbench', str(wb),
                '--python', str(py_exe),
                '--project', str(proj),
                '--output', str(proj / '.agents' / 'mcp_config.json'),
                '--plugin-output', str(plugins_dir / 'model-desk-brain'),
            ])
        self.assertEqual(code, 2)
        self.assertIn('--plugin-output', stderr_conflict.getvalue())
        self.assertEqual(list(plugins_dir.iterdir()), [])

        # Symlink parent targeting protected Antigravity global directory is rejected.
        alias = self.root / 'antigravity_plugins_alias'
        try:
            alias.symlink_to(antigravity_dir, target_is_directory=True)
        except OSError:
            alias = None
        if alias is not None:
            with self.assertRaises(self.preparer.ConfigError):
                self.preparer.generate(**base, plugin_output=str(alias / 'model-desk-brain'))
            self.assertEqual(list(antigravity_dir.iterdir()), [])

        # Failure writing first file (plugin.json) rolls back the new plugin directory.
        partial_first = plugins_dir / 'rollback-first'
        with mock.patch.object(self.preparer.os, 'fdopen', side_effect=OSError('fixture first write failure')):
            with self.assertRaises(OSError):
                self.preparer.generate(**base, plugin_output=str(partial_first))
        self.assertFalse(partial_first.exists())

        # Failure writing second file (mcp_config.json) removes both plugin.json and plugin dir.
        partial_second = plugins_dir / 'rollback-second'
        real_fdopen = self.preparer.os.fdopen
        calls = {'count': 0}

        def fail_on_second_fdopen(fd, *args, **kwargs):
            calls['count'] += 1
            if calls['count'] == 2:
                raise OSError('fixture second write failure')
            return real_fdopen(fd, *args, **kwargs)

        with mock.patch.object(self.preparer.os, 'fdopen', side_effect=fail_on_second_fdopen):
            with self.assertRaises(OSError):
                self.preparer.generate(**base, plugin_output=str(partial_second))
        self.assertFalse(partial_second.exists())
        self.assertEqual(list(plugins_dir.iterdir()), [])

    def test_generated_plugin_mcp_config_launches_real_stdio_brain_with_zero_io_and_spaced_project(self):
        spaced_project = self.root / 'my plugin app space'
        plugins_dir = spaced_project / '.agents' / 'plugins'
        plugins_dir.mkdir(parents=True)
        unrelated_cwd = self.root / 'unrelated plugin cwd'
        unrelated_cwd.mkdir()

        CountingHandler.hits = []
        counting_server = ThreadingHTTPServer(('127.0.0.1', 0), CountingHandler)
        counting_server.daemon_threads = True
        counting_thread = threading.Thread(target=counting_server.serve_forever, daemon=True)
        counting_thread.start()
        try:
            counting_url = 'http://127.0.0.1:%d' % counting_server.server_address[1]
            unknown_plugin_dir = plugins_dir / 'model-desk-brain'
            res_unknown = self.preparer.generate(
                workbench=str(HERE.parent),
                python=sys.executable,
                project=str(spaced_project),
                panel_url=counting_url,
                plugin_output=str(unknown_plugin_dir),
            )
            self.assertTrue(res_unknown['ok'])
            manifest = json.loads((unknown_plugin_dir / 'plugin.json').read_text(encoding='utf-8'))
            self.assertEqual(manifest['name'], 'model-desk-brain')
            cfg = json.loads((unknown_plugin_dir / 'mcp_config.json').read_text(encoding='utf-8'))
            entry = cfg['mcpServers']['model_desk_brain']

            client = self._track(StdioClient(
                command=[entry['command'], *entry['args']],
                cwd=unrelated_cwd,
            ))
            initialized = client.initialize()
            self.assertEqual(initialized['result']['serverInfo']['name'], 'model-desk-brain')
            tools = {tool['name'] for tool in client.list_tools()}
            self.assertEqual(tools, set(brain.TOOLS))
            self.assertNotIn('brain_wait', tools)
            self.assertNotIn('brain_wakeup_probe', tools)
            described = visible_payload(client.call('brain_describe'))
            self.assertFalse(described['connected'])
            self.assertEqual(described['context']['host']['id'], 'antigravity')
            self.assertEqual(described['context']['role'], 'brain')
            self.assertEqual(described['context']['project'], str(spaced_project))
            self.assertEqual(described['context']['session']['binding'], 'unknown')
            self.assertEqual(described['context']['session']['native']['state'], 'unknown')
            self.assertFalse(described['context']['mutations_allowed'])
            self.assertEqual(CountingHandler.hits, [])
            client.close()

            bound_plugin_dir = plugins_dir / 'model-desk-brain-bound'
            res_bound = self.preparer.generate(
                workbench=str(HERE.parent),
                python=sys.executable,
                project=str(spaced_project),
                owner='agy-plugin-owner',
                session_binding='user_bound',
                session_id='agy-plugin-chat-1',
                panel_url=counting_url,
                plugin_name='model-desk-brain-bound',
                plugin_output=str(bound_plugin_dir),
            )
            self.assertTrue(res_bound['ok'])
            bound_cfg = json.loads((bound_plugin_dir / 'mcp_config.json').read_text(encoding='utf-8'))
            bound_entry = bound_cfg['mcpServers']['model_desk_brain']
            bound_client = self._track(StdioClient(
                command=[bound_entry['command'], *bound_entry['args']],
                cwd=unrelated_cwd,
            ))
            bound_client.initialize()
            bound_desc = visible_payload(bound_client.call('brain_describe'))
            self.assertFalse(bound_desc['connected'])
            self.assertEqual(bound_desc['context']['host']['id'], 'antigravity')
            self.assertEqual(bound_desc['context']['project'], str(spaced_project))
            self.assertEqual(bound_desc['context']['owner']['id'], 'agy-plugin-owner')
            self.assertEqual(bound_desc['context']['session']['binding'], 'user_bound')
            self.assertEqual(bound_desc['context']['session']['reference'], 'agy-plugin-chat-1')
            self.assertTrue(bound_desc['context']['session']['operator_bound'])
            self.assertFalse(bound_desc['context']['session']['verified'])
            self.assertTrue(bound_desc['context']['mutations_allowed'])
            self.assertEqual(CountingHandler.hits, [])
            bound_client.close()
        finally:
            counting_server.shutdown()
            counting_server.server_close()
            counting_thread.join(timeout=5)


if __name__ == '__main__':
    unittest.main()
