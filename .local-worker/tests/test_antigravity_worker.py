"""Isolated source checks for the Antigravity ACP executor."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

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
    def test_temporary_profile_preserves_only_when_requested(self):
        keep = {'value': False}
        with agy._temporary_profile('modeldesk-agy-test-', preserve=lambda: keep['value']) as kept:
            Path(kept, 'marker').write_text('x', encoding='utf-8')
            keep['value'] = True
        try:
            self.assertTrue(kept.is_dir())
            self.assertTrue((kept / 'marker').is_file())
        finally:
            shutil.rmtree(kept, ignore_errors=True)
        with agy._temporary_profile('modeldesk-agy-test-') as removed:
            path = removed
        self.assertFalse(path.exists())

    def _recovery_fixture(self, root, **task_overrides):
        project = root / 'project'
        run = project / '.model-desk/runs/fixture'
        run.mkdir(parents=True, exist_ok=True)
        recovery = root / 'modeldesk-agy-task-fixture'
        recovery.mkdir(exist_ok=True)
        install = {'node': 'node.exe', 'acpx': 'fixture.mjs', 'executable': 'agy.exe'}
        job = agy._job(recovery, install, 'task', 'fixture', 0)
        job['attempt_file'] = str(run / agy.ATTEMPT)
        (run / agy.ATTEMPT).touch()
        Path(job['native_log']).touch()
        state_file = Path(job['state_dir']) / 'sessions' / (job['session_key'] + '.json')
        state_file.parent.mkdir(parents=True, exist_ok=True)
        record = {
            'acpx_record_id': job['session_key'],
            'acp_session_id': 'fixture-session',
            'cwd': job['cwd'],
            'pid': 17,
            'closed': False,
            'agent_argv': [
                'agy.exe', 'acp', '--disable-telemetry', '--sandbox',
                '--log-file', job['native_log'], '--gemini-dir', job['profile'],
                '--app-data-dir', 'antigravity-cli',
            ],
        }
        agy.registry.write_json(recovery / 'antigravity-job.json', job)
        agy.registry.write_json(state_file, record)
        task = {
            'id': 'fixture',
            'project': str(project),
            'engine': 'antigravity',
            'kind': 'chat',
            'status': 'failed',
            'launcher_pid': 16,
            'created_at': '2026-11-28T07:55:00+00:00',
            'ended_at': '2026-11-28T08:00:00+00:00',
            'antigravity': {
                'cleanup': 'unknown',
                'prompt_attempted': True,
                'outcome_unknown': True,
                'session_id': 'fixture-session',
            },
        }
        task.update(task_overrides)
        agy.registry.write_json(run / 'task.json', task)
        (run / agy.EVENTS).write_text(
            '{"type":"process","pid":17}\n{"type":"session","id":"fixture-session"}\n',
            encoding='utf-8',
        )
        return project, run, recovery, install, state_file

    def _close_recovery_session(self, job, _temp, emit):
        self.assertEqual(job['action'], 'finalize')
        self.assertNotIn('prompt_file', job)
        emit({'type': 'finalize', 'session_key': job['session_key'],
              'session_id': job['expected_session_id'], 'state': 'closed'})
        return 0

    def test_recovery_requires_original_job_and_preserves_unknown_outcome(self):
        import psutil

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            project, run, recovery, install, state_file = self._recovery_fixture(root, ended_at=None)
            original = agy.registry.read_json(state_file)
            with patch.object(agy.tempfile, 'gettempdir', return_value=str(root)), \
                 patch.object(agy, 'installation', return_value=install), \
                 patch.object(psutil, 'Process', side_effect=psutil.NoSuchProcess(17)), \
                 patch.object(agy, '_drive', return_value=0) as drive:
                agy.registry.write_json(state_file, {**original, 'acp_session_id': 'foreign-session'})
                with self.assertRaisesRegex(ValueError, '身份不一致'):
                    agy.finalize_session('fixture', str(project), recovery)
                drive.assert_not_called()

                agy.registry.write_json(state_file, original)
                with self.assertRaisesRegex(ValueError, '有效关闭回执'):
                    agy.finalize_session('fixture', str(project), recovery)
                self.assertEqual(agy.registry.read_task(run)['antigravity']['cleanup'], 'unknown')

                drive.side_effect = self._close_recovery_session
                agy.finalize_session('fixture', str(project), recovery)
            result = agy.registry.read_task(run)
            self.assertEqual(result['status'], 'failed')
            self.assertEqual(result['antigravity']['cleanup'], 'closed')
            self.assertTrue(result['antigravity']['outcome_unknown'])

    def test_recovery_allows_post_end_pid_reuse_without_stopping_processes(self):
        import psutil

        ended = datetime(2026, 11, 28, 8, 0, tzinfo=timezone.utc)
        recycled = ended.timestamp() + agy.PID_REUSE_CLOCK_TOLERANCE_SECONDS + 1
        cases = (
            ('timezone offset and both PIDs reused', ended.astimezone(timezone(timedelta(hours=8))), recycled),
            ('process exits during lookup', ended, psutil.NoSuchProcess(17)),
        )
        for label, ended_at, native_creation in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                project, run, recovery, install, _ = self._recovery_fixture(root, ended_at=ended_at.isoformat())
                launcher = Mock(spec=psutil.Process)
                launcher.create_time.return_value = recycled
                native = Mock(spec=psutil.Process)
                if isinstance(native_creation, psutil.NoSuchProcess):
                    native.create_time.side_effect = native_creation
                else:
                    native.create_time.return_value = native_creation
                processes = {16: launcher, 17: native}

                with patch.object(agy.tempfile, 'gettempdir', return_value=str(root)), \
                     patch.object(agy, 'installation', return_value=install), \
                     patch.object(psutil, 'Process', side_effect=processes.__getitem__), \
                     patch.object(agy, '_drive', side_effect=self._close_recovery_session) as drive:
                    result = agy.finalize_session('fixture', str(project), recovery)
                drive.assert_called_once()
                self.assertEqual(result, {'task_id': 'fixture', 'cleanup': 'closed', 'model_called': False})
                for process in processes.values():
                    process.kill.assert_not_called()
                    process.terminate.assert_not_called()
                state = agy.registry.read_task(run)
                self.assertEqual(state['status'], 'failed')
                self.assertEqual(state['antigravity']['cleanup'], 'closed')
                self.assertTrue(state['antigravity']['outcome_unknown'])
                with self.assertRaisesRegex(ValueError, '禁止重发'):
                    agy.recovery_guard(state)

    def test_recovery_refuses_pids_without_evidence_of_reuse(self):
        import psutil

        ended = datetime(2026, 11, 28, 8, 0, tzinfo=timezone.utc).timestamp()
        boundary = ended + agy.PID_REUSE_CLOCK_TOLERANCE_SECONDS
        reused = ended + 900
        cases = (
            ('launcher still alive', {}, ended - 1, reused),
            ('native still alive', {}, reused, ended - 1),
            ('within clock tolerance', {}, reused, ended + 5),
            ('at clock tolerance boundary', {}, reused, boundary),
            ('missing end time', {'ended_at': None}, reused, reused),
            ('naive end time', {'ended_at': '2026-11-28T08:00:00'}, reused, reused),
            ('invalid end time', {'ended_at': 'invalid'}, reused, reused),
            ('end precedes start', {'started_at': '2026-11-28T08:01:00+00:00'}, reused, reused),
            ('process lookup denied', {}, reused, psutil.AccessDenied(17)),
            ('zombie process', {}, reused, psutil.ZombieProcess(17)),
            ('creation time unavailable', {}, reused, None),
            ('non-finite creation time', {}, reused, float('inf')),
        )
        for label, overrides, launcher_time, native_time in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                project, run, recovery, install, _ = self._recovery_fixture(root, **overrides)
                launcher = Mock(spec=psutil.Process)
                launcher.create_time.return_value = launcher_time
                native = Mock(spec=psutil.Process)
                native.create_time.return_value = native_time

                def lookup(pid):
                    if pid == 16:
                        return launcher
                    if isinstance(native_time, psutil.Error):
                        raise native_time
                    return native

                with patch.object(agy.tempfile, 'gettempdir', return_value=str(root)), \
                     patch.object(agy, 'installation', return_value=install), \
                     patch.object(psutil, 'Process', side_effect=lookup), \
                     patch.object(agy, '_drive') as drive:
                    with self.assertRaisesRegex(ValueError, '原会话仍可能存活'):
                        agy.finalize_session('fixture', str(project), recovery)
                drive.assert_not_called()
                self.assertEqual(agy.registry.read_task(run)['antigravity']['cleanup'], 'unknown')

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

    def test_catalog_preserves_real_thought_levels_and_marks_missing_as_unknown_or_unconfigurable(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(agy.registry, 'HERE', Path(directory)):
            agy.registry.write_json(Path(directory) / agy.CATALOG, {
                'release': agy.CLI_SHA512,
                'status': 'ready',
                'models': [
                    {
                        'modelId': 'm-four',
                        'name': 'Four Level',
                        'thought_level': {
                            'status': 'supported',
                            'default_value': 'high',
                            'options': [{'value': v, 'name': v.upper()} for v in ('low', 'medium', 'high', 'xhigh')],
                        },
                    },
                    {
                        'modelId': 'm-three',
                        'name': 'Three Level',
                        'thought_level': {
                            'status': 'supported',
                            'default_value': 'medium',
                            'options': [{'value': v, 'name': v.upper()} for v in ('low', 'medium', 'high')],
                        },
                    },
                    {
                        'modelId': 'm-none',
                        'name': 'Unconfigurable',
                        'thought_level': {'status': 'unconfigurable', 'options': []},
                    },
                    {'modelId': 'm-legacy', 'name': 'Legacy Catalog Row'},
                ],
            })
            by_id = {row['modelId']: row for row in agy.catalog()['models']}
            self.assertEqual(by_id['m-four']['thought_level']['status'], 'supported')
            self.assertEqual(by_id['m-four']['thought_level']['levels'], ['low', 'medium', 'high', 'xhigh'])
            self.assertEqual(by_id['m-four']['thought_level']['default_value'], 'high')
            self.assertEqual(by_id['m-three']['thought_level']['levels'], ['low', 'medium', 'high'])
            self.assertEqual(by_id['m-none']['thought_level']['status'], 'unconfigurable')
            self.assertFalse(by_id['m-none']['thought_level']['configurable'])
            self.assertEqual(by_id['m-legacy']['thought_level']['status'], 'unknown')
            self.assertEqual(by_id['m-legacy']['thought_level']['levels'], [])

            self.assertEqual(agy.validate_thought_level('m-four', 'xhigh'), 'xhigh')
            self.assertEqual(agy.validate_thought_level('m-three', 'high'), 'high')
            for mid in ('m-four', 'm-three', 'm-none', 'm-legacy'):
                self.assertEqual(agy.validate_thought_level(mid, 'default'), 'default')
                self.assertEqual(agy.validate_thought_level(mid, None), 'default')
            for mid, level in [('m-three', 'xhigh'), ('m-none', 'low'), ('m-legacy', 'high'), ('m-four', '../bad')]:
                with self.subTest(mid=mid, level=level), self.assertRaises(ValueError):
                    agy.validate_thought_level(mid, level)

    def test_legacy_model_and_task_snapshot_precedence(self):
        legacy_row = {'provider': 'antigravity', 'model': 'm-legacy'}
        view = agy.model_thought_view(legacy_row, entry={'modelId': 'm-legacy', 'name': 'Legacy'})
        self.assertEqual(view['requested'], 'default')
        self.assertTrue(view['is_default'])
        self.assertEqual(view['catalog_status'], 'unknown')
        self.assertTrue(view['valid_for_catalog'])

        self.assertEqual(agy.task_thought_level({'id': 'legacy-task', 'model_snapshot': {'thought_level': 'xhigh'}}), 'default')
        frozen_state = {'id': 'queued-task', 'antigravity_thought_level': 'high'}
        self.assertEqual(agy.task_thought_level(frozen_state), 'high')
        frozen_default = {'id': 'queued-default', 'antigravity_thought_level': 'default'}
        self.assertEqual(agy.task_thought_level(frozen_default), 'default')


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

    def _run(self, scenario, action='task', cancelled=False, kind='chat', extra_job=None):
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
            if extra_job:
                job.update(extra_job)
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

    def test_recovery_only_closes_matching_session_without_a_prompt(self):
        code, events, attempted = self._run('close_ok', action='finalize',
                                            extra_job={'expected_session_id': 'fixture-session'})
        self.assertEqual(code, 0)
        self.assertFalse(attempted)
        self.assertEqual(events[0], {'type': 'finalize', 'session_key': 'modeldesk-agy-test',
                                     'session_id': 'fixture-session', 'state': 'closed'})
        for scenario, session in [('close_failed', 'fixture-session'), ('wrong_id', 'other-session')]:
            with self.subTest(scenario=scenario):
                code, events, attempted = self._run(scenario, action='finalize',
                                                    extra_job={'expected_session_id': session})
                self.assertNotEqual(code, 0)
                self.assertFalse(attempted)
                self.assertNotIn('finalize', [event['type'] for event in events])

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

    def test_catalog_queries_per_model_thought_levels_in_empty_session(self):
        fixture_models = [
            {'modelId': 'm-four', 'name': 'Four', 'defaultThought': 'high', 'levels': ['low', 'medium', 'high', 'xhigh']},
            {'modelId': 'm-three', 'name': 'Three', 'defaultThought': 'medium', 'levels': ['low', 'medium', 'high']},
            {'modelId': 'm-unconf', 'name': 'Unconfigurable', 'noThoughtOption': True},
            {'modelId': 'm-unknown', 'name': 'Unknown', 'noConfigOptions': True},
        ]
        code, events, attempted = self._run('catalog', action='catalog', extra_job={'fixture_models': fixture_models})
        self.assertEqual(code, 0)
        self.assertFalse(attempted)
        self.assertEqual([e['type'] for e in events], ['catalog', 'cleanup'])
        self.assertEqual(events[-1], {'type': 'cleanup', 'state': 'closed'})
        by_id = {row['modelId']: row['thought_level'] for row in events[0]['models']}
        self.assertEqual(by_id['m-four']['status'], 'supported')
        self.assertEqual(by_id['m-four']['levels'], ['low', 'medium', 'high', 'xhigh'])
        self.assertEqual(by_id['m-four']['default_value'], 'high')
        self.assertEqual(by_id['m-three']['status'], 'supported')
        self.assertEqual(by_id['m-three']['levels'], ['low', 'medium', 'high'])
        self.assertEqual(by_id['m-three']['default_value'], 'medium')
        self.assertEqual(by_id['m-unconf']['status'], 'unconfigurable')
        self.assertEqual(by_id['m-unconf']['levels'], [])
        self.assertEqual(by_id['m-unknown']['status'], 'unknown')
        self.assertEqual(by_id['m-unknown']['levels'], [])

    def test_explicit_thought_level_and_native_default_emit_distinct_acp_receipts(self):
        fixture_models = [
            {'modelId': 'm-base', 'name': 'Base', 'defaultThought': 'high', 'levels': ['low', 'medium', 'high', 'xhigh']},
            {'modelId': 'm-alt', 'name': 'Alt', 'defaultThought': 'medium', 'levels': ['low', 'medium', 'high']},
        ]
        # Explicit level after switching base model via setConfigOption('model') then setConfigOption('thought_level').
        code, events, attempted = self._run(
            'success',
            extra_job={'model': 'm-alt', 'thought_level': 'high', 'fixture_models': fixture_models},
        )
        self.assertEqual(code, 0)
        self.assertTrue(attempted)
        receipt = next(e for e in events if e['type'] == 'thought_level')
        self.assertEqual((receipt['requested'], receipt['applied'], receipt['verified'], receipt['model'], receipt['source']),
                         ('high', 'high', True, 'm-alt', 'acp_set_config_option'))
        self.assertEqual(events[-1], {'type': 'cleanup', 'state': 'closed'})

        # Native default: requested='default', ACP observed applied='high'.
        code_def, events_def, attempted_def = self._run(
            'success',
            extra_job={'model': 'm-base', 'thought_level': 'default', 'fixture_models': fixture_models},
        )
        self.assertEqual(code_def, 0)
        self.assertTrue(attempted_def)
        receipt_def = next(e for e in events_def if e['type'] == 'thought_level')
        self.assertEqual((receipt_def['requested'], receipt_def['applied'], receipt_def['verified'], receipt_def['model']),
                         ('default', 'high', True, 'm-base'))
        self.assertEqual(receipt_def['source'], 'acp_config_options')

    def test_explicit_thought_level_verification_failure_exits_before_send_and_closes_cleanly(self):
        fixture_models = [
            {'modelId': 'm-three', 'name': 'Three', 'defaultThought': 'high', 'levels': ['low', 'medium', 'high']},
        ]
        cases = [
            ('success', 'xhigh', 'thought_level_unavailable'),
            ('thought_set_mismatch', 'low', 'thought_level_mismatch'),
            ('thought_set_unverified', 'low', 'thought_level_unverified'),
            ('thought_set_model_drift', 'low', 'model_mismatch'),
            ('no_set_config_option', 'low', 'thought_level_unsupported'),
        ]
        for scenario, level, expected_reason in cases:
            with self.subTest(scenario=scenario, level=level):
                code, events, attempted = self._run(
                    scenario,
                    extra_job={'model': 'm-three', 'thought_level': level, 'fixture_models': fixture_models},
                )
                self.assertEqual(code, 1)
                self.assertFalse(attempted)
                err = next(e for e in events if e['type'] == 'error')
                self.assertEqual(err.get('reason'), expected_reason)
                self.assertFalse(err.get('outcome_unknown'))
                self.assertEqual(events[-1], {'type': 'cleanup', 'state': 'closed'})

    def test_worker_honors_frozen_task_thought_snapshot_and_records_presend_mismatch(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            project, run = root / 'project', root / 'run'
            project.mkdir()
            run.mkdir()
            source = project / 'fixture.txt'
            source.write_text('known bytes', encoding='utf-8')
            (run / 'prompt.txt').write_text('Read the staged fixture', encoding='utf-8')
            # Task snapshot froze 'medium'; later model registry changed to 'xhigh'.
            state = {'id': 'test-thought-snap', 'kind': 'chat', 'project': str(project), 'timeout': 5,
                     'readonly_files': ['fixture.txt'], 'antigravity_thought_level': 'medium'}
            latest_model = {'provider': 'antigravity', 'model': 'fixture-model', 'thought_level': 'xhigh'}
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
                self.assertEqual(agy.run_task(run, state, latest_model), 0)
            self.assertEqual(state['status'], 'completed')
            self.assertEqual(state['antigravity_thought_level'], 'medium')
            self.assertEqual(state['antigravity_thought_receipt']['requested'], 'medium')
            self.assertEqual(state['antigravity_thought_receipt']['applied'], 'medium')
            self.assertTrue(state['antigravity_thought_receipt']['verified'])
            self.assertEqual(state['summary'], 'Antigravity 原生账户费用未知')
            self.assertTrue(state['antigravity']['protection_verified'])
            self.assertEqual(state['antigravity']['cleanup'], 'closed')

            # Pre-send mismatch fails without prompt_attempted, with clean close and explicit receipt.
            run_fail = root / 'run-fail'
            run_fail.mkdir()
            (run_fail / 'prompt.txt').write_text('Read the staged fixture', encoding='utf-8')
            fail_state = {'id': 'test-thought-fail', 'kind': 'chat', 'project': str(project), 'timeout': 5,
                          'readonly_files': ['fixture.txt'], 'antigravity_thought_level': 'xhigh'}
            real_job = agy._job
            def job_with_mismatch(*args, **kwargs):
                built = real_job(*args, **kwargs)
                built['scenario'] = 'thought_set_mismatch'
                return built
            def update_fail(_path, **fields):
                fail_state.update(fields)
                return fail_state
            with patch.object(agy.workflow_settings, 'snapshot', return_value=settings), \
                    patch.object(panel_server, 'scope_gate'), patch.object(agy, 'installation', return_value=install), \
                    patch.object(agy, 'availability', return_value={'ready': True}), \
                    patch.object(agy, '_job', side_effect=job_with_mismatch), \
                    patch.object(agy.registry, 'patch_task', side_effect=update_fail), \
                    patch.object(agy.delegation_policy, 'record_executor'):
                self.assertEqual(agy.run_task(run_fail, fail_state, latest_model), 1)
            self.assertEqual(fail_state['status'], 'failed')
            self.assertFalse(fail_state['antigravity']['prompt_attempted'])
            self.assertFalse(fail_state['antigravity']['outcome_unknown'])
            self.assertEqual(fail_state['antigravity']['cleanup'], 'closed')
            self.assertFalse((run_fail / agy.ATTEMPT).exists())
            self.assertEqual(fail_state['antigravity_thought_receipt']['requested'], 'xhigh')
            self.assertEqual(fail_state['antigravity_thought_receipt']['applied'], 'high')
            self.assertFalse(fail_state['antigravity_thought_receipt']['verified'])
            self.assertIn('thought_level_mismatch', fail_state['error'])


if __name__ == '__main__':
    unittest.main()
