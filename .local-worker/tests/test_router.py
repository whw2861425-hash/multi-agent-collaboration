"""Routing negative tests for capacity semantics, risk calibration and no-leak.

These pin the E1 contract: approximate token guesses only warn, explicit
declarations/declared minimums and the capability-complexity gate still block,
paid authorization and manual selection keep working, rework risk is
family-deduplicated from independent review evidence, and the public JSON keeps
prediction, actual ledger and unknown price apart without leaking secrets.
"""
import json
from datetime import datetime, timezone
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import model_registry as registry
import workflow_settings as settings
import model_router as router


SYSTEM_ERRORS = (
    '已达到本任务模型请求次数上限；需要主脑验收或重新拆分',
    '本次请求的保守费用会超出单任务或今日预算，已阻止发送',
    'Internal error: turn failed: Connection error.',
    '输入与输出的保守估计超过上下文窗口，请缩小上下文或降低输出上限',
)


def failed_record(task_id, model_id, category, error=None, parent=None):
    record = {'id': task_id, 'status': 'failed', 'model_id': model_id,
              'route': {'requirements': {'category': category}}}
    if error:
        record['error'] = error
    if parent:
        record['parent_task_id'] = parent
    return record


class RouterBase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.saved = registry.HERE, registry.REGISTRY, registry.RUNS
        registry.HERE = Path(self.temp.name)
        registry.REGISTRY = registry.HERE / 'models.json'
        registry.RUNS = registry.HERE / 'runs'
        self.local = {'id': 'local', 'name': 'local', 'provider': 'local', 'model': 'qwen', 'enabled': True,
                      'max_input_tokens': 262144, 'max_output_tokens': 8192,
                      'preferred_tasks': ['单文件修改', '信息整理'], 'max_task_complexity': 'simple',
                      'cost_preference': 'economy'}
        self.paid = {'id': 'paid', 'name': 'paid', 'provider': 'deepseek', 'api_base': 'https://api.deepseek.com',
                     'model': 'deepseek-flash', 'enabled': True, 'api_key_set': True, 'max_input_tokens': 1000000,
                     'max_output_tokens': 64000,
                     'preferred_tasks': ['多文件修改', '复杂逻辑分析', '疑难问题排查'],
                     'max_task_complexity': 'complex', 'cost_preference': 'balanced',
                     'billing': {'balance': {'status': 'ready', 'is_available': True,
                                             'balance_infos': [{'currency': 'CNY', 'total_balance': '10'}]}}}
        self.on = {**settings.DEFAULTS, 'enabled': True, 'paid_allowed': True}
        self.body = {'kind': 'edit', 'engine': 'dsh', 'route_mode': 'auto', 'prompt': 'task', 'files': ['a.py'],
                     'routing': {'category': 'code_small', 'complexity': 'simple', 'input_tokens': 8192,
                                 'output_tokens': 4096, 'expected_calls': 3}}

    def tearDown(self):
        registry.HERE, registry.REGISTRY, registry.RUNS = self.saved
        self.temp.cleanup()

    def choose(self, body=None, **kwargs):
        return router.choose(body or self.body, kwargs.pop('models', [self.local, self.paid]),
                             kwargs.pop('settings', self.on), **kwargs)

    def manual(self, model_id, **routing):
        merged = {'category': 'code_small', 'complexity': 'simple', 'expected_calls': 1}
        merged.update(routing)
        return {**self.body, 'route_mode': 'manual', 'model_id': model_id, 'routing': merged}


class CapacitySemanticsTests(RouterBase):
    def test_approximate_estimates_warn_instead_of_hard_blocking(self):
        body = self.manual('local', estimated_input_tokens=300000, estimated_output_tokens=9000)
        route = self.choose(body)
        self.assertEqual(route['model_id'], 'local')
        self.assertTrue(route['warnings'])
        self.assertTrue(any('近似' in warning for warning in route['warnings']))
        self.assertEqual(route['requirements']['capacity']['estimates']['output_tokens'], 9000)
        self.assertEqual(route['requirements']['capacity']['estimate_semantics'], 'approximate')
        self.assertIn('近似', route['reason'])

    def test_explicit_declarations_and_declared_minimums_still_gate(self):
        for routing in ({'input_tokens': 300000}, {'output_tokens': 9000}):
            self.assertEqual(self.choose(self.manual('local', **routing))['model_id'], 'local')
        for routing in ({'min_input_tokens': 300000}, {'min_output_tokens': 9000}):
            with self.assertRaises(ValueError):
                self.choose(self.manual('local', **routing))

    def test_capability_complexity_gate_is_unchanged(self):
        body = {**self.body, 'routing': {**self.body['routing'], 'category': 'code_multi', 'complexity': 'complex'}}
        route = self.choose(body)
        self.assertEqual(route['model_id'], 'paid')
        self.assertIn('复杂度', route['excluded'][0]['reason'])

    def test_single_request_target_is_clamped_to_model_ceiling(self):
        route = self.choose({**self.manual('paid'), 'request_output_tokens': 32768})
        self.assertEqual(route['single_request_output']['task_target'], 32768)
        self.assertEqual(route['single_request_output']['model_ceiling'], 64000)
        self.assertEqual(route['single_request_output']['effective_target'], 32768)
        self.assertEqual(self.paid['max_output_tokens'], 64000)
        # The model ceiling is a capability bound; the task target only clamps it.
        body = {**self.manual('local'), 'request_output_tokens': 9000}
        clamped = self.choose(body)
        self.assertEqual(clamped['single_request_output']['effective_target'], 8192)

    def test_requirements_stay_backward_compatible_with_approximate_defaults(self):
        req = router.requirements(self.body)
        self.assertEqual((req['input_tokens'], req['output_tokens'], req['expected_calls']), (8192, 4096, 3))
        self.assertEqual(req['capacity']['declared'], {'input_tokens': 8192, 'output_tokens': 4096})
        default = router.requirements({'kind': 'edit', 'routing': {}})
        self.assertIsNone(default['capacity']['declared']['input_tokens'])
        self.assertEqual(default['capacity']['estimates']['input_tokens'], 4096)
        self.assertEqual(default['output_tokens'], 4096)

    def test_declared_minimum_round_trips_through_stored_requirements(self):
        req = router.requirements({'kind': 'edit', 'routing': {'min_output_tokens': 6000}})
        self.assertEqual(req['min_output_tokens'], 6000)
        self.assertEqual(req['capacity']['minimum']['output_tokens'], 6000)
        replayed = router.requirements({'kind': 'edit', 'routing': req})
        self.assertEqual(replayed['min_output_tokens'], 6000)
        absent = router.requirements({'kind': 'edit', 'routing': {}})
        self.assertNotIn('min_output_tokens', absent)
        self.assertNotIn('min_input_tokens', absent)

    def test_legacy_unclassified_history_still_lowers_expected_cost_backward_compatibly(self):
        body = self.manual('paid', expected_calls=3)
        base = self.choose(body)['estimated_cost_cny']
        history = [{'model_id': 'paid', 'status': 'failed',
                    'route': {'requirements': {'category': 'code_small'}}}]
        self.assertEqual(self.choose(body, history=history)['estimated_cost_cny'], base)

    def test_estimate_override_prices_and_round_trips_without_becoming_strict(self):
        body=self.manual('paid', input_tokens=4096, estimated_input_tokens=200000)
        route=self.choose(body)
        replay=self.choose({**body,'routing':route['requirements']})
        self.assertEqual(replay['requirements']['capacity']['estimates']['input_tokens'],200000)
        self.assertEqual(route['estimated_cost_cny'],replay['estimated_cost_cny'])
        base=self.choose(self.manual('paid',input_tokens=4096))
        self.assertGreater(route['estimated_cost_cny'],base['estimated_cost_cny'])


class AuthorizationTests(RouterBase):
    def test_manual_selection_declared_candidates_and_failed_ids_still_work(self):
        self.assertEqual(self.choose(self.manual('local'))['model_id'], 'local')
        body = {**self.body, 'routing': {**self.body['routing'], 'category': 'other',
                                         'eligible_model_ids': ['local'], 'failed_model_ids': ['local']}}
        with self.assertRaisesRegex(ValueError, '失败'):
            self.choose(body)

    def test_paid_permission_is_not_bypassed_and_never_silently_falls_back(self):
        complex_body = {**self.body, 'routing': {**self.body['routing'], 'category': 'code_multi',
                                                 'complexity': 'complex'}}
        with self.assertRaisesRegex(ValueError, '付费执行'):
            self.choose(complex_body, settings={**self.on, 'paid_allowed': False})
        route = self.choose(complex_body)
        self.assertEqual(route['model_id'], 'paid')

    def test_unknown_paid_price_is_an_error_not_zero(self):
        unknown = {**self.paid, 'provider': 'glm', 'api_base': 'https://example.invalid/v1', 'pricing_cny': None}
        with self.assertRaisesRegex(ValueError, '单价'):
            self.choose(self.manual('paid'), models=[unknown])
        self.assertIsNone(router.rates_for(unknown))
        self.assertFalse(router.pricing_info(unknown)['known'])
        self.assertTrue(router.pricing_info(self.local)['known'])
        self.assertEqual(router.pricing_info(self.local)['source'], 'self_hosted')


class ReworkRiskTests(RouterBase):
    def test_quality_family_is_deduplicated_and_system_failures_excluded(self):
        history = [
            {'id': 'Q1', 'status': 'completed', 'model_id': 'paid',
             'route': {'requirements': {'category': 'code_multi'}},
             'review': {'state': 'returned', 'executor_status': 'completed', 'returned_criteria': ['c1']}},
            failed_record('Q2', 'paid', 'code_multi', error='DSH 提前结束：max_tokens', parent='Q1'),
        ]
        history += [failed_record('S%d' % index, 'paid', 'code_multi', error=text)
                    for index, text in enumerate(SYSTEM_ERRORS)]
        risk = router.rework_risk(history, 'paid', 'code_multi')
        self.assertEqual(risk['verified_samples'], 1)
        self.assertEqual(risk['quality_rework_families'], 1)
        self.assertEqual(risk['families'], 5)
        self.assertEqual(risk['excluded']['system_families'], 4)
        self.assertEqual(risk['confidence'], 'low')
        self.assertTrue(any('校准成熟' in note for note in risk['notes']))
        self.assertEqual(risk['basis'], 'verified_independent_review')
        self.assertEqual(risk['retry_factor'], round(1 + 2 / 3, 4))

    def test_system_failures_do_not_become_a_price_multiplier(self):
        all_system = [failed_record('S%d' % index, 'paid', 'code_small', error=text)
                      for index, text in enumerate(SYSTEM_ERRORS * 3)]
        risk = router.rework_risk(all_system, 'paid', 'code_small')
        self.assertEqual(risk['basis'], 'no_samples')
        self.assertEqual(risk['retry_factor'], 1.0)
        self.assertEqual(risk['excluded']['system_families'], 12)

        mixed = [failed_record('S%d' % index, 'paid', 'code_small', error=text)
                 for index, text in enumerate(SYSTEM_ERRORS)]
        mixed += [failed_record('U%d' % index, 'paid', 'code_small') for index in range(5)]
        risk = router.rework_risk(mixed, 'paid', 'code_small')
        self.assertEqual(risk['verified_samples'], 0)
        self.assertEqual(risk['basis'], 'unverified_legacy_default')
        self.assertEqual(risk['excluded']['system_families'], 4)
        self.assertLess(risk['retry_factor'], 5.5)  # legacy counted all 9 failures

    def test_empty_history_is_an_honest_default(self):
        risk = router.rework_risk([], 'paid', 'code_small')
        self.assertEqual(risk['retry_factor'], 1.0)
        self.assertEqual(risk['basis'], 'no_samples')
        self.assertEqual(risk['confidence'], 'none')
        self.assertIsNone(risk['quality_rework_rate'])

    def test_cost_block_separates_prediction_observed_and_unknown(self):
        history = [{'id': 'h1', 'model_id': 'paid', 'status': 'completed',
                    'route': {'requirements': {'category': 'code_small'}},
                    'cost_settled_cny': 0.0123, 'cost_unknown_calls': 2, 'model_calls': 4}]
        route = self.choose(self.manual('paid'), history=history)
        cost = route['cost']
        self.assertEqual(cost['prediction']['kind'], 'prediction')
        self.assertAlmostEqual(cost['observed']['settled_cost_cny'], 0.0123)
        self.assertEqual(cost['observed']['unknown_cost_calls'], 2)
        self.assertEqual(cost['observed']['observed_calls'], 4)
        self.assertEqual(cost['observed']['settled_samples'], 1)
        self.assertTrue(cost['pricing']['known'])
        self.assertEqual(cost['pricing']['source'], 'official_schedule')
        prediction = cost['prediction']
        self.assertLessEqual(prediction['interval_low_cny'], prediction['estimated_cost_cny'])
        self.assertGreaterEqual(prediction['interval_high_cny'], prediction['estimated_cost_cny'])

    def test_public_route_json_does_not_leak_secrets(self):
        paid = {**self.paid, 'api_key': 'TOP-SECRET-ABC', 'billing_token': 'SECRET-TOKEN-XYZ'}
        route = self.choose(self.manual('paid'), models=[self.local, paid])
        blob = json.dumps(route, ensure_ascii=False)
        self.assertNotIn('TOP-SECRET-ABC', blob)
        self.assertNotIn('SECRET-TOKEN-XYZ', blob)
        self.assertNotIn('api_key', blob)
        self.assertNotIn('billing_token', blob)
        self.assertIn('estimated_cost_cny', route)
        self.assertIn('failure_risk', route)

    def test_risk_dictionary_is_json_serializable_and_read_only(self):
        history = [failed_record('S1', 'paid', 'code_small', error='429 Too Many Requests')]
        before = json.dumps(history, ensure_ascii=False, sort_keys=True)
        route = self.choose(self.manual('paid'), history=history)
        json.dumps(route, ensure_ascii=False)
        self.assertEqual(json.dumps(history, ensure_ascii=False, sort_keys=True), before)


class RoutePreviewTests(RouterBase):
    def setUp(self):
        super().setUp()
        registry.write_json(registry.REGISTRY, {'default_model': 'local', 'models': [self.local]})
        self.project = registry.HERE / 'project'
        self.project.mkdir()
        self.manual = {'kind': 'edit', 'route_mode': 'manual', 'engine': 'dsh',
                       'model_id': 'local', 'prompt': 'task', 'files': ['a.py']}

    def test_edit_requires_the_same_project_as_dispatch(self):
        import panel_server as panel

        with patch.object(panel.dsh_worker, 'availability', return_value={'ready': True}):
            with self.assertRaises(panel.RoutePreviewError) as preview:
                panel.preview_route(self.manual)
            with self.assertRaises(ValueError) as dispatch:
                panel.submit_task(dict(self.manual))
        self.assertEqual(str(preview.exception), str(dispatch.exception))

    def test_missing_readonly_file_in_legacy_context_is_refused(self):
        import panel_server as panel

        body = {**self.manual, 'kind': 'chat', 'project': str(self.project)}
        with patch.object(panel.dsh_worker, 'availability', return_value={'ready': True}):
            with self.assertRaises(panel.RoutePreviewError) as failure:
                panel.preview_route(body)
        preview = failure.exception.preview
        self.assertFalse(preview['selected'])
        self.assertFalse(preview['candidates'][0]['selected'])
        self.assertIn('已存在的文件', preview['no_candidate_reason'])

    def test_backup_preview_preserves_paid_budget_lock_and_unknown_resources(self):
        import panel_server as panel

        models = [self.paid, {**self.paid, 'id': 'second', 'name': 'Separate paid backend'}]
        candidate = {'model_id': 'second', 'engine': 'dsh', 'eligible': True}
        args = dict(mode='auto', route={'candidates': [candidate]},
                    routing_body=self.body, routing_data={'models': models},
                    settings={**self.on, 'enforce_paid_budget': True},
                    tasks=[], task_conn_obs={}, daily_cost={'remaining_cny': 10},
                    kind='edit', files=['a.py'], readonly_files=[], project_resolved=self.project,
                    link_parent=None, stage_limited=False, require_brain_agent=False,
                    readiness_fn=lambda _engine: {'ready': True}, reservations={}, primary_model_id='paid',
                    primary_resource='first-backend')
        conc = {'shared_resource': {'resource': 'other-backend'}, 'currently_blocked': False,
                'parallel_semantic': {'independent_endpoints_parallel': True}}
        access = {'access_mode': 'project', 'access_mode_label': '项目范围'}
        with patch.object(panel, '_preview_candidate_gate', return_value=(access, None)), \
                patch.object(panel, '_preview_concurrency_for', return_value=conc), \
                patch.object(panel.execution_resources, 'safe_snapshot') as snapshot:
            alternatives, _ = panel._preview_alternatives(**args, res_error='')
            self.assertEqual(len(alternatives), 1)
            self.assertIn('共享付费预算锁', alternatives[0]['reason'])
            self.assertFalse(alternatives[0]['shares_primary_resource'])
            none, note = panel._preview_alternatives(**args, res_error='unreadable')
            self.assertEqual(none, [])
            self.assertIn('资源注册表不可读', note)
            snapshot.assert_not_called()

    def test_successful_manual_preview_reports_binding_and_access_without_enqueue(self):
        import panel_server as panel

        body = {**self.manual, 'project': str(self.project), 'write_scope': 'declared_files'}
        with patch.object(panel.dsh_worker, 'availability', return_value={'ready': True}), \
                patch.object(panel.EXECUTOR, 'submit') as submit:
            route = panel.preview_route(body)
        self.assertTrue(route['selected'])
        self.assertEqual(route['resolved']['engine'], 'dsh')
        self.assertEqual(route['binding']['model_id'], 'local')
        self.assertEqual(route['task_access']['write_scope'], 'declared_files')
        submit.assert_not_called()
        self.assertFalse((self.project / '.model-desk').exists())

    def test_codex_and_antigravity_multi_model_auto_candidates_and_preview(self):
        import antigravity_worker
        import execution_endpoints as ep
        import execution_engines as engines
        import panel_server as panel

        native_settings = {**self.on, 'enforce_paid_budget': False, 'enforce_model_call_limit': False}
        ep.update('codex', {'enabled': True}, native_settings)
        ep.update('codex', {'register_native_model': {'model': 'Sol', 'auto_candidate': True}}, native_settings)
        ep.update('codex', {'register_native_model': {'model': 'Astra', 'auto_candidate': True}}, native_settings)
        ep.update('codex', {'register_native_model': {'model': 'extra', 'auto_candidate': False}}, native_settings)

        registry.write_json(registry.HERE / antigravity_worker.CATALOG, {
            'release': antigravity_worker.CLI_SHA512,
            'status': 'ready',
            'models': [
                {'modelId': 'gemini-4-pro', 'name': 'Gemini 4 Pro'},
                {'modelId': 'claude-opus-5.5', 'name': 'Claude Opus 5.5'},
            ],
        })
        ep.update('antigravity', {'enabled': True}, native_settings)
        gem = ep.update('antigravity', {'register_native_model': {'model': 'gemini-4-pro', 'auto_candidate': True}}, native_settings)['model']
        opus = ep.update('antigravity', {'register_native_model': {'model': 'claude-opus-5.5', 'auto_candidate': True}}, native_settings)['model']

        with patch.object(panel.workflow_settings, 'snapshot', return_value=native_settings), \
             patch.object(engines, 'availability', return_value={'ready': True, 'name': 'fixture'}), \
             patch.object(engines, 'public_availability', return_value={'ready': True, 'name': 'fixture'}), \
             patch.object(panel, 'public_tasks', return_value=[]), \
             patch.object(panel.EXECUTOR, 'submit') as submit:
            # Auto preview with both Codex models eligible selects one and marks the other eligible,
            # while non-auto Codex model is excluded with an explicit endpoint-candidate explanation.
            codex_auto = panel.preview_route({
                'kind': 'chat', 'route_mode': 'auto', 'project': str(self.project),
                'prompt': 'inspect', 'files': [],
                'routing': {'category': 'analysis', 'complexity': 'medium',
                            'eligible_model_ids': ['codex-Sol', 'codex-Astra']},
            })
            self.assertTrue(codex_auto['selected'])
            self.assertIn(codex_auto['model_id'], ('codex-Sol', 'codex-Astra'))
            by_id = {item['model_id']: item for item in codex_auto['candidates']}
            self.assertTrue(by_id['codex-Sol']['eligible'])
            self.assertTrue(by_id['codex-Astra']['eligible'])
            self.assertFalse(by_id['codex-extra']['eligible'])
            self.assertIn('自动候选', by_id['codex-extra']['reason'])
            self.assertFalse(by_id['codex-Astra']['account_verification']['verified'])
            self.assertTrue(any('账户可用性' in w for w in codex_auto['warnings']))

            # Auto preview targeting Astra succeeds without switching card current_model away from Sol.
            astra_auto = panel.preview_route({
                'kind': 'chat', 'route_mode': 'auto', 'project': str(self.project),
                'prompt': 'inspect', 'files': [],
                'routing': {'category': 'analysis', 'complexity': 'medium',
                            'eligible_model_ids': ['codex-Astra']},
            })
            self.assertEqual(astra_auto['model_id'], 'codex-Astra')
            self.assertEqual(ep.snapshot()['endpoints']['codex']['current_model'], 'codex-Sol')

            # Manual preview can dispatch non-auto registered Codex model without switching card current_model.
            extra_manual = panel.preview_route({
                'kind': 'chat', 'route_mode': 'manual', 'model_id': 'codex-extra',
                'project': str(self.project), 'prompt': 'inspect', 'files': [],
            })
            self.assertTrue(extra_manual['selected'])
            self.assertEqual(extra_manual['model_id'], 'codex-extra')
            self.assertEqual(extra_manual['binding']['model_id'], 'codex-extra')

            # Antigravity auto preview evaluates both Gemini and Claude Opus 5.5 without switching current_model.
            ag_auto = panel.preview_route({
                'kind': 'chat', 'route_mode': 'auto', 'project': str(self.project),
                'prompt': 'inspect', 'files': [],
                'routing': {'category': 'analysis', 'complexity': 'medium',
                            'eligible_model_ids': [gem['id'], opus['id']]},
            })
            self.assertTrue(ag_auto['selected'])
            ag_by_id = {item['model_id']: item for item in ag_auto['candidates']}
            self.assertTrue(ag_by_id[gem['id']]['eligible'])
            self.assertTrue(ag_by_id[opus['id']]['eligible'])

            ag_opus = panel.preview_route({
                'kind': 'chat', 'route_mode': 'auto', 'project': str(self.project),
                'prompt': 'inspect', 'files': [],
                'routing': {'category': 'analysis', 'complexity': 'medium',
                            'eligible_model_ids': [opus['id']]},
            })
            self.assertEqual(ag_opus['model_id'], opus['id'])
            self.assertEqual(ag_opus['model'], 'claude-opus-5.5')
            self.assertEqual(ep.snapshot()['endpoints']['antigravity']['current_model'], gem['id'])
        submit.assert_not_called()

    def test_connectivity_verdict_and_describe_preserve_unknown_freshness_and_no_circuit_breaker(self):
        from datetime import timedelta
        import failure_classification as fc

        now = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
        unknown = router.describe_connectivity(self.local, moment=now)
        self.assertEqual(unknown['state'], 'unknown')
        self.assertFalse(unknown['observed'])
        self.assertFalse(unknown['blocked'])
        self.assertFalse(unknown['remote_probed'])

        fresh_fail_model = {**self.local, 'last_check': {
            'ok': False, 'kind': 'generation', 'at': (now - timedelta(seconds=60)).isoformat()}}
        fresh = router.connectivity_verdict(fresh_fail_model, moment=now)
        self.assertEqual(fresh['state'], 'failed_fresh')
        self.assertTrue(fresh['blocked'])
        self.assertFalse(fresh['stale'])

        stale_fail_model = {**self.local, 'last_check': {
            'ok': False, 'kind': 'generation', 'at': (now - timedelta(seconds=3600)).isoformat()}}
        stale = router.connectivity_verdict(stale_fail_model, moment=now)
        self.assertEqual(stale['state'], 'failed_stale')
        self.assertFalse(stale['blocked'])
        self.assertTrue(stale['stale'])

        reach_fail = router.connectivity_verdict({**self.local, 'last_check': {
            'ok': False, 'kind': 'reachability', 'at': (now - timedelta(seconds=10)).isoformat()}}, moment=now)
        self.assertEqual(reach_fail['state'], 'reachability_failed')
        self.assertFalse(reach_fail['blocked'])
        self.assertTrue(reach_fail['stale'])

        ok_check = router.connectivity_verdict({**self.local, 'last_check': {
            'ok': True, 'kind': 'generation', 'at': (now - timedelta(seconds=30)).isoformat()}}, moment=now)
        self.assertEqual(ok_check['state'], 'observed_ok')
        self.assertTrue(ok_check['observed'])
        self.assertFalse(ok_check['blocked'])

        # Recent task connectivity failure is advisory only (no global circuit breaker)
        # and is superseded by a later completed task on the same model.
        recent_history = [{'id': 't-net-1', 'model_id': 'local', 'status': 'failed',
                           'error': '429 Too Many Requests',
                           'ended_at': (now - timedelta(seconds=120)).isoformat()}]
        obs = fc.connectivity_observations(recent_history)
        self.assertEqual(obs['local']['reason'], 'server_rate_limited')
        described = router.describe_connectivity(self.local, history=recent_history, moment=now)
        self.assertEqual(described['state'], 'observed_task_fault_fresh')
        self.assertFalse(described['blocked'])
        self.assertTrue(described['recent_task_fault']['advisory_only'])
        self.assertTrue(described['recent_task_fault']['fresh'])
        route = self.choose(self.body, models=[self.local], history=recent_history, moment=now)
        self.assertEqual(route['model_id'], 'local')
        self.assertTrue(any('仅提示' in w for w in route['warnings']))

        superseded_history = recent_history + [{'id': 't-ok-2', 'model_id': 'local', 'status': 'completed',
                                                'ended_at': (now - timedelta(seconds=30)).isoformat()}]
        self.assertEqual(fc.connectivity_observations(superseded_history), {})
        self.assertEqual(router.describe_connectivity(self.local, history=superseded_history, moment=now)['state'],
                         'unknown')

    def test_preview_alternatives_exclude_over_limit_and_hard_refused_candidates(self):
        import execution_endpoints as ep
        import execution_engines as engines
        import panel_server as panel

        local_ok = {**self.local, 'id': 'local-ok', 'name': 'Local OK', 'api_base': 'http://127.0.0.1:1235/v1',
                    'default_agent': 'pi'}
        local_fresh_fail = {**self.local, 'id': 'local-fail', 'name': 'Local Fresh Fail',
                            'api_base': 'http://127.0.0.1:1236/v1', 'default_agent': 'dsh',
                            'last_check': {'ok': False, 'kind': 'generation', 'at': registry.now()}}
        local_disabled_ep = {**self.local, 'id': 'local-dis', 'name': 'Local Disabled',
                             'api_base': 'http://127.0.0.1:1237/v1', 'enabled': False}
        paid_model = {**self.paid, 'id': 'paid-ds', 'default_agent': 'dsh'}
        registry.write_json(registry.REGISTRY, {
            'default_model': 'paid-ds',
            'models': [local_ok, local_fresh_fail, local_disabled_ep, paid_model],
        })
        ep.update('codex', {'enabled': True}, {**self.on, 'enforce_paid_budget': False, 'enforce_model_call_limit': False})
        ep.update('codex', {'register_native_model': {'model': 'Sol', 'auto_candidate': True}},
                  {**self.on, 'enforce_paid_budget': False, 'enforce_model_call_limit': False})

        # paid_allowed=False + enforce_paid_budget=True: manual preview of paid_ds fails,
        # only local-ok survives as a valid read-only alternative (never paid, never fresh-failed,
        # never disabled, never native with hard limits), and paid_allowed stays False.
        strict = {**self.on, 'paid_allowed': False, 'enforce_paid_budget': True, 'enforce_model_call_limit': True}
        with patch.object(panel.workflow_settings, 'snapshot', return_value=strict), \
             patch.object(engines, 'availability', return_value={'ready': True, 'name': 'fixture'}), \
             patch.object(engines, 'public_availability', return_value={'ready': True, 'name': 'fixture'}), \
             patch.object(panel, 'public_tasks', return_value=[]), \
             patch.object(panel, 'build_opener', side_effect=AssertionError('preview must not probe network')), \
             patch.object(panel.EXECUTOR, 'submit') as submit:
            with self.assertRaises(panel.RoutePreviewError) as caught:
                panel.preview_route({
                    'kind': 'chat', 'route_mode': 'manual', 'model_id': 'paid-ds',
                    'project': str(self.project), 'prompt': 'inspect', 'files': [],
                    'routing': {'category': 'analysis', 'complexity': 'simple', 'expected_calls': 1},
                })
            preview = caught.exception.preview
            self.assertFalse(preview['selected'])
            self.assertTrue(preview['binding']['preserved'])
            self.assertEqual([item['model_id'] for item in preview['alternatives']], ['local-ok'])
            self.assertEqual(preview['alternatives'][0]['connectivity']['state'], 'unknown')
            self.assertFalse(strict['paid_allowed'])

            # Global call limit exceeded -> zero alternatives may leak through.
            with self.assertRaises(panel.RoutePreviewError) as over_calls:
                panel.preview_route({
                    'kind': 'chat', 'route_mode': 'manual', 'model_id': 'local-ok',
                    'project': str(self.project), 'prompt': 'inspect', 'files': [],
                    'routing': {'category': 'analysis', 'complexity': 'simple',
                                'expected_calls': strict['max_model_calls'] + 5},
                })
            self.assertEqual(over_calls.exception.preview['alternatives'], [])

            # local_only scope with only paid models -> zero alternatives.
            local_only = {**self.on, 'model_scope': 'local_only', 'paid_allowed': True}
            with patch.object(panel.workflow_settings, 'snapshot', return_value=local_only), \
                 patch.object(registry, 'list_models', return_value={'default_model': 'paid-ds', 'models': [paid_model]}):
                with self.assertRaises(panel.RoutePreviewError) as scoped_fail:
                    panel.preview_route({
                        'kind': 'chat', 'route_mode': 'manual', 'model_id': 'paid-ds',
                        'project': str(self.project), 'prompt': 'inspect', 'files': [],
                    })
                self.assertEqual(scoped_fail.exception.preview['alternatives'], [])
        submit.assert_not_called()

    def test_preview_concurrency_explains_shared_account_capacity_and_independent_parallelism(self):
        import brain_context
        import brain_gateway
        import execution_endpoints as ep
        import execution_engines as engines
        import execution_resources as resources
        import panel_server as panel

        local_pi = {**self.local, 'id': 'local-pi', 'name': 'Local Pi',
                    'api_base': 'http://127.0.0.1:1239/v1', 'default_agent': 'pi'}
        registry.write_json(registry.REGISTRY, {'default_model': 'local-pi', 'models': [local_pi]})
        native_settings = {**self.on, 'enforce_paid_budget': False, 'enforce_model_call_limit': False,
                           'max_parallel_tasks': 1}
        ep.update('codex', {'enabled': True}, native_settings)
        ep.update('codex', {'register_native_model': {'model': 'Sol', 'auto_candidate': True}}, native_settings)
        ep.update('codex', {'register_native_model': {'model': 'Astra', 'auto_candidate': True}}, native_settings)

        # Default capacity=1 stays serial and clearly explained without changing defaults.
        with patch.object(panel.workflow_settings, 'snapshot', return_value=native_settings), \
             patch.object(engines, 'availability', return_value={'ready': True, 'name': 'fixture'}), \
             patch.object(engines, 'public_availability', return_value={'ready': True, 'name': 'fixture'}), \
             patch.object(panel, 'public_tasks', return_value=[]):
            default_preview = panel.preview_route({
                'kind': 'chat', 'route_mode': 'manual', 'model_id': 'codex-Sol',
                'project': str(self.project), 'prompt': 'inspect', 'files': [],
            })
        self.assertEqual(default_preview['concurrency']['capacity'], 1)
        self.assertTrue(default_preview['concurrency']['is_default_serial'])
        self.assertTrue(any(r['code'] == 'capacity_default_serial' for r in default_preview['concurrency']['serial_reasons']))
        self.assertEqual(settings.DEFAULTS['max_parallel_tasks'], 1)

        # With capacity=2 and codex-Sol holding the shared Codex ChatGPT account lock:
        # codex-Astra clearly reports shared_account_busy, while independent local-pi remains parallel-eligible.
        parallel_settings = {**native_settings, 'max_parallel_tasks': 2}
        sol_state = {'id': 't-codex-1', 'model_id': 'codex-Sol', 'engine': 'codex', 'kind': 'chat',
                     'project': str(self.project), 'workspace': None}
        sol_reqs = resources.requests_for(sol_state, registry.get_model('codex-Sol'), parallel_settings)
        resources.acquire('t-codex-1', str(self.project), sol_reqs, capacity=2)

        with patch.object(panel.workflow_settings, 'snapshot', return_value=parallel_settings), \
             patch.object(brain_gateway, '_settings', return_value=parallel_settings), \
             patch.object(engines, 'availability', return_value={'ready': True, 'name': 'fixture'}), \
             patch.object(engines, 'public_availability', return_value={'ready': True, 'name': 'fixture'}), \
             patch.object(panel, 'public_tasks', return_value=[]):
            astra_preview = panel.preview_route({
                'kind': 'chat', 'route_mode': 'manual', 'model_id': 'codex-Astra',
                'project': str(self.project), 'prompt': 'inspect', 'files': [],
            })
            self.assertTrue(astra_preview['concurrency']['currently_blocked'])
            self.assertEqual(astra_preview['concurrency']['blocking_count'], 1)
            self.assertNotIn('t-codex-1', str(astra_preview['concurrency']))
            self.assertTrue(any(r['code'] == 'shared_account_busy' for r in astra_preview['concurrency']['blocking_reasons']))
            alt_pi = next(item for item in astra_preview['alternatives'] if item['model_id'] == 'local-pi')
            self.assertFalse(alt_pi['shares_primary_resource'])
            self.assertFalse(alt_pi['concurrency']['currently_blocked'])
            self.assertTrue(alt_pi['concurrency']['parallel_semantic']['independent_endpoints_parallel'])

            pi_preview = panel.preview_route({
                'kind': 'chat', 'route_mode': 'manual', 'model_id': 'local-pi',
                'project': str(self.project), 'prompt': 'inspect', 'files': [],
            })
            self.assertFalse(pi_preview['concurrency']['currently_blocked'])
            self.assertEqual(pi_preview['concurrency']['remaining_slots'], 1)
            self.assertTrue(pi_preview['concurrency']['parallel_semantic']['same_project_isolated_parallel'])

            # Shared brain_route_preview forwards connectivity, concurrency and alternatives cleanly.
            self.addCleanup(brain_gateway._CAPABILITIES.clear)
            ctx = brain_context.build_context(project=str(self.project), host='codex', owner='main-a',
                                              role='brain', operator_session='s-1', session_binding='user_bound')
            cap = brain_gateway.register_connection(ctx.declaration())['capability']
            broker_preview = brain_gateway.handle('route_preview', {
                'model_id': 'codex-Astra', 'prompt': 'inspect', 'kind': 'chat',
            }, cap)['preview']
            self.assertEqual(broker_preview['concurrency']['blocking_count'], 1)
            self.assertNotIn('t-codex-1', str(broker_preview['concurrency']))
            self.assertEqual(broker_preview['connectivity']['remote_probed'], False)
            self.assertIn('local-pi', [a['model_id'] for a in broker_preview['alternatives']])
        self.assertFalse((self.project / '.model-desk').exists())


class ExecutionScopeRoutingTests(RouterBase):
    """The global execution-model scope is an authoritative router gate."""

    def scoped(self, scope, body=None, **kwargs):
        return router.choose(body or self.body, kwargs.pop('models', [self.local, self.paid]),
                             {**self.on, 'model_scope': scope}, **kwargs)

    def test_default_all_scope_keeps_the_existing_route(self):
        route = self.scoped('all')
        self.assertEqual(route['model_id'], 'local')
        self.assertEqual(route['model_scope']['value'], 'all')
        self.assertEqual(route['model_scope']['candidate'], 'local')

    def test_preview_payload_is_unchanged_by_an_explicit_all_scope(self):
        # Compare identical observations; live pricing includes the query time.
        moment = datetime(2026, 10, 16, 12, 0, tzinfo=timezone.utc)
        plain = self.choose(moment=moment)
        scoped = self.scoped('all', moment=moment)
        # The snapshot records wall-clock query time independently of the
        # pricing period passed above; comparing it makes this test race a clock.
        for route in (plain, scoped):
            datetime.fromisoformat(route.pop('pricing_snapshot'))
        self.assertEqual(plain, scoped)

    def test_a_manual_paid_model_is_refused_under_local_only(self):
        with self.assertRaisesRegex(ValueError, '执行模型范围'):
            self.scoped('local_only', self.manual('paid'))

    def test_a_manual_local_model_is_refused_under_paid_only(self):
        with self.assertRaisesRegex(ValueError, '执行模型范围'):
            self.scoped('paid_only', self.manual('local'))

    def test_excluded_reason_names_the_matching_class(self):
        with self.assertRaises(ValueError) as error:
            self.scoped('local_only', self.manual('paid'))
        self.assertIn('付费模型', str(error.exception))
        with self.assertRaises(ValueError) as error:
            self.scoped('paid_only', self.manual('local'))
        self.assertIn('本地/自建模型', str(error.exception))

    def test_scope_information_is_recorded_on_the_route(self):
        route = self.scoped('paid_only', self.manual('paid'))
        self.assertEqual(route['model_scope']['label'], '仅付费模型')
        self.assertTrue(route['model_scope']['candidate_paid'])
        self.assertFalse(route['model_scope']['is_default'])
        self.assertIn('仅付费模型', route['reason'])

    def test_invalid_scope_setting_is_refused_for_manual_too(self):
        for value in ('paid', 3, True, ''):
            with self.assertRaisesRegex(ValueError, '执行模型范围'):
                router.choose(self.manual('local'), [self.local, self.paid], {**self.on, 'model_scope': value})


if __name__ == '__main__':
    unittest.main()
