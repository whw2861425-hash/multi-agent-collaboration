"""Atomic whole-task reservations for finite concurrency; no provider calls.

Shared project readers/isolated
worktrees conflict with original-tree writers; backend/account aliases conflict
even when model IDs differ. Unknown backend identities conservatively serialize.
"""
import hashlib
import ipaddress
import os
import re
from pathlib import Path
from urllib.parse import urlsplit

import model_registry as registry
from execution_engines import AGENTS


class ResourceBusy(ValueError):
    def __init__(self, holders, *, capacity=False):
        self.holders = sorted(set(holders))
        self.capacity = capacity
        super().__init__('等待执行资源；占用任务：' + '、'.join(self.holders))


def _path(value):
    path = Path(str(value or ''))
    if not value or not path.is_absolute():
        raise ValueError('执行资源需要明确的项目或安装目录')
    return os.path.normcase(str(path.resolve()))


def _key(kind, identity):
    return kind + ':' + hashlib.sha256(identity.encode('utf-8')).hexdigest()


def backend_identity(state, model):
    """Only public connection fields; never reads keys, tokens or auth files."""
    engine = state.get('engine')
    if engine == 'codex':
        # All selected native models share this client's login and quota.
        return 'codex:chatgpt'
    if engine == 'antigravity':
        return 'antigravity:default-account'
    if engine == 'workbuddy':
        config = state.get('workbuddy_connection') or {}
        return 'workbuddy:' + _path(config['profile']) if config.get('profile') else 'unresolved'
    if engine == 'zcode':
        config = state.get('zcode_connection') or {}
        # One desktop installation owns the native channel, regardless of its
        # currently selected port or model. No account secrets are inspected.
        return 'zcode:' + _path(config['home']) if config.get('home') else 'unresolved'
    try:
        url = urlsplit(str(model.get('api_base') or ''))
        if url.username is not None or url.password is not None:
            raise ValueError('执行端地址不能包含认证文本')
        if url.scheme not in {'http', 'https'} or not url.hostname:
            return 'unresolved'
        host = url.hostname.rstrip('.').casefold()
        try:
            address = ipaddress.ip_address(host)
            host = 'loopback' if address.is_loopback else str(address)
        except ValueError:
            if host == 'localhost':
                host = 'loopback'
        port = url.port or (443 if url.scheme == 'https' else 80)
        return 'network:' + host + ':' + str(port)
    except ValueError:
        # Missing/invalid public identity must not create independent capacity.
        return 'unresolved'


def requests_for(state, model, settings):
    task_id = state.get('id')
    if not isinstance(task_id, str) or not task_id:
        raise ValueError('执行资源需要任务标识')
    # Historical unbound consultations keep an explicit global serial slot;
    # this sentinel is not a guessed project and is never used as a file path.
    project = _path(state['project']) if state.get('project') else 'unbound'
    plan = state.get('workspace') or {}
    isolated = plan.get('eligible') is True and state.get('engine') in AGENTS
    if state.get('engine') == 'workbuddy':
        isolated = isolated and state.get('workbuddy_tool_mode') == 'native-development-v1'
    if state.get('engine') == 'zcode':
        isolated = isolated and state.get('zcode_tool_mode') == 'zcode-native-v1'
    identity = backend_identity(state, model)
    rows = [
        {'resource': _key('model', str(state.get('model_id') or 'unknown')), 'mode': 'exclusive'},
        {'resource': _key('backend', identity), 'mode': 'exclusive'},
        # Unknown public identity might alias any known native/backend account.
        {'resource': _key('backend_pool', 'all'),
         'mode': 'exclusive' if identity == 'unresolved' else 'shared'},
        {'resource': _key('project', project),
         'mode': 'shared' if project != 'unbound' and (isolated or state.get('kind') == 'chat') else 'exclusive'},
    ]
    group = model.get('resource_group')
    if isinstance(group, str) and group.strip():
        rows.append({'resource': _key('group', group.strip()), 'mode': 'exclusive'})
    if settings.get('enforce_paid_budget', True) and model.get('provider') != 'local':
        rows.append({'resource': _key('budget', 'paid'), 'mode': 'exclusive'})
    return _requests(rows)


def _requests(rows):
    if not isinstance(rows, list) or not rows:
        raise ValueError('执行资源清单为空或无效')
    result = {}
    for row in rows:
        if not isinstance(row, dict) or set(row) != {'resource', 'mode'}:
            raise ValueError('执行资源请求格式无效')
        resource, mode = row['resource'], row['mode']
        if (not isinstance(resource, str) or not re.fullmatch(r'(?:model|backend|backend_pool|group|project|budget):[0-9a-f]{64}', resource)
                or mode not in {'shared', 'exclusive'}
                or (mode == 'shared' and not resource.startswith(('project:', 'backend_pool:')))):
            raise ValueError('执行资源请求格式无效')
        if resource in result and result[resource] != mode:
            raise ValueError('执行资源清单包含互相冲突的模式')
        result[resource] = mode
    return [{'resource': key, 'mode': result[key]} for key in sorted(result)]


def _bundle(project, requests):
    kinds = [row['resource'].split(':', 1)[0] for row in requests]
    if any(kinds.count(kind) != 1 for kind in ('model', 'backend', 'project', 'backend_pool')):
        raise ValueError('执行资源缺少必需的完整占用')
    if any(kinds.count(kind) > 1 for kind in ('budget', 'group')):
        raise ValueError('执行资源包含重复占用')
    project_key = _key('project', project if project else 'unbound')
    if not any(row['resource'] == project_key and (project is not None or row['mode'] == 'exclusive') for row in requests):
        raise ValueError('执行资源项目身份不匹配')
    modes = {row['resource']: row['mode'] for row in requests}
    expected = 'exclusive' if _key('backend', 'unresolved') in modes else 'shared'
    if modes.get(_key('backend_pool', 'all')) != expected:
        raise ValueError('执行资源后端身份屏障不匹配')


def _file(path):
    return Path(path) if path is not None else Path(registry.HERE) / 'task-reservations.json'


def _load(path):
    if not path.exists():
        return {'schema': 1, 'tasks': {}}
    try:
        if path.stat().st_size > 4 * 1024 * 1024:
            raise ValueError()
        data = registry.read_json(path)
        if type(data.get('schema')) is not int or data['schema'] != 1 or not isinstance(data.get('tasks'), dict):
            raise ValueError()
        for task_id, row in data['tasks'].items():
            if not isinstance(task_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', task_id) or not isinstance(row, dict):
                raise ValueError()
            if ('project' not in row or row.get('requests') != _requests(row.get('requests')) or
                    (row.get('project') is not None and _path(row.get('project')) != row.get('project')) or
                    type(row.get('pid')) is not int or row['pid'] < 1 or
                    not isinstance(row.get('created_at'), str) or not row['created_at']):
                raise ValueError()
            _bundle(row['project'], row['requests'])
        return data
    except (ValueError, TypeError, AttributeError):
        raise ValueError('执行资源注册表无效；未自动清空或重置') from None


def acquire(task_id, project, requests, *, capacity=1, path=None):
    """Take all resources or none under one lock; no partial-lease deadlocks."""
    if not isinstance(task_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', task_id):
        raise ValueError('执行资源需要任务标识')
    if type(capacity) is not int or not 1 <= capacity <= 8:
        raise ValueError('并发上限须为 1 至 8')
    project, requests, file = _path(project) if project else None, _requests(requests), _file(path)
    _bundle(project, requests)
    with registry.file_lock(file.with_suffix('.lock')):
        data = _load(file)
        old = data['tasks'].get(task_id)
        if old:
            if old['project'] != project or old['requests'] != requests:
                raise ValueError('已有任务的资源或项目不能静默替换')
            return {'acquired': False, 'reservation': dict(old)}
        conflicts = []
        wanted = {row['resource']: row['mode'] for row in requests}
        for holder, value in data['tasks'].items():
            if any(row['resource'] in wanted and (row['mode'] == 'exclusive' or wanted[row['resource']] == 'exclusive')
                   for row in value['requests']):
                conflicts.append(holder)
        full = len(data['tasks']) >= capacity
        if conflicts or full:
            raise ResourceBusy(conflicts or list(data['tasks']), capacity=full)
        value = {'project': project, 'requests': requests, 'created_at': registry.now(), 'pid': os.getpid()}
        data['tasks'][task_id] = value
        registry.write_json(file, data)
    return {'acquired': True, 'reservation': value}


def release(task_id, *, path=None, expected=None):
    """Release only this task's entire bundle; every other owner is retained."""
    file = _file(path)
    with registry.file_lock(file.with_suffix('.lock')):
        data = _load(file)
        if task_id not in data['tasks']:
            return False
        if expected is not None and data['tasks'][task_id] != expected:
            raise ValueError('执行资源已变化；拒绝释放过时快照')
        del data['tasks'][task_id]
        registry.write_json(file, data)
    return True


def snapshot(path=None):
    file = _file(path)
    if not file.exists():
        return {}
    with registry.file_lock(file.with_suffix('.lock')):
        return _load(file)['tasks']


def safe_snapshot(path=None):
    """Read-only reservation snapshot that never creates files and surfaces corruption."""
    file = _file(path)
    try:
        return _load(file)['tasks'], ''
    except (OSError, ValueError, RuntimeError):
        return {}, '执行资源注册表无法读取'


def _capacity_value(settings):
    raw = (settings or {}).get('max_parallel_tasks', 1)
    return raw if type(raw) is int and 1 <= raw <= 8 else 1


def backend_scope_info(engine, model=None, *, connection=None):
    """Safe, public description of the backend/account exclusion scope.

    Reuses ``backend_identity`` without reading credentials or exposing local
    installation/profile filesystem paths.
    """
    model = model if isinstance(model, dict) else {}
    state = {'engine': engine}
    if engine == 'workbuddy' and isinstance(connection, dict):
        state['workbuddy_connection'] = connection
    elif engine == 'zcode' and isinstance(connection, dict):
        state['zcode_connection'] = connection
    identity = backend_identity(state, model)
    resource = _key('backend', identity)
    if engine == 'codex':
        return {
            'identity_kind': 'shared_account', 'resource': resource, 'resolved': True,
            'label': 'Codex ChatGPT 登录账户（同账号多模型共享互斥锁）',
            'serial_rule': 'Codex 下所有已登记模型共享同一 ChatGPT 登录账户与额度，同账号任务串行互斥。',
        }
    if engine == 'antigravity':
        return {
            'identity_kind': 'shared_account', 'resource': resource, 'resolved': True,
            'label': 'Antigravity 默认登录账户（同账号多模型共享互斥锁）',
            'serial_rule': 'Antigravity 下所有已登记模型共享同一默认账户通道，同账号任务串行互斥。',
        }
    if engine == 'workbuddy':
        if identity != 'unresolved':
            return {
                'identity_kind': 'shared_account', 'resource': resource, 'resolved': True,
                'label': 'WorkBuddy 同配置目录原生账户通道（互斥）',
                'serial_rule': '同一 WorkBuddy 配置目录共享原生宿主通道，同配置目录任务串行互斥。',
            }
        return {
            'identity_kind': 'unresolved_backend', 'resource': resource, 'resolved': False,
            'label': 'WorkBuddy 原生配置目录未确认（保守全局串行屏障）',
            'serial_rule': '未确认原生配置目录时按保守全局串行屏障处理，避免与已知通道重叠。',
        }
    if engine == 'zcode':
        if identity != 'unresolved':
            return {
                'identity_kind': 'shared_account', 'resource': resource, 'resolved': True,
                'label': 'ZCode 同桌面安装原生通道（互斥）',
                'serial_rule': '同一 ZCode 桌面安装共享原生通道，切换端口或模型仍串行互斥。',
            }
        return {
            'identity_kind': 'unresolved_backend', 'resource': resource, 'resolved': False,
            'label': 'ZCode 安装目录未确认（保守全局串行屏障）',
            'serial_rule': '未确认安装目录时按保守全局串行屏障处理，避免与已知通道重叠。',
        }
    if identity.startswith('network:'):
        return {
            'identity_kind': 'shared_backend', 'resource': resource, 'resolved': True,
            'label': '共享模型后端（同一后端的模型串行）',
            'serial_rule': '指向同一地址的模型共享后端锁，切换模型名不增加并行容量。',
        }
    return {
        'identity_kind': 'unresolved_backend', 'resource': resource, 'resolved': False,
        'label': '后端身份未确认（保守全局串行屏障）',
        'serial_rule': '缺少可核对的公开后端地址时取得全局独占屏障，保守串行。',
    }


def capacity_summary(settings, *, reservations=None, registry_error='', path=None):
    if reservations is None and not registry_error:
        reservations, registry_error = safe_snapshot(path)
    reservations = reservations if isinstance(reservations, dict) else {}
    capacity = _capacity_value(settings)
    active = len(reservations)
    return {
        'capacity': capacity,
        'default_capacity': 1,
        'is_default_serial': capacity == 1,
        'active_reservations': active,
        'remaining_slots': None if registry_error else max(0, capacity - active),
        'registry_readable': not registry_error,
        'registry_error': registry_error,
        'read_only': True,
    }


def _conflicts_by_kind(requests, reservations):
    wanted = {row['resource']: row['mode'] for row in requests}
    by_kind = {}
    for holder, value in reservations.items():
        for row in value.get('requests') or []:
            resource = row.get('resource')
            if resource in wanted and (row.get('mode') == 'exclusive' or wanted[resource] == 'exclusive'):
                kind = resource.split(':', 1)[0]
                by_kind.setdefault(kind, set()).add(holder)
    return {kind: sorted(holders) for kind, holders in by_kind.items()}


def inspect_concurrency(state, model, settings, *, connection=None, reservations=None, registry_error='', path=None):
    """Explain serialization and parallelism for one prospective task without acquiring locks."""
    if reservations is None and not registry_error:
        reservations, registry_error = safe_snapshot(path)
    reservations = reservations if isinstance(reservations, dict) else {}
    settings = settings if isinstance(settings, dict) else {}
    model = model if isinstance(model, dict) else {}
    probe_state = dict(state or {})
    probe_state.setdefault('id', '__preview__')
    engine = probe_state.get('engine')
    kind = probe_state.get('kind', 'chat')
    if engine == 'workbuddy' and isinstance(connection, dict) and 'workbuddy_connection' not in probe_state:
        probe_state['workbuddy_connection'] = connection
    elif engine == 'zcode' and isinstance(connection, dict) and 'zcode_connection' not in probe_state:
        probe_state['zcode_connection'] = connection
    scope = backend_scope_info(engine, model, connection=connection)
    cap = capacity_summary(settings, reservations=reservations, registry_error=registry_error)
    capacity = cap['capacity']
    active = cap['active_reservations']

    if registry_error:
        reason = {'code': 'resource_registry_unreadable', 'label': '执行资源注册表不可读',
                  'detail': registry_error, 'holder_count': 0}
        return {
            **cap,
            'state': 'registry_unreadable',
            'currently_blocked': True,
            'blocking_count': 0,
            'blocking_reasons': [reason],
            'serial_reasons': [reason],
            'shared_resource': scope,
            'parallel_semantic': {
                'project_mode': 'unknown',
                'workspace_isolated': False,
                'independent_endpoints_parallel': False,
                'same_project_isolated_parallel': False,
                'summary': '执行资源注册表不可读，当前按 fail-closed 保留未知，不自动清空或放宽互斥。',
            },
            'note': '仅只读解释现有资源锁与并发上限；不放宽共享账户互斥，也不修改默认并发设置。',
        }

    plan = probe_state.get('workspace') if isinstance(probe_state.get('workspace'), dict) else {}
    requests = None
    project_mode = 'shared' if kind == 'chat' and probe_state.get('project') else 'exclusive'
    try:
        requests = requests_for(probe_state, model, settings)
        project_row = next((r for r in requests if r['resource'].startswith('project:')), None)
        if project_row:
            project_mode = project_row['mode']
    except ValueError:
        requests = None

    blocking_reasons = []
    blocking_holders = set()
    if requests is not None:
        by_kind = _conflicts_by_kind(requests, reservations)
        if 'model' in by_kind:
            holders = by_kind['model']
            blocking_holders.update(holders)
            blocking_reasons.append({
                'code': 'same_model_busy', 'label': '同一模型正在执行',
                'detail': '同一模型一次仅允许一个任务占用。',
                'holder_count': len(holders),
            })
        if 'backend' in by_kind:
            holders = by_kind['backend']
            blocking_holders.update(holders)
            code = 'shared_account_busy' if scope['identity_kind'] == 'shared_account' else 'shared_backend_busy'
            label = '同账号共享资源占用中' if scope['identity_kind'] == 'shared_account' else '同后端共享资源占用中'
            blocking_reasons.append({
                'code': code, 'label': label,
                'detail': scope['serial_rule'],
                'holder_count': len(holders),
            })
        if 'backend_pool' in by_kind:
            holders = by_kind['backend_pool']
            blocking_holders.update(holders)
            blocking_reasons.append({
                'code': 'unresolved_backend_barrier_busy', 'label': '未知后端全局串行屏障占用中',
                'detail': '存在未确认后端身份的任务，当前独占全局后端资源。',
                'holder_count': len(holders),
            })
        if 'group' in by_kind:
            holders = by_kind['group']
            blocking_holders.update(holders)
            blocking_reasons.append({
                'code': 'resource_group_busy', 'label': '共享资源组占用中',
                'detail': '同一资源组的其他任务正在执行。',
                'holder_count': len(holders),
            })
        if 'budget' in by_kind:
            holders = by_kind['budget']
            blocking_holders.update(holders)
            blocking_reasons.append({
                'code': 'paid_budget_serial_busy', 'label': '强制金额上限下付费任务占用中',
                'detail': '金额上限已开启，当前有付费任务正在执行。',
                'holder_count': len(holders),
            })
        if 'project' in by_kind:
            holders = by_kind['project']
            blocking_holders.update(holders)
            blocking_reasons.append({
                'code': 'project_serial_busy', 'label': '同项目独占写任务占用中',
                'detail': '当前项目与现有项目锁冲突。',
                'holder_count': len(holders),
            })
    if active >= capacity:
        holders = sorted(reservations.keys())
        blocking_holders.update(holders)
        blocking_reasons.append({
            'code': 'capacity_full', 'label': f'当前全局并发容量已满（{active}/{capacity}）',
            'detail': f'同时执行上限为 {capacity}，已有 {active} 个任务占用，新任务将排队。',
            'holder_count': len(holders),
        })

    serial_reasons = []
    if capacity == 1:
        serial_reasons.append({
            'code': 'capacity_default_serial',
            'label': '全局并发上限为 1（默认串行）',
            'detail': '当前同时执行任务上限保持默认 1，所有任务按串行排队；如需多端并行请由你在“预算与权限”中显式提高上限。',
        })
    serial_reasons.append({
        'code': ('shared_account_mutex' if scope['identity_kind'] == 'shared_account' else
                 'shared_backend_mutex' if scope['identity_kind'] == 'shared_backend' else
                 'unresolved_backend_barrier'),
        'label': scope['label'],
        'detail': scope['serial_rule'],
    })
    group = model.get('resource_group')
    if isinstance(group, str) and group.strip():
        serial_reasons.append({
            'code': 'resource_group_mutex',
            'label': f'显式资源归并组 {group.strip()}（互斥）',
            'detail': f'该模型声明了资源组 {group.strip()}，同组模型串行互斥。',
        })
    if settings.get('enforce_paid_budget', True) and model.get('provider') not in (None, '', 'local'):
        serial_reasons.append({
            'code': 'paid_budget_serialized',
            'label': '开启金额上限时付费任务串行',
            'detail': '强制金额上限开启期间，付费任务持有共享预算锁一次仅运行一个；本地独立端点不受付费预算锁阻塞。',
        })
    workspace_isolated = bool(kind == 'edit' and plan.get('eligible') is True and engine in AGENTS and project_mode == 'shared')
    if kind == 'edit' and not workspace_isolated:
        ws_reason = str(plan.get('reason') or '').strip()
        if not ws_reason:
            ws_reason = '该执行端不支持隔离工作区或未提供有效 Git 仓库根目录' if engine not in AGENTS else '当前未启用隔离工作区'
        serial_reasons.append({
            'code': 'project_unisolated_serial',
            'label': '未隔离编辑任务独占项目锁（同项目串行）',
            'detail': ws_reason + '；不能与同项目其他任务重叠，跨项目独立端点仍可并行。',
        })

    independent_parallel = bool(capacity > 1 and scope['resolved'])
    same_project_parallel = bool(independent_parallel and project_mode == 'shared')
    if capacity == 1:
        summary = (f'当前全局并发上限为 1（默认串行，已占用 {active}/1）；所有任务顺序排队。'
                   '提高上限后，其他独立端点与隔离 Git 工作区可并行，同账号/同后端仍保持互斥。')
    elif blocking_reasons:
        summary = (f'当前需排队等待（{"；".join(r["label"] for r in blocking_reasons[:2])}，全局容量 {active}/{capacity}）；'
                   '其他不冲突的独立端点与隔离工作区仍保留并行语义。')
    elif same_project_parallel:
        summary = (f'当前全局容量可用（已占用 {active}/{capacity}）；'
                   + ('本任务可使用隔离 Git 工作区，' if workspace_isolated else '只读任务共享项目，')
                   + '与其他独立端点可并行；同账号/同后端仍保持串行互斥。')
    elif independent_parallel:
        summary = (f'当前全局容量可用（已占用 {active}/{capacity}）；本任务未启用隔离工作区，将独占当前项目（同项目串行），'
                   '其他项目的独立端点仍可并行。')
    else:
        summary = f'后端身份未确认，将取得保守全局串行屏障（当前占用 {active}/{capacity}）。'

    return {
        **cap,
        'state': 'blocked' if blocking_reasons else ('serial_default' if capacity == 1 else 'parallel_eligible'),
        'currently_blocked': bool(blocking_reasons),
        'blocking_count': len(blocking_holders),
        'blocking_reasons': blocking_reasons,
        'serial_reasons': serial_reasons,
        'shared_resource': scope,
        'parallel_semantic': {
            'project_mode': project_mode,
            'workspace_isolated': workspace_isolated,
            'independent_endpoints_parallel': independent_parallel,
            'same_project_isolated_parallel': same_project_parallel,
            'summary': summary,
        },
        'note': '仅只读解释现有资源锁与当前并发上限；不放宽共享账户互斥，也不修改默认并发（1）。',
    }


def describe_endpoint_concurrency(endpoint_id, models, settings, *, runtime=None, reservations=None,
                                  registry_error='', path=None):
    """Read-only shared-resource and capacity explanation for one endpoint card/diagnostic."""
    if reservations is None and not registry_error:
        reservations, registry_error = safe_snapshot(path)
    reservations = reservations if isinstance(reservations, dict) else {}
    settings = settings if isinstance(settings, dict) else {}
    models = [m for m in (models or []) if isinstance(m, dict)]
    cap = capacity_summary(settings, reservations=reservations, registry_error=registry_error)
    capacity = cap['capacity']
    active = cap['active_reservations']
    connection = (runtime or {}).get('configuration_values') if isinstance(runtime, dict) else None

    if registry_error:
        reason = {'code': 'resource_registry_unreadable', 'label': '执行资源注册表不可读', 'detail': registry_error}
        return {
            **cap,
            'state': 'registry_unreadable',
            'currently_blocked': True,
            'blocking_count': 0,
            'resource_scope': backend_scope_info(endpoint_id, models[0] if models else {}, connection=connection),
            'shared_groups': [],
            'serial_reasons': [reason],
            'parallel_semantic': {
                'independent_endpoints_parallel': False,
                'summary': '执行资源注册表不可读；按 fail-closed 保留未知，未清空或放宽互斥。',
            },
            'note': '仅只读说明共享资源与当前并发上限；不放宽共享账户互斥，也不修改默认并发（1）。',
        }

    native = endpoint_id in {'workbuddy', 'zcode', 'codex', 'antigravity'}
    enabled_models = [m for m in models if m.get('enabled', True)]
    inspected = enabled_models or models
    serial_reasons = []
    if capacity == 1:
        serial_reasons.append({
            'code': 'capacity_default_serial',
            'label': '全局并发上限为 1（默认串行）',
            'detail': '当前全局同时执行任务上限为 1；无论执行端是否独立，任务均按串行排队。',
        })

    shared_groups = []
    blocking_holders = set()
    if active >= capacity and reservations:
        blocking_holders.update(reservations.keys())

    if native:
        scope = backend_scope_info(endpoint_id, inspected[0] if inspected else {}, connection=connection)
        pool_key = _key('backend_pool', 'all')
        for holder, value in reservations.items():
            req_map = {r.get('resource'): r.get('mode') for r in (value.get('requests') or [])}
            if scope['resource'] in req_map or (not scope['resolved'] and pool_key in req_map) or req_map.get(pool_key) == 'exclusive':
                blocking_holders.add(holder)
        serial_reasons.append({
            'code': 'shared_account_mutex' if scope['resolved'] else 'unresolved_backend_barrier',
            'label': scope['label'],
            'detail': scope['serial_rule'] + (
                f' 当前已登记 {len(models)} 个模型，同账号下仍共用这把互斥锁。' if len(models) > 1 else ''),
        })
        if len(models) > 1:
            shared_groups.append({
                'label': scope['label'],
                'model_ids': [m.get('id') for m in models if m.get('id')],
                'model_names': [m.get('name') or m.get('id') for m in models if m.get('id')],
            })
        resolved = scope['resolved']
    else:
        grouped = {}
        unresolved_models = []
        for m in inspected:
            info = backend_scope_info(endpoint_id, m)
            entry = grouped.setdefault(info['resource'], {'info': info, 'models': []})
            entry['models'].append(m)
            if not info['resolved']:
                unresolved_models.append(m)
        if len(grouped) == 1:
            scope = next(iter(grouped.values()))['info']
        elif len(grouped) > 1:
            scope = {
                'identity_kind': 'multiple_backends', 'resource': None, 'resolved': not unresolved_models,
                'label': f'包含 {len(grouped)} 个独立公开后端（同后端模型互斥，不同后端可独立）',
                'serial_rule': '指向同一后端地址或同一 resource_group 的模型串行互斥；指向不同后端的模型在并发上限 > 1 时可并行。',
            }
        else:
            scope = {
                'identity_kind': 'no_models', 'resource': None, 'resolved': True,
                'label': '尚未配置模型（按所选模型公开后端隔离）',
                'serial_rule': '添加模型后按模型 ID、公开后端地址和项目工作区隔离规则加锁。',
            }
        for resource, entry in grouped.items():
            if len(entry['models']) > 1 or not entry['info']['resolved']:
                shared_groups.append({
                    'label': entry['info']['label'],
                    'model_ids': [m.get('id') for m in entry['models'] if m.get('id')],
                    'model_names': [m.get('name') or m.get('id') for m in entry['models'] if m.get('id')],
                })
        pool_key = _key('backend_pool', 'all')
        backend_keys = set(grouped.keys())
        for holder, value in reservations.items():
            req_map = {r.get('resource'): r.get('mode') for r in (value.get('requests') or [])}
            if (backend_keys & set(req_map)) or req_map.get(pool_key) == 'exclusive':
                blocking_holders.add(holder)
        serial_reasons.append({
            'code': 'shared_backend_mutex' if scope['resolved'] else 'unresolved_backend_barrier',
            'label': scope['label'],
            'detail': scope['serial_rule'],
        })
        if settings.get('enforce_paid_budget', True) and any(m.get('provider') != 'local' for m in inspected):
            serial_reasons.append({
                'code': 'paid_budget_serialized',
                'label': '开启金额上限时付费模型串行',
                'detail': '强制金额上限开启期间，付费任务共享预算锁一次仅运行一个；本地独立端点不受此锁影响。',
            })
        resolved = scope['resolved']

    if blocking_holders:
        serial_reasons.append({
            'code': 'active_reservation_busy',
            'label': f'当前存在占用任务（全局 {active}/{capacity}）',
            'detail': '冲突任务将在资源释放前排队。',
        })

    independent_parallel = bool(capacity > 1 and resolved)
    if capacity == 1:
        summary = (f'全局并发上限为 1（默认串行，当前占用 {active}/1）；同账号/同后端保持互斥，'
                   '提高并发上限后，其他独立端点与隔离 Git 工作区可并行。')
    elif blocking_holders:
        summary = (f'当前存在资源或容量占用（全局 {active}/{capacity}）。'
                   '资源独立的任务仍可在配置的容量内并行。')
    elif independent_parallel:
        summary = (f'当前全局容量可用（已占用 {active}/{capacity}）；同账号/同后端保持串行互斥，'
                   '其他独立端点与隔离 Git 工作区可并行。')
    else:
        summary = f'存在未确认后端身份的配置，将按保守全局串行屏障处理（当前占用 {active}/{capacity}）。'

    return {
        **cap,
        'state': 'blocked' if blocking_holders else ('serial_default' if capacity == 1 else 'parallel_eligible'),
        'currently_blocked': bool(blocking_holders),
        'blocking_count': len(blocking_holders),
        'resource_scope': scope,
        'shared_groups': shared_groups,
        'serial_reasons': serial_reasons,
        'parallel_semantic': {
            'independent_endpoints_parallel': independent_parallel,
            'summary': summary,
        },
        'note': '仅只读说明共享资源与当前并发上限；不放宽共享账户互斥，也不修改默认并发（1）。',
    }
