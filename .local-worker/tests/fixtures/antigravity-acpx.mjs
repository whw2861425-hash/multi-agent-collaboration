import fs from 'node:fs';
import path from 'node:path';
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';

const require = createRequire(import.meta.url);
const job = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
const session = 'fixture-session';
export const createAgentRegistry = options => options;
export const createFileSessionStore = options => options;
export function createAcpRuntime(options) {
  assert.equal(options.permissionMode, 'deny-all');
  assert.equal(options.fs, false);
  assert.equal(options.terminal, false);
  const argv = options.agentRegistry.overrides.antigravity;
  assert.equal(argv[argv.indexOf('--gemini-dir') + 1], job.profile);
  assert(argv.includes('--sandbox'));
  const settings = JSON.parse(fs.readFileSync(path.join(job.profile, 'antigravity-cli/settings.json'), 'utf8'));
  assert.equal(settings.toolPermission, 'strict');
  assert.equal(settings.useG1Credits, false);
  assert.equal(settings.permissions.deny.includes('write_file(*)'), job.kind === 'chat');
  assert.equal(settings.permissions.deny.includes('command(*)'), job.kind === 'chat');
  assert.equal(settings.allowNonWorkspaceAccess, false);
  assert.equal(settings.enableTerminalSandbox, true);
  for (const name of ['mcp', 'read_url', 'execute_url', 'unsandboxed']) {
    assert(settings.permissions.deny.includes(name + '(*)'));
  }
  const fixtureModels = Array.isArray(job.fixture_models) && job.fixture_models.length
    ? job.fixture_models
    : [{ modelId: 'fixture-model', name: 'Fixture model', defaultThought: 'high', levels: ['low', 'medium', 'high', 'xhigh'] }];
  let currentModelId = fixtureModels[0].modelId;
  let currentThoughtLevel = fixtureModels[0].defaultThought ?? null;
  const findModel = id => fixtureModels.find(item => item.modelId === id) ?? null;
  const buildConfigOptions = (modelId, thoughtValue) => {
    const row = findModel(modelId);
    const options = [{
      id: 'model',
      category: 'model',
      name: 'Model',
      type: 'select',
      currentValue: modelId,
      options: fixtureModels.map(item => ({ value: item.modelId, name: item.name })),
    }];
    if (row && Array.isArray(row.levels) && job.scenario !== 'no_thought_option') {
      options.push({
        id: 'thought_level',
        category: 'thought_level',
        name: 'Thought Level',
        type: 'select',
        currentValue: thoughtValue,
        options: row.levels.map(level => ({ value: level, name: level.toUpperCase() })),
      });
    }
    return options;
  };
  return {
    ensureSession: async () => {
      assert.notEqual(job.action, 'finalize');
      return { backendSessionId: session };
    },
    findSession: async ({ sessionKey, agent }) => {
      assert.equal(job.action, 'finalize');
      assert.equal(sessionKey, job.session_key);
      assert.equal(agent, 'antigravity');
      return { acpxRecordId: job.session_key, backendSessionId: session, cwd: job.cwd };
    },
    getStatus: async () => ({
      models: {
        currentModelId,
        availableModelIds: fixtureModels.map(item => item.modelId),
        availableModels: fixtureModels.map(({ modelId, name }) => ({ modelId, name })),
      },
      ...(job.scenario === 'status_config_options'
        ? { configOptions: buildConfigOptions(currentModelId, currentThoughtLevel) }
        : {}),
    }),
    setModel: async ({ model }) => {
      const target = findModel(model);
      if (!target) throw new Error('unknown model');
      currentModelId = target.modelId;
      currentThoughtLevel = target.defaultThought ?? null;
    },
    ...(job.scenario === 'no_set_config_option' ? {} : {
      setConfigOption: async ({ handle, key, value }) => {
        assert.equal(handle.backendSessionId, session);
        if (key === 'model') {
          const target = findModel(value);
          if (!target) throw new Error('unknown model');
          if (job.scenario === 'model_set_fail_one' && value === job.fail_model) {
            throw new Error('model probe failed');
          }
          if (job.scenario === 'no_config_options') return {};
          if (job.scenario === 'model_set_mismatch') {
            return { configOptions: buildConfigOptions(currentModelId, currentThoughtLevel) };
          }
          currentModelId = target.modelId;
          currentThoughtLevel = target.defaultThought ?? null;
          if (target.noConfigOptions) return {};
          if (target.noThoughtOption) {
            return {
              configOptions: [{
                id: 'model',
                category: 'model',
                name: 'Model',
                type: 'select',
                currentValue: currentModelId,
                options: fixtureModels.map(item => ({ value: item.modelId, name: item.name })),
              }],
            };
          }
          return { configOptions: buildConfigOptions(currentModelId, currentThoughtLevel) };
        }
        if (key === 'thought_level') {
          if (job.scenario === 'thought_set_unverified') return {};
          if (job.scenario === 'thought_set_model_drift') {
            return { configOptions: buildConfigOptions('drifted-model', value) };
          }
          if (job.scenario === 'thought_set_mismatch') {
            return { configOptions: buildConfigOptions(currentModelId, currentThoughtLevel) };
          }
          const row = findModel(currentModelId);
          if (!row || !Array.isArray(row.levels) || !row.levels.includes(value)) {
            throw new Error('unsupported thought level');
          }
          currentThoughtLevel = value;
          return { configOptions: buildConfigOptions(currentModelId, currentThoughtLevel) };
        }
        throw new Error('unexpected config key: ' + key);
      },
    }),
    close: async ({ handle, discardPersistentState }) => {
      if (job.action === 'finalize') {
        assert.equal(handle.backendSessionId, session);
        assert.equal(discardPersistentState, true);
        if (job.scenario === 'close_failed') throw new Error('fixture backend close refused');
      }
    },
    shutdown: async () => {},
    startTurn({ onPermissionRequest }) {
      const agents = path.join(job.profile, 'config');
      const { evaluate, toolTarget } = require(path.join(agents, 'antigravity-native-guard.cjs'));
      const policy = JSON.parse(fs.readFileSync(path.join(agents, 'modeldesk-policy.json'), 'utf8'));
      const nativeEvent = { conversationId: session, workspacePaths: [job.cwd] };
      const check = (name, args, expected, event = nativeEvent) => {
        assert.equal(evaluate({ ...event, toolCall: { name, args } }, policy, 'tool').decision, expected);
      };
      const commandArgs = { CommandLine: 'git status --short', Cwd: job.cwd };
      let finish;
      const result = new Promise(resolve => { finish = resolve; });
      const events = async function* () {
        if (job.scenario === 'cancel') {
          fs.closeSync(fs.openSync(job.cancel_file, 'w'));
          await result;
          return;
        }
        if (job.scenario !== 'missing_guard') {
          evaluate(nativeEvent, policy, 'pre');
          const target = job.kind === 'edit' ? path.join(job.cwd, 'changed.txt') : job.files[0];
          if (job.scenario === 'guard_matrix') {
            const record = path.join(job.cwd, '.model-desk', 'record.txt');
            const git = path.join(job.cwd, '.git');
            const outside = path.join(path.dirname(job.cwd), 'outside.txt');
            const readonly = path.join(job.cwd, 'fixture.txt');
            const scoped = { ...policy, writable: ['changed.txt', 'fixture.txt'], readonly: ['fixture.txt'] };
            assert(toolTarget({ Path: target }, scoped, 'edit').target);
            assert(toolTarget({ Path: readonly }, scoped, 'read').target);
            for (const [file, reason] of [[record, 'record_path'], [git, 'protected_path'],
              [outside, 'outside_workspace'], [readonly, 'write_scope'], ['relative.txt', 'path']]) {
              assert.equal(toolTarget({ Path: file }, scoped, 'edit').reason, reason);
            }
            assert.equal(toolTarget({ Path: target }, { ...scoped, record_project: job.cwd }, 'edit').reason,
              'original_project');
            assert.equal(toolTarget({ Path: target }, { ...scoped, writable: [] }, 'edit').reason, 'write_scope');
            const link = path.join(job.cwd, 'hard-link.txt');
            fs.linkSync(readonly, link);
            assert.equal(toolTarget({ Path: link }, policy, 'edit').reason, 'path_type');
            for (const name of ['mcp_tool', 'read_url', 'unsandboxed']) {
              check(name, { Path: target }, 'deny');
            }
            for (const command of ['git status; git log', 'node --check "' + outside + '"',
              'git status -- .model-desk', 'git status -- .git', 'npm test', 'git diff --output=fixture.txt']) {
              check('run_command', { ...commandArgs, CommandLine: command }, 'deny');
            }
            check('run_command', { Path: target }, 'deny');
            check('update_steps', { CommandLine: 'git status' }, 'deny');
          }
          if (job.scenario === 'command_success' || job.scenario === 'command_receipts') {
            check('update_steps', { Steps: [{ Title: 'Validate patch', Status: 'in_progress' }] }, 'allow');
            check('run_command', commandArgs, 'force_ask');
            // The ACP callback must recognize the native name even when ACP infers a generic kind.
            const request = { sessionId: session, inferredKind: 'other', raw: { toolCall: {
              title: 'run_command', toolCallId: 'command-1', rawInput: JSON.stringify(commandArgs),
            } } };
            const changeTool = fields => ({ ...request, raw: { toolCall: { ...request.raw.toolCall, ...fields } } });
            if (job.scenario === 'command_receipts') {
              const subdir = path.join(job.cwd, 'subdir');
              fs.mkdirSync(subdir);
              for (const denied of [
                { ...request, sessionId: 'other-session' },
                changeTool({ title: 'other_command', kind: 'execute' }),
                changeTool({ rawInput: { ...commandArgs, CommandLine: 'git log' } }),
                changeTool({ rawInput: { ...commandArgs, Cwd: subdir } }),
                changeTool({ rawInput: { ...commandArgs, Unknown: true } }),
              ]) {
                assert.equal((await onPermissionRequest(denied)).outcome, 'reject_once');
              }
            }
            assert.equal((await onPermissionRequest(request)).outcome, 'allow_once');
            if (job.scenario === 'command_receipts') {
              assert.equal((await onPermissionRequest(changeTool({ toolCallId: 'command-2' }))).outcome, 'reject_once');
              check('run_command', commandArgs, 'force_ask');
              assert.equal((await onPermissionRequest(request)).outcome, 'reject_once');
              assert.equal((await onPermissionRequest(changeTool({ toolCallId: 'command-2' }))).outcome, 'allow_once');
            }
          }
          if (job.scenario === 'command_chat') {
            check('run_command', commandArgs, 'deny');
            check('update_steps', { Steps: [] }, 'allow');
          }
          const input = { ...nativeEvent, toolCall: {
            name: job.kind === 'edit' ? 'write_file' : 'read_file', args: { Path: target },
          } };
          assert.equal(evaluate(input, policy, 'tool').decision, 'force_ask');
          const request = {
            sessionId: session,
            inferredKind: job.kind === 'edit' ? 'edit' : 'read',
            raw: { toolCall: { rawInput: { Path: target } } },
          };
          if (job.scenario === 'wrong_session') {
            const denied = await onPermissionRequest({ ...request, sessionId: 'other-session' });
            assert.equal(denied.outcome, 'reject_once');
          }
          const permission = await onPermissionRequest(request);
          assert.equal(permission.outcome, 'allow_once');
          if (job.kind === 'edit') fs.writeFileSync(target, 'fixture edit');
          if (job.scenario === 'guarded') {
            const denied = await onPermissionRequest({ ...request, inferredKind: 'execute' });
            assert.equal(denied.outcome, 'reject_once');
          }
          if (job.scenario === 'replay') {
            assert.equal((await onPermissionRequest(request)).outcome, 'reject_once');
          }
          if (job.scenario === 'record_denied') {
            const toolCall = { name: 'write_file', args: { Path: path.join(job.cwd, '.model-desk', 'record.txt') } };
            assert.equal(evaluate({ ...nativeEvent, toolCall }, policy, 'tool').decision, 'deny');
          }
          evaluate(nativeEvent, policy, 'post');
          if (job.scenario === 'partial_guard') evaluate(nativeEvent, policy, 'pre');
        }
        if (job.scenario === 'provider_error') {
          fs.writeFileSync(job.native_log, 'E1126 11:24:09.970653 513 errorreport.go:282] '
            + 'agent executor error: generating and executing: transport error (PermissionDenied, HTTP 403): fixture\n');
        }
        yield { type: 'text_delta', text: 'fixture output' };
        finish({ status: 'completed', stopReason: 'end_turn' });
      };
      return { events: events(), result, promptStarted: Promise.resolve(), cancel: async () => finish({ status: 'cancelled' }) };
    },
  };
}
