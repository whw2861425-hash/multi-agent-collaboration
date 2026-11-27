"""Isolated source checks for the Antigravity ACP executor."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import antigravity_worker as agy
import endpoint_readiness
import execution_endpoints
import executor_adapter
import executor_contract
import panel_server
import runtime_paths


class AntigravityWorkerTests(unittest.TestCase):
    def test_catalog_readiness_keeps_the_explicit_endpoint_enable_gate(self):
        spec = executor_contract.describe('antigravity')
        self.assertEqual(spec['worker'], 'antigravity_worker.run_task')
        self.assertEqual(spec['capabilities']['methods']['dispatch'], executor_adapter.STATE_SUPPORTED)
        self.assertEqual(spec['capabilities']['methods']['usage'], executor_adapter.STATE_UNSUPPORTED)
        self.assertEqual(spec['capabilities']['methods']['subagent'], executor_adapter.STATE_UNSUPPORTED)
        self.assertIn('antigravity_worker.py', panel_server.WORKER_SCRIPTS)
        with patch.object(agy, 'installation', return_value={'executable': 'agy.exe', 'version': agy.VERSION}), \
                patch.object(agy, 'catalog', return_value={'models': [{'modelId': 'x'}], 'status': 'ready'}):
            info = agy.availability()
        self.assertTrue(info['ready'])
        self.assertEqual(info['readiness']['code'], 'runtime_ready')
        self.assertFalse(execution_endpoints.defaults()['antigravity']['enabled'])

    def test_task_types_and_account_limits_are_enforced(self):
        permitted = {'paid_allowed': True, 'enforce_paid_budget': False, 'enforce_model_call_limit': False}
        agy.validate_task({'kind': 'chat'}, permitted)
        agy.validate_task({'kind': 'edit'}, permitted)
        for body, settings in [
            ({'kind': 'other'}, permitted),
            ({'kind': 'edit', 'files': ['.model-desk/records.db']}, permitted),
            ({'kind': 'edit', 'test_command': 'run'}, permitted),
            ({'kind': 'edit', 'continue_task': 'old'}, permitted),
            ({'kind': 'chat', 'test_command': 'run'}, permitted),
            ({'kind': 'chat', 'reuse_session': True}, permitted),
            ({'kind': 'chat'}, {**permitted, 'paid_allowed': False}),
            ({'kind': 'chat'}, {**permitted, 'enforce_model_call_limit': True}),
            ({'kind': 'chat'}, {**permitted, 'enforce_paid_budget': True}),
        ]:
            with self.subTest(body=body, settings=settings), self.assertRaises(ValueError):
                agy.validate_task(body, settings)

    def test_edit_requires_eligible_prepared_worktree(self):
        for plan in (None, {'eligible': False}, {'eligible': True}):
            with self.subTest(plan=plan), self.assertRaises(ValueError):
                agy._edit_workspace(Path('unused'), {'workspace': plan})

    def test_invalid_explicit_cli_path_does_not_fall_back(self):
        with patch.dict(os.environ, {runtime_paths.AGY_EXE_ENV: 'relative.exe'}), \
                patch.object(runtime_paths, 'which') as which:
            self.assertIsNone(runtime_paths.agy_executable())
            which.assert_not_called()

    def test_context_copies_only_explicit_non_sensitive_project_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project, work = root / 'project', root / 'work'
            project.mkdir()
            work.mkdir()
            (project / 'fixture.txt').write_text('known bytes', encoding='utf-8')
            (project / '.agents').mkdir()
            (project / '.agents' / 'hooks.json').write_text('{}', encoding='utf-8')
            files = agy._context_files({'project': str(project), 'readonly_files': ['fixture.txt']}, work)
            self.assertEqual(len(files), 1)
            self.assertEqual((work / 'fixture.txt').read_text(), 'known bytes')
            with self.assertRaises(ValueError):
                agy._context_files({'project': str(project), 'readonly_files': ['.agents/hooks.json']}, work)

    def test_catalog_failure_has_fixed_diagnostic(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(agy.registry, 'HERE', Path(directory)), \
                patch.object(agy, 'installation', return_value={}), \
                patch.object(agy, '_drive', side_effect=lambda job, temp, emit: emit({'type': 'error', 'code': 'agy_auth_required'})):
            with self.assertRaises(endpoint_readiness.DiagnosticError) as caught:
                agy.refresh_catalog()
            self.assertEqual(caught.exception.code, 'agy_auth_required')
            self.assertEqual(agy.catalog()['models'], [])

    def test_only_a_listed_native_model_can_be_selected(self):
        settings = {'execution_agent': 'dsh'}
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(agy.registry, 'HERE', Path(directory)), \
                patch.object(agy.registry, 'REGISTRY', Path(directory) / 'models.json'):
            agy.registry.write_json(Path(directory) / agy.CATALOG, {'release': agy.CLI_SHA512,
                'status': 'ready', 'models': [{'modelId': 'fixture-model', 'name': 'Fixture model'}]})
            row = execution_endpoints.update('antigravity', {'native_model': 'fixture-model'}, settings)
            model = agy.registry.get_model(row['current_model'])
            self.assertEqual(model['default_agent'], 'antigravity')
            self.assertFalse(row['enabled'])
            self.assertIsNone(model['pricing_cny'])
            with self.assertRaises(ValueError):
                execution_endpoints.update('antigravity', {'native_model': 'not-in-catalog'}, settings)


@unittest.skipUnless(shutil.which('node'), 'Node.js required')
class AntigravityBridgeTests(unittest.TestCase):
    def test_native_hook_can_load_from_a_different_working_directory(self):
        with tempfile.TemporaryDirectory(prefix='agy hook ') as directory:
            root = Path(directory).resolve()
            profile = root / 'profile'
            profile.mkdir()
            agy._configure_guard(profile)
            hooks = json.loads((profile / 'config' / 'hooks.json').read_text(encoding='utf-8'))
            command = hooks['modeldesk-protection']['PreInvocation'][0]['command']
            process = subprocess.run(command, cwd=root, input='{}', shell=True,
                                     capture_output=True, encoding='utf-8', check=True, timeout=10)
            self.assertEqual(json.loads(process.stdout), {'terminationBehavior': 'terminate'})

    def _run(self, scenario, action='task', cancelled=False, kind='chat'):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            install = {'executable': 'agy.exe',
                       'acpx': str(ROOT / 'tests' / 'fixtures' / 'antigravity-acpx.mjs')}
            job = agy._job(root, install, action, 'test', 5, kind=kind)
            work = Path(job['cwd'])
            job['revision'] = agy._configure_guard(Path(job['profile']))
            fixture = work / 'fixture.txt'
            fixture.write_text('fixed fixture', encoding='utf-8')
            prompt = root / 'prompt.txt'
            prompt.write_text('Read the fixture', encoding='utf-8')
            job.update({
                'scenario': scenario, 'cancel_file': str(root / 'cancelled.flag'), 'prompt_file': str(prompt),
                'files': [os.path.normcase(str(fixture))], 'model': 'fixture-model',
                'attempt_file': str(root / 'attempt.flag'), 'guard_evidence': str(root / 'guard.jsonl'),
            })
            if cancelled:
                Path(job['cancel_file']).touch()
            path = root / 'job.json'
            path.write_text(json.dumps(job), encoding='utf-8')
            run = subprocess.run(['node', str(agy.RUNTIME / 'run-antigravity.mjs'), str(path)],
                                 capture_output=True, encoding='utf-8', timeout=15)
            self.assertEqual(run.stderr, '')
            self.assertFalse((work / '.agents').exists())
            if kind == 'edit':
                self.assertEqual((work / 'changed.txt').read_text(), 'fixture edit')
                self.assertFalse((work / '.model-desk').exists())
            return run.returncode, [json.loads(line) for line in run.stdout.splitlines()], Path(job['attempt_file']).exists()

    def test_catalog_never_sends_a_prompt(self):
        code, events, attempted = self._run('catalog', action='catalog')
        self.assertEqual(code, 0)
        self.assertFalse(attempted)
        self.assertEqual([event['type'] for event in events], ['catalog', 'cleanup'])

    def test_permission_requires_exact_native_guard_evidence(self):
        code, events, attempted = self._run('guarded')
        self.assertEqual(code, 1)
        self.assertTrue(attempted)
        self.assertEqual([e['allowed'] for e in events if e['type'] == 'permission'], [True, False])
        result = next(e for e in events if e['type'] == 'result')
        self.assertEqual(result['reason'], 'tool_denied')

    def test_edit_can_write_and_names_record_denial_in_parent_proof(self):
        for scenario in ('success', 'record_denied', 'replay', 'wrong_session'):
            with self.subTest(scenario=scenario):
                code, events, attempted = self._run(scenario, kind='edit')
                self.assertEqual(code, int(scenario != 'success'))
                self.assertTrue(attempted)
                proof = next(e for e in events if e['type'] == 'protection')
                self.assertTrue(proof['paired_invocations'])
                self.assertEqual(proof['source'], 'model-desk-record-protection')
                self.assertEqual(proof['scope'], 'global')
                self.assertEqual(proof['session_id'], 'fixture-session')
                self.assertEqual(proof['approved_writes'], 1)
                if scenario == 'record_denied':
                    self.assertEqual(proof['denials'], [{'tool': 'write_file', 'reason': 'record_path'}])

    def test_edit_guard_path_and_tool_matrix(self):
        code, events, attempted = self._run('guard_matrix', kind='edit')
        self.assertEqual(code, 1)
        self.assertTrue(attempted)
        proof = next(e for e in events if e['type'] == 'protection')
        self.assertEqual(proof['denied_tools'],
                         ['mcp_tool', 'read_url', 'unsandboxed', 'run_command', 'update_steps'])
        self.assertEqual(proof['allowed_commands'], 0)
        self.assertEqual([e['reason'] for e in proof['denials'] if e['tool'] == 'run_command'], [
            'command_shell', 'command_path', 'command_path', 'command_path',
            'command_not_allowed', 'command_not_allowed', 'command',
        ])

    def test_edit_command_requires_matching_one_use_receipt(self):
        for scenario, expected in [
            ('command_success', [True]),
            ('command_receipts', [False] * 5 + [True, False, False, True]),
        ]:
            with self.subTest(scenario=scenario):
                code, events, attempted = self._run(scenario, kind='edit')
                self.assertEqual(code, int(not all(expected)))
                self.assertTrue(attempted)
                permissions = [e for e in events if e['type'] == 'permission' and e.get('kind') != 'edit']
                self.assertEqual([e['allowed'] for e in permissions], expected)
                proof = next(e for e in events if e['type'] == 'protection')
                self.assertTrue(proof['paired_invocations'])
                self.assertEqual(proof['denied_tools'], [])
                self.assertEqual(proof['allowed_commands'], sum(expected))

    def test_chat_guard_denies_commands_and_accepts_progress(self):
        code, events, attempted = self._run('command_chat')
        self.assertEqual(code, 1)
        self.assertTrue(attempted)
        proof = next(e for e in events if e['type'] == 'protection')
        self.assertEqual(proof['denials'], [{'tool': 'run_command', 'reason': 'read_only'}])
        self.assertEqual(proof['allowed_commands'], 0)

    def test_nominal_end_turn_without_guard_is_unknown(self):
        for scenario in ('missing_guard', 'partial_guard'):
            with self.subTest(scenario=scenario):
                code, events, attempted = self._run(scenario)
                self.assertEqual(code, 1)
                self.assertTrue(attempted)
                result = next(e for e in events if e['type'] == 'result')
                self.assertEqual(result['status'], 'failed')
                self.assertTrue(result['outcome_unknown'])

    def test_native_http_error_overrules_a_normal_acp_stop(self):
        code, events, attempted = self._run('provider_error')
        self.assertEqual(code, 1)
        self.assertTrue(attempted)
        result = next(e for e in events if e['type'] == 'result')
        self.assertEqual((result['status'], result['reason'], result['http']),
                         ('failed', 'provider_error', 403))

    def test_native_evidence_allows_read_only_completion(self):
        code, events, attempted = self._run('success')
        self.assertEqual(code, 0)
        self.assertTrue(attempted)
        result = next(e for e in events if e['type'] == 'result')
        self.assertEqual(result, {'type': 'result', 'status': 'completed', 'reads': 1, 'outcome_unknown': False})
        protection = next(e for e in events if e['type'] == 'protection')
        self.assertTrue(protection['paired_invocations'])
        self.assertEqual(protection['approved_reads'], 1)
        self.assertEqual(events[-1], {'type': 'cleanup', 'state': 'closed'})

    def test_worker_records_scoped_completion_and_does_not_modify_the_project(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            project, run = root / 'project', root / 'run'
            project.mkdir()
            run.mkdir()
            source = project / 'fixture.txt'
            source.write_text('known bytes', encoding='utf-8')
            (run / 'prompt.txt').write_text('Read the staged fixture', encoding='utf-8')
            state = {'id': 'test-worker', 'kind': 'chat', 'project': str(project), 'timeout': 5,
                     'readonly_files': ['fixture.txt']}
            model = {'provider': 'antigravity', 'model': 'fixture-model'}
            install = {'executable': 'agy.exe', 'node': shutil.which('node'),
                       'acpx': str(ROOT / 'tests' / 'fixtures' / 'antigravity-acpx.mjs')}
            settings = {'paid_allowed': True, 'enforce_paid_budget': False, 'enforce_model_call_limit': False}
            def update(_path, **fields):
                state.update(fields)
                return state
            with patch.object(agy.workflow_settings, 'snapshot', return_value=settings), \
                    patch.object(panel_server, 'scope_gate'), patch.object(agy, 'installation', return_value=install), \
                    patch.object(agy, 'availability', return_value={'ready': True}), \
                    patch.object(agy.registry, 'patch_task', side_effect=update), \
                    patch.object(agy.delegation_policy, 'record_executor'):
                self.assertEqual(agy.run_task(run, state, model), 0)
            self.assertEqual(state['status'], 'completed')
            self.assertTrue(state['antigravity']['protection_verified'])
            self.assertEqual(state['antigravity']['cleanup'], 'closed')
            self.assertTrue((run / agy.ATTEMPT).is_file())
            self.assertEqual(list(project.iterdir()), [source])
            self.assertEqual(source.read_text(encoding='utf-8'), 'known bytes')

    def test_cancellation_before_and_after_send(self):
        for before in (True, False):
            with self.subTest(before=before):
                code, events, attempted = self._run('cancel', cancelled=before)
                self.assertEqual(code, 0)
                self.assertEqual(attempted, not before)
                result = next(e for e in events if e['type'] == 'result')
                self.assertEqual(result['status'], 'cancelled')
                self.assertEqual(result['outcome_unknown'], not before)
                self.assertEqual(any(e['type'] == 'cancel_dispatched' for e in events), not before)
                self.assertEqual(events[-1]['state'], 'not_created' if before else 'closed')


if __name__ == '__main__':
    unittest.main()
