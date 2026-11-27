"""Explainable, deterministic routing; presets are declarations, not benchmarks."""
from datetime import datetime
from decimal import Decimal
import math

import deepseek_billing as billing
import failure_classification as failure
import model_scope
import preset_runtime

LEVELS = {'simple': 0, 'medium': 1, 'complex': 2}
# A failed connection check only blocks automatic routing while it is *fresh* and
# was produced by a real generation test.  An aged failure must never permanently
# exclude a capable local model: the dispatch path rechecks reachability with a
# bounded read-only probe before it really sends anything.
CONNECTIVITY_BLOCK_SECONDS = 900
CATEGORIES = {
    'code_small': ('简单代码', '小型代码', '单文件', '小范围', '简单修改'),
    'code_multi': ('多文件', '大型代码', '较大型', '重构', '架构'),
    'debug': ('排查', '疑难', '调试', '复杂逻辑'),
    'writing': ('文案', '文档', '写作'),
    'extract': ('提取', '整理', '重复', '信息'),
    'analysis': ('分析', '长上下文', '逻辑', '整理'),
    'tests': ('测试', '验收'),
    'other': (),
}


def is_paid(model):
    return model.get('provider') != 'local'


def _moment(value, moment=None):
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith('Z'):
        text = text[:-1] + '+00:00'
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        reference = moment or datetime.now().astimezone()
        parsed = parsed.replace(tzinfo=reference.tzinfo)
    return parsed


def connectivity_verdict(model, moment=None):
    """Read-only verdict on the stored connection check for one model.

    Pure and deterministic: it never performs network I/O and never writes a
    record, so the route preview stays free of side effects.  A read-only
    reachability check is never treated as a capability verdict, and an aged
    generation failure stops excluding the model and becomes a warning that the
    dispatch path will recheck.
    """
    check = model.get('last_check') if isinstance(model, dict) else None
    if not isinstance(check, dict) or check.get('ok') not in (True, False):
        raw_kind = str(check.get('kind')) if isinstance(check, dict) and check.get('kind') else None
        return {'blocked': False, 'stale': False, 'kind': raw_kind, 'age_seconds': None,
                'recoverable': False, 'reason': '',
                'state': 'unknown', 'label': '连接状态未知（未测试）', 'observed': False,
                'checked_at': None, 'freshness_seconds': CONNECTIVITY_BLOCK_SECONDS, 'source': 'none'}
    kind = str(check.get('kind') or 'generation')
    checked_at = check.get('at').strip() if isinstance(check.get('at'), str) and check.get('at').strip() else None
    at = _moment(checked_at, moment)
    age = None
    if at is not None:
        reference = moment or datetime.now().astimezone()
        if reference.tzinfo is None:
            reference = reference.replace(tzinfo=at.tzinfo)
        age = (reference - at).total_seconds()
    if check.get('ok') is True:
        label = '上次只读可达性通过（未做生成）' if kind == 'reachability' else '上次连接测试通过'
        return {'blocked': False, 'stale': False, 'kind': kind, 'age_seconds': age,
                'recoverable': False, 'reason': '',
                'state': 'observed_ok', 'label': label, 'observed': True,
                'checked_at': checked_at, 'freshness_seconds': CONNECTIVITY_BLOCK_SECONDS,
                'source': 'model.last_check'}
    if kind == 'reachability':
        return {'blocked': False, 'stale': True, 'kind': kind, 'age_seconds': age, 'recoverable': True,
                'reason': '上次只读可达性检查未通过；派发前会重新做一次只读可达性检查，这不是模型能力结论',
                'state': 'reachability_failed', 'label': '上次只读可达性未通过（派发前重检）', 'observed': True,
                'checked_at': checked_at, 'freshness_seconds': CONNECTIVITY_BLOCK_SECONDS,
                'source': 'model.last_check'}
    if age is None:
        # A legacy failure with no timestamp cannot be proven old, so the
        # historical conservative block stays (every new check writes ``at``).
        return {'blocked': True, 'stale': False, 'kind': kind, 'age_seconds': None, 'recoverable': True,
                'reason': '连接测试失败且没有时间戳；请在面板重新测试连接后重试'
                          '（这是可恢复的检查，不是能力结论）',
                'state': 'failed_fresh', 'label': '连接测试失败（无时间戳 · 保守阻断）', 'observed': True,
                'checked_at': None, 'freshness_seconds': CONNECTIVITY_BLOCK_SECONDS,
                'source': 'model.last_check'}
    if age > CONNECTIVITY_BLOCK_SECONDS:
        return {'blocked': False, 'stale': True, 'kind': kind, 'age_seconds': age, 'recoverable': True,
                'reason': '上次连接测试早已失败（约 %d 秒前）；不再据此排除模型，派发前会重新做只读可达性检查'
                          % int(age),
                'state': 'failed_stale', 'label': '上次连接测试失败已过期（不再阻断，派发前重检）', 'observed': True,
                'checked_at': checked_at, 'freshness_seconds': CONNECTIVITY_BLOCK_SECONDS,
                'source': 'model.last_check'}
    return {'blocked': True, 'stale': False, 'kind': kind, 'age_seconds': age, 'recoverable': True,
            'reason': '刚刚的连接测试失败；可在面板重新测试连接后重试（这是可恢复的检查，不是能力结论）',
            'state': 'failed_fresh', 'label': '近期连接测试失败（新鲜期内阻断自动路由）', 'observed': True,
            'checked_at': checked_at, 'freshness_seconds': CONNECTIVITY_BLOCK_SECONDS,
            'source': 'model.last_check'}


def _native_runtime_connectivity(provider, runtime):
    """Map already-observed native adapter local channel state without probing remote models."""
    if not isinstance(runtime, dict) or not runtime:
        return None
    proof = runtime.get('readiness') if isinstance(runtime.get('readiness'), dict) else {}
    code = proof.get('code') if isinstance(proof.get('code'), str) else ''
    if provider == 'zcode':
        conn = runtime.get('connection_state')
        if conn == 'connected':
            return ('local_channel_observed', 'ZCode 本地桥接已连接（远端模型服务未实测）',
                    '已观察到本机 ZCode 桥接连通；远端模型服务状态未知，不在预览/诊断时发送请求。')
        if runtime.get('auto_connect_pending') or code == 'auto_connect_pending':
            return ('auto_connect_pending', 'ZCode 桌面未打开（允许派发前自动连接，远端未知）',
                    '当前桌面未打开但允许任务前自动连接；远端模型服务尚未实测。')
        if conn == 'running_without_bridge' or code == 'bridge_missing':
            return ('channel_unavailable', 'ZCode 运行中但未开启本地桥接',
                    '已观察到 ZCode 桌面运行中但未开启桥接通道。')
        if conn == 'closed' or code == 'desktop_closed':
            return ('channel_unavailable', 'ZCode 桌面未连接',
                    '已观察到 ZCode 桌面尚未连接，且未开启自动连接。')
        return ('unknown', 'ZCode 本地通道与远端连接状态未知',
                '无法确认本机桥接或远端服务状态，保持未知。')
    if provider == 'workbuddy':
        if runtime.get('ready') is True:
            return ('local_channel_observed', 'WorkBuddy 本地原生宿主已发现（登录与远端未实测）',
                    '已发现同配置目录原生通道；登录授权与远端服务状态在实际任务时核实。')
        if code == 'native_channel_unavailable':
            return ('channel_unavailable', 'WorkBuddy 本地原生通道未就绪',
                    '尚未发现同配置目录的 WorkBuddy 原生通道。')
        if code in ('configuration_missing', 'configuration_unreadable', 'installation_path_invalid',
                    'installation_incomplete', 'version_unsupported', 'installation_unavailable'):
            return ('channel_unavailable', proof.get('label') or 'WorkBuddy 本地环境未就绪',
                    proof.get('detail') or '本地安装或连接配置未通过预检。')
        return ('unknown', 'WorkBuddy 通道与远端连接状态未知',
                '缺少可确认的原生通道状态，保持未知。')
    if provider == 'codex':
        if runtime.get('ready') is True:
            return ('local_channel_observed', 'Codex 本地 CLI/登录/沙箱通过（远端服务未实测）',
                    '本地预检通过不代表远端模型服务或当前账户对该模型的可用性已实测。')
        if code in ('codex_login_required', 'codex_cli_missing', 'codex_sandbox_unavailable', 'version_unsupported'):
            return ('channel_unavailable', proof.get('label') or 'Codex 本地通道未就绪',
                    proof.get('detail') or '本地 CLI、登录或 MXC 沙箱未通过预检。')
        return ('unknown', 'Codex 本地通道与远端连接状态未知',
                '缺少可确认的本地通道证据，保持未知。')
    if provider == 'antigravity':
        if runtime.get('ready') is True:
            return ('local_channel_observed', 'Antigravity 本地 CLI 与目录已就绪（远端服务未实测）',
                    '已读取真实本地目录；远端模型服务连通性未在预览/诊断时探测。')
        if code in ('agy_auth_required', 'agy_cli_missing', 'catalog_stale', 'version_unsupported',
                    'node_missing', 'dependency_missing', 'native_tools_unavailable'):
            return ('channel_unavailable', proof.get('label') or 'Antigravity 本地通道未就绪',
                    proof.get('detail') or '本地 CLI、认证或模型目录未就绪。')
        return ('unknown', 'Antigravity 本地通道与远端连接状态未知',
                '缺少可确认的本地通道证据，保持未知。')
    return None


def describe_connectivity(model, *, history=(), report=None, task_observations=None, runtime=None, moment=None):
    """Explainable read-only connectivity state from observed facts only.

    Reuses ``connectivity_verdict`` freshness/expiry rules (900s). Never runs a
    network probe, never guesses health, and never adds a global circuit breaker.
    """
    import execution_engines
    model = model if isinstance(model, dict) else {}
    verdict = connectivity_verdict(model, moment=moment)
    provider = model.get('provider') or ''
    native = provider in execution_engines.NATIVE_AGENTS

    result = {
        **verdict,
        'remote_probed': False,
        'recent_task_fault': None,
        'read_only': True,
        'note': '仅反映系统已观察到的连接测试、本地通道或历史任务记录；未知如实保留，不主动网络探测，不新增全局熔断。',
    }
    if native and verdict['state'] == 'unknown':
        native_info = _native_runtime_connectivity(provider, runtime)
        if native_info is not None:
            n_state, n_label, n_reason = native_info
            result.update(state=n_state, label=n_label, reason=n_reason,
                          observed=n_state != 'unknown',
                          source='adapter_runtime' if n_state != 'unknown' else 'none')
        else:
            result.update(label='原生通道与远端连接状态未知',
                          reason='尚未观察到本地通道或远端连接状态，保持未知。')

    obs_map = task_observations
    if obs_map is None and history:
        obs_map = failure.connectivity_observations(history, model_id=model.get('id'), report=report)
    obs = obs_map.get(model.get('id')) if isinstance(obs_map, dict) and model.get('id') else None
    if isinstance(obs, dict) and obs.get('state') == 'task_connectivity_failed':
        obs_at = obs.get('at')
        obs_moment = _moment(obs_at, moment)
        obs_age = None
        if obs_moment is not None:
            reference = moment or datetime.now().astimezone()
            if reference.tzinfo is None:
                reference = reference.replace(tzinfo=obs_moment.tzinfo)
            obs_age = (reference - obs_moment).total_seconds()
        fresh = None if obs_age is None else (obs_age <= CONNECTIVITY_BLOCK_SECONDS)
        stale = bool(obs_age is not None and obs_age > CONNECTIVITY_BLOCK_SECONDS)
        result['recent_task_fault'] = {
            'reason': obs.get('reason') or 'network_error',
            'label': obs.get('label') or '连接故障',
            'at': obs_at,
            'age_seconds': obs_age,
            'fresh': fresh,
            'stale': stale,
            'freshness_seconds': CONNECTIVITY_BLOCK_SECONDS,
            'advisory_only': True,
            'source': obs.get('source') or 'executor_field',
        }
        if result['state'] == 'unknown':
            if fresh is True:
                result.update(
                    state='observed_task_fault_fresh',
                    label=f"近期任务观察到{obs['label']}（仅提示，未熔断）",
                    observed=True, source='task_history',
                    reason=f"近期任务观察到连接类系统故障（约 {int(obs_age)} 秒前）；仅作提示，不构成全局熔断或模型能力结论。",
                )
            elif stale:
                result.update(
                    state='observed_task_fault_stale',
                    label=f"历史任务曾发生{obs['label']}（已过新鲜期）",
                    observed=True, stale=True, source='task_history',
                    reason=f"历史任务曾记录连接类故障（约 {int(obs_age)} 秒前，已超 {CONNECTIVITY_BLOCK_SECONDS} 秒新鲜期）；不据此排除模型。",
                )
            else:
                result.update(
                    state='observed_task_fault_unknown_age',
                    label=f"历史任务记录过{obs['label']}（时间未知，仅提示）",
                    observed=True, source='task_history',
                    reason=f"历史任务记录过连接类故障但缺少时间戳；仅作提示，不构成全局熔断。",
                )
    return result


def rates_for(model, moment=None, ceiling=False):
    if not is_paid(model):
        return {'cache_hit_input': '0', 'cache_miss_input': '0', 'output': '0', 'label': '自建模型，无 API 账单'}
    if billing.is_official(model):
        price = billing.pricing(model, moment)
        rates = price['rates']
        if not rates:
            return None
        if ceiling:
            canonical = billing.ALIASES.get(model.get('model'), model.get('model'))
            values = billing.RATES[canonical]['peak']
            rates = dict(zip(('cache_hit_input', 'cache_miss_input', 'output'), values))
        return {**rates, 'label': price['label'] if not ceiling else '按峰价保守预留'}
    rates = model.get('pricing_cny')
    return {**rates, 'label': '用户填写单价'} if rates else None


def cost(rates, input_tokens, output_tokens, cache_fraction=0):
    hit = Decimal(str(cache_fraction))
    return (Decimal(input_tokens) * ((1 - hit) * Decimal(rates['cache_miss_input']) + hit * Decimal(rates['cache_hit_input']))
            + Decimal(output_tokens) * Decimal(rates['output'])) / Decimal(1000000)


def _nonneg_int(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def normalize_usage(usage):
    """Validate a provider usage report without inventing missing numbers.

    Only a report carrying both prompt and completion tokens can settle cost.
    Billing-critical fields that are present but invalid, and cache/reasoning
    fields that contradict the token totals, make the report unusable: the
    request stays "费用待核对" instead of being charged on invented numbers.
    Missing (not contradictory) cache fields conservatively bill the whole
    prompt at the miss rate. ``completion_tokens`` already includes reasoning
    output for DeepSeek, so a larger separate reasoning figure is a
    contradiction rather than something to add on top.
    """
    if not isinstance(usage, dict):
        return {'valid': False, 'usage': {}, 'issues': ['缺少 usage 字段'], 'note': '未返回用量，费用待核对'}
    values, issues, invalid = {}, [], []
    for name in ('prompt_tokens', 'completion_tokens', 'prompt_cache_hit_tokens', 'prompt_cache_miss_tokens'):
        if name in usage and usage[name] is not None:
            if _nonneg_int(usage[name]):
                values[name] = usage[name]
            else:
                invalid.append(name + ' 字段无效')
    total = usage.get('total_tokens')
    if total is not None and not _nonneg_int(total):
        issues.append('total_tokens 字段无效，已忽略')
        total = None
    if invalid:
        return {'valid': False, 'usage': values, 'issues': issues + invalid, 'note': '用量字段无效，费用待核对'}
    prompt = values.get('prompt_tokens')
    completion = values.get('completion_tokens')
    if prompt is None or completion is None:
        issues.append('缺少输入用量' if prompt is None else '缺少输出用量')
        return {'valid': False, 'usage': values, 'issues': issues, 'note': '用量不完整，费用待核对'}
    details = usage.get('completion_tokens_details')
    if details is not None and not isinstance(details, dict):
        return {'valid': False, 'usage': values, 'issues': issues + ['completion_tokens_details 字段无效'],
                'note': '推理输出字段无效，费用待核对'}
    reasoning = details.get('reasoning_tokens') if isinstance(details, dict) else None
    if reasoning is not None:
        if not _nonneg_int(reasoning):
            return {'valid': False, 'usage': values, 'issues': issues + ['reasoning_tokens 字段无效'],
                    'note': '推理输出字段无效，费用待核对'}
        if reasoning > completion:
            return {'valid': False, 'usage': values, 'issues': issues + ['推理输出大于总输出，字段矛盾'],
                    'note': '用量字段矛盾，费用待核对'}
    if prompt == 0 and completion == 0:
        # A real relayed completion always consumed prompt tokens; an all-zero report is an anomaly.
        return {'valid': False, 'usage': values, 'issues': issues + ['用量全零，视为未返回有效用量'],
                'note': '用量全零，费用待核对'}
    hit = values.get('prompt_cache_hit_tokens')
    miss = values.get('prompt_cache_miss_tokens')
    cache_details = usage.get('prompt_tokens_details')
    if hit is None and isinstance(cache_details, dict) and 'cached_tokens' in cache_details:
        hit = cache_details['cached_tokens']
        if not _nonneg_int(hit):
            return {'valid': False, 'usage': values, 'issues': issues + ['缓存命中字段无效'], 'note': '缓存用量无效，费用待核对'}
    cache_complete = hit is not None or miss is not None
    if hit is not None and hit > prompt:
        return {'valid': False, 'usage': values, 'issues': issues + ['缓存命中大于输入用量，字段矛盾'],
                'note': '缓存字段矛盾，费用待核对'}
    if miss is not None and miss > prompt:
        return {'valid': False, 'usage': values, 'issues': issues + ['缓存未命中大于输入用量，字段矛盾'],
                'note': '缓存字段矛盾，费用待核对'}
    if hit is not None and miss is not None:
        if hit + miss != prompt:
            return {'valid': False, 'usage': values, 'issues': issues + ['缓存命中与未命中之和与输入用量不一致'],
                    'note': '缓存字段矛盾，费用待核对'}
    elif hit is None and miss is None:
        issues.append('缺少缓存命中字段，输入按未命中计价')
        hit, miss = 0, prompt
    elif hit is None:
        hit = prompt - miss
    else:
        miss = prompt - hit
    if total is not None and total != prompt + completion:
        issues.append('总用量与输入/输出明细不一致，按明细结算')
    normalized = {'prompt_tokens': prompt, 'completion_tokens': completion,
                  'total_tokens': total if total is not None else prompt + completion,
                  'prompt_cache_hit_tokens': hit, 'prompt_cache_miss_tokens': miss}
    return {'valid': True, 'usage': normalized, 'cache_complete': cache_complete,
            'issues': issues, 'note': '；'.join(issues)}


def usage_cost(rates, normalized):
    """Cost a validated usage report with the rates snapshotted at request time."""
    usage = normalized.get('usage') if isinstance(normalized, dict) and 'usage' in normalized else normalized
    hit = Decimal(usage.get('prompt_cache_hit_tokens', 0))
    miss = Decimal(usage.get('prompt_cache_miss_tokens', 0))
    output = Decimal(usage.get('completion_tokens', 0))
    return (hit * Decimal(str(rates['cache_hit_input'])) + miss * Decimal(str(rates['cache_miss_input']))
            + output * Decimal(str(rates['output']))) / Decimal(1000000)


def requirements(body):
    raw = body.get('routing', {})
    if not isinstance(raw, dict):
        raise ValueError('路由参数应为对象')
    category = raw.get('category', 'code_small' if body.get('kind') == 'edit' and len(body.get('files', [])) <= 2 else 'code_multi' if body.get('kind') == 'edit' else 'analysis')
    complexity = raw.get('complexity', 'medium' if category in {'code_multi', 'debug'} else 'simple')
    if category not in CATEGORIES or complexity not in LEVELS:
        raise ValueError('请选择有效的任务类别和复杂度')
    result = {'category': category, 'complexity': complexity}
    prompt_bytes = len(str(body.get('prompt', '')).encode('utf-8'))
    defaults = {'input_tokens': max(4096, prompt_bytes + 2048), 'output_tokens': 4096,
                'expected_calls': 3 if body.get('kind') == 'edit' else 1}
    upper = {'input_tokens': 1048576, 'output_tokens': 131072, 'expected_calls': 100000}
    declared = {}
    for field in ('input_tokens', 'output_tokens', 'expected_calls'):
        value = raw.get(field, defaults[field])
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= upper[field]:
            raise ValueError('路由输入、输出和调用次数估计必须是有效整数')
        result[field] = value
        declared[field] = field in raw
    # These legacy fields were always caller estimates, not engine counts.
    # Only an explicit min_* requirement is a strict capacity declaration.
    estimates = {}
    for field, legacy in (('estimated_input_tokens', 'input_tokens'),
                          ('estimated_output_tokens', 'output_tokens')):
        value = raw.get(field)
        if value is None:
            estimates[legacy] = result[legacy] if declared[legacy] else defaults[legacy]
        else:
            if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= upper[legacy]:
                raise ValueError('近似 token 估计必须是有效整数')
            estimates[legacy] = value
    minimum = {}
    for field, legacy in (('min_input_tokens', 'input_tokens'), ('min_output_tokens', 'output_tokens')):
        value = raw.get(field)
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= upper[legacy]:
            raise ValueError('最低容量要求必须是有效整数')
        minimum[legacy] = value
    result['capacity'] = {
        'declared': {field: (result[field] if declared[field] else None) for field in ('input_tokens', 'output_tokens')},
        'estimates': estimates,
        'minimum': minimum,
        'declared_is_strict': False,
        'estimate_semantics': 'approximate',
        'notes': ['input_tokens/output_tokens 与 estimated_* 都是近似估计；只有明确 min_* 最低容量是门禁'],
    }
    result['estimated_input_tokens'] = estimates['input_tokens']
    result['estimated_output_tokens'] = estimates['output_tokens']
    # Echo an explicitly declared minimum at the top level only, so a rework that
    # reuses these requirements keeps the strict minimum without inventing one.
    for field, legacy in (('min_input_tokens', 'input_tokens'), ('min_output_tokens', 'output_tokens')):
        if legacy in minimum:
            result[field] = minimum[legacy]
    cache = raw.get('cache_fraction', 0)
    if isinstance(cache, bool) or not isinstance(cache, (int, float)) or not math.isfinite(cache) or not 0 <= cache <= 1:
        raise ValueError('缓存命中比例估计应在 0 到 1 之间')
    result['cache_fraction'] = cache
    for field in ('eligible_model_ids', 'failed_model_ids'):
        value = raw.get(field)
        if value is not None and (not isinstance(value, list) or len(value) > 100 or any(not isinstance(v, str) for v in value)):
            raise ValueError('候选模型和失败模型列表格式不正确')
        result[field] = value
    result['assessment'] = str(raw.get('assessment', ''))[:1500]
    acceptance = raw.get('acceptance', '')
    if isinstance(acceptance, (list, tuple)):
        # Keep the canonical array shape: each element is one condition and must
        # never be flattened into a single str(list) requirement.
        result['acceptance'] = [str(item).strip()[:500] for item in list(acceptance)[:20] if str(item).strip()]
    else:
        result['acceptance'] = str(acceptance or '')[:1500]
    return result


def balance_limit(model):
    if not billing.is_official(model):
        return None
    state = model.get('billing', {}).get('balance', {})
    if state.get('status') != 'ready' or state.get('stale') or state.get('is_available') is not True:
        raise ValueError('DeepSeek 余额未确认或不可用，请刷新余额')
    values = [Decimal(str(r['total_balance'])) for r in state.get('balance_infos', []) if r.get('currency') == 'CNY']
    if not values:
        raise ValueError('缺少人民币余额，不能按人民币预算自动派发')
    return max(Decimal(0), max(values))


def _wilson_interval(successes, total, z=1.96):
    """95% Wilson score interval, honest for the small samples seen here."""
    if total <= 0:
        return 0.0, 1.0
    p = successes / total
    denominator = 1 + z * z / total
    centre = (p + z * z / (2 * total)) / denominator
    margin = (z / denominator) * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total))
    return max(0.0, centre - margin), min(1.0, centre + margin)


def _strict_bound(declared, minimum):
    """Largest explicit capacity bound (declaration or minimum), or None."""
    values = [v for v in (declared, minimum) if isinstance(v, int) and not isinstance(v, bool)]
    return max(values) if values else None


def _risk_confidence(verified_samples):
    if not verified_samples:
        return 'none'
    if verified_samples < 5:
        return 'low'
    if verified_samples < 20:
        return 'medium'
    return 'high'


def rework_risk(history, model_id, category, report=None):
    """Explainable rework risk for one model/category from real review evidence.

    Rework families (a task plus its corrective children) are counted once, so a
    single returned deliverable cannot inflate the rate.  Cancelled, system and
    unreviewed records are excluded from the verified rate, a handful of system
    failures never becomes a price multiplier, and a tiny sample is reported as
    low confidence instead of a mature calibration.  With no verified sample the
    point estimate stays neutral when only unclassified history exists; an
    uncalibrated range is labelled separately and never claims model quality.
    """
    report = report if isinstance(report, dict) else failure.classify_history(history)
    families = {}
    for finding in report['findings']:
        if model_id is not None and finding.get('model_id') != model_id:
            continue
        if category and finding.get('category') != category:
            continue
        families.setdefault(finding['family'], []).append(finding)

    verified = quality = system = cancelled = unverified = unverified_failed = 0
    samples = []
    for key, members in sorted(families.items()):
        outcome = failure.family_outcome(members)
        independent = any(m['source'] == 'independent_review'
                          and m['outcome'] in (failure.OUTCOME_QUALITY, failure.OUTCOME_SUCCESS)
                          for m in members)
        if independent and outcome in (failure.OUTCOME_QUALITY, failure.OUTCOME_SUCCESS):
            verified += 1
            if outcome == failure.OUTCOME_QUALITY:
                quality += 1
            samples.append({'family': key, 'outcome': outcome, 'task_id': members[0]['task_id'],
                            'source': 'independent_review', 'reason': members[0]['reason']})
        elif outcome == failure.OUTCOME_CANCELLED:
            cancelled += 1
        elif outcome == failure.OUTCOME_SYSTEM:
            system += 1
        else:
            unverified += 1
            if any(m['outcome'] != failure.OUTCOME_SUCCESS for m in members):
                unverified_failed += 1

    exclusions = {'system_families': system, 'cancelled_families': cancelled, 'unreviewed_families': unverified}
    notes = ['按返工家族去重；取消、纯系统失败与未验收样本不计入质量返工率']
    if verified:
        rate = (quality + 1) / (verified + 2)
        low, high = _wilson_interval(quality, verified)
        retry, retry_low, retry_high = 1 + rate, 1 + low, 1 + high
        basis, method = 'verified_independent_review', 'wilson_95'
        if verified < 5:
            notes.append('独立验收样本仅 %d 个，不足以声称校准成熟' % verified)
    elif unverified:
        retry, retry_low, retry_high = 1.0, 1.0, 2.0
        basis, method = 'unverified_legacy_default', 'uncalibrated_range'
        notes.append('没有独立验收样本，不用未知失败放大价格；1–2倍仅为未校准范围，不是统计置信区间')
    else:
        retry = retry_low = retry_high = 1.0
        basis, method = 'no_samples', 'none'
        notes.append('同类历史无可用样本，按无返工风险的诚实默认处理')

    return {'schema': failure.SCHEMA,
            'model_id': model_id,
            'category': category,
            'families': len(families),
            'verified_samples': verified,
            'quality_rework_families': quality,
            'quality_rework_rate': (quality / verified) if verified else None,
            'confidence': _risk_confidence(verified),
            'basis': basis,
            'retry_factor': round(retry, 4),
            'retry_factor_low': round(retry_low, 4),
            'retry_factor_high': round(retry_high, 4),
            'interval': {'low': round(retry_low, 4), 'high': round(retry_high, 4), 'method': method},
            'excluded': exclusions,
            'samples': samples[:5],
            'notes': notes}


def cost_observations(history, model_id, category):
    """Actual recorded spend next to the prediction (unknown cost stays separate)."""
    settled = Decimal(0)
    unknown_calls = calls = settled_samples = 0
    for record in history or ():
        if not isinstance(record, dict) or record.get('model_id') != model_id:
            continue
        requirements = (record.get('route') or {}).get('requirements') or {}
        if category and requirements.get('category') != category:
            continue
        amount = record.get('cost_settled_cny')
        if isinstance(amount, (int, float)) and not isinstance(amount, bool):
            settled += Decimal(str(amount))
            settled_samples += 1
        unknown = record.get('cost_unknown_calls')
        if isinstance(unknown, int) and not isinstance(unknown, bool):
            unknown_calls += unknown
        recorded_calls = record.get('model_calls')
        if isinstance(recorded_calls, int) and not isinstance(recorded_calls, bool):
            calls += recorded_calls
    return {'settled_cost_cny': float(settled), 'unknown_cost_calls': unknown_calls,
            'observed_calls': calls, 'settled_samples': settled_samples,
            'source': 'task history cost_settled_cny / cost_unknown_calls（实际账本，未知单独列出）'}


def pricing_info(model):
    """Where a price comes from, and whether there is a trustworthy one at all."""
    if not is_paid(model):
        return {'known': True, 'source': 'self_hosted', 'note': '自建模型，无 API 账单'}
    if billing.is_official(model):
        return {'known': rates_for(model) is not None, 'source': 'official_schedule',
                'note': '官方峰谷价目表，按请求时快照结算'}
    return {'known': bool(model.get('pricing_cny')), 'source': 'user_pricing_cny',
            'note': '用户填写人民币单价'}


AGENT_SOURCE_LABELS = {
    'explicit': '本次显式指定',
    'model': '模型默认',
    'global': '全局默认',
    'parent': '沿用原任务',
    'invalid': '配置无效',
}

ACCESS_MODE_LABELS = {
    'project': '项目范围',
    'full': '完全访问',
    'read_only': '只读',
    'declared_files': '仅限定文件',
}

WRITE_SCOPE_LABELS = {
    'read_only': '只读（不得修改文件）',
    'workspace': '工作范围内自主执行（预期交付文件可留空）',
    'declared_files': '仅允许修改明确列出的文件',
    'legacy': '沿用历史任务原有规则（不静默放宽）',
}

ACCESS_SOURCE_LABELS = {
    'endpoint_setting': '执行端已保存设置',
    'parent_snapshot': '沿用原任务快照',
    'engine_fixed': '执行端固定策略',
    'unresolved': '待确定执行端',
}


def resolve_endpoint_mode(engine, parent=None):
    """Read-only lookup of the effective endpoint access mode for one engine.

    Never writes configuration or calls a model; corrupt configuration raises
    ``ValueError`` so callers fail closed.
    """
    import endpoint_access
    if engine in ('pi', 'dsh'):
        return endpoint_access.for_dispatch(engine, parent), (
            'parent_snapshot' if parent is not None else 'endpoint_setting')
    if engine == 'workbuddy':
        if parent is not None:
            mode = parent.get('workbuddy_access_mode', 'project')
            if mode not in endpoint_access.MODES:
                raise ValueError('WorkBuddy 原任务访问权限快照无效')
            return mode, 'parent_snapshot'
        import workbuddy_native_tools
        return workbuddy_native_tools.access_mode(), 'endpoint_setting'
    if engine == 'zcode':
        if parent is not None:
            mode = parent.get('zcode_access_mode')
            if mode is None:
                return 'project', 'parent_snapshot'
            if mode not in endpoint_access.MODES:
                raise ValueError('ZCode 原任务访问权限快照无效')
            return mode, 'parent_snapshot'
        import zcode_worker
        return zcode_worker.configuration()['access_mode'], 'endpoint_setting'
    if engine in ('codex', 'antigravity'):
        return 'project', 'engine_fixed'
    if engine == 'direct':
        return 'read_only', 'engine_fixed'
    if engine == 'aider':
        return 'declared_files', 'engine_fixed'
    return None, 'unresolved'


def _access_note(engine, kind, access_mode, write_scope):
    import endpoint_access
    if kind == 'chat':
        if access_mode in endpoint_access.MODES:
            return ('只读任务不获得写入或终端修改权限；执行端已保存权限（'
                    + ACCESS_MODE_LABELS[access_mode] + '）仅用于 edit 任务。工作台记录保护始终保留。')
        if engine == 'direct':
            return '直接询问模型仅进行只读对话，不使用工具或修改项目文件。'
        return '只读任务不得修改项目文件；工作台记录保护始终保留。'
    if engine == 'dsh':
        base = ('DSH 使用 workspace-write 策略并校验工具显式路径。'
                if access_mode == 'project' else 'DSH 使用 danger-full-access；允许项目外普通文件读写。')
    elif engine == 'pi':
        base = ('Pi 使用工具参数显式路径校验（无操作系统沙箱，任意脚本动态路径不能完整静态判断）。'
                if access_mode == 'project' else 'Pi 允许项目外普通文件读写。')
    elif engine == 'workbuddy':
        base = ('WorkBuddy 使用项目范围与原生工具参数保护。'
                if access_mode == 'project' else 'WorkBuddy 使用原生完全访问，允许项目外普通文件读写。')
    elif engine == 'zcode':
        base = ('ZCode 使用项目范围与工具参数保护（无操作系统沙箱）。'
                if access_mode == 'project' else 'ZCode 允许必要项目外普通文件读写。')
    elif engine == 'codex':
        base = 'Codex 使用 Windows MXC 项目沙箱；明确文件模式仅允许修改执行目录内已有文件。'
    elif engine == 'antigravity':
        base = 'Antigravity 编辑运行在隔离 Git 工作区，禁止非工作区访问且不开放终端自测。'
    elif engine == 'aider':
        base = 'Aider 仅允许修改明确列出的文件。'
    else:
        base = '实际访问边界将随最终解析出的执行端确定。'
    scope_note = ('仅修改明确列出的文件；工作台记录、认证与只读保护始终保留。'
                  if write_scope == 'declared_files' else '工作台记录、认证与只读保护始终保留。')
    return base + scope_note


def describe_task_access(kind, engine=None, requested_write_scope=None, *, files=(), readonly_files=(),
                         parent=None, stage_limited=False):
    """Read-only projection of a task's actual access permissions for preview.

    Reuses ``endpoint_access.policy_for_dispatch`` and saved endpoint access
    modes; never returns private home or ``deny_paths`` locations.
    """
    import endpoint_access
    import execution_engines
    if kind not in ('chat', 'edit'):
        raise ValueError('任务类型不正确')
    file_list = [str(item).strip() for item in (files or ()) if str(item or '').strip()]
    readonly_list = [str(item).strip() for item in (readonly_files or ()) if str(item or '').strip()]
    if engine in execution_engines.AGENTS or engine is None:
        contract = endpoint_access.policy_for_dispatch(
            kind, requested_write_scope, parent=parent, stage_limited=stage_limited)
        write_scope = 'legacy' if contract is None else contract['write_scope']
    else:
        if requested_write_scope is not None:
            raise ValueError('该执行端尚不支持任务写入范围契约')
        write_scope = 'read_only' if kind == 'chat' else 'declared_files'

    access_mode, access_source = resolve_endpoint_mode(engine, parent=parent) if engine is not None else (None, 'unresolved')
    access_label = ACCESS_MODE_LABELS.get(access_mode, '随执行端确定') if access_mode else '随执行端确定'
    if kind == 'chat':
        effective_access = 'read_only'
        effective_label = '只读'
    elif access_mode:
        effective_access = access_mode
        effective_label = ACCESS_MODE_LABELS.get(access_mode, access_mode)
    else:
        effective_access = 'unknown'
        effective_label = '随执行端确定'

    sandbox_mode = None
    if engine == 'dsh' and access_mode in endpoint_access.MODES:
        sandbox_mode = endpoint_access.sandbox(kind, access_mode)
    elif engine == 'pi' and access_mode in endpoint_access.MODES:
        sandbox_mode = ('project-argument-guard' if kind == 'edit' and access_mode == 'project'
                        else endpoint_access.sandbox(kind, access_mode))
    elif engine == 'codex':
        sandbox_mode = 'mxc-read-only' if kind == 'chat' else 'mxc-project'
    elif engine == 'antigravity':
        sandbox_mode = 'strict-read-only' if kind == 'chat' else 'isolated-git-workspace'
    elif engine in ('workbuddy', 'zcode') and access_mode in endpoint_access.MODES:
        sandbox_mode = 'read-only' if kind == 'chat' else ('project-guard' if access_mode == 'project' else 'full-guard')

    kind_label = '只读咨询 / 分析（chat）' if kind == 'chat' else '文件修改（edit）'
    write_scope_label = WRITE_SCOPE_LABELS.get(write_scope, write_scope)
    engine_label = execution_engines.LABELS.get(engine, engine) if engine else ''
    parts = [kind_label, write_scope_label]
    if engine_label:
        parts.append(engine_label + ' · ' + effective_label)
    if parent is not None:
        parts.insert(0, '沿用原任务权限')
    if kind == 'edit' and write_scope == 'declared_files':
        parts.append('限定 %d 个文件' % len(file_list))
    elif kind == 'chat' and (readonly_list or file_list):
        parts.append('只读上下文 %d 个文件' % len(readonly_list or file_list))
    elif readonly_list:
        parts.append('只读保护 %d 个文件' % len(readonly_list))

    return {
        'kind': kind,
        'kind_label': kind_label,
        'read_only_task': kind == 'chat',
        'write_scope': write_scope,
        'write_scope_label': write_scope_label,
        'access_mode': access_mode,
        'access_mode_label': access_label,
        'access_mode_source': access_source,
        'access_mode_source_label': ACCESS_SOURCE_LABELS.get(access_source, access_source),
        'effective_access': effective_access,
        'effective_access_label': effective_label,
        'sandbox_mode': sandbox_mode,
        'files_count': len(file_list),
        'readonly_files_count': len(readonly_list),
        'inherited': parent is not None,
        'parent_task_id': parent.get('id') if isinstance(parent, dict) else None,
        'summary': ' · '.join(parts),
        'note': _access_note(engine, kind, access_mode, write_scope),
    }


def _global_agent(settings):
    """Describe the fallback without turning an unused broken value into a crash."""
    import execution_engines
    try:
        return execution_engines.selected(settings)
    except ValueError:
        return 'invalid'


def _peek_candidate_access(engine):
    """Best-effort read-only endpoint access mode for one candidate row."""
    if not engine:
        return None, '未解析'
    try:
        mode, _source = resolve_endpoint_mode(engine)
        return mode, ACCESS_MODE_LABELS.get(mode, mode or '未解析')
    except ValueError as error:
        return None, '权限配置无效：' + str(error)


def evaluate(body, models, settings, history=(), daily_remaining=None, moment=None, daily_uncertain=False,
             *, parent_agent_source=False):
    """Evaluate routing and return both success and structured failure details.

    Pure and read-only: performs no model calls, no dispatch, no model
    substitution, no automatic retry and no billing. Keeps the exact legacy
    selection and sorting rules intact.
    """
    import execution_engines
    import execution_endpoints
    endpoint_controls = execution_endpoints.snapshot()
    mode = body.get('route_mode', 'manual') if isinstance(body, dict) else 'manual'
    kind = body.get('kind', 'chat') if isinstance(body, dict) else 'chat'
    scope_info = None
    try:
        req = requirements(body)
        if mode not in {'auto', 'manual'}:
            raise ValueError('路由方式不正确')
        # Global execution-model scope.  It is an authoritative filter for every
        # path that reaches this function (automatic routing, explicit manual model,
        # the manual default model and the preview endpoint).  An illegal stored
        # value is refused instead of being silently widened.
        raw_scope = settings.get('model_scope', model_scope.DEFAULT_SCOPE)
        try:
            scope = model_scope.normalize(raw_scope)
        except ValueError as error:
            raise ValueError('执行模型范围设置无效，已拒绝路由：' + str(error)) from None
        scope_info = model_scope.describe(scope)
        # Do not resolve the global agent here: automatic routing must be able to
        # choose a model whose saved preference is the other agent.  The final
        # candidate resolves its own agent below, and every agent-dependent gate
        # (availability, paid execution) uses that resolved value.
        requested = execution_engines.requested_engine(body)
        if mode == 'auto' and (not settings.get('enabled') or not settings.get('readable', True)):
            raise ValueError('协作总开关已关闭，请开启后使用自动路由')
        if mode == 'auto' and requested is not None and requested not in execution_engines.AGENTS:
            raise ValueError('自动协作请使用 DSH 或 Pi 执行器')
        if settings.get('enforce_model_call_limit', True) and req['expected_calls'] > settings['max_model_calls']:
            raise ValueError('预计请求次数超过任务上限，请拆分任务或调整限制')
        capacity = req['capacity']
        strict_input = _strict_bound(None, capacity['minimum'].get('input_tokens'))
        strict_output = _strict_bound(None, capacity['minimum'].get('output_tokens'))
        est_input = capacity['estimates']['input_tokens']
        est_output = capacity['estimates']['output_tokens']
        request_target = body.get('request_output_tokens')
        if request_target is not None and (isinstance(request_target, bool) or not isinstance(request_target, int)
                                           or not 1 <= request_target <= 131072):
            raise ValueError('单请求输出额度需要是 1 到 131072 的整数')
    except ValueError as error:
        message = str(error)
        return {
            'ok': False, 'selected': False, 'error': message, 'no_candidate_reason': message,
            'mode': mode, 'model_id': None, 'model_name': '', 'model': '', 'provider': '',
            'engine': None, 'agent_source': None, 'agent_label': '', 'reason': message,
            'resolved': None, 'candidates': [], 'excluded': [], 'alternatives': [],
            'connectivity': None, 'warnings': [],
            'model_scope': scope_info, 'read_only': True, 'model_called': False, 'task_dispatched': False,
        }

    classification = failure.classify_history(history)
    task_conn_obs = failure.connectivity_observations(history, report=classification)
    candidates, excluded, excluded_details = [], [], []
    relevant_models = [model for model in models if mode != 'manual' or model['id'] == body.get('model_id')]
    for model in relevant_models:
        agent = None
        agent_source = None
        effective_model = model
        connectivity = describe_connectivity(model, task_observations=task_conn_obs, moment=moment)
        try:
            if not model_scope.matches(scope, is_paid(model)):
                # Explicitly refused, never replaced by a model of the other
                # class; the reason is surfaced verbatim when no candidate is
                # left inside the scope.
                raise ValueError(model_scope.reason(scope, is_paid(model)))
            if not model.get('enabled', True):
                raise ValueError('模型已停用')
            agent, agent_source = execution_engines.resolution(body, settings, model=model)
            if parent_agent_source and agent_source == 'explicit':
                agent_source = 'parent'
            execution_endpoints.gate(agent, model, settings, controls=endpoint_controls, automatic=mode == 'auto')
            effective_model = execution_endpoints.apply_preset(model, agent, endpoint_controls)
            if agent_source == 'model' and agent in execution_engines.AGENTS:
                # A saved model preference is authoritative for this candidate:
                # an unavailable adapter refuses the route instead of quietly
                # falling back to the global engine.  Explicit/global engines are
                # checked by the dispatch entry point, which also owns task type
                # and project validation.
                availability = execution_engines.availability(agent)
                if not availability.get('ready'):
                    detail = str(availability.get('message') or '').strip()
                    raise ValueError(execution_engines.LABELS[agent]
                                     + ' 执行器未就绪；不会切换到其他执行器'
                                     + (('：' + detail) if detail else ''))
            elif mode == 'auto' and agent not in execution_engines.AGENTS:
                raise ValueError('自动协作请使用 DSH 或 Pi 执行器')
            connectivity = describe_connectivity(effective_model, task_observations=task_conn_obs, moment=moment)
            if mode == 'auto':
                if connectivity['blocked']:
                    raise ValueError(connectivity['reason'])
                if req['eligible_model_ids'] is not None and effective_model['id'] not in req['eligible_model_ids']:
                    raise ValueError('主脑依据能力说明排除')
                if effective_model['id'] in (req['failed_model_ids'] or []):
                    raise ValueError('本项任务已经在此模型失败，需要重新评估')
                limit = effective_model.get('max_task_complexity', 'simple' if not is_paid(effective_model) else 'complex')
                if LEVELS[req['complexity']] > LEVELS[limit]:
                    raise ValueError('超过用户声明的任务复杂度上限')
            # Strict gates use explicit minimum requirements only. Both legacy
            # token fields and estimated_* are estimates and only warn.
            model_input = effective_model.get('max_input_tokens', 32768)
            model_output = effective_model.get('max_output_tokens', 4096)
            if strict_input is not None and strict_input > model_input:
                raise ValueError('声明的输入容量超过模型上下文窗口')
            if strict_output is not None and strict_output > model_output:
                raise ValueError('声明的单次输出超过模型最大输出能力')
            if (strict_input or 0) + (strict_output or 0) > model_input:
                raise ValueError('声明或最低容量超过模型上下文窗口')
            warnings = []
            if connectivity is not None and connectivity.get('recoverable') and connectivity.get('reason'):
                warnings.append(connectivity['reason'])
            elif (connectivity is not None and isinstance(connectivity.get('recent_task_fault'), dict)
                  and connectivity['recent_task_fault'].get('fresh') is True):
                fault = connectivity['recent_task_fault']
                warnings.append(f"近期任务 {fault.get('task_id') or ''} 曾记录{fault.get('label') or '连接故障'}（仅提示，未全局熔断）")
            if est_input + est_output > model_input:
                warnings.append('近似 token 估计 %d + %d 超过模型窗口 %d：仅作提示，请缩小范围或换更大窗口的模型'
                                % (est_input, est_output, model_input))
            if est_output > model_output:
                warnings.append('近似单次输出估计 %d 超过模型最大输出 %d：具体单次请求以模型上限为准'
                                % (est_output, model_output))
            rates = rates_for(effective_model, moment)
            cap = None
            native = effective_model.get('provider') in execution_engines.NATIVE_AGENTS
            if native:
                import importlib
                importlib.import_module(effective_model['provider'] + '_worker').validate_task(body, settings)
                if mode == 'auto' and req['eligible_model_ids'] is None:
                    raise ValueError('原生账户额度费用未知；自动路由需主脑明确列入 eligible_model_ids，或手动选择')
                warnings.append('原生账户用量和实际底层请求数未返回；成本未知，不按免费或最低价排序')
            if is_paid(effective_model) and not native:
                if not settings.get('paid_allowed'):
                    raise ValueError('付费执行未开启')
                if agent not in execution_engines.AGENTS:
                    raise ValueError('付费任务请使用 DSH 或 Pi，以执行逐次请求预算检查')
                if not rates:
                    raise ValueError('缺少可核对的单价，请在模型中填写人民币单价')
                if not effective_model.get('api_key_set', False):
                    raise ValueError('未配置 API Key')
                balance = balance_limit(effective_model)
                if balance is not None and balance <= 0:
                    raise ValueError('余额不足，请充值后重新派发')
                if settings.get('enforce_paid_budget', True):
                    if daily_uncertain:
                        raise ValueError('今日存在未结算或待核对费用，请核对后再启用金额上限')
                    cap = min(Decimal(str(settings['task_budget_cny'])),
                              Decimal(str(daily_remaining if daily_remaining is not None else settings['daily_budget_cny'])))
                    if balance is not None:
                        cap = min(cap, balance)
                    if cap <= 0:
                        raise ValueError('付费任务预算、今日剩余额度或余额不足')
            risk = rework_risk(history, effective_model['id'], req['category'], report=classification)
            retry_factor = risk['retry_factor']
            base_cost = cost(rates, est_input, est_output, req['cache_fraction']) if rates else Decimal(0)
            estimate = base_cost * Decimal(str(req['expected_calls'] * retry_factor))
            prediction = {'kind': 'prediction', 'estimated_cost_cny': float(estimate), 'base_cost_cny': float(base_cost),
                          'expected_calls': req['expected_calls'], 'retry_factor': retry_factor,
                          'retry_factor_interval': risk['interval'],
                          'interval_low_cny': float(base_cost * Decimal(str(req['expected_calls'] * risk['retry_factor_low']))),
                          'interval_high_cny': float(base_cost * Decimal(str(req['expected_calls'] * risk['retry_factor_high']))),
                          'interval_basis': risk['interval']['method'], 'risk_basis': risk['basis'],
                          'input_source': {'declared': capacity['declared'], 'estimates': capacity['estimates'],
                                           'minimum': capacity['minimum'], 'cache_fraction': req['cache_fraction']},
                          'source': '请求时单价快照 + 预计输入/输出/次数；这是预测，不是实际账单'}
            if native:
                prediction = {'kind': 'unknown', 'estimated_cost_cny': None, 'base_cost_cny': None,
                              'source': '原生账户额度；未取得可核对金额，不能等同于零费用'}
            # Estimates rank models and inform the user; usage-based caps are
            # checked at the gateway. A worst-case forecast is not spending.
            matches = [tag for tag in effective_model.get('preferred_tasks', [])
                       if any(term in tag for term in CATEGORIES[req['category']])]
            if mode == 'auto' and effective_model.get('preferred_tasks') and not matches and req['eligible_model_ids'] is None:
                raise ValueError('任务类别未匹配能力标签；需要主脑依据说明提供候选模型')
            reason = ('手动指定；' if mode == 'manual' else '满足复杂度、上下文与输出要求；')
            reason += ('执行 Agent：' + execution_engines.LABELS.get(agent, agent)
                       + '（' + AGENT_SOURCE_LABELS.get(agent_source, '全局默认') + '）；')
            if scope != model_scope.ALL:
                reason += '执行模型范围：' + model_scope.LABELS[scope] + '；'
            reason += ('匹配标签：' + '、'.join(matches) + '；') if matches else '主脑候选或未设置标签；'
            reason += (execution_engines.LABELS[agent] + ' 登录账户原生额度，费用未知' if native else
                       f"{rates['label'] if rates else '无单价'}，预计总成本 ¥{estimate:.4f}")
            if warnings:
                reason += '；' + warnings[0]
            if risk['verified_samples']:
                reason += (f"，独立验收样本 {risk['verified_samples']} 个、质量返工家族 {risk['quality_rework_families']} 个"
                           f"（置信 {risk['confidence']}）")
            elif risk['basis'] == 'unverified_legacy_default':
                reason += "，无独立验收样本；未知失败不用于放大价格"
            candidates.append({'model': effective_model, 'estimated_cost_cny': None if native else float(estimate),
                               'budget_cny': float(cap) if cap is not None else 0,
                               'reason': reason, 'retry_factor': retry_factor, 'matched_tags': matches,
                               'warnings': warnings, 'risk': risk, 'prediction': prediction,
                               'pricing': pricing_info(effective_model), 'engine': agent,
                               'agent_source': agent_source, 'connectivity': connectivity})
        except ValueError as error:
            if agent is None:
                try:
                    agent, agent_source = execution_engines.resolution(body, settings, model=model)
                    if parent_agent_source and agent_source == 'explicit':
                        agent_source = 'parent'
                except ValueError:
                    agent, agent_source = None, 'invalid'
            access_mode, access_mode_label = _peek_candidate_access(agent)
            excluded.append({'model_id': model['id'], 'model_name': model['name'], 'reason': str(error)})
            excluded_details.append({
                'model_id': model['id'],
                'model_name': model.get('name') or model['id'],
                'model': model.get('model') or '',
                'provider': model.get('provider') or '',
                'engine': agent,
                'agent_label': execution_engines.LABELS.get(agent, agent) if agent else '未解析',
                'agent_source': agent_source,
                'agent_source_label': AGENT_SOURCE_LABELS.get(agent_source, ''),
                'eligible': False,
                'selected': False,
                'status': 'excluded',
                'status_label': '已排除',
                'reason': str(error),
                'warnings': [],
                'estimated_cost_cny': None,
                'access_mode': access_mode,
                'access_mode_label': access_mode_label,
                'connectivity': connectivity,
            })

    if not candidates:
        if mode == 'manual' and not relevant_models:
            target_id = body.get('model_id')
            missing_reason = (f'手动指定的模型 {target_id} 不存在于已配置模型列表中；不会自动替换为其他模型'
                              if target_id else '未指定手动执行模型；不会自动替换为其他模型')
            excluded_details.append({
                'model_id': target_id or '',
                'model_name': str(target_id or '未指定模型'),
                'model': '',
                'provider': '',
                'engine': None,
                'agent_label': '未解析',
                'agent_source': None,
                'agent_source_label': '',
                'eligible': False,
                'selected': False,
                'status': 'excluded',
                'status_label': '已排除',
                'reason': missing_reason,
                'warnings': [],
                'estimated_cost_cny': None,
                'access_mode': None,
                'access_mode_label': '未解析',
                'connectivity': describe_connectivity({}, moment=moment),
            })
            message = '需要主脑重新拆分任务或人工调整：' + missing_reason
        elif not models:
            message = '需要主脑重新拆分任务或人工调整：当前尚未配置任何执行模型；请先添加并启用执行模型'
        else:
            detail = '；'.join(f"{row['model_name']}：{row['reason']}" for row in excluded) or '没有可用模型'
            message = '需要主脑重新拆分任务或人工调整：' + detail
        failed_conn = (excluded_details[0]['connectivity']
                       if len(excluded_details) == 1 else None)
        return {
            'ok': False, 'selected': False, 'error': message, 'no_candidate_reason': message,
            'mode': mode, 'model_id': None, 'model_name': '', 'model': '', 'provider': '',
            'engine': None, 'agent_source': None, 'agent_label': '', 'reason': message,
            'requirements': req, 'resolved': None, 'candidates': excluded_details, 'excluded': excluded,
            'alternatives': [], 'connectivity': failed_conn,
            'warnings': [], 'model_scope': scope_info,
            'read_only': True, 'model_called': False, 'task_dispatched': False,
        }

    candidates.sort(key=lambda row: (row['estimated_cost_cny'] is None, row['estimated_cost_cny'] or 0,
                                     is_paid(row['model']),
                                     {'economy': 0, 'balanced': 1, 'quality': 2}.get(row['model'].get('cost_preference'), 1),
                                     -len(row['matched_tags'])))
    selected = candidates[0]
    model = selected['model']
    observed = cost_observations(history, model['id'], req['category'])
    model_ceiling = model.get('max_output_tokens', 4096)
    goal = request_target if request_target is not None else est_output

    candidate_rows = []
    for index, row in enumerate(candidates):
        item = row['model']
        is_selected = index == 0
        access_mode, access_mode_label = _peek_candidate_access(row['engine'])
        row_reason = row['reason']
        if not is_selected:
            row_reason = f"符合当前条件（未排第一，当前规则优先选中 {model.get('name') or model['id']}）；" + row_reason
        candidate_rows.append({
            'model_id': item['id'],
            'model_name': item.get('name') or item['id'],
            'model': item.get('model') or '',
            'provider': item.get('provider') or '',
            'engine': row['engine'],
            'agent_label': execution_engines.LABELS.get(row['engine'], row['engine']),
            'agent_source': row['agent_source'],
            'agent_source_label': AGENT_SOURCE_LABELS.get(row['agent_source'], row['agent_source']),
            'eligible': True,
            'selected': is_selected,
            'status': 'selected' if is_selected else 'eligible',
            'status_label': '已选中' if is_selected else '可选（未排第一）',
            'reason': row_reason,
            'warnings': list(row['warnings']),
            'estimated_cost_cny': row['estimated_cost_cny'],
            'access_mode': access_mode,
            'access_mode_label': access_mode_label,
            'connectivity': row['connectivity'],
        })
    alternatives = [dict(row) for row in candidate_rows if row['eligible'] and not row['selected']]
    candidate_rows.extend(excluded_details)

    agent_label = execution_engines.LABELS.get(selected['engine'], selected['engine'])
    return {'ok': True, 'selected': True, 'read_only': True, 'model_called': False, 'task_dispatched': False,
            'mode': mode, 'model_id': model['id'], 'model_name': model.get('name') or model['id'],
            'model': model.get('model') or '', 'provider': model.get('provider') or '',
            'reason': selected['reason'], 'no_candidate_reason': '', 'requirements': req,
            'engine': selected['engine'], 'agent_source': selected['agent_source'],
            'agent_label': agent_label,
            'resolved': {
                'model_id': model['id'],
                'model_name': model.get('name') or model['id'],
                'model': model.get('model') or '',
                'provider': model.get('provider') or '',
                'engine': selected['engine'],
                'agent_label': agent_label,
                'agent_source': selected['agent_source'],
                'agent_source_label': AGENT_SOURCE_LABELS.get(selected['agent_source'], selected['agent_source']),
                'connectivity': selected['connectivity'],
            },
            'connectivity': selected['connectivity'],
            'alternatives': alternatives,
            'model_default_agent': model.get('default_agent', 'follow_global'),
            'global_agent': _global_agent(settings),
            'agent_preset': preset_runtime.selected_id(model),
            'routing_preset': model.get('routing_preset'),
            'estimated_cost_cny': selected['estimated_cost_cny'], 'budget_cny': selected['budget_cny'],
            'budget_enforced': settings.get('enforce_paid_budget', True),
            'candidates': candidate_rows, 'excluded': excluded,
            'rates': rates_for(model, moment), 'pricing_snapshot': datetime.now().astimezone().isoformat(),
            'model_scope': {**model_scope.describe(scope),
                            'candidate': model_scope.candidate_kind(is_paid(model)),
                            'candidate_paid': bool(is_paid(model)),
                            'selected_note': '本次已选中范围内的候选；未替换模型，也未回退到另一类'},
            'warnings': selected['warnings'],
            'failure_risk': selected['risk'],
            'single_request_output': {'task_target': request_target, 'model_ceiling': model_ceiling,
                                      'effective_target': min(goal, model_ceiling),
                                      'note': '模型最大输出是能力上限；任务单请求输出目标只约束本次请求，二者不同'},
            'cost': {'prediction': selected['prediction'], 'observed': observed, 'pricing': selected['pricing']}}


def choose(body, models, settings, history=(), daily_remaining=None, moment=None, daily_uncertain=False):
    result = evaluate(body, models, settings, history=history, daily_remaining=daily_remaining,
                      moment=moment, daily_uncertain=daily_uncertain)
    if not result.get('ok'):
        raise ValueError(result['error'])
    return result
