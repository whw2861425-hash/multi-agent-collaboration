from pathlib import Path
from http.server import ThreadingHTTPServer
import json
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import collaboration_status as status
import brain_mcp_server as brain
import panel_server as panel


class StartupStatusTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.project = self.temp.name
        runtime_home = tempfile.TemporaryDirectory()
        self.addCleanup(runtime_home.cleanup)
        self.runtime_file = Path(runtime_home.name) / '.local-worker' / 'panel-runtime.json'
        self.runtime_file.parent.mkdir()
        runtime_patch = mock.patch.object(status, 'RUNTIME_FILE', self.runtime_file)
        self.addCleanup(runtime_patch.stop)
        runtime_patch.start()
        self.settings = {'enabled': True, 'readable': True, 'model_scope': 'local_only', 'paid_allowed': False}
        self.candidates = {'workflow': self.settings, 'dispatch_ready_model_ids': ['home'],
                           'models': [{'model_id': 'home', 'name': 'Qwen', 'engine': 'pi', 'dispatch_ready': True,
                                       'capability_notes': 'DO_NOT_EXPORT', 'api_key': 'DO_NOT_EXPORT'}]}

    def call(self, settings=None, candidates=None, project=None):
        with mock.patch.object(status.workflow_settings, 'snapshot', return_value=settings or self.settings), \
             mock.patch.object(status.brain_gateway, '_candidates', return_value=candidates if candidates is not None else self.candidates) as read:
            result = status.snapshot(self.project if project is None else project)
        self.assertEqual(list(Path(self.project).iterdir()), [], 'no project records or Git initialized')
        return result, read

    def test_same_formatter_as_native_brain_and_no_private_candidate_fields(self):
        self.assertIs(status.build_signal, brain._preflight_signal)
        data, read = self.call()
        self.assertEqual(data['user_signal']['state'], 'ready')
        self.assertIn('Qwen', data['user_signal']['text'])
        self.assertEqual(data['project'], str(Path(self.project).resolve()))
        self.assertFalse(data['host_verified'])
        self.assertNotIn('DO_NOT_EXPORT', json.dumps(data))
        self.assertFalse(data['model_called'])
        self.assertFalse(data['task_dispatched'])
        self.assertFalse(data['service_started'])
        self.assertEqual(data['candidate_source'], 'local')
        self.assertIn('本进程预检', data['user_signal']['text'])
        read.assert_called_once_with(None, {})

    def test_disabled_and_unreadable_do_not_probe_execution_agents(self):
        for settings, state in [({**self.settings, 'enabled': False}, 'disabled'),
                                ({**self.settings, 'readable': False}, 'unavailable')]:
            data, read = self.call(settings=settings)
            self.assertEqual(data['user_signal']['state'], state)
            read.assert_not_called()

    def test_project_never_falls_back_to_cwd_or_installation(self):
        for project in ['', 'relative-project', str(Path(self.project) / 'not-created')]:
            data, read = self.call(project=project)
            self.assertIsNone(data['project'])
            self.assertEqual(data['user_signal']['state'], 'unavailable')
            self.assertIn('缺少可信', data['user_signal']['text'])
            read.assert_not_called()

    def test_enabled_without_dispatchable_model_is_not_green(self):
        data, _ = self.call(candidates={'workflow': self.settings, 'models': [], 'dispatch_ready_model_ids': []})
        self.assertEqual(data['user_signal']['state'], 'no_executor')
        self.assertNotIn('已就绪', data['user_signal']['text'])

    def test_candidate_snapshot_wins_when_switch_changes_during_preflight(self):
        data, _ = self.call(candidates={**self.candidates, 'workflow': {**self.settings, 'enabled': False}})
        self.assertEqual(data['user_signal']['state'], 'disabled')

    def test_candidate_failure_does_not_expose_raw_exception_or_claim_ready(self):
        with mock.patch.object(status.workflow_settings, 'snapshot', return_value=self.settings), \
             mock.patch.object(status.brain_gateway, '_candidates', side_effect=RuntimeError('DO_NOT_EXPORT')):
            data = status.snapshot(self.project)
        self.assertEqual(data['user_signal']['state'], 'unavailable')
        self.assertNotIn('DO_NOT_EXPORT', json.dumps(data))

    def test_cli_uses_running_panels_candidates_and_rejects_foreign_installation(self):
        panel_rows = {**self.candidates, 'dispatch_ready_model_ids': ['native'],
                      'models': [{'model_id': 'native', 'name': 'DSH 模型', 'engine': 'dsh',
                                  'dispatch_ready': True, 'api_key': 'DO_NOT_EXPORT'}]}
        with ThreadingHTTPServer(('127.0.0.1', 0), panel.Handler) as server:
            self.runtime_file.write_text(
                json.dumps({'url': f'http://127.0.0.1:{server.server_port}'}), encoding='utf-8')
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(thread.join, 2)
            try:
                with mock.patch.object(status.workflow_settings, 'snapshot', return_value=self.settings), \
                     mock.patch.object(status.brain_gateway, '_candidates', return_value=panel_rows) as read:
                    with mock.patch.object(panel, 'HERE', self.runtime_file.parent):
                        data = status.snapshot(self.project)
                    self.assertEqual(data['candidate_source'], 'panel')
                    self.assertIn('DSH 模型', data['user_signal']['text'])
                    self.assertNotIn('DO_NOT_EXPORT', json.dumps(data))
                    read.assert_called_once_with(None, {})
                    read.reset_mock()
                    with mock.patch.object(panel, 'HERE', Path(self.project) / '.local-worker'):
                        data = status.snapshot(self.project)
                    self.assertEqual(data['user_signal']['state'], 'unavailable')
                    self.assertIsNone(data['candidate_source'])
                    self.assertEqual(data['models'], [])
                    read.assert_called_once_with(None, {})
                    read.reset_mock()
                    # An older panel replies 404 to the candidate route.
                    with mock.patch.object(status, 'PANEL_STATUS_PATH', '/api/unknown-candidate-route'):
                        with mock.patch.object(panel, 'HERE', Path(self.project) / '.local-worker'):
                            data = status.snapshot(self.project)
                        self.assertEqual(data['user_signal']['state'], 'unavailable')
                        self.assertEqual(data['models'], [])
                        read.assert_not_called()

                        with mock.patch.object(panel, 'HERE', self.runtime_file.parent):
                            data = status.snapshot(self.project)
                        self.assertEqual(data['candidate_source'], 'local')
                        self.assertEqual(data['user_signal']['state'], 'ready')
                        read.assert_called_once_with(None, {})
            finally:
                server.shutdown()
        self.assertEqual(list(Path(self.project).iterdir()), [])

    def test_two_projects_use_only_each_explicit_project(self):
        with tempfile.TemporaryDirectory() as other:
            a, _ = self.call()
            b, _ = self.call(project=other)
            self.assertNotEqual(a['project'], b['project'])
            self.assertIn(b['project'], b['user_signal']['text'])
            self.assertEqual(list(Path(other).iterdir()), [])


if __name__ == '__main__':
    unittest.main()
