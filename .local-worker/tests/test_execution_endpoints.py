"""Offline endpoint admission, native placeholder and controller tests."""
from copy import deepcopy
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, build_opener, ProxyHandler

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import execution_endpoints as ep
import execution_engines as engines
import model_registry as registry
import model_router as router
import panel_server as panel
import workflow_settings


class EndpointTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.enterContext(patch.object(registry, 'HERE', self.root))
        self.enterContext(patch.object(registry, 'REGISTRY', self.root / 'models.json'))
        self.settings = {**workflow_settings.DEFAULTS, 'enabled': True, 'paid_allowed': True,
                         'enforce_paid_budget': False, 'enforce_model_call_limit': False}
        self.local = {'id': 'local', 'name': 'Local', 'model': 'qwen', 'provider': 'local',
                      'api_base': 'http://127.0.0.1:1', 'enabled': True, 'default_agent': 'pi',
                      'max_input_tokens': 32768, 'max_output_tokens': 4096}
        self.other = {**self.local, 'id': 'other', 'name': 'Other'}
        registry.write_json(registry.REGISTRY, {'default_model': 'local', 'models': [self.local, self.other]})
        self.enterContext(patch.object(engines, 'availability', return_value={'ready': True, 'name': 'fixture'}))

    def test_dispatch_freezes_access_and_does_not_trust_request_override(self):
        import endpoint_access
        endpoint_access.update('pi', 'project')
        body = {'kind': 'edit', 'prompt': 'fixture', 'model_id': 'local', 'engine': 'pi',
                'project': str(self.root), 'files': ['probe.txt'], 'execution_access_mode': 'full'}
        with patch.object(panel.EXECUTOR, 'submit'), \
             patch.object(workflow_settings, 'snapshot', return_value=self.settings), \
             patch.object(panel, 'connectivity_gate', return_value={'blocked': False, 'checked': False, 'message': '', 'verdict': '', 'check': None}):
            row = panel.submit_task(body)
            self.assertEqual(row['execution_access_mode'], 'project')
            endpoint_access.update('pi', 'full')
            self.assertEqual(registry.read_task(registry.task_dir(row['id']))['execution_access_mode'], 'project')

    def test_missing_store_is_read_only_and_new_native_disabled(self):
        self.assertTrue(ep.snapshot()['endpoints']['pi']['enabled'])
        self.assertFalse(ep.snapshot()['endpoints']['workbuddy']['enabled'])
        self.assertFalse((self.root / ep.CONFIG_NAME).exists())

    def preset(self, **changes):
        return {'preferred_tasks':['代码修改','文档'],'capability_notes':'endpoint fixture',
                'cost_preference':'quality','max_task_complexity':'complex',**changes}

    def test_preset_applies_to_all_models_and_future_models_without_rewriting_registry(self):
        before=registry.REGISTRY.read_bytes();flags=ep.snapshot()
        ep.update('pi',{'preset':self.preset()},self.settings)
        for model in [self.local,self.other,{**self.local,'id':'future'}]:
            effective=ep.apply_preset(model,'pi')
            self.assertEqual(effective['capability_notes'],'endpoint fixture')
            self.assertEqual(effective['routing_preset']['source'],'endpoint')
            self.assertEqual(effective['api_base'],model['api_base'])
        self.assertNotIn('capability_notes',ep.apply_preset(self.local,'dsh'))
        self.assertEqual(registry.REGISTRY.read_bytes(),before)
        self.assertEqual(ep.snapshot()['endpoints']['pi']['enabled'],flags['endpoints']['pi']['enabled'])
        self.assertIsNone(ep.snapshot()['endpoints']['pi']['current_model'])

    def test_preset_validation_and_legacy_clear_are_strict(self):
        original={**self.local,'capability_notes':'legacy','cost_preference':'economy'}
        self.assertEqual(ep.apply_preset(original,'pi')['capability_notes'],'legacy')
        for value in [{},self.preset(cost_preference='free'),self.preset(preferred_tasks='text'),
                      self.preset(max_task_complexity='unlimited'),self.preset(pricing_cny={})]:
            with self.subTest(value=value),self.assertRaises(ValueError):ep.update('pi',{'preset':value},self.settings)
        with self.assertRaises(ValueError):ep.update('pi',{'preset':self.preset(),'enabled':False},self.settings)
        ep.update('pi',{'preset':self.preset()},self.settings)
        ep.update('pi',{'preset':None},self.settings)
        self.assertEqual(ep.apply_preset(original,'pi')['capability_notes'],'legacy')

    def test_actual_agent_preset_controls_auto_route_and_is_snapshotted(self):
        ep.update('pi',{'preset':self.preset()},self.settings)
        ep.update('dsh',{'preset':self.preset(max_task_complexity='simple')},self.settings)
        body={'kind':'chat','prompt':'fixture','model_id':'local','route_mode':'auto',
              'routing':{'category':'code_small','complexity':'medium','input_tokens':100,
                         'output_tokens':100,'expected_calls':1,'eligible_model_ids':['local']}}
        route=router.choose(body,registry.list_models()['models'],self.settings)
        self.assertEqual(route['routing_preset']['endpoint'],'pi')
        self.assertEqual(route['routing_preset']['values']['max_task_complexity'],'complex')
        with self.assertRaisesRegex(ValueError,'复杂度'):
            router.choose({**body,'engine':'dsh'},registry.list_models()['models'],self.settings)
        ep.update('pi',{'preset':self.preset(max_task_complexity='simple')},self.settings)
        self.assertEqual(route['routing_preset']['values']['max_task_complexity'],'complex')

    def test_shared_candidates_publish_effective_preset_and_keep_model_prices(self):
        import brain_gateway
        ep.update('pi', {'preset': self.preset()}, self.settings)
        priced = {**self.local, 'pricing_cny': {'output': 12}}
        self.assertEqual(ep.apply_preset(priced, 'pi')['pricing_cny'], priced['pricing_cny'])
        with patch.object(brain_gateway, '_settings', return_value=self.settings):
            result = brain_gateway._candidates(None, {})
        for row in result['models']:
            self.assertEqual(row['capability_notes'], 'endpoint fixture')
            self.assertEqual(row['routing_preset']['endpoint'], 'pi')
            self.assertEqual(row['preferred_tasks'], self.preset()['preferred_tasks'])
        ep.update('workbuddy', {'preset': self.preset(capability_notes='native endpoint')}, self.settings)
        for name in ['native-a', 'native-b']:
            self.assertEqual(ep.apply_preset({'id': name}, 'workbuddy')['capability_notes'], 'native endpoint')
        raw = json.loads((self.root / ep.CONFIG_NAME).read_text(encoding='utf-8'))
        raw['endpoints']['pi']['preset']['max_task_complexity'] = 'invalid'
        registry.write_json(self.root / ep.CONFIG_NAME, raw)
        self.assertFalse(ep.snapshot()['readable'])
        with self.assertRaises(ValueError):
            ep.apply_preset(self.local, 'pi')

    def test_update_changes_only_endpoint_not_settings_models_or_records(self):
        before = registry.REGISTRY.read_bytes()
        ep.update('pi', {'enabled': False}, self.settings)
        self.assertFalse(ep.snapshot()['endpoints']['pi']['enabled'])
        self.assertTrue(ep.snapshot()['endpoints']['dsh']['enabled'])
        self.assertEqual(before, registry.REGISTRY.read_bytes())
        self.assertFalse((self.root / 'workflow.json').exists())
        self.assertFalse((self.root / '.model-desk').exists())

    def test_strict_updates_and_foreign_model_are_refused(self):
        for key, body in [('unknown', {'enabled': True}), ('pi', {'enabled': 1}),
                          ('pi', {'enabled': False, 'paid_allowed': True}),
                          ('dsh', {'current_model': 'local'}), ('pi', {'current_model': 'missing'}),
                          ('workbuddy', {'current_model': 'local'}), ('pi', {})]:
            with self.subTest(key=key, body=body), self.assertRaises(ValueError):
                ep.update(key, body, self.settings)

    def test_corruption_fails_closed_without_rewriting(self):
        path = self.root / ep.CONFIG_NAME
        for raw in ['{', '[]', '{"schema":1,"endpoints":{"pi":{"enabled":"yes","current_model":null}}}']:
            path.write_text(raw, encoding='utf-8')
            self.assertFalse(ep.snapshot()['readable'])
            with self.assertRaises(ValueError):
                ep.gate('pi', self.local, self.settings)
            self.assertEqual(path.read_text(encoding='utf-8'), raw)

    def test_manual_auto_and_direct_routes_cannot_bypass_disabled_endpoint(self):
        ep.update('pi', {'enabled': False}, self.settings)
        for mode, override in [('manual', {}), ('auto', {}), ('manual', {'engine': 'pi'}),
                               ('manual', {'engine': 'direct'}), ('manual', {'engine': 'aider'})]:
            with self.subTest(mode=mode, override=override), self.assertRaisesRegex(ValueError, '已禁用'):
                router.choose({'kind': 'chat', 'prompt': 'fixture', 'model_id': 'local',
                               'route_mode': mode, **override}, [self.local], self.settings)

    def test_explicit_enabled_engine_is_deliberate_not_silent_fallback(self):
        ep.update('pi', {'enabled': False}, self.settings)
        result = router.choose({'kind': 'chat', 'prompt': 'fixture', 'model_id': 'local',
                                'route_mode': 'manual', 'engine': 'dsh'}, [self.local], self.settings)
        self.assertEqual(result['engine'], 'dsh')
        self.assertEqual(result['agent_source'], 'explicit')

    def test_selected_model_filters_auto_but_keeps_manual_and_existing_task_identity(self):
        ep.update('pi', {'current_model': 'other'}, self.settings)
        result = router.choose({'kind': 'chat', 'prompt': 'fixture', 'route_mode': 'auto'},
                               [self.local, self.other], self.settings)
        self.assertEqual(result['model_id'], 'other')
        result = router.choose({'kind': 'chat', 'prompt': 'fixture', 'route_mode': 'manual',
                                'model_id': 'local'}, [self.local], self.settings)
        self.assertEqual(result['model_id'], 'local')
        self.assertEqual(ep.gate('pi', self.local, self.settings), 'pi')

    def test_enable_does_not_widen_legacy_scope_or_paid_policy(self):
        self.settings['model_scope'] = 'paid_only'
        self.settings['paid_allowed'] = False
        ep.update('pi', {'enabled': True}, self.settings)
        with self.assertRaisesRegex(ValueError, '仅付费'):
            router.choose({'kind': 'chat', 'prompt': 'fixture', 'route_mode': 'manual', 'model_id': 'local'},
                          [self.local], self.settings)
        self.assertFalse(self.settings['paid_allowed'])
        self.assertEqual(self.settings['model_scope'], 'paid_only')

    def test_stale_selection_is_visible_and_no_auto_substitution(self):
        ep.update('pi', {'current_model': 'other'}, self.settings)
        with self.assertRaisesRegex(ValueError, '当前模型'):
            router.choose({'kind': 'chat', 'prompt': 'fixture', 'route_mode': 'auto'}, [self.local], self.settings)
        result = ep.public_rows([self.local], self.settings, {'pi': {'ready': True}})
        self.assertTrue(result['rows'][0]['selection_error'])
        self.assertIsNone(result['rows'][0]['model'])

    def test_workbuddy_card_never_implies_native_queue_or_balance(self):
        ep.update('workbuddy', {'enabled': True}, self.settings)
        result = ep.public_rows([self.local], self.settings, {'pi': {'ready': True}})
        native = next(row for row in result['rows'] if row['id'] == 'workbuddy')
        self.assertFalse(native['ready'])
        self.assertIsNone(native['balance'])
        self.assertEqual(native['billing_source'], 'workbuddy-native-account')
        with self.assertRaisesRegex(ValueError, '互换'):
            ep.gate('workbuddy', self.local, self.settings)

    def test_invalid_model_agent_is_visible_not_silently_reassigned(self):
        invalid = {**self.local, 'default_agent': 'invalid'}
        result = ep.public_rows([invalid], self.settings, {})
        self.assertEqual(result['unassigned_models'], [invalid])

    def test_queued_start_checks_switch_before_spawning_and_keeps_identity(self):
        run = self.root / 'run'; run.mkdir()
        original = {'id': 'fixture', 'model_id': 'local', 'engine': 'pi', 'kind': 'chat', 'status': 'queued'}
        registry.write_json(run / 'task.json', original)
        ep.update('pi', {'enabled': False}, self.settings)
        with patch.object(registry, 'task_dir', return_value=run), patch.object(registry, 'get_model', return_value=self.local), \
             patch.object(workflow_settings, 'snapshot', return_value=self.settings), patch.object(panel.subprocess, 'Popen') as spawn:
            panel.execute_task('fixture')
        spawn.assert_not_called()
        result = registry.read_task(run)
        self.assertEqual((result['status'], result['engine'], result['model_id']), ('failed', 'pi', 'local'))
        self.assertIn('已禁用', result['error'])

    def test_worker_gate_runs_before_thinking_metadata_or_model_requests(self):
        import dsh_worker
        ep.update('pi', {'enabled': False}, self.settings)
        with patch.object(workflow_settings, 'snapshot', return_value=self.settings), \
             patch.object(dsh_worker.thinking_config, 'prepare_for_task') as probe:
            with self.assertRaisesRegex(ValueError, '已禁用'):
                dsh_worker.run_task(self.root, {'engine': 'pi'}, deepcopy(self.local))
        probe.assert_not_called()

    def test_global_http_endpoint_auth_and_atomic_update(self):
        server = ThreadingHTTPServer(('127.0.0.1', 0), panel.Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        self.addCleanup(server.server_close); self.addCleanup(server.shutdown)
        opener = build_opener(ProxyHandler({}))
        url = f'http://127.0.0.1:{server.server_port}/api/execution-endpoints/pi'
        raw = json.dumps({'enabled': False}).encode()
        with self.assertRaises(HTTPError) as error:
            opener.open(Request(url, data=raw, headers={'Content-Type': 'application/json'}))
        self.assertEqual(error.exception.code, 403)
        with opener.open(Request(url, data=raw, headers={'Content-Type': 'application/json',
                                                       'X-Panel-Token': panel.TOKEN})) as response:
            self.assertFalse(json.load(response)['enabled'])
        # Existing Codex MCP processes know /api/workflow but not the new URL.
        compat = f'http://127.0.0.1:{server.server_port}/api/workflow'
        headers = {'Content-Type': 'application/json', 'X-Panel-Token': panel.TOKEN}
        envelope = {'endpoint_settings': {'id': 'pi', 'values': {'enabled': True}}}
        with opener.open(Request(compat, data=json.dumps(envelope).encode(), headers=headers)) as response:
            self.assertTrue(json.load(response)['enabled'])
        self.assertFalse((self.root / 'workflow.json').exists())
        with self.assertRaises(HTTPError) as mixed:
            opener.open(Request(compat, data=json.dumps({**envelope, 'paid_allowed': True}).encode(), headers=headers))
        self.assertEqual(mixed.exception.code, 400)

    def test_codex_proxy_allows_only_declared_endpoint_controls(self):
        import codex_mcp_server as mcp
        for key in ep.IDS:
            self.assertEqual(mcp.validate_request('/api/execution-endpoints/'+key, 'POST'), '/api/execution-endpoints/'+key)
        with self.assertRaises(mcp.PanelError):
            mcp.validate_request('/api/execution-endpoints/unknown', 'POST')

    def test_dsh_candidates_and_common_startup_signal_exclude_disabled_endpoint(self):
        import brain_gateway
        ep.update('pi', {'enabled': False}, self.settings)
        with patch.object(brain_gateway, '_settings', return_value=self.settings):
            result = brain_gateway._candidates(None, {})
        self.assertEqual(result['selectable_model_ids'], [])
        for row in result['models']:
            self.assertFalse(row['dispatch_ready'])
            self.assertFalse(row['endpoint_allowed'])
            self.assertIn('已禁用', row['selectable_reason'])

    def test_codex_multi_model_registration_verification_and_preserved_defaults(self):
        import brain_gateway
        import codex_worker

        self.assertEqual(codex_worker.model_row_id('Sol'), 'codex-Sol')
        self.assertEqual(codex_worker.model_row_id('Astra'), 'codex-Astra')
        self.assertEqual(codex_worker.model_row_id('gpt-5.4'), 'codex-gpt-5.4')
        for bad in ('auto', 'AUTO', '../bad', 'bad slug', '-bad', ''):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                codex_worker.model_row_id(bad)

        ep.update('codex', {'enabled': True}, self.settings)
        first = ep.update('codex', {'register_native_model': {'model': 'Sol', 'auto_candidate': True}}, self.settings)
        self.assertEqual(first['current_model'], 'codex-Sol')
        self.assertEqual(first['auto_models'], ['codex-Sol'])
        self.assertFalse(first['model']['account_verification']['verified'])
        self.assertEqual(first['model']['account_verification']['state'], 'unverified')

        second = ep.update('codex', {'register_native_model': {'model': 'Astra', 'auto_candidate': True}}, self.settings)
        self.assertEqual(second['current_model'], 'codex-Sol')
        self.assertEqual(second['auto_models'], ['codex-Sol', 'codex-Astra'])
        self.assertFalse(second['model']['account_verification']['verified'])

        third = ep.update('codex', {'register_native_model': {'model': 'gpt-5.4', 'auto_candidate': False}}, self.settings)
        self.assertEqual(third['current_model'], 'codex-Sol')
        self.assertEqual(third['auto_models'], ['codex-Sol', 'codex-Astra'])

        # Preserves existing manual default_model and forbids faking verification via upsert/register.
        self.assertEqual(registry.list_models()['default_model'], 'local')
        with self.assertRaises(ValueError):
            registry.upsert_model({'provider': 'codex', 'model': 'Sol',
                                   'account_verification': {'verified': True, 'state': 'verified'}})
        with self.assertRaises(ValueError):
            ep.update('codex', {'register_native_model': {'model': 'Sol', 'verified': True}}, self.settings)

        # Only real execution evidence marks the matching Codex model verified.
        verified = registry.record_codex_verification('codex-Sol', 'Sol', task_id='t-verify', executor_version='0.171.0-alpha.13.2')
        self.assertTrue(verified['account_verification']['verified'])
        self.assertEqual(verified['account_verification']['state'], 'verified')
        models_by_id = {m['id']: m for m in registry.list_models()['models']}
        self.assertTrue(models_by_id['codex-Sol']['account_verification']['verified'])
        self.assertFalse(models_by_id['codex-Astra']['account_verification']['verified'])

        # Both Sol and Astra pass automatic gate; gpt-5.4 is manual-only unless checked.
        self.assertEqual(ep.gate('codex', models_by_id['codex-Sol'], self.settings, automatic=True), 'codex')
        self.assertEqual(ep.gate('codex', models_by_id['codex-Astra'], self.settings, automatic=True), 'codex')
        with self.assertRaisesRegex(ValueError, '自动候选'):
            ep.gate('codex', models_by_id['codex-gpt-5.4'], self.settings, automatic=True)
        self.assertEqual(ep.gate('codex', models_by_id['codex-gpt-5.4'], self.settings, automatic=False), 'codex')

        # Shared brain candidates expose both auto models + manual-only distinction + honest verification.
        with patch.object(brain_gateway, '_settings', return_value=self.settings), \
             patch.object(engines, 'public_availability', return_value={'ready': True, 'name': 'fixture'}):
            cand = brain_gateway._candidates(None, {})
        by_id = {row['model_id']: row for row in cand['models']}
        self.assertTrue(by_id['codex-Sol']['auto_candidate'])
        self.assertTrue(by_id['codex-Sol']['dispatch_ready'])
        self.assertTrue(by_id['codex-Sol']['is_current_model'])
        self.assertTrue(by_id['codex-Sol']['account_verification']['verified'])
        self.assertTrue(by_id['codex-Astra']['auto_candidate'])
        self.assertTrue(by_id['codex-Astra']['dispatch_ready'])
        self.assertFalse(by_id['codex-Astra']['is_current_model'])
        self.assertFalse(by_id['codex-Astra']['account_verification']['verified'])
        self.assertFalse(by_id['codex-gpt-5.4']['auto_candidate'])
        self.assertTrue(by_id['codex-gpt-5.4']['manual_endpoint_allowed'])

        # Switching current_model keeps the auto_models pool; empty auto_models blocks auto only.
        ep.update('codex', {'current_model': 'codex-Astra'}, self.settings)
        self.assertEqual(ep.snapshot()['endpoints']['codex']['auto_models'], ['codex-Sol', 'codex-Astra'])
        ep.update('codex', {'auto_models': []}, self.settings)
        with self.assertRaisesRegex(ValueError, '自动候选'):
            ep.gate('codex', models_by_id['codex-Sol'], self.settings, automatic=True)
        self.assertEqual(ep.gate('codex', models_by_id['codex-Sol'], self.settings, automatic=False), 'codex')

    def test_antigravity_multi_model_real_catalog_registration_and_policy(self):
        import antigravity_worker
        import brain_gateway

        registry.write_json(self.root / antigravity_worker.CATALOG, {
            'release': antigravity_worker.CLI_SHA512,
            'status': 'ready',
            'models': [
                {'modelId': 'gemini-4-pro', 'name': 'Gemini 4 Pro'},
                {'modelId': 'claude-opus-5.5', 'name': 'Claude Opus 5.5'},
                {'modelId': 'claude-sonnet-5.5', 'name': 'Claude Sonnet 5.5'},
            ],
        })
        ep.update('antigravity', {'enabled': True}, self.settings)
        with self.assertRaisesRegex(ValueError, '目录'):
            ep.update('antigravity', {'register_native_model': {'model': 'claude-not-in-catalog'}}, self.settings)

        gem = ep.update('antigravity', {'register_native_model': {'model': 'gemini-4-pro', 'auto_candidate': True}}, self.settings)
        opus = ep.update('antigravity', {'register_native_model': {'model': 'claude-opus-5.5', 'auto_candidate': True}}, self.settings)
        sonnet = ep.update('antigravity', {'register_native_model': {'model': 'claude-sonnet-5.5', 'auto_candidate': False}}, self.settings)
        gem_id, opus_id, sonnet_id = gem['model']['id'], opus['model']['id'], sonnet['model']['id']

        self.assertEqual(ep.snapshot()['endpoints']['antigravity']['current_model'], gem_id)
        self.assertEqual(ep.snapshot()['endpoints']['antigravity']['auto_models'], [gem_id, opus_id])
        self.assertEqual(registry.list_models()['default_model'], 'local')

        rows = ep.public_rows(registry.list_models()['models'], self.settings, {'antigravity': {'ready': True}})
        ag_row = next(r for r in rows['rows'] if r['id'] == 'antigravity')
        self.assertTrue(ag_row['supports_multi_native'])
        self.assertEqual(ag_row['current_model'], gem_id)
        self.assertEqual(ag_row['auto_candidate_ids'], [gem_id, opus_id])
        self.assertEqual(len(ag_row['models']), 3)

        # Authorization stays enforced in brain_candidates when hard budget caps are enabled.
        strict_settings = {**self.settings, 'enforce_paid_budget': True}
        with patch.object(brain_gateway, '_settings', return_value=strict_settings), \
             patch.object(engines, 'public_availability', return_value={'ready': True, 'name': 'fixture'}):
            blocked = {row['model_id']: row for row in brain_gateway._candidates(None, {})['models']}
        self.assertFalse(blocked[opus_id]['dispatch_ready'])
        self.assertIn('硬上限', blocked[opus_id]['authorization_note'])

        with patch.object(brain_gateway, '_settings', return_value=self.settings), \
             patch.object(engines, 'public_availability', return_value={'ready': True, 'name': 'fixture'}):
            allowed = {row['model_id']: row for row in brain_gateway._candidates(None, {})['models']}
        self.assertTrue(allowed[gem_id]['dispatch_ready'])
        self.assertTrue(allowed[opus_id]['dispatch_ready'])
        self.assertFalse(allowed[sonnet_id]['auto_candidate'])
        self.assertTrue(allowed[sonnet_id]['manual_endpoint_allowed'])

    def test_http_dot_model_id_delete_and_legacy_config_compat(self):
        # Non-multi endpoints refuse auto_models / register_native_model.
        for endpoint_id in ('pi', 'dsh', 'workbuddy', 'zcode'):
            with self.subTest(endpoint_id=endpoint_id), self.assertRaises(ValueError):
                ep.update(endpoint_id, {'auto_models': []}, self.settings)

        # Legacy execution-endpoints.json without auto_models stays single-current-model for auto routing.
        registry.upsert_model({'provider': 'codex', 'model': 'Sol'})
        registry.upsert_model({'provider': 'codex', 'model': 'Astra'})
        legacy_endpoints = ep.defaults()
        legacy_endpoints['codex'] = {'enabled': True, 'current_model': 'codex-Sol'}
        registry.write_json(self.root / ep.CONFIG_NAME, {'schema': 1, 'endpoints': legacy_endpoints})
        models_by_id = {m['id']: m for m in registry.list_models()['models']}
        self.assertEqual(ep.gate('codex', models_by_id['codex-Sol'], self.settings, automatic=True), 'codex')
        with self.assertRaisesRegex(ValueError, '当前模型'):
            ep.gate('codex', models_by_id['codex-Astra'], self.settings, automatic=True)
        self.assertEqual(ep.gate('codex', models_by_id['codex-Astra'], self.settings, automatic=False), 'codex')

        # HTTP routes support dotted Codex model IDs (e.g. codex-gpt-5.4) and prune cleanly on delete.
        ep.update('codex', {'register_native_model': {'model': 'gpt-5.4', 'set_current': True}}, self.settings)
        server = ThreadingHTTPServer(('127.0.0.1', 0), panel.Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        opener = build_opener(ProxyHandler({}))
        headers = {'Content-Type': 'application/json', 'X-Panel-Token': panel.TOKEN}
        base = f'http://127.0.0.1:{server.server_port}/api/models/codex-gpt-5.4'
        with patch.object(panel, 'public_tasks', return_value=[]):
            with opener.open(Request(base + '/save', data=json.dumps({'provider': 'codex', 'model': 'gpt-5.4', 'enabled': False}).encode(), headers=headers)) as resp:
                self.assertFalse(json.load(resp)['enabled'])
            with opener.open(Request(base + '/save', data=json.dumps({'provider': 'codex', 'model': 'gpt-5.4', 'enabled': True}).encode(), headers=headers)) as resp:
                self.assertTrue(json.load(resp)['enabled'])
            with opener.open(Request(base + '/delete', data=b'{}', headers=headers)) as resp:
                self.assertTrue(json.load(resp)['ok'])
        after = ep.snapshot()['endpoints']['codex']
        self.assertIsNone(after['current_model'])
        self.assertNotIn('codex-gpt-5.4', after.get('auto_models') or [])
        self.assertIn('codex-Sol', after.get('auto_models') or [])

    def test_queued_native_snapshot_survives_card_switch_and_worker_rejects_mismatch(self):
        import antigravity_worker

        ep.update('codex', {'enabled': True}, self.settings)
        ep.update('codex', {'register_native_model': {'model': 'Sol', 'auto_candidate': True}}, self.settings)
        ep.update('codex', {'register_native_model': {'model': 'Astra', 'auto_candidate': True}}, self.settings)
        sol = registry.get_model('codex-Sol')
        # Switch card current_model and remove Sol from auto_models; queued task snapshot still passes scope_gate.
        ep.update('codex', {'current_model': 'codex-Astra'}, self.settings)
        ep.update('codex', {'auto_models': ['codex-Astra']}, self.settings)
        self.assertEqual(panel.scope_gate(sol, self.settings, task_id='queued-sol', engine='codex')['model_id'], 'codex-Sol')
        # Disabling the endpoint still blocks the queued task.
        ep.update('codex', {'enabled': False}, self.settings)
        with self.assertRaisesRegex(ValueError, '已禁用'):
            panel.scope_gate(sol, self.settings, task_id='queued-sol', engine='codex')

        # Antigravity worker refuses mismatched task snapshot before invoking ACP.
        run = self.root / 'ag-run'
        run.mkdir()
        state = {'id': 'ag-1', 'kind': 'chat', 'engine': 'antigravity', 'model_id': 'antigravity-expected',
                 'model': 'claude-opus-5.5', 'timeout': 30, 'status': 'running'}
        registry.write_json(run / 'task.json', state)
        wrong_model = {'id': 'antigravity-other', 'provider': 'antigravity', 'model': 'gemini-4-pro', 'enabled': True}
        with patch.object(antigravity_worker, '_drive') as drive, \
             patch.object(workflow_settings, 'snapshot', return_value=self.settings):
            code = antigravity_worker.run_task(run, state, wrong_model)
        self.assertEqual(code, 1)
        drive.assert_not_called()
        saved = registry.read_task(run)
        self.assertEqual(saved['status'], 'failed')
        self.assertIn('不匹配', saved['error'])

    def test_legacy_native_model_switch_never_widens_explicit_auto_models_pool(self):
        import antigravity_worker

        # Codex: switching current_model via legacy native_model keeps an explicit auto_models pool
        # (both selective exclusion and explicit empty pool) completely intact.
        ep.update('codex', {'enabled': True}, self.settings)
        ep.update('codex', {'register_native_model': {'model': 'Sol', 'auto_candidate': True}}, self.settings)
        ep.update('codex', {'register_native_model': {'model': 'gpt-5.4', 'auto_candidate': False}}, self.settings)
        switched = ep.update('codex', {'native_model': 'gpt-5.4'}, self.settings)
        self.assertEqual(switched['current_model'], 'codex-gpt-5.4')
        self.assertEqual(switched['auto_models'], ['codex-Sol'])
        models_by_id = {m['id']: m for m in registry.list_models()['models']}
        with self.assertRaisesRegex(ValueError, '自动候选'):
            ep.gate('codex', models_by_id['codex-gpt-5.4'], self.settings, automatic=True)
        self.assertEqual(ep.gate('codex', models_by_id['codex-gpt-5.4'], self.settings, automatic=False), 'codex')
        self.assertEqual(ep.gate('codex', models_by_id['codex-Sol'], self.settings, automatic=True), 'codex')

        ep.update('codex', {'auto_models': []}, self.settings)
        switched_empty = ep.update('codex', {'native_model': 'Astra'}, self.settings)
        self.assertEqual(switched_empty['current_model'], 'codex-Astra')
        self.assertEqual(switched_empty['auto_models'], [])
        astra = registry.get_model('codex-Astra')
        with self.assertRaisesRegex(ValueError, '自动候选'):
            ep.gate('codex', astra, self.settings, automatic=True)
        self.assertEqual(ep.gate('codex', astra, self.settings, automatic=False), 'codex')

        # Antigravity: same shared control logic for both selective exclusion and empty pool.
        registry.write_json(self.root / antigravity_worker.CATALOG, {
            'release': antigravity_worker.CLI_SHA512,
            'status': 'ready',
            'models': [
                {'modelId': 'gemini-4-pro', 'name': 'Gemini 4 Pro'},
                {'modelId': 'claude-opus-5.5', 'name': 'Claude Opus 5.5'},
                {'modelId': 'claude-sonnet-5.5', 'name': 'Claude Sonnet 5.5'},
            ],
        })
        ep.update('antigravity', {'enabled': True}, self.settings)
        gem = ep.update('antigravity', {'register_native_model': {'model': 'gemini-4-pro', 'auto_candidate': True}}, self.settings)['model']
        sonnet = ep.update('antigravity', {'register_native_model': {'model': 'claude-sonnet-5.5', 'auto_candidate': False}}, self.settings)['model']
        ag_switched = ep.update('antigravity', {'native_model': 'claude-sonnet-5.5'}, self.settings)
        self.assertEqual(ag_switched['current_model'], sonnet['id'])
        self.assertEqual(ag_switched['auto_models'], [gem['id']])
        with self.assertRaisesRegex(ValueError, '自动候选'):
            ep.gate('antigravity', registry.get_model(sonnet['id']), self.settings, automatic=True)
        self.assertEqual(ep.gate('antigravity', registry.get_model(sonnet['id']), self.settings, automatic=False), 'antigravity')

        ep.update('antigravity', {'auto_models': []}, self.settings)
        ag_empty = ep.update('antigravity', {'native_model': 'claude-opus-5.5'}, self.settings)
        opus_id = ag_empty['current_model']
        self.assertEqual(ag_empty['auto_models'], [])
        with self.assertRaisesRegex(ValueError, '自动候选'):
            ep.gate('antigravity', registry.get_model(opus_id), self.settings, automatic=True)
        self.assertEqual(ep.gate('antigravity', registry.get_model(opus_id), self.settings, automatic=False), 'antigravity')

        # Legacy config without auto_models preserves single-current-model behavior via native_model.
        ep.update('codex', {'auto_models': None}, self.settings)
        legacy = ep.update('codex', {'native_model': 'Sol'}, self.settings)
        self.assertEqual(legacy['current_model'], 'codex-Sol')
        self.assertIsNone(ep.snapshot()['endpoints']['codex'].get('auto_models'))
        self.assertEqual(ep.gate('codex', models_by_id['codex-Sol'], self.settings, automatic=True), 'codex')

    def test_four_native_models_persist_and_new_automatic_membership_is_explicit(self):
        import antigravity_worker

        registry.write_json(self.root / antigravity_worker.CATALOG, {
            'release': antigravity_worker.CLI_SHA512, 'status': 'ready',
            'models': [
                {'modelId': 'gemini-4-neon', 'name': 'Gemini 4 Neon'},
                {'modelId': 'claude-sonnet-5-5', 'name': 'Claude Sonnet 5.5'},
            ],
        })
        for endpoint, primary, secondary in [
            ('codex', 'gpt-6.2-sol', 'gpt-6.2-astra'),
            ('antigravity', 'gemini-4-neon', 'claude-sonnet-5-5'),
        ]:
            with self.subTest(endpoint=endpoint):
                ep.update(endpoint, {'enabled': True}, self.settings)
                first = ep.update(endpoint, {'register_native_model': {'model': primary, 'auto_candidate': True}},
                                  self.settings)['model']
                second = ep.update(endpoint, {'register_native_model': {'model': secondary, 'set_current': True}},
                                   self.settings)['model']
                row = ep.snapshot()['endpoints'][endpoint]
                self.assertEqual(row['current_model'], second['id'])
                self.assertEqual(row['auto_models'], [first['id']])
                self.assertEqual(ep.gate(endpoint, registry.get_model(second['id']), self.settings), endpoint)
                with self.assertRaisesRegex(ValueError, '自动候选'):
                    ep.gate(endpoint, registry.get_model(second['id']), self.settings, automatic=True)
                ep.update(endpoint, {'auto_models': [first['id'], second['id']]}, self.settings)
                self.assertEqual(ep.gate(endpoint, registry.get_model(second['id']), self.settings, automatic=True),
                                 endpoint)

        models = {model['model'] for model in registry.list_models()['models']}
        self.assertTrue({'gpt-6.2-sol', 'gpt-6.2-astra', 'gemini-4-neon', 'claude-sonnet-5-5'} <= models)
        registry.upsert_model({'provider': 'codex', 'model': 'gpt-6.2-sol', 'enabled': False},
                              model_id='codex-gpt-6.2-sol')
        with self.assertRaisesRegex(ValueError, '已启用'):
            ep.update('codex', {'native_model': 'gpt-6.2-sol'}, self.settings)
        self.assertEqual(ep.snapshot()['endpoints']['codex']['current_model'], 'codex-gpt-6.2-astra')

    def test_register_native_model_enforces_32_auto_candidate_limit_without_corrupting_config(self):
        import antigravity_worker

        # Codex: fill up to 32 auto candidates, reject 33rd auto candidate without mutating config or registry.
        ep.update('codex', {'enabled': True}, self.settings)
        for index in range(1, ep.MAX_AUTO_MODELS + 1):
            ep.update('codex', {'register_native_model': {'model': f'm{index:02d}', 'auto_candidate': True}}, self.settings)
        snap = ep.snapshot()
        self.assertTrue(snap['readable'])
        self.assertEqual(len(snap['endpoints']['codex']['auto_models']), ep.MAX_AUTO_MODELS)

        with self.assertRaisesRegex(ValueError, '32'):
            ep.update('codex', {'register_native_model': {'model': 'm33', 'auto_candidate': True}}, self.settings)
        after_reject = ep.snapshot()
        self.assertTrue(after_reject['readable'])
        self.assertEqual(len(after_reject['endpoints']['codex']['auto_models']), ep.MAX_AUTO_MODELS)
        self.assertNotIn('codex-m33', after_reject['endpoints']['codex']['auto_models'])
        self.assertFalse(any(m['id'] == 'codex-m33' for m in registry.list_models()['models']))

        # Re-registering an existing member of the 32-item pool succeeds without exceeding the cap.
        existing = ep.update('codex', {'register_native_model': {'model': 'm01', 'name': 'Codex · M01', 'auto_candidate': True}}, self.settings)
        self.assertEqual(len(existing['auto_models']), ep.MAX_AUTO_MODELS)
        self.assertTrue(ep.snapshot()['readable'])

        # Registering the 33rd model as manual-only (auto_candidate=False) succeeds and keeps config readable.
        manual_only = ep.update('codex', {'register_native_model': {'model': 'm33', 'auto_candidate': False}}, self.settings)
        self.assertTrue(ep.snapshot()['readable'])
        self.assertEqual(len(manual_only['auto_models']), ep.MAX_AUTO_MODELS)
        self.assertNotIn('codex-m33', manual_only['auto_models'])
        m33 = registry.get_model('codex-m33')
        with self.assertRaisesRegex(ValueError, '自动候选'):
            ep.gate('codex', m33, self.settings, automatic=True)
        self.assertEqual(ep.gate('codex', m33, self.settings, automatic=False), 'codex')

        # Antigravity: same 32-item cap enforced cleanly without writing an unreadable config.
        catalog_models = [{'modelId': f'ag-{index:02d}', 'name': f'AG {index:02d}'}
                          for index in range(1, ep.MAX_AUTO_MODELS + 2)]
        registry.write_json(self.root / antigravity_worker.CATALOG, {
            'release': antigravity_worker.CLI_SHA512,
            'status': 'ready',
            'models': catalog_models,
        })
        ep.update('antigravity', {'enabled': True}, self.settings)
        for index in range(1, ep.MAX_AUTO_MODELS + 1):
            ep.update('antigravity', {'register_native_model': {'model': f'ag-{index:02d}', 'auto_candidate': True}}, self.settings)
        self.assertTrue(ep.snapshot()['readable'])
        self.assertEqual(len(ep.snapshot()['endpoints']['antigravity']['auto_models']), ep.MAX_AUTO_MODELS)

        ag33_id = antigravity_worker.model_row_id('ag-33')
        with self.assertRaisesRegex(ValueError, '32'):
            ep.update('antigravity', {'register_native_model': {'model': 'ag-33', 'auto_candidate': True}}, self.settings)
        ag_after = ep.snapshot()
        self.assertTrue(ag_after['readable'])
        self.assertEqual(len(ag_after['endpoints']['antigravity']['auto_models']), ep.MAX_AUTO_MODELS)
        self.assertNotIn(ag33_id, ag_after['endpoints']['antigravity']['auto_models'])
        self.assertFalse(any(m['id'] == ag33_id for m in registry.list_models()['models']))

        ag_manual = ep.update('antigravity', {'register_native_model': {'model': 'ag-33', 'auto_candidate': False}}, self.settings)
        self.assertTrue(ep.snapshot()['readable'])
        self.assertEqual(len(ag_manual['auto_models']), ep.MAX_AUTO_MODELS)
        self.assertNotIn(ag33_id, ag_manual['auto_models'])
        self.assertEqual(ep.gate('antigravity', registry.get_model(ag33_id), self.settings, automatic=False), 'antigravity')

    def test_antigravity_per_model_thought_level_config_snapshot_and_observability(self):
        import antigravity_worker

        registry.write_json(self.root / antigravity_worker.CATALOG, {
            'release': antigravity_worker.CLI_SHA512,
            'status': 'ready',
            'models': [
                {
                    'modelId': 'gemini-4-neon',
                    'name': 'Gemini 4 Neon',
                    'thought_level': {
                        'status': 'supported',
                        'default_value': 'high',
                        'options': [{'value': v, 'name': v.upper()} for v in ('low', 'medium', 'high', 'xhigh')],
                    },
                },
                {
                    'modelId': 'claude-sonnet-5.5',
                    'name': 'Claude Sonnet 5.5',
                    'thought_level': {
                        'status': 'supported',
                        'default_value': 'medium',
                        'options': [{'value': v, 'name': v.upper()} for v in ('low', 'medium', 'high')],
                    },
                },
                {
                    'modelId': 'model-no-thought',
                    'name': 'No Thought',
                    'thought_level': {'status': 'unconfigurable', 'options': []},
                },
                {'modelId': 'model-legacy-cat', 'name': 'Legacy Catalog'},
            ],
        })
        ep.update('antigravity', {'enabled': True}, self.settings)

        # Register per-model thought levels (explicit + native default); reject unsupported values.
        neon = ep.update('antigravity', {'register_native_model': {'model': 'gemini-4-neon', 'thought_level': 'xhigh'}}, self.settings)['model']
        sonnet = ep.update('antigravity', {'register_native_model': {'model': 'claude-sonnet-5.5', 'thought_level': 'default'}}, self.settings)['model']
        unconf = ep.update('antigravity', {'register_native_model': {'model': 'model-no-thought'}}, self.settings)['model']
        legacy_cat = ep.update('antigravity', {'register_native_model': {'model': 'model-legacy-cat'}}, self.settings)['model']

        self.assertEqual(neon['thought_level'], 'xhigh')
        self.assertEqual(neon['thinking_level'], 'default')
        self.assertEqual(neon['antigravity_thought']['levels'], ['low', 'medium', 'high', 'xhigh'])
        self.assertEqual(sonnet['thought_level'], 'default')
        self.assertEqual(sonnet['antigravity_thought']['levels'], ['low', 'medium', 'high'])
        self.assertEqual(unconf['thought_level'], 'default')
        self.assertEqual(unconf['antigravity_thought']['catalog_status'], 'unconfigurable')
        self.assertEqual(legacy_cat['thought_level'], 'default')
        self.assertEqual(legacy_cat['antigravity_thought']['catalog_status'], 'unknown')

        for bad_payload in [
            {'model': 'claude-sonnet-5.5', 'thought_level': 'xhigh'},
            {'model': 'model-no-thought', 'thought_level': 'low'},
            {'model': 'model-legacy-cat', 'thought_level': 'high'},
        ]:
            with self.subTest(bad_payload=bad_payload), self.assertRaises(ValueError):
                ep.update('antigravity', {'register_native_model': bad_payload}, self.settings)
        # Codex does not accept Antigravity's thought_level parameter.
        with self.assertRaises(ValueError):
            ep.update('codex', {'register_native_model': {'model': 'Sol', 'thought_level': 'high'}}, self.settings)

        # Updating one model's thought_level does not disturb other models or endpoint defaults.
        before_ep = ep.snapshot()['endpoints']['antigravity']
        updated_sonnet = ep.update('antigravity', {'model_thought_level': {'model_id': sonnet['id'], 'thought_level': 'high'}}, self.settings)['model']
        self.assertEqual(updated_sonnet['thought_level'], 'high')
        self.assertEqual(registry.get_model(neon['id'])['thought_level'], 'xhigh')
        self.assertEqual(ep.snapshot()['endpoints']['antigravity'], before_ep)
        self.assertEqual(registry.list_models()['default_model'], 'local')

        # Dispatch freezes task snapshot; later model config changes never mutate queued task.
        proj = self.root / 'proj'
        proj.mkdir()
        (proj / 'note.txt').write_text('hello', encoding='utf-8')
        body = {'kind': 'chat', 'prompt': 'inspect', 'model_id': sonnet['id'], 'route_mode': 'manual',
                'project': str(proj), 'readonly_files': ['note.txt'], 'antigravity_thought_level': 'low'}
        with patch.object(panel.EXECUTOR, 'submit'), \
             patch.object(workflow_settings, 'snapshot', return_value=self.settings), \
             patch.object(panel, 'connectivity_gate', return_value={'blocked': False, 'checked': False, 'message': '', 'verdict': '', 'check': None}):
            queued = panel.submit_task(body)
        self.assertEqual(queued['antigravity_thought_level'], 'high')
        self.assertEqual(queued['antigravity']['thought_level']['requested'], 'high')
        self.assertIsNone(queued['antigravity']['thought_level']['applied'])

        # A model whose saved tier was withdrawn cannot be offered as a route alternative.
        catalog_path = self.root / antigravity_worker.CATALOG
        catalog = registry.read_json(catalog_path)
        withdrawn = deepcopy(catalog)
        withdrawn['models'][0]['thought_level']['options'].pop()
        with patch.object(workflow_settings, 'snapshot', return_value=self.settings):
            initial_preview = panel.preview_route(body)
            self.assertEqual(initial_preview['resolved']['antigravity_thought_level'], 'high')
            self.assertIn(neon['id'], {candidate['model_id'] for candidate in initial_preview['alternatives']})
            registry.write_json(catalog_path, withdrawn)
            updated_preview = panel.preview_route(body)
            self.assertNotIn(neon['id'], {candidate['model_id'] for candidate in updated_preview['alternatives']})
        registry.write_json(catalog_path, catalog)

        # Updating sonnet while queued is allowed and keeps queued snapshot intact.
        ep.update('antigravity', {'model_thought_level': {'model_id': sonnet['id'], 'thought_level': 'low'}}, self.settings)
        self.assertEqual(registry.get_model(sonnet['id'])['thought_level'], 'low')
        saved_queued = registry.read_task(registry.task_dir(queued['id'], str(proj)))
        self.assertEqual(saved_queued['antigravity_thought_level'], 'high')

        # HTTP thought_level-only save works while task is queued and preserves queued snapshot.
        server = ThreadingHTTPServer(('127.0.0.1', 0), panel.Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        opener = build_opener(ProxyHandler({}))
        headers = {'Content-Type': 'application/json', 'X-Panel-Token': panel.TOKEN}
        url = f'http://127.0.0.1:{server.server_port}/api/models/{sonnet["id"]}/save'
        with opener.open(Request(url, data=json.dumps({'thought_level': 'default'}).encode(), headers=headers)) as resp:
            self.assertEqual(json.load(resp)['thought_level'], 'default')
        self.assertEqual(registry.read_task(registry.task_dir(queued['id'], str(proj)))['antigravity_thought_level'], 'high')

        # Observability separates requested level and ACP receipt, and handles legacy tasks honestly.
        obs_new = panel.observability_view({
            'id': 't-new', 'engine': 'antigravity', 'kind': 'chat', 'model': 'gemini-4-neon',
            'antigravity_thought_level': 'default',
            'antigravity_thought_receipt': {'requested': 'default', 'applied': 'high', 'verified': True,
                                            'model': 'gemini-4-neon', 'source': 'acp_config_options'},
        })
        self.assertEqual(obs_new['antigravity_thought']['requested'], 'default')
        self.assertEqual(obs_new['antigravity_thought']['applied'], 'high')
        self.assertFalse(obs_new['cost']['known'])
        self.assertEqual(obs_new['cost']['billing_source'], 'antigravity-native-account')

        obs_legacy = panel.observability_view({'id': 't-old', 'engine': 'antigravity', 'kind': 'chat', 'model': 'gemini-4-neon'})
        self.assertEqual(obs_legacy['antigravity_thought']['requested'], 'legacy_unset')
        self.assertIsNone(obs_legacy['antigravity_thought']['applied'])
        self.assertEqual(obs_legacy['antigravity_thought']['source'], 'legacy_unrecorded')

        # Authorization still refuses dispatch when hard budget or call caps are enforced.
        for bad_settings in [
            {**self.settings, 'paid_allowed': False},
            {**self.settings, 'enforce_paid_budget': True},
            {**self.settings, 'enforce_model_call_limit': True},
        ]:
            with self.subTest(bad_settings=bad_settings), \
                 patch.object(panel.EXECUTOR, 'submit'), \
                 patch.object(workflow_settings, 'snapshot', return_value=bad_settings), \
                 self.assertRaises(ValueError):
                panel.submit_task(body)


if __name__ == '__main__':
    unittest.main()
