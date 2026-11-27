"""DSH brain -> Codex worker -> independent review, with a local JSONL fixture."""
from pathlib import Path
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import brain_context
import brain_gateway
import codex_worker as worker
import endpoint_access
import execution_endpoints
import model_registry as registry
import panel_server as panel
import task_finalization


SESSION = '0199a213-81c0-7800-8aa1-bbab2a035a53'
FIXTURE = f"""
import json
from pathlib import Path
import sys
assert 'fixture objective' in sys.stdin.read()
Path('result.txt').write_text('verified fixture', encoding='utf-8')
events = [
    {{'type': 'thread.started', 'thread_id': {SESSION!r}}},
    {{'type': 'turn.started'}},
    {{'type': 'item.completed', 'item': {{'type': 'agent_message', 'text': 'fixture delivery'}}}},
    {{'type': 'turn.completed', 'usage': {{'input_tokens': 10, 'output_tokens': 2}}}},
]
for event in events:
    print(json.dumps(event), flush=True)
"""


class CodexExecutorTests(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.project = base / 'project'
        self.project.mkdir()
        runtime = base / 'runtime'
        runtime.mkdir()
        self.enterContext(patch.object(registry, 'HERE', runtime))
        self.enterContext(patch.object(registry, 'REGISTRY', runtime / 'models.json'))
        self.enterContext(patch.object(registry, 'RUNS', runtime / 'runs'))
        registry.write_json(registry.REGISTRY, {'default_model': '', 'models': []})
        self.settings = {'enabled': True, 'paid_allowed': True, 'enforce_paid_budget': False,
                         'enforce_model_call_limit': False}
        registry.write_json(runtime / 'workflow.json', self.settings)
        self.model = registry.upsert_model({'provider': 'codex', 'model': 'fixture-model'})
        execution_endpoints.update('codex', {'enabled': True, 'current_model': self.model['id']}, self.settings)
        self.install = {'executable': 'fixture', 'version': 'fixture', 'size': 1, 'mtime_ns': 1}
        self.enterContext(patch.object(worker, 'installation', return_value=self.install))
        self.enterContext(patch.object(worker, '_check_mxc', return_value=True))
        self.sandbox = self.enterContext(patch.object(worker, 'sandbox_preflight'))
        self.scheduled = self.enterContext(patch.object(panel.EXECUTOR, 'submit'))
        self.capability = self.connection()

    def connection(self, host='dsh', session='fixture-dsh'):
        context = brain_context.build_context(project=str(self.project), host=host, owner='fixture',
                                              role='brain', operator_session=session, session_binding='user_bound')
        registered = brain_gateway.register_connection(context.declaration())
        self.addCleanup(brain_gateway._CAPABILITIES.pop, registered['capability'], None)
        return registered['capability']

    def payload(self, request='fixture-dispatch'):
        return {'request_id': request, 'prompt': 'fixture objective', 'kind': 'edit', 'files': ['result.txt'],
                'model_id': self.model['id'], 'acceptance': ['检查 result.txt 内容']}

    def run_through_queue(self, task_id, fixture=FIXTURE):
        start_process = subprocess.Popen
        run = registry.task_dir(task_id, str(self.project))
        launch_count = []

        class LocalWorker:
            pid = 123456789

            def wait(self):
                with patch.object(sys, 'argv', ['codex_worker.py', '--run-id', task_id]):
                    return worker.main()

        def launch(args, **kwargs):
            if Path(args[1]).name == 'codex_worker.py':
                launch_count.append(args)
                self.assertEqual(args[2:], ['--run-id', task_id])
                return LocalWorker()
            return start_process(args, **kwargs)

        with patch.object(panel.subprocess, 'Popen', side_effect=launch), \
             patch.object(worker, 'command', return_value=[sys.executable, '-u', '-c', fixture]):
            panel.execute_task(task_id)
        self.assertEqual(len(launch_count), 1)
        return registry.read_task(run)

    def test_dsh_routes_once_then_independently_accepts(self):
        candidate = next(row for row in brain_gateway.handle('candidates', {}, self.capability)['models']
                         if row['model_id'] == self.model['id'])
        self.assertTrue(candidate['dispatch_ready'])
        self.assertEqual(candidate['billing_source'], 'codex-native-account')
        preview = brain_gateway.handle('route_preview', {'model_id': self.model['id']}, self.capability)
        self.assertEqual(preview['preview']['engine'], 'codex')
        request = self.payload()
        response = brain_gateway.handle('dispatch', request, self.capability)
        task_id = response['task']['task_id']
        again = brain_gateway.handle('dispatch', request, self.capability)
        self.assertTrue(again['reused'])
        self.assertEqual(again['task']['task_id'], task_id)
        self.scheduled.assert_called_once()
        task = self.run_through_queue(task_id)
        self.assertEqual(task['status'], 'completed', task.get('error'))
        self.assertEqual(task['model_calls'], None)
        self.assertEqual(task['usage']['input_tokens'], 10)
        self.assertEqual(task_finalization.view(task)['state'], 'settled')
        delivery = brain_gateway.handle('delivery', {'task_id': task_id}, self.capability)
        self.assertFalse(delivery['accepted'])
        self.assertEqual(delivery['answer'], 'fixture delivery')
        self.assertEqual(delivery['native_execution']['session_id'], SESSION)
        self.assertEqual(delivery['native_execution']['cleanup'], 'closed')
        self.assertIsNone(delivery['native_execution']['cost_cny'])
        self.assertEqual((self.project / 'result.txt').read_text(encoding='utf-8'), 'verified fixture')
        review = {'request_id': 'fixture-review', 'task_id': task_id, 'action': 'accept',
                  'criteria': [{'id': 'c1', 'status': 'pass', 'evidence': [
                      {'source': 'reviewer_file', 'detail': '独立读取 result.txt 并核对预期文本'}]}]}
        foreign = self.connection('codex', 'fixture-other')
        with self.assertRaises(brain_gateway.BrokerError):
            brain_gateway.handle('review', review, foreign)
        brain_gateway.handle('review', review, self.capability)
        self.assertTrue(brain_gateway.handle('delivery', {'task_id': task_id}, self.capability)['accepted'])

    def test_codex_host_has_same_candidate_and_gates(self):
        cap = self.connection('codex', 'same-host-fixture')
        ready = brain_gateway.handle('candidates', {}, cap)['dispatch_ready_model_ids']
        self.assertIn(self.model['id'], ready)
        for overrides in ({'paid_allowed': False}, {'enforce_paid_budget': True}, {'enforce_model_call_limit': True}):
            registry.write_json(registry.HERE / 'workflow.json', {**self.settings, **overrides})
            self.assertNotIn(self.model['id'], brain_gateway.handle('candidates', {}, cap)['dispatch_ready_model_ids'])
            with self.assertRaises(brain_gateway.BrokerError):
                brain_gateway.handle('dispatch', self.payload(), cap)
        self.scheduled.assert_not_called()

    def test_unknown_result_does_not_grant_a_retry(self):
        task_id = brain_gateway.handle('dispatch', self.payload(), self.capability)['task']['task_id']
        task = self.run_through_queue(task_id, "import sys; sys.stdin.read()")
        self.assertEqual(task['status'], 'failed')
        self.assertTrue(task['codex']['prompt_attempted'])
        self.assertTrue(task['codex']['outcome_unknown'])
        self.assertEqual(task['codex']['cleanup'], 'closed')
        with self.assertRaisesRegex(ValueError, '不能重发'):
            worker.recovery_guard(task)

    def test_sandbox_failure_never_launches_codex_turn(self):
        self.sandbox.side_effect = ValueError('fixture MXC missing')
        task_id = brain_gateway.handle('dispatch', self.payload(), self.capability)['task']['task_id']
        task = self.run_through_queue(task_id)
        self.assertEqual(task['status'], 'failed')
        self.assertFalse(task['codex']['prompt_attempted'])
        self.assertEqual(task['codex']['cleanup'], 'not_created')
        self.assertFalse((self.project / 'result.txt').exists())

    def test_profile_respects_explicit_write_scope_and_omits_credentials(self):
        policy = endpoint_access.policy_for_dispatch('edit', 'declared_files')
        state = {'kind': 'edit', 'task_policy': policy}
        (self.project / 'edit.txt').write_text('fixture', encoding='utf-8')
        (self.project / 'locked.txt').write_text('fixture', encoding='utf-8')
        opts = worker.profile_options(state, self.project, self.project,
                                      ['edit.txt', 'locked.txt'], ['locked.txt'])
        filesystem = tomllib.loads(opts[3])['permissions'][worker.PROFILE]['filesystem']
        workspace = filesystem[':workspace_roots']
        self.assertEqual(workspace['.'], 'read')
        self.assertEqual(workspace['edit.txt'], 'write')
        self.assertEqual(workspace['locked.txt'], 'read')
        self.assertEqual(workspace['.model-desk'], 'deny')
        with self.assertRaises(ValueError):
            worker.profile_options(state, self.project, self.project, ['nested/.env'], [])
        with patch.dict(worker.os.environ, {'OPENAI_API_KEY': 'mock', 'WORKBENCH_SECRET': 'mock'}):
            self.assertNotIn('OPENAI_API_KEY', worker.cli_environment())
            self.assertNotIn('WORKBENCH_SECRET', worker.cli_environment())
        args = worker.command(self.install, self.project, self.project, 'fixture-model', opts)
        self.assertEqual(args[args.index('--model') + 1], 'fixture-model')
        self.assertIn('--ignore-user-config', args)
        self.assertIn('--ephemeral', args)
        self.assertEqual(args[-1], '-')

    def test_declared_scope_refuses_new_file_before_opening_a_turn(self):
        payload = {**self.payload(), 'write_scope': 'declared_files'}
        task_id = brain_gateway.handle('dispatch', payload, self.capability)['task']['task_id']
        task = self.run_through_queue(task_id)
        self.assertEqual(task['status'], 'failed')
        self.assertIn('逐文件写入需要已有文件：result.txt', task['error'])
        self.assertFalse(task['codex']['prompt_attempted'])
        self.sandbox.assert_not_called()


if __name__ == '__main__':
    unittest.main()
