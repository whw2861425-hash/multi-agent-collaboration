"""Local facts only: no model/service starts, auth reads, desktops or real config."""
from contextlib import ExitStack
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import brain_gateway
import endpoint_readiness as readiness
import execution_endpoints as endpoints
import execution_engines as engines
import model_registry as registry
import workflow_settings
import workbuddy_worker as wb
import zcode_worker as zc


class ReadinessTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        self.enterContext(patch.object(registry,'HERE',self.root))
        self.enterContext(patch.object(registry,'REGISTRY',self.root/'models.json'))
        self.settings={**workflow_settings.DEFAULTS,'enabled':True,'readable':True,'model_scope':'all',
                       'paid_allowed':True,'enforce_paid_budget':False,'enforce_model_call_limit':False}
        self.model={'id':'local','name':'Local','provider':'local','enabled':True,'default_agent':'pi'}
        self.agents={key:{'ready':True,'readiness':readiness.runtime('runtime_ready')} for key in endpoints.IDS}
        self.controls={'readable':True,'error':'','endpoints':endpoints.defaults()}
        for value in self.controls['endpoints'].values():value['enabled']=True

    def row(self,key='pi',models=None,settings=None):
        rows=endpoints.public_rows(models if models is not None else [self.model],settings or self.settings,
                                  self.agents,controls=self.controls)['rows']
        return next(r for r in rows if r['id']==key)

    def test_read_only_explanations_create_no_files_and_do_not_modify_inputs(self):
        before=json.dumps([self.settings,self.model,self.controls,self.agents],sort_keys=True)
        result=self.row()
        self.assertTrue(result['diagnostic']['precheck_passed'])
        self.assertEqual(result['diagnostic']['code'],'runtime_ready')
        self.assertEqual(list(self.root.iterdir()),[])
        self.assertEqual(json.dumps([self.settings,self.model,self.controls,self.agents],sort_keys=True),before)
        self.assertIn('不证明',result['diagnostic']['note'])

    def test_disabled_and_runtime_problem_are_both_visible_without_changing_ready(self):
        self.controls['endpoints']['workbuddy']['enabled']=False
        self.agents['workbuddy']={'ready':False,'readiness':readiness.runtime('native_channel_unavailable')}
        native={**self.model,'id':'native','default_agent':'workbuddy','provider':'workbuddy'}
        row=self.row('workbuddy',[native])
        self.assertFalse(row['ready']);self.assertFalse(row['diagnostic']['precheck_passed'])
        self.assertEqual([i['code'] for i in row['diagnostic']['issues']],['endpoint_disabled','native_channel_unavailable'])

    def test_global_switch_off_is_not_reported_as_a_broken_installation(self):
        row=self.row(settings={**self.settings,'enabled':False})
        self.assertTrue(row['ready']);self.assertEqual(row['diagnostic']['code'],'workflow_disabled')
        self.assertFalse(row['diagnostic']['precheck_passed'])

    def test_stale_selection_never_silently_uses_another_model(self):
        self.controls['endpoints']['pi']['current_model']='removed'
        row=self.row()
        self.assertIsNone(row['model']);self.assertEqual(row['diagnostic']['code'],'model_missing')
        self.assertEqual(self.controls['endpoints']['pi']['current_model'],'removed')

    def test_disabled_model_and_empty_model_set_have_different_reasons(self):
        self.controls['endpoints']['pi']['current_model']='local'
        self.assertEqual(self.row(models=[{**self.model,'enabled':False}])['diagnostic']['code'],'model_disabled')
        self.controls['endpoints']['pi']['current_model']=None
        self.assertEqual(self.row(models=[])['diagnostic']['code'],'no_models')

    def test_scope_and_authorization_are_distinct_from_runtime_readiness(self):
        paid={**self.model,'provider':'deepseek'}
        row=self.row(models=[paid],settings={**self.settings,'model_scope':'local_only'})
        self.assertTrue(row['ready']);self.assertEqual(row['diagnostic']['code'],'scope_excluded')
        row=self.row(models=[paid],settings={**self.settings,'paid_allowed':False})
        self.assertEqual(row['diagnostic']['code'],'paid_not_allowed')
        self.assertEqual(self.row(settings={**self.settings,'model_scope':'invalid'})['diagnostic']['code'],'scope_invalid')

    def test_local_option_keeps_the_endpoint_eligible_without_paid_authorization(self):
        paid={**self.model,'provider':'deepseek','id':'paid'}
        self.assertTrue(self.row(models=[self.model,paid],settings={**self.settings,'paid_allowed':False})['diagnostic']['precheck_passed'])

    def test_native_hard_limits_explained_without_disabling_them(self):
        for engine in ('workbuddy','zcode'):
            native={**self.model,'id':'native','provider':engine,'default_agent':engine}
            settings={**self.settings,'enforce_paid_budget':True}
            row=self.row(engine,[native],settings)
            self.assertEqual(row['diagnostic']['code'],'native_limits_unsupported')
            self.assertTrue(settings['enforce_paid_budget']);self.assertTrue(row['ready'])

    def test_corrupt_controls_and_permission_settings_are_explained(self):
        self.controls['readable']=False
        self.assertEqual(self.row()['diagnostic']['code'],'endpoint_config_unreadable')
        self.controls['readable']=True
        with patch('endpoint_access.saved',side_effect=ValueError('invalid access')):
            row=self.row()
        self.assertEqual(row['diagnostic']['code'],'access_config_unreadable')
        self.assertTrue(row['ready']);self.assertFalse(row['diagnostic']['precheck_passed'])

    def test_legacy_missing_runtime_evidence_never_becomes_green(self):
        self.agents['pi']={}
        self.assertEqual(self.row()['diagnostic']['code'],'runtime_unknown')

    def test_invalid_runtime_diagnostic_shape_does_not_break_cards_or_claim_ready(self):
        for proof in ({'schema':1,'issues':None},{'schema':True,'issues':[]},{'schema':1,'issues':[{'code':[]}]},
                      {'schema':1,'issues':[{'code':'runtime_ready'}]}):
            self.agents['pi']={'ready':False,'readiness':proof}
            self.assertEqual(self.row()['diagnostic']['code'],'runtime_unknown')
            self.assertFalse(self.row()['diagnostic']['precheck_passed'])

    def test_candidate_tools_and_panel_share_the_same_explanation(self):
        registry.write_json(registry.REGISTRY,{'default_model':'local','models':[self.model]})
        self.agents['pi']={'ready':False,'readiness':readiness.runtime('configuration_missing')}
        with patch.object(brain_gateway,'_settings',return_value=self.settings),patch.object(endpoints,'snapshot',return_value=self.controls),patch.object(engines,'availability',side_effect=lambda k:self.agents[k]):
            response=brain_gateway._candidates(None,{})
        candidate=next(r for r in response['execution_endpoints']['rows'] if r['id']=='pi')
        self.assertEqual(candidate['diagnostic'],self.row()['diagnostic'])
        self.assertIn('MODEL_DESK_PI_HOME',candidate['diagnostic']['next_step'])
        self.assertNotIn('models',candidate);self.assertNotIn('runtime',candidate)
        self.assertEqual(response['dispatch_ready_model_ids'],[])
        self.assertFalse((self.root/'.model-desk').exists())

    def test_one_broken_adapter_does_not_break_other_cards_or_leak_exception(self):
        def available(engine):
            if engine=='workbuddy':raise RuntimeError('PRIVATE_NATIVE_ERROR')
            return self.agents[engine]
        with patch.object(engines,'availability',side_effect=available):
            result=engines.public_agents()
            selected,legacy=engines.public_selection({**self.settings,'execution_agent':'workbuddy'})
        self.assertEqual(selected,'workbuddy');self.assertFalse(legacy['ready'])
        self.assertTrue(result['pi']['ready']);self.assertFalse(result['workbuddy']['ready'])
        self.assertNotIn('PRIVATE_NATIVE_ERROR',json.dumps(result))

    def test_diagnostic_connectivity_reuses_freshness_rules_and_preserves_unknown(self):
        from datetime import datetime,timedelta,timezone
        now=datetime(2026,11,28,12,0,tzinfo=timezone.utc)
        # Untested model stays honestly unknown without probing network or creating files.
        unknown_row=self.row()
        conn=unknown_row['diagnostic']['connectivity']
        self.assertEqual(conn['state'],'unknown')
        self.assertFalse(conn['observed'])
        self.assertFalse(conn['remote_probed'])
        self.assertEqual(list(self.root.iterdir()),[])

        # Fresh generation check failure blocks automatic routing; aged (>900s) expires to stale.
        fresh_model={**self.model,'last_check':{'ok':False,'kind':'generation',
                                                'at':(now-timedelta(seconds=120)).isoformat()}}
        stale_model={**self.model,'last_check':{'ok':False,'kind':'generation',
                                                'at':(now-timedelta(seconds=3600)).isoformat()}}
        fresh_diag=readiness.diagnose({**unknown_row,'models':[fresh_model],'auto_candidate_ids':['local']},
                                      self.settings,moment=now)
        self.assertEqual(fresh_diag['connectivity']['state'],'failed_fresh')
        self.assertTrue(fresh_diag['connectivity']['blocked'])

        stale_diag=readiness.diagnose({**unknown_row,'models':[stale_model],'auto_candidate_ids':['local']},
                                      self.settings,moment=now)
        self.assertEqual(stale_diag['connectivity']['state'],'failed_stale')
        self.assertFalse(stale_diag['connectivity']['blocked'])
        self.assertTrue(stale_diag['connectivity']['stale'])

        # Native endpoint reports observed local channel state and keeps remote unprobed.
        self.agents['zcode']={'ready':True,'connection_state':'connected','readiness':readiness.runtime('runtime_ready')}
        zcode_model={'id':'zcode-1','name':'ZCode · M','provider':'zcode','model':'p/m','enabled':True,'default_agent':'zcode'}
        z_row=self.row('zcode',[zcode_model])
        self.assertEqual(z_row['diagnostic']['connectivity']['state'],'local_channel_observed')
        self.assertFalse(z_row['diagnostic']['connectivity']['remote_probed'])

    def test_diagnostic_concurrency_explains_shared_account_capacity_and_corrupt_registry(self):
        import execution_resources as resources
        # Default capacity=1 stays serial and never creates reservation files.
        default_row=self.row()
        self.assertEqual(default_row['diagnostic']['concurrency']['capacity'],1)
        self.assertTrue(default_row['diagnostic']['concurrency']['is_default_serial'])
        self.assertEqual(list(self.root.iterdir()),[])

        # Capacity=2: active Codex reservation marks codex endpoint blocked (shared account across models)
        # while independent Pi endpoint with a distinct backend remains parallel-eligible.
        parallel_settings={**self.settings,'max_parallel_tasks':2}
        project=self.root/'proj';project.mkdir()
        sol={'id':'codex-Sol','name':'Codex · Sol','provider':'codex','model':'Sol','enabled':True,'default_agent':'codex'}
        astra={'id':'codex-Astra','name':'Codex · Astra','provider':'codex','model':'Astra','enabled':True,'default_agent':'codex'}
        pi_local={**self.model,'api_base':'http://127.0.0.1:1235/v1'}
        sol_reqs=resources.requests_for({'id':'t-codex-busy','model_id':'codex-Sol','engine':'codex',
                                         'kind':'chat','project':str(project)},sol,parallel_settings)
        resources.acquire('t-codex-busy',str(project),sol_reqs,capacity=2)

        rows=endpoints.public_rows([pi_local,sol,astra],parallel_settings,self.agents,controls=self.controls)['rows']
        codex_diag=next(r for r in rows if r['id']=='codex')['diagnostic']['concurrency']
        pi_diag=next(r for r in rows if r['id']=='pi')['diagnostic']['concurrency']
        self.assertTrue(codex_diag['currently_blocked'])
        self.assertEqual(codex_diag['blocking_count'],1)
        self.assertNotIn('t-codex-busy',str(codex_diag))
        self.assertEqual(codex_diag['shared_groups'][0]['model_ids'],['codex-Sol','codex-Astra'])
        self.assertFalse(pi_diag['currently_blocked'])
        self.assertEqual(pi_diag['remaining_slots'],1)
        self.assertTrue(pi_diag['parallel_semantic']['independent_endpoints_parallel'])

        # Brain candidates shares identical diagnostic + capacity summary without leaking private paths.
        wb_model={'id':'wb-1','name':'WorkBuddy · M','provider':'workbuddy','model':'m','enabled':True,'default_agent':'workbuddy'}
        registry.write_json(registry.REGISTRY,{'default_model':'local','models':[pi_local,sol,astra,wb_model]})
        self.agents['workbuddy']={'ready':True,'configuration_values':{'home':'C:\\SECRET_HOME','profile':'C:\\SECRET_PROFILE'},
                                  'readiness':readiness.runtime('runtime_ready')}
        with patch.object(brain_gateway,'_settings',return_value=parallel_settings), \
             patch.object(endpoints,'snapshot',return_value=self.controls), \
             patch.object(engines,'availability',side_effect=lambda k:self.agents[k]):
            cand=brain_gateway._candidates(None,{})
        self.assertEqual(cand['concurrency']['active_reservations'],1)
        self.assertEqual(cand['concurrency']['capacity'],2)
        self.assertNotIn('SECRET_HOME',json.dumps(cand,ensure_ascii=False))
        self.assertNotIn('SECRET_PROFILE',json.dumps(cand,ensure_ascii=False))
        cand_codex=next(r for r in cand['execution_endpoints']['rows'] if r['id']=='codex')
        self.assertEqual(cand_codex['diagnostic']['concurrency'],codex_diag)

        # Corrupt task-reservations.json fails closed without overwriting the file.
        res_file=self.root/'task-reservations.json'
        res_file.write_text('not-valid-json',encoding='utf-8')
        corrupt_row=self.row(settings=parallel_settings)
        self.assertEqual(corrupt_row['diagnostic']['concurrency']['state'],'registry_unreadable')
        self.assertFalse(corrupt_row['diagnostic']['concurrency']['registry_readable'])
        self.assertEqual(res_file.read_text(encoding='utf-8'),'not-valid-json')


class NativeReadinessTests(unittest.TestCase):
    def setUp(self):
        self.stack=self.enterContext(ExitStack())
        self.info={'version':'3.16.3','fingerprint':'fixture','executable':'C:/fixture/app.exe'}
        self.config={'home':'C:/fixture','port':19765,'access_mode':'project','auto_connect':False}
        self.catalog={'models':[{'providerId':'account:fixture','modelId':'fixture-model'}],
                      'installation':'fixture','connection':{'home':'C:/fixture','port':19765}}

    def zcode(self,**values):
        defaults={'configuration':self.config,'installation':self.info,'bridge_connected':True,
                  'desktop_state':'running','catalog':self.catalog,'usage_cache':{'providers':{}}}
        for name,value in {**defaults,**values}.items():
            self.stack.enter_context(patch.object(zc,name,side_effect=value if isinstance(value,BaseException) else None,
                                                   return_value=None if isinstance(value,BaseException) else value))
        return zc.availability()

    def workbuddy(self,**values):
        import workbuddy_native_tools as tools
        self.stack.enter_context(patch.object(tools,'access_mode',return_value='project'))
        self.stack.enter_context(patch.object(tools,'revision',return_value='fixture'))
        defaults={'configuration':{'home':'C:/fixture','profile':'C:/profile'},'installation':self.info,
                  'catalog':{'models':[]}}
        for name,value in {**defaults,**values}.items():
            self.stack.enter_context(patch.object(wb,name,side_effect=value if isinstance(value,BaseException) else None,
                                                   return_value=None if isinstance(value,BaseException) else value))
        self.stack.enter_context(patch.object(wb.os,'listdir',return_value=['fixture']))
        self.stack.enter_context(patch.object(wb.bridge,'select_channel',side_effect=wb.bridge.HostUnavailable('PRIVATE_NATIVE_ERROR')))
        return wb.availability()

    def test_workbuddy_distinguishes_configuration_installation_and_channel(self):
        for values,code in (({'configuration':{'home':'','profile':''}},'configuration_missing'),
                ({'configuration':ValueError('PRIVATE_NATIVE_ERROR')},'configuration_unreadable'),
                ({'installation':readiness.DiagnosticError('version_unsupported','PRIVATE_NATIVE_ERROR')},'version_unsupported'),
                ({},'native_channel_unavailable')):
            with self.subTest(code=code),ExitStack() as scope:
                original=self.stack;self.stack=scope
                result=self.workbuddy(**values);self.stack=original
                self.assertFalse(result['ready']);self.assertEqual(result['readiness']['code'],code)
                self.assertNotIn('PRIVATE_NATIVE_ERROR',json.dumps(result))

    def test_zcode_corrupt_usage_is_not_a_failed_execution_channel(self):
        result=self.zcode(usage_cache=ValueError('PRIVATE_NATIVE_ERROR'))
        self.assertTrue(result['ready']);self.assertEqual(result['readiness']['code'],'runtime_ready')
        self.assertEqual(result['usage_status'],'unavailable');self.assertNotIn('PRIVATE_NATIVE_ERROR',json.dumps(result))

    def test_zcode_connected_empty_catalog_is_not_ready_for_tasks(self):
        result=self.zcode(catalog={**self.catalog,'models':[],'preferred':None})
        self.assertTrue(result['connected'])
        self.assertFalse(result['ready'])
        self.assertEqual(result['readiness']['code'],'zcode_catalog_empty')

    def test_zcode_auto_connect_only_when_desktop_is_positively_absent(self):
        result=self.zcode(configuration={**self.config,'auto_connect':True},bridge_connected=False,desktop_state='absent')
        self.assertTrue(result['ready']);self.assertTrue(result['auto_connect_pending'])
        self.assertEqual(result['readiness']['code'],'auto_connect_pending')

    def test_zcode_unknown_desktop_cannot_advertise_auto_connection(self):
        result=self.zcode(configuration={**self.config,'auto_connect':True},bridge_connected=False,desktop_state='unknown')
        self.assertFalse(result['ready']);self.assertFalse(result['auto_connect_pending'])
        self.assertEqual(result['readiness']['code'],'connection_unknown')

    def test_zcode_failed_bridge_probe_is_not_proof_of_absent_desktop(self):
        result=self.zcode(configuration={**self.config,'auto_connect':True},bridge_connected=OSError('PRIVATE_NATIVE_ERROR'),desktop_state='absent')
        self.assertFalse(result['ready']);self.assertEqual(result['connection_state'],'unknown')
        self.assertNotIn('PRIVATE_NATIVE_ERROR',json.dumps(result))

    def test_zcode_running_without_bridge_and_stale_catalog_both_visible(self):
        result=self.zcode(bridge_connected=False,desktop_state='running',catalog={'models':[]})
        self.assertFalse(result['ready'])
        self.assertEqual([i['code'] for i in result['readiness']['issues']],['bridge_missing','catalog_stale'])

    def test_zcode_rejects_unverified_version_with_specific_reason(self):
        result=self.zcode(installation=readiness.DiagnosticError('version_unsupported','PRIVATE_NATIVE_ERROR'))
        self.assertFalse(result['ready']);self.assertEqual(result['readiness']['code'],'version_unsupported')
        self.assertNotIn('PRIVATE_NATIVE_ERROR',json.dumps(result))

    def test_zcode_closed_without_auto_and_catalog_valid(self):
        result=self.zcode(bridge_connected=False,desktop_state='absent')
        self.assertFalse(result['ready']);self.assertEqual(result['readiness']['code'],'desktop_closed')

    def test_zcode_malformed_catalog_binding_is_reported_without_crashing(self):
        result=self.zcode(catalog={'models':[],'installation':'fixture','connection':None})
        self.assertFalse(result['ready']);self.assertEqual(result['readiness']['code'],'catalog_stale')

    def test_pi_missing_home_and_dsh_missing_components_have_fixed_codes(self):
        import pi_worker as pi
        import dsh_worker as dsh
        import runtime_paths
        with patch.object(pi,'PI_HOME',runtime_paths.UNSET):
            self.assertEqual(pi.availability()['readiness']['code'],'configuration_missing')
        with tempfile.TemporaryDirectory() as directory:
            missing=Path(directory)/'missing'
            with patch.object(dsh,'EXECUTABLE',missing),patch.object(dsh,'NODE',missing),patch.object(dsh.runtime_paths,'acpx_runtime',return_value=missing):
                result=dsh.availability()
                self.assertFalse(result['ready'])
                self.assertEqual([i['code'] for i in result['readiness']['issues']],['executable_missing','node_missing','dependency_missing'])
