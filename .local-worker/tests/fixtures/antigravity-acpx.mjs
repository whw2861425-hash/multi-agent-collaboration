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
  const settings = JSON.parse(fs.readFileSync(path.join(job.profile, 'antigravity-cli/settings.json'), 'utf8'));
  assert.equal(settings.toolPermission, 'strict');
  assert.equal(settings.useG1Credits, false);
  assert.equal(settings.permissions.deny.includes('write_file(*)'), job.kind === 'chat');
  assert(settings.permissions.deny.includes('command(*)'));
  return {
    ensureSession: async () => ({ backendSessionId: session }),
    getStatus: async () => ({
      models: { currentModelId: 'fixture-model', availableModelIds: ['fixture-model'],
        availableModels: [{ modelId: 'fixture-model', name: 'Fixture model' }] },
    }),
    close: async () => {},
    shutdown: async () => {},
    startTurn({ onPermissionRequest }) {
      const agents = path.join(job.profile, 'config');
      const { evaluate, toolTarget } = require(path.join(agents, 'antigravity-native-guard.cjs'));
      const policy = JSON.parse(fs.readFileSync(path.join(agents, 'modeldesk-policy.json'), 'utf8'));
      const nativeEvent = { conversationId: session, workspacePaths: [job.cwd] };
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
            for (const name of ['run_command', 'mcp_tool', 'read_url', 'unsandboxed']) {
              const toolCall = { name, args: { Path: target } };
              assert.equal(evaluate({ ...nativeEvent, toolCall }, policy, 'tool').decision, 'deny');
            }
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
