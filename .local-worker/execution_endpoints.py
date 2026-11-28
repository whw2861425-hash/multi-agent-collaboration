"""Global execution-endpoint controls, shared by every brain and task entry.

No model calls, service startup, credential access or writes on inspection.
Missing configuration preserves DSH/Pi behaviour; a new adapter starts disabled.
"""
import json
from pathlib import Path

import execution_engines
import model_registry as registry

IDS = ('pi', 'dsh', *execution_engines.NATIVE_AGENTS)
MULTI_MODEL_NATIVE = ('codex', 'antigravity')
LABELS = {**execution_engines.LABELS, 'workbuddy': 'WorkBuddy'}
CONFIG_NAME = 'execution-endpoints.json'
PRESET_FIELDS = ('preferred_tasks', 'capability_notes', 'cost_preference', 'max_task_complexity')
MAX_AUTO_MODELS = 32


def _validate_auto_models(value):
    if value is None:
        return None
    if (not isinstance(value, list) or len(value) > MAX_AUTO_MODELS or
            any(not isinstance(item, str) or not item.strip() for item in value)):
        raise ValueError('执行端自动候选模型配置无效')
    return list(dict.fromkeys(item.strip() for item in value))


def validate_preset(value):
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != set(PRESET_FIELDS):
        raise ValueError('执行端预设需完整包含任务类型、能力说明、成本定位和复杂度上限')
    tags = value['preferred_tasks']
    if (not isinstance(tags, list) or len(tags) > 12 or
            any(not isinstance(t, str) or not 1 <= len(t.strip()) <= 40 for t in tags)):
        raise ValueError('适合的任务最多 12 项，每项 1 到 40 字')
    if (not isinstance(value['capability_notes'], str) or len(value['capability_notes']) > 3000 or
            value['cost_preference'] not in ('economy', 'balanced', 'quality') or
            value['max_task_complexity'] not in ('simple', 'medium', 'complex')):
        raise ValueError('执行端能力与成本预设无效')
    return {**value, 'preferred_tasks': list(dict.fromkeys(t.strip() for t in tags)),
            'capability_notes': value['capability_notes'].strip()}


def apply_preset(model, engine, controls=None):
    controls = snapshot() if controls is None else controls
    if not controls['readable']:
        raise ValueError(controls['error'])
    preset = controls['endpoints'].get(engine, {}).get('preset')
    return {**model, **(preset or {}), 'routing_preset': {
        'source': 'endpoint' if preset is not None else 'legacy_model', 'endpoint': engine,
        'values': {key: (preset or model).get(key) for key in PRESET_FIELDS}}}


def defaults():
    return {key: {'enabled': key in ('pi', 'dsh'), 'current_model': None} for key in IDS}


def snapshot():
    path = Path(registry.HERE) / CONFIG_NAME
    try:
        if not path.exists():
            return {'endpoints': defaults(), 'readable': True, 'error': ''}
        raw = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(raw, dict) or raw.get('schema') != 1 or not isinstance(raw.get('endpoints'), dict):
            raise ValueError('执行端配置结构无效')
        result = defaults()
        if set(raw['endpoints']) - set(IDS):
            raise ValueError('执行端配置含未知执行端')
        for key, value in raw['endpoints'].items():
            allowed_keys = {'enabled', 'current_model', 'preset', *({'auto_models'} if key in MULTI_MODEL_NATIVE else ())}
            if (not isinstance(value, dict) or not {'enabled', 'current_model'} <= set(value) or
                    set(value) - allowed_keys):
                raise ValueError('执行端配置字段无效')
            if type(value['enabled']) is not bool or (value['current_model'] is not None and
                    (not isinstance(value['current_model'], str) or not value['current_model'])):
                raise ValueError('执行端配置值无效')
            result[key] = dict(value)
            if 'preset' in value:
                result[key]['preset'] = validate_preset(value['preset'])
            if 'auto_models' in value:
                result[key]['auto_models'] = _validate_auto_models(value['auto_models'])
        return {'endpoints': result, 'readable': True, 'error': ''}
    except (OSError, ValueError, TypeError):
        return {'endpoints': {key: {'enabled': False, 'current_model': None} for key in IDS},
                'readable': False, 'error': '执行端配置无法读取；已阻止新派发，请检查配置'}


def associated(model, settings):
    return execution_engines.resolution({}, settings, model=model)[0]


def gate(engine, model, settings, *, controls=None, automatic=False):
    controls = controls if controls is not None else snapshot()
    if not controls['readable']:
        raise ValueError(controls['error'])
    # Legacy direct/Aider calls must not bypass the model's disabled endpoint.
    key = engine if engine in IDS else associated(model, settings)
    row = controls['endpoints'].get(key)
    if row and not row['enabled']:
        raise ValueError(LABELS[key] + ' 执行端已禁用；不会切换到其他执行端')
    execution_engines.validate_model(key, model)
    if automatic and row:
        auto_models = row.get('auto_models') if key in MULTI_MODEL_NATIVE else None
        if auto_models is not None:
            if not auto_models:
                raise ValueError(LABELS[key] + ' 未选择参与自动候选的模型；请手动指定或在执行端设置中勾选自动候选')
            if model.get('id') not in auto_models:
                raise ValueError(LABELS[key] + ' 自动候选模型为 ' + '、'.join(auto_models) + '；此模型未列入该执行端的自动候选')
        elif row['current_model'] and model.get('id') != row['current_model']:
            raise ValueError(LABELS[key] + ' 当前模型为 ' + row['current_model'] + '；此模型未选作该执行端的当前模型')
    return key


def on_native_model_deleted(endpoint, model_id):
    if endpoint not in MULTI_MODEL_NATIVE or not isinstance(model_id, str) or not model_id:
        return
    path = Path(registry.HERE) / CONFIG_NAME
    if not path.exists():
        return
    with registry.file_lock(Path(registry.HERE) / 'execution-endpoints.lock'):
        old = snapshot()
        if not old['readable']:
            return
        pref = old['endpoints'][endpoint]
        changed = False
        if isinstance(pref.get('auto_models'), list):
            if model_id in pref['auto_models']:
                pref['auto_models'] = [item for item in pref['auto_models'] if item != model_id]
                changed = True
            if pref.get('current_model') == model_id:
                pref['current_model'] = None
                changed = True
        elif pref.get('current_model') == model_id:
            pref['current_model'] = None
            remaining = [m for m in registry.list_models()['models'] if m.get('provider') == endpoint]
            if remaining:
                # Do not silently widen auto routing to other previously unselected models.
                pref['auto_models'] = []
            changed = True
        if changed:
            registry.write_json(path, {'schema': 1, 'endpoints': old['endpoints']})


def _prospective_multi_native_id(endpoint, model_name):
    if endpoint == 'codex':
        import codex_worker
        return codex_worker.model_row_id(model_name)
    if endpoint == 'antigravity':
        import antigravity_worker
        entry = antigravity_worker.catalog_model(model_name)
        if entry is None:
            raise ValueError('请先读取 Antigravity 模型目录并选择已列出的模型')
        return antigravity_worker.model_row_id(entry['modelId'])
    raise ValueError('执行端不支持多原生模型登记')


def _register_multi_native(endpoint, payload, settings):
    allowed_fields = {'model', 'name', 'set_current', 'auto_candidate', *({'thought_level'} if endpoint == 'antigravity' else ())}
    if not isinstance(payload, dict) or not payload or set(payload) - allowed_fields:
        raise ValueError(LABELS[endpoint] + ' 原生模型登记参数无效')
    set_current = payload.get('set_current')
    if set_current is not None and type(set_current) is not bool:
        raise ValueError('set_current 需要布尔值')
    auto_candidate = payload.get('auto_candidate')
    if 'auto_candidate' in payload and type(auto_candidate) is not bool:
        raise ValueError('auto_candidate 需要布尔值')
    target_id = _prospective_multi_native_id(endpoint, payload.get('model'))
    upsert_body = {'provider': endpoint, 'model': payload.get('model')}
    if payload.get('name'):
        upsert_body['name'] = payload['name']
    if endpoint == 'antigravity' and 'thought_level' in payload:
        import antigravity_worker
        upsert_body['thought_level'] = antigravity_worker.validate_thought_level(
            payload.get('model'), payload.get('thought_level'))
    with registry.file_lock(Path(registry.HERE) / 'execution-endpoints.lock'):
        old = snapshot()
        if not old['readable']:
            raise ValueError(old['error'])
        with registry.registry_lock():
            models = registry.read_registry()['models']
        enabled_ids = [m['id'] for m in models if m.get('enabled', True) and associated(m, settings) == endpoint]
        prior = next((m for m in models if m['id'] == target_id), None)
        if prior is not None and not prior.get('enabled', True) and (set_current is True or auto_candidate is True):
            raise ValueError('请选择属于此执行端且已启用的模型')
        pref = old['endpoints'][endpoint]
        previous_current = pref.get('current_model')
        if pref.get('auto_models') is not None:
            pool = list(pref['auto_models'])
        elif previous_current:
            pool = [previous_current] if previous_current in enabled_ids else []
        else:
            pool = enabled_ids
        if auto_candidate is True:
            if target_id not in pool:
                if len(pool) >= MAX_AUTO_MODELS:
                    raise ValueError(
                        f'{LABELS[endpoint]} 自动候选模型最多 {MAX_AUTO_MODELS} 项，请先移出部分自动候选或取消勾选自动候选')
                pool.append(target_id)
        elif auto_candidate is False:
            pool = [item for item in pool if item != target_id]
        next_auto = _validate_auto_models(pool)
        model = registry.upsert_model(upsert_body)
        if set_current is True or (set_current is None and model.get('enabled', True)
                                   and previous_current not in enabled_ids):
            pref['current_model'] = model['id']
        pref['auto_models'] = next_auto
        registry.write_json(Path(registry.HERE) / CONFIG_NAME, {'schema': 1, 'endpoints': old['endpoints']})
    return {'ok': True, 'endpoint': endpoint, 'model': model, **pref}


def _select_multi_native_current(endpoint, native_model, settings):
    target_id = _prospective_multi_native_id(endpoint, native_model)
    with registry.file_lock(Path(registry.HERE) / 'execution-endpoints.lock'):
        old = snapshot()
        if not old['readable']:
            raise ValueError(old['error'])
        with registry.registry_lock():
            model_rows = registry.read_registry()['models']
        prior = next((m for m in model_rows if m['id'] == target_id), None)
        if prior is not None and not prior.get('enabled', True):
            raise ValueError('请选择属于此执行端且已启用的模型')
        model = registry.upsert_model({'provider': endpoint, 'model': native_model})
        pref = old['endpoints'][endpoint]
        pref['current_model'] = model['id']
        registry.write_json(Path(registry.HERE) / CONFIG_NAME, {'schema': 1, 'endpoints': old['endpoints']})
    return {'ok': True, 'endpoint': endpoint, **pref}


def _update_antigravity_thought_level(payload, settings):
    if (not isinstance(payload, dict) or not payload
            or set(payload) - {'model_id', 'model', 'thought_level'}
            or 'thought_level' not in payload
            or not (payload.get('model_id') or payload.get('model'))):
        raise ValueError('Antigravity 模型思考强度参数无效')
    target_id = payload.get('model_id')
    target_code = payload.get('model')
    if target_id is not None and (not isinstance(target_id, str) or not target_id):
        raise ValueError('Antigravity 模型标识无效')
    if target_code is not None and (not isinstance(target_code, str) or not target_code):
        raise ValueError('Antigravity 原生模型标识无效')
    models = registry.list_models()['models']
    row = next((m for m in models if m.get('provider') == 'antigravity'
                and (not target_id or m.get('id') == target_id)
                and (not target_code or m.get('model') == target_code)), None)
    if row is None:
        raise ValueError('未找到已登记的 Antigravity 模型')
    updated = registry.upsert_antigravity_model(
        {'provider': 'antigravity', 'model': row['model'], 'thought_level': payload['thought_level']},
        row['id'],
    )
    return {'ok': True, 'endpoint': 'antigravity', 'model': updated}


def update(endpoint, body, settings):
    if endpoint in MULTI_MODEL_NATIVE and isinstance(body, dict):
        if endpoint == 'antigravity' and body == {'refresh_native_models': True}:
            import antigravity_worker
            return antigravity_worker.refresh_catalog()
        if endpoint == 'antigravity' and set(body) == {'model_thought_level'}:
            return _update_antigravity_thought_level(body['model_thought_level'], settings)
        if set(body) == {'register_native_model'}:
            return _register_multi_native(endpoint, body['register_native_model'], settings)
        if set(body) == {'native_model'}:
            return _select_multi_native_current(endpoint, body['native_model'], settings)
        if set(body) == {'auto_models'}:
            selected = _validate_auto_models(body['auto_models'])
            if selected is not None:
                models = registry.list_models()['models']
                for mid in selected:
                    model = next((m for m in models if m['id'] == mid), None)
                    if not model or not model.get('enabled', True) or associated(model, settings) != endpoint:
                        raise ValueError('自动候选模型必须属于此执行端且已启用')
            with registry.file_lock(Path(registry.HERE) / 'execution-endpoints.lock'):
                old = snapshot()
                if not old['readable']:
                    raise ValueError(old['error'])
                if selected is None:
                    old['endpoints'][endpoint].pop('auto_models', None)
                else:
                    old['endpoints'][endpoint]['auto_models'] = selected
                registry.write_json(Path(registry.HERE) / CONFIG_NAME, {'schema': 1, 'endpoints': old['endpoints']})
            return {'ok': True, 'endpoint': endpoint, **old['endpoints'][endpoint]}
    if endpoint == 'zcode' and isinstance(body, dict):
        import zcode_worker
        if set(body) == {'access_mode'}:
            return zcode_worker.set_access_mode(body['access_mode'])
        if set(body) == {'native_setup'}:
            return zcode_worker.configure(body['native_setup'])
        if body == {'connect_native': True}:
            return zcode_worker.connect()
        if body == {'refresh_native_models': True}:
            return zcode_worker.refresh_catalog()
        if set(body) == {'native_model'}:
            model = zcode_worker.select_model(body['native_model'])
            return update(endpoint, {'current_model': model['id']}, settings)
        if set(body)=={'native_selection'}:
            selection=body['native_selection']
            if not isinstance(selection,dict) or set(selection)!={'model','reasoning'}:raise ValueError('ZCode 模型与思考强度设置无效')
            model=zcode_worker.select_model(selection['model'],selection['reasoning'])
            return update(endpoint,{'current_model':model['id']},settings)
        if body=={'refresh_native_usage':True}:
            current=snapshot()['endpoints'][endpoint]['current_model']
            candidates=[m for m in registry.list_models()['models'] if m.get('provider')=='zcode' and m.get('enabled',True)]
            model=registry.get_model(current) if current else candidates[0] if len(candidates)==1 else None
            if not model or model.get('provider')!='zcode':raise ValueError('请先选择 ZCode 原生模型')
            return zcode_worker.refresh_usage(model['native_selection']['providerId'])
    if endpoint in ('pi', 'dsh') and isinstance(body, dict) and set(body) == {'access_mode'}:
        import endpoint_access
        return endpoint_access.update(endpoint, body['access_mode'])
    if endpoint == 'workbuddy' and isinstance(body, dict) and set(body) == {'access_mode'}:
        import workbuddy_native_tools
        return workbuddy_native_tools.set_access_mode(body['access_mode'])
    if endpoint in IDS and isinstance(body, dict) and set(body) == {'preset'}:
        preset = validate_preset(body['preset'])
        with registry.file_lock(Path(registry.HERE) / 'execution-endpoints.lock'):
            old = snapshot()
            if not old['readable']:
                raise ValueError(old['error'])
            old['endpoints'][endpoint]['preset'] = preset
            registry.write_json(Path(registry.HERE) / CONFIG_NAME, {'schema': 1, 'endpoints': old['endpoints']})
        return {'ok': True, 'endpoint': endpoint, 'preset': preset}
    if endpoint == 'workbuddy' and isinstance(body, dict) and set(body) == {'refresh_native_models'}:
        import workbuddy_worker
        if body['refresh_native_models'] is not True:
            raise ValueError('读取原生列表需要明确操作')
        return workbuddy_worker.refresh_catalog()
    if endpoint == 'workbuddy' and isinstance(body, dict) and set(body) == {'native_model'}:
        import workbuddy_worker
        model = workbuddy_worker.select_model(body['native_model'])
        return update(endpoint, {'current_model': model['id']}, settings)
    if endpoint == 'workbuddy' and isinstance(body, dict) and set(body) == {'native_setup'}:
        import workbuddy_worker
        return workbuddy_worker.configure(body['native_setup'])
    if endpoint not in IDS or not isinstance(body, dict) or not body or set(body) - {'enabled', 'current_model'}:
        raise ValueError('执行端设置无效')
    if 'enabled' in body and type(body['enabled']) is not bool:
        raise ValueError('执行端开关必须是布尔值')
    if 'current_model' in body:
        selected = body['current_model']
        if selected is not None:
            if not isinstance(selected, str):
                raise ValueError('当前模型无效')
            models = registry.list_models()['models']
            model = next((m for m in models if m['id'] == selected), None)
            if not model or not model.get('enabled', True) or associated(model, settings) != endpoint:
                raise ValueError('请选择属于此执行端且已启用的模型')
    with registry.file_lock(Path(registry.HERE) / 'execution-endpoints.lock'):
        old = snapshot()
        if not old['readable']:
            raise ValueError(old['error'])
        old['endpoints'][endpoint].update(body)
        registry.write_json(Path(registry.HERE) / CONFIG_NAME, {'schema': 1, 'endpoints': old['endpoints']})
    return {'ok': True, 'endpoint': endpoint, **old['endpoints'][endpoint]}


def public_rows(models, settings, agents=None, *, controls=None):
    import endpoint_readiness
    import execution_resources
    controls = snapshot() if controls is None else controls
    agents = execution_engines.public_agents() if agents is None else agents
    reservations, registry_error = execution_resources.safe_snapshot()
    rows = []
    assigned = set()
    for key in IDS:
        group = []
        for model in models:
            try:
                if associated(model, settings) == key:
                    group.append(model)
                    assigned.add(model['id'])
            except ValueError:
                pass
        pref = controls['endpoints'][key]
        enabled_models = [m for m in group if m.get('enabled', True)]
        selected = next((m for m in group if m['id'] == pref['current_model']), None)
        # No migration: several legacy models remain eligible until explicitly selected.
        display = selected if pref['current_model'] else enabled_models[0] if len(enabled_models) == 1 else None
        if key in MULTI_MODEL_NATIVE and pref.get('auto_models') is not None:
            auto_candidates = [m for m in enabled_models if m['id'] in pref['auto_models']]
            missing_auto = [mid for mid in pref['auto_models'] if not any(m['id'] == mid for m in group)]
            disabled_auto = [mid for mid in pref['auto_models']
                             if any(m['id'] == mid and not m.get('enabled', True) for m in group)]
            auto_selection_error = (
                '部分自动候选模型已移除或改属其他执行端，请重新确认' if missing_auto else
                '部分自动候选模型已停用，请启用或取消勾选' if disabled_auto else '')
        else:
            auto_candidates = (([selected] if (selected and selected.get('enabled', True)) else [])
                               if pref['current_model'] else list(enabled_models))
            auto_selection_error = ''
        info = dict(agents.get(key, {}))
        if key in ('pi', 'dsh'):
            import endpoint_access
            try:
                info['access_mode'] = endpoint_access.saved(key)
            except ValueError as exc:
                info.update(access_mode=None, message=str(exc))
                info['readiness']=endpoint_readiness.runtime('access_config_unreadable')
        rows.append({'id': key, 'name': LABELS[key], **pref, 'models': group,
                     'preset': pref.get('preset'),
                     'supports_multi_native': key in MULTI_MODEL_NATIVE,
                     'auto_models': pref.get('auto_models') if key in MULTI_MODEL_NATIVE else None,
                     'auto_candidates': auto_candidates,
                     'auto_candidate_ids': [m['id'] for m in auto_candidates],
                     'auto_selection_error': auto_selection_error,
                     'model': display, 'runtime': info, 'ready': bool(info.get('ready')),
                     'readable': controls['readable'], 'error': controls['error'],
                     'selection_error': ('当前模型已移除或改属其他执行端，请重新选择'
                                         if pref['current_model'] and selected is None else
                                         '当前模型已停用，请启用或重新选择' if selected and not selected.get('enabled', True) else ''),
                     'billing_source': key+'-native-account' if key in execution_engines.NATIVE_AGENTS else 'model-provider',
                     'balance': None,
                     'message': info.get('message', '')})
        rows[-1]['diagnostic']=endpoint_readiness.diagnose(
            rows[-1],settings,reservations=reservations,registry_error=registry_error)
    return {'rows': rows, 'unassigned_models': [m for m in models if m['id'] not in assigned],
            'readable': controls['readable'], 'error': controls['error']}
