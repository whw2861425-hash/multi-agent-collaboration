'use strict';

const assert = require('node:assert/strict');
const { spawnSync } = require('node:child_process');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { test } = require('node:test');

const runtime = path.resolve(__dirname, '../agent-runtime');
const guard = path.join(runtime, 'antigravity-native-guard.cjs');
const { commandTarget, evaluate, revision } = require(guard);

function setup(t) {
  const root = fs.realpathSync.native(fs.mkdtempSync(path.join(os.tmpdir(), 'agy-command-')));
  t.after(() => fs.rmSync(root, { force: true, recursive: true }));
  const workspace = path.join(root, 'workspace');
  const original = path.join(root, 'original');
  fs.mkdirSync(workspace);
  fs.mkdirSync(original);
  for (const file of ['fixture.txt', 'test file.js', 'test_demo.py']) {
    fs.writeFileSync(path.join(workspace, file), '');
  }
  fs.writeFileSync(path.join(original, 'outside.js'), '');
  return {
    workspace, original, root, policy: {
      workspace, kind: 'edit', record_project: original, session: 'fixture-session',
      revision: revision(guard), evidence: path.join(root, 'guard.jsonl'),
    },
  };
}

test('direct command grammar permits tests and read-only Git operations', t => {
  const { workspace, policy } = setup(t);
  for (const command of [
    'node --check "test file.js"', 'node --test', 'node --test "test file.js"',
    'node --check "' + path.join(workspace, 'test file.js') + '"',
    'python -m unittest -v tests.test_demo', 'py -m unittest discover -s . -p "test_*.py"',
    'python -m pytest -q test_demo.py::test_demo', 'py -m pytest . -k "demo and smoke"',
    'git status --short', 'git diff --stat -- fixture.txt', 'git log -1 --oneline',
    'git show HEAD~1', 'git rev-parse --show-toplevel', 'git ls-files -- fixture.txt',
  ]) {
    assert.match(commandTarget({ CommandLine: command, Cwd: workspace }, policy).target, /^command:[a-f0-9]{64}$/,
      command);
  }
});

test('command guard rejects shell forms, unsupported options and protected targets', t => {
  const { workspace, original, policy } = setup(t);
  const check = (command, extra = {}) => commandTarget({ CommandLine: command, Cwd: workspace, ...extra }, policy);
  for (const command of [
    'git status; git log', 'git status | git log', 'git status & git log', 'git status > fixture.txt',
    'git status < fixture.txt', 'git status ' + String.fromCharCode(96), 'git $(status)', 'git ${SHELL}',
    'git %VAR%', 'git status\n', 'git status\n git log', 'git status "fixture.txt',
    'git "status"fixture.txt', 'git status ^',
  ]) assert.equal(check(command).reason, 'command_shell', command);
  for (const command of [
    'git status -- .git', 'git status -- .model-desk', 'git ls-files -- .env',
    'node --test ../workspace/test_demo.py', 'node --test //server/share/file.js',
    'node --check "' + path.join(original, 'outside.js') + '"',
  ]) assert.equal(check(command).reason, 'command_path', command);
  for (const command of [
    'git add fixture.txt', 'git -c alias.status=log status', 'git diff --no-index fixture.txt fixture.txt',
    'git diff --output=fixture.txt', 'git log --ext-diff', 'git rev-parse --git-path',
    'npm test', 'pip install pytest', 'npx pytest', 'powershell dir', 'cmd dir', 'node -e foo',
    'python -m pytest -p plugin', 'py -m pytest --junitxml=fixture.txt',
  ]) assert.equal(check(command).reason, 'command_not_allowed', command);
  assert.equal(check('git status', { Cwd: original }).reason, 'command_path');
  assert.equal(check('git status', { Cwd: '.' }).reason, 'command_path');
  assert.equal(check('git status', { Unknown: true }).reason, 'command');
  assert.equal(check('git status', { Cwd: null }).reason, 'command');
});

test('hook records progress and a command receipt only for the bound session', t => {
  const { workspace, policy } = setup(t);
  const hook = (name, args, conversationId = policy.session) => evaluate({
    conversationId, workspacePaths: [workspace], toolCall: { name, args },
  }, policy, 'tool');
  const command = { CommandLine: 'git status', Cwd: workspace };
  assert.equal(hook('run_command', command, 'another-session').decision, 'deny');
  assert.equal(hook('unknown_tool', command).decision, 'deny');
  assert.equal(hook('update_steps', { Steps: [{ Title: 'Finish', Status: 'done' }] }).decision, 'allow');
  assert.equal(hook('update_steps', { Path: workspace }).decision, 'deny');
  assert.equal(hook('run_command', command).decision, 'force_ask');
  const events = fs.readFileSync(policy.evidence, 'utf8').trim().split('\n').map(JSON.parse);
  assert.deepEqual(events.map(event => [event.tool, event.decision]), [
    ['unknown_tool', 'deny'], ['update_steps', 'allow'], ['update_steps', 'deny'], ['run_command', 'force_ask'],
  ]);
  assert.equal(events.at(-1).target, commandTarget(command, policy).target);
  assert.equal(events.at(-1).kind, 'execute');
});

test('ACP consumes only matching command receipts and blocks replay', async t => {
  for (const [scenario, kind, allowed, code] of [
    ['command_success', 'edit', 1, 0], ['command_receipts', 'edit', 2, 1], ['command_chat', 'chat', 0, 1],
    ['guard_matrix', 'edit', 0, 1],
  ]) {
    await t.test(scenario, t => {
      const { workspace, root, policy } = setup(t);
      const profile = path.join(root, 'profile');
      const config = path.join(profile, 'config');
      const nativeConfig = path.join(profile, 'antigravity-cli');
      fs.mkdirSync(config, { recursive: true });
      fs.mkdirSync(nativeConfig);
      fs.copyFileSync(guard, path.join(config, path.basename(guard)));
      const deny = ['mcp(*)', 'read_url(*)', 'execute_url(*)', 'unsandboxed(*)'];
      if (kind === 'chat') deny.push('command(*)', 'write_file(*)');
      fs.writeFileSync(path.join(nativeConfig, 'settings.json'), JSON.stringify({
        toolPermission: 'strict', useG1Credits: false, allowNonWorkspaceAccess: false,
        enableTerminalSandbox: true, permissions: { deny },
      }));
      const jobPath = path.join(root, 'job.json');
      const prompt = path.join(root, 'prompt.txt');
      fs.writeFileSync(prompt, 'Fixture only');
      const fixture = path.join(workspace, 'fixture.txt');
      fs.writeFileSync(jobPath, JSON.stringify({
        acpx: path.join(__dirname, 'fixtures/antigravity-acpx.mjs'),
        action: 'task', scenario, kind, cwd: workspace, profile, revision: policy.revision,
        files: [process.platform === 'win32' ? fixture.toLowerCase() : fixture],
        executable: 'agy.exe', model: 'fixture-model', cancel_file: path.join(root, 'cancel.flag'),
        attempt_file: path.join(root, 'attempt.flag'), prompt_file: prompt,
        guard_evidence: policy.evidence, native_log: path.join(root, 'native.log'),
      }));
      const run = spawnSync(process.execPath, [path.join(runtime, 'run-antigravity.mjs'), jobPath], {
        encoding: 'utf8', timeout: 10000,
      });
      assert.ifError(run.error);
      assert.equal(run.stderr, '');
      const events = run.stdout.trim().split('\n').map(JSON.parse);
      assert.equal(run.status, code, run.stdout);
      const proof = events.find(event => event.type === 'protection');
      assert.equal(proof?.allowed_commands, allowed, run.stdout);
      assert.equal(proof.paired_invocations, true);
      assert.equal(events.find(event => event.type === 'result').reason, code ? 'tool_denied' : undefined);
    });
  }
});
