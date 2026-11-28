import fs from 'node:fs';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import { createRequire } from 'node:module';

const require = createRequire(import.meta.url);
const { commandTarget, source, toolTarget } = require('./antigravity-native-guard.cjs');
const job = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
const emit = data => process.stdout.write(JSON.stringify(data) + '\n');
const { createAcpRuntime, createAgentRegistry, createFileSessionStore } =
  await import(pathToFileURL(job.acpx).href);

let handle;
let nativeSession;
let policy;
let timer;
let denied = false;
let attempted = false;
let ended = false;
let allowedReads = 0;
let allowedWrites = 0;
let allowedCommands = 0;
let hasOutput = false;
const cancelled = () => fs.existsSync(job.cancel_file);
const guardEvents = () => {
  if (!policy || !fs.existsSync(policy.evidence)) return [];
  return fs.readFileSync(policy.evidence, 'utf8').trim().split('\n').filter(Boolean)
    .map(line => JSON.parse(line));
};

function verifyRecordProtection(event) {
  return event?.type === 'pre' && event.session === nativeSession
    && event.source === source && event.probe === 'ok' && event.scope === 'global'
    && event.root === policy.workspace && event.record_project === policy.record_project
    && event.revision === job.revision && event.kind === job.kind;
}

function guardSummary(events) {
  let open = false;
  let ordered = true;
  let completed = 0;
  for (const event of events) {
    ordered &&= event.session === nativeSession;
    if (event.type === 'pre') {
      ordered &&= !open && verifyRecordProtection(event);
      open = true;
    } else if (event.type === 'post') {
      ordered &&= open;
      open = false;
      completed += 1;
    } else {
      ordered &&= event.type === 'tool' && open;
    }
  }
  return { paired_invocations: ordered && !open && completed > 0, completed_invocations: completed };
}

function providerStatus(file) {
  if (!fs.existsSync(file)) return null;
  const descriptor = fs.openSync(file, 'r');
  try {
    const size = fs.fstatSync(descriptor).size;
    const buffer = Buffer.alloc(Math.min(size, 128 * 1024));
    fs.readSync(descriptor, buffer, 0, buffer.length, size - buffer.length);
    // CLI 1.5.17 can emit an apparent ACP end_turn alongside a failed HTTP
    // request. Use only the native logger's fixed location and status field.
    const status = /^E\d{4}\s+\S+\s+\d+\s+errorreport\.go:\d+\]\s+(?:agent executor error: )?generating and executing: transport error \([A-Za-z_]+, HTTP ([45]\d{2})\):/m;
    return Number(status.exec(buffer.toString('utf8'))?.[1]) || null;
  } finally {
    fs.closeSync(descriptor);
  }
}

const approved = new Set();
const approvedCommandCalls = new Set();
const permission = async request => {
  try {
    const tool = request.raw.toolCall;
    const input = typeof tool.rawInput === 'string' ? JSON.parse(tool.rawInput) : tool.rawInput;
    const command = (tool.name ?? tool.title) === 'run_command';
    const kind = command ? 'execute' : request.inferredKind;
    const locations = (tool.locations ?? []).map(item => item.path ?? null);
    const callId = tool.toolCallId;
    const commandCall = command && typeof callId === 'string' && callId && !approvedCommandCalls.has(callId)
      && locations.length === 0;
    const { target } = command
      ? (commandCall ? commandTarget(input, policy) : {})
      : toolTarget(input, policy, kind, locations);
    const evidence = guardEvents();
    const invocation = evidence.findLastIndex(item => item.type === 'pre' || item.type === 'post');
    const receipt = evidence.findIndex((item, index) => index > invocation && !approved.has(index)
      && item.session === nativeSession && item.type === 'tool' && item.decision === 'force_ask'
      && item.kind === kind && item.target === target && (!command || item.tool === 'run_command'));
    const allowedKind = kind === 'read' || (job.kind === 'edit' && (kind === 'edit' || commandCall));
    const allowed = request.sessionId === nativeSession && allowedKind
      && target && verifyRecordProtection(evidence[invocation]) && receipt >= 0;
    if (allowed) {
      approved.add(receipt);
      if (kind === 'read') allowedReads += 1;
      else if (command) {
        approvedCommandCalls.add(callId);
        allowedCommands += 1;
      }
      else allowedWrites += 1;
      emit({ type: 'permission', kind, allowed: true });
      return { outcome: 'allow_once' };
    }
  } catch {
    // An unrecognized tool payload or missing guard evidence fails closed.
  }
  denied = true;
  emit({ type: 'permission', allowed: false });
  return { outcome: 'reject_once' };
};
const argv = [job.executable, 'acp', '--disable-telemetry', '--sandbox', '--log-file', job.native_log,
  '--gemini-dir', job.profile, '--app-data-dir', 'antigravity-cli'];
const runtime = createAcpRuntime({
  cwd: job.cwd,
  agentRegistry: createAgentRegistry({ overrides: { antigravity: argv } }),
  sessionStore: createFileSessionStore({ stateDir: job.state_dir }),
  permissionMode: 'deny-all',
  nonInteractivePermissions: 'deny',
  mcpServers: [],
  fs: false,
  terminal: false,
  onPermissionRequest: permission,
  processLifecycle: {
    onSpawned: child => emit({ type: 'process', pid: child.pid }),
    onExit: child => emit({ type: 'process_exit', pid: child.pid }),
  },
  ...(job.timeout > 0 ? { timeoutMs: job.timeout * 1000 } : {}),
});

const KNOWN_REASONS = new Set([
  'native_session_missing',
  'model_unavailable',
  'model_mismatch',
  'thought_level_unsupported',
  'thought_level_unavailable',
  'thought_level_unverified',
  'thought_level_mismatch',
]);

function extractConfigOptions(payload) {
  if (Array.isArray(payload)) return payload;
  if (!payload || typeof payload !== 'object') return null;
  for (const candidate of [
    payload.configOptions,
    payload.response?.configOptions,
    payload.result?.configOptions,
    payload.raw?.configOptions,
    payload.session?.configOptions,
  ]) {
    if (Array.isArray(candidate)) return candidate;
  }
  return null;
}

function findConfigOption(configOptions, key) {
  if (!Array.isArray(configOptions)) return null;
  return configOptions.find(opt => opt && typeof opt === 'object'
    && (opt.id === key || opt.category === key)) ?? null;
}

function flattenSelectOptions(options) {
  if (!Array.isArray(options)) return [];
  const out = [];
  const seen = new Set();
  const push = (value, name, description) => {
    if (typeof value !== 'string' || !value || value === 'default' || seen.has(value)) return;
    seen.add(value);
    out.push({
      value,
      name: typeof name === 'string' && name ? name : value,
      ...(typeof description === 'string' && description ? { description } : {}),
    });
  };
  for (const item of options) {
    if (!item) continue;
    if (typeof item === 'string') {
      push(item, item);
    } else if (typeof item === 'object') {
      if (Array.isArray(item.options)) {
        for (const sub of item.options) {
          if (typeof sub === 'string') push(sub, sub);
          else if (sub && typeof sub === 'object') push(sub.value, sub.name, sub.description);
        }
      } else {
        push(item.value, item.name, item.description);
      }
    }
  }
  return out;
}

function parseThoughtOption(configOptions) {
  if (!Array.isArray(configOptions)) {
    return { known: false, configurable: false, id: 'thought_level', options: [], currentValue: null };
  }
  const opt = findConfigOption(configOptions, 'thought_level');
  if (!opt) {
    return { known: true, configurable: false, id: 'thought_level', options: [], currentValue: null };
  }
  const options = flattenSelectOptions(opt.options);
  const currentValue = typeof opt.currentValue === 'string' && opt.currentValue ? opt.currentValue : null;
  return {
    known: true,
    configurable: options.length > 0,
    id: typeof opt.id === 'string' && opt.id ? opt.id : 'thought_level',
    options,
    currentValue,
  };
}

function parseModelValue(configOptions) {
  const opt = findConfigOption(configOptions, 'model');
  return (opt && typeof opt.currentValue === 'string' && opt.currentValue) ? opt.currentValue : null;
}

try {
  if (job.action === 'finalize') {
    const original = await runtime.findSession({ sessionKey: job.session_key, agent: 'antigravity', cwd: job.cwd });
    const sessionId = original?.agentSessionId ?? original?.backendSessionId;
    if (!original || original.acpxRecordId !== job.session_key ||
        typeof sessionId !== 'string' || sessionId !== job.expected_session_id ||
        original.cwd !== job.cwd) throw new Error('recovery_identity_mismatch');
    // A detached runtime has no retained owner. Require a backend close,
    // since the default local release would only update the file store.
    await runtime.close({ handle: original, reason: '工作台关闭中断任务的原会话', discardPersistentState: true });
    emit({ type: 'finalize', session_key: job.session_key, session_id: sessionId, state: 'closed' });
  } else if (!cancelled()) {
    handle = await runtime.ensureSession({ sessionKey: job.session_key, agent: 'antigravity', mode: 'persistent', cwd: job.cwd });
    const status = await runtime.getStatus({ handle });
    nativeSession = handle.agentSessionId ?? handle.backendSessionId;
    if (typeof nativeSession !== 'string' || !nativeSession) throw new Error('native_session_missing');
    if (job.action === 'catalog') {
      const available = status.models?.availableModels ?? [];
      const initialModelId = status.models?.currentModelId ?? null;
      const initialOptions = extractConfigOptions(status);
      const enriched = [];
      for (const item of available) {
        if (cancelled()) break;
        let modelOptions = (initialModelId && item.modelId === initialModelId && initialOptions)
          ? initialOptions
          : null;
        let probeFailed = false;
        if (!modelOptions && typeof runtime.setConfigOption === 'function') {
          try {
            const receipt = await runtime.setConfigOption({ handle, key: 'model', value: item.modelId });
            const candidate = extractConfigOptions(receipt);
            if (candidate) {
              const returnedModel = parseModelValue(candidate);
              if (returnedModel === null || returnedModel === item.modelId) {
                modelOptions = candidate;
              } else {
                probeFailed = true;
              }
            }
          } catch (error) {
            if (error?.code === -32000 && /authenticat/i.test(String(error?.message))) throw error;
            probeFailed = true;
          }
        }
        const parsed = (!probeFailed && modelOptions) ? parseThoughtOption(modelOptions) : null;
        const thought = parsed && parsed.known
          ? {
              status: parsed.configurable ? 'supported' : 'unconfigurable',
              config_id: parsed.id || 'thought_level',
              configurable: parsed.configurable,
              default_value: parsed.currentValue,
              options: parsed.options,
              levels: parsed.options.map(opt => opt.value),
            }
          : {
              status: 'unknown',
              config_id: 'thought_level',
              configurable: false,
              default_value: null,
              options: [],
              levels: [],
            };
        enriched.push({ ...item, thought_level: thought });
      }
      if (!cancelled()) emit({ type: 'catalog', models: enriched });
    } else if (!cancelled()) {
      if (!status.models?.availableModelIds.includes(job.model)) throw new Error('model_unavailable');
      const requestedThought = (typeof job.thought_level === 'string' && job.thought_level && job.thought_level !== 'default')
        ? job.thought_level
        : 'default';
      let configOptions = extractConfigOptions(status);
      let modelReceiptSource = configOptions ? 'acp_status' : null;
      if (typeof runtime.setConfigOption === 'function') {
        if (status.models.currentModelId !== job.model || !configOptions) {
          try {
            const modelReceipt = await runtime.setConfigOption({ handle, key: 'model', value: job.model });
            const nextOptions = extractConfigOptions(modelReceipt);
            if (nextOptions) {
              configOptions = nextOptions;
              modelReceiptSource = 'acp_config_options';
            }
          } catch (error) {
            if (requestedThought !== 'default' || status.models.currentModelId !== job.model
                || (error?.code === -32000 && /authenticat/i.test(String(error?.message)))) {
              throw error;
            }
          }
        }
      } else if (status.models.currentModelId !== job.model) {
        await runtime.setModel({ handle, model: job.model });
      }
      const afterModelStatus = await runtime.getStatus({ handle });
      if (afterModelStatus?.models?.currentModelId !== job.model) throw new Error('model_mismatch');
      const configModelId = parseModelValue(configOptions);
      if (configModelId !== null && configModelId !== job.model) throw new Error('model_mismatch');

      const initialThought = parseThoughtOption(configOptions);
      let thoughtReceipt = {
        requested: requestedThought,
        applied: initialThought.known ? initialThought.currentValue : null,
        verified: requestedThought === 'default' && Boolean(initialThought.known && initialThought.currentValue),
        model: configModelId || job.model,
        source: (initialThought.known && initialThought.currentValue) ? (modelReceiptSource || 'acp_config_options') : 'unknown',
        available_levels: initialThought.known ? initialThought.options.map(opt => opt.value) : [],
      };

      if (requestedThought !== 'default' && !cancelled()) {
        if (typeof runtime.setConfigOption !== 'function') {
          emit({ type: 'thought_level', ...thoughtReceipt, verified: false });
          throw new Error('thought_level_unsupported');
        }
        if (initialThought.known && (!initialThought.configurable || !thoughtReceipt.available_levels.includes(requestedThought))) {
          emit({ type: 'thought_level', ...thoughtReceipt, verified: false });
          throw new Error('thought_level_unavailable');
        }
        const configId = initialThought.id || 'thought_level';
        const setReceipt = await runtime.setConfigOption({ handle, key: configId, value: requestedThought });
        const receiptOptions = extractConfigOptions(setReceipt);
        if (!receiptOptions) {
          emit({ type: 'thought_level', ...thoughtReceipt, applied: null, verified: false, source: 'acp_set_config_option' });
          throw new Error('thought_level_unverified');
        }
        const verifiedModel = parseModelValue(receiptOptions);
        const verifiedThought = parseThoughtOption(receiptOptions);
        const verifiedLevels = verifiedThought.known ? verifiedThought.options.map(opt => opt.value) : [];
        if (verifiedModel !== null && verifiedModel !== job.model) {
          emit({
            type: 'thought_level',
            requested: requestedThought,
            applied: verifiedThought.currentValue,
            verified: false,
            model: verifiedModel,
            source: 'acp_set_config_option',
            available_levels: verifiedLevels,
          });
          throw new Error('model_mismatch');
        }
        if (!verifiedThought.known || !verifiedThought.configurable
            || !verifiedLevels.includes(requestedThought)
            || verifiedThought.currentValue !== requestedThought) {
          emit({
            type: 'thought_level',
            requested: requestedThought,
            applied: verifiedThought.currentValue,
            verified: false,
            model: verifiedModel || job.model,
            source: 'acp_set_config_option',
            available_levels: verifiedLevels,
          });
          throw new Error('thought_level_mismatch');
        }
        const postThoughtStatus = await runtime.getStatus({ handle });
        if (postThoughtStatus?.models?.currentModelId !== job.model) {
          emit({
            type: 'thought_level',
            requested: requestedThought,
            applied: verifiedThought.currentValue,
            verified: false,
            model: postThoughtStatus?.models?.currentModelId || job.model,
            source: 'acp_set_config_option',
            available_levels: verifiedLevels,
          });
          throw new Error('model_mismatch');
        }
        thoughtReceipt = {
          requested: requestedThought,
          applied: verifiedThought.currentValue,
          verified: true,
          model: verifiedModel || job.model,
          source: 'acp_set_config_option',
          available_levels: verifiedLevels,
        };
      }
      if (!cancelled()) {
      policy = {
        workspace: job.cwd,
        files: job.files,
        kind: job.kind,
        record_project: job.record_project,
        readonly: job.readonly,
        writable: job.writable,
        deny_paths: job.deny_paths,
        session: nativeSession,
        revision: job.revision,
        evidence: job.guard_evidence,
      };
      fs.writeFileSync(path.join(job.profile, 'config', 'modeldesk-policy.json'), JSON.stringify(policy), { flag: 'wx' });
      emit({ type: 'session', id: nativeSession });
      emit({ type: 'thought_level', ...thoughtReceipt });
      if (!cancelled()) {
        const text = fs.readFileSync(job.prompt_file, 'utf8');
        fs.writeFileSync(job.attempt_file, nativeSession + '\n', { flag: 'wx' });
        attempted = true;
        emit({ type: 'prompt_attempted' });
        const turn = runtime.startTurn({ handle, text, mode: 'prompt', requestId: job.session_key, onPermissionRequest: permission });
        void turn.promptStarted.then(() => emit({ type: 'prompt_sent' }), () => {});
        let cancelDelivery;
        timer = setInterval(() => {
          if (!cancelDelivery && cancelled()) {
            emit({ type: 'cancel_requested', session_id: nativeSession });
            cancelDelivery = turn.cancel({ reason: '工作台收到取消' }).then(
              () => emit({ type: 'cancel_dispatched' }), () => emit({ type: 'cancel_unconfirmed' }));
          }
        }, 200);
        for await (const event of turn.events) {
          if (event.type === 'text_delta' && event.stream !== 'thought' && typeof event.text === 'string') {
            hasOutput ||= Boolean(event.text.trim());
            emit({ type: 'output', text: event.text });
          }
          if (event.type === 'tool_call') emit({ type: 'tool', status: event.status ?? null });
        }
        const result = await turn.result;
        clearInterval(timer);
        await cancelDelivery;
        ended = result.status === 'completed' || result.status === 'cancelled';
        const evidence = guardEvents();
        const proof = guardSummary(evidence);
        const deniedTools = evidence.filter(event => event.type === 'tool' && event.decision === 'deny');
        denied ||= deniedTools.length > 0;
        const http = providerStatus(job.native_log);
        const guarded = proof.paired_invocations;
        const recordProof = evidence.find(verifyRecordProtection);
        emit({ type: 'protection', ...proof,
          ...(recordProof ? { source, scope: 'global', session_id: nativeSession, revision: job.revision } : {}),
          approved_reads: allowedReads, approved_writes: allowedWrites, allowed_commands: allowedCommands,
          denied_tools: [...new Set(deniedTools.map(event => event.tool).filter(Boolean))],
          denials: deniedTools.map(({ tool, reason }) => ({ tool, reason })) });
        if (result.status === 'completed' && result.stopReason === 'end_turn' && !cancelled() &&
            guarded && hasOutput && !denied && !http) {
          emit({ type: 'result', status: 'completed', reads: allowedReads, outcome_unknown: false });
        } else if (result.status === 'cancelled' || cancelled()) {
          // acpx can synthesize a cancelled stop reason after local abort.
          emit({ type: 'result', status: 'cancelled', outcome_unknown: true });
        } else {
          emit({ type: 'result', status: 'failed', outcome_unknown: !ended || !guarded,
            reason: denied ? 'tool_denied' : http ? 'provider_error' : 'turn_unverified', ...(http ? { http } : {}) });
          process.exitCode = 1;
        }
      }
      }
    }
  }
  if (job.action !== 'finalize' && !attempted && cancelled()) {
    emit({ type: 'result', status: 'cancelled', outcome_unknown: false });
  }
} catch (error) {
  const authorizationNeeded = error?.code === -32000 && /authenticat/i.test(String(error?.message));
  const reason = KNOWN_REASONS.has(error?.message) ? error.message : null;
  emit({ type: 'error', code: authorizationNeeded ? 'agy_auth_required' : 'agy_runtime_error',
    ...(reason ? { reason } : {}), outcome_unknown: attempted && !ended });
  process.exitCode = 1;
} finally {
  clearInterval(timer);
  let closed = true;
  try {
    if (handle) await runtime.close({ handle, reason: '工作台关闭当前专用会话' });
  } catch {
    closed = false;
  }
  try {
    await runtime.shutdown();
  } catch {
    closed = false;
  }
  if (closed) {
    emit({ type: 'cleanup', state: handle ? 'closed' : 'not_created' });
  } else {
    emit({ type: 'cleanup', state: 'unknown' });
    process.exitCode = 1;
  }
}
