'use strict';

const fs = require('node:fs');
const path = require('node:path');
const { createHash } = require('node:crypto');
const source = 'model-desk-record-protection';
const revision = file => createHash('sha256').update(fs.readFileSync(file)).digest('hex');
const pathKey = value => process.platform === 'win32' ? value.toLowerCase() : value;
const tools = new Map([
  ['read_file', 'read'],
  ['view_file', 'read'],
  ['write_file', 'edit'],
  ['edit_file', 'edit'],
]);
const protectedNames = new Set([
  '.git', '.agents', '.gemini', '.antigravity', '.codex', '.dsh', '.zcode', '.workbuddy', '.codebuddy',
  '.ssh', '.aws', '.azure', '.gnupg', '.kube', '.npmrc', '.pypirc', '.mcp.json',
  'auth.json', 'credentials.json', 'secrets.json', 'tokens.json', 'antigravity.json', 'antigravity-catalog.json',
]);

function inside(target, root) {
  const relative = path.relative(root, target);
  return relative !== '..' && !relative.startsWith('..' + path.sep) && !path.isAbsolute(relative);
}

function fileTarget(value, policy, kind) {
  if (typeof value !== 'string' || /[\x00-\x1f]/.test(value)) return { reason: 'path' };
  if (process.platform === 'win32') {
    if (/^\/[a-z]:\//i.test(value)) value = value.slice(1);
    if (!/^[a-z]:[\\/]/i.test(value) || /[:*?"<>|]/.test(value.slice(2))) return { reason: 'path' };
  }
  if (!path.isAbsolute(value)) return { reason: 'path' };
  const parts = value.slice(path.parse(value).root.length).split(/[\\/]+/);
  if (parts.some(part => /^\.+$/.test(part) || /[. ]$/.test(part)
    || /^(?:con|prn|aux|nul|com[1-9¹²³]|lpt[1-9¹²³])(?:\.|$)/i.test(part))) return { reason: 'path' };
  const names = parts.map(part => part.toLowerCase());
  if (names.includes('.model-desk')) return { reason: 'record_path' };
  if (names.some(name => protectedNames.has(name) || name === '.env' || name.startsWith('.env.'))) {
    return { reason: 'protected_path' };
  }
  const target = pathKey(path.normalize(value));
  const workspace = pathKey(policy.workspace);
  if (policy.record_project && inside(target, pathKey(policy.record_project))) return { reason: 'original_project' };
  if (!inside(target, workspace) || target === workspace) return { reason: 'outside_workspace' };
  if ((policy.deny_paths ?? []).some(root => inside(target, pathKey(root)))) return { reason: 'protected_path' };
  if (policy.kind === 'chat' && (kind !== 'read' || !policy.files.includes(target))) return { reason: 'read_only' };
  if (kind === 'edit' && ((policy.readonly ?? []).some(file => pathKey(path.resolve(workspace, file)) === target)
      || (Array.isArray(policy.writable) && !policy.writable.some(file => pathKey(path.resolve(workspace, file)) === target)))) {
    return { reason: 'write_scope' };
  }
  try {
    // Check every existing component before allowing a new file. A reparse
    // point or hard link can direct IO to a different tree or record.
    let current = workspace;
    const relative = path.relative(workspace, target).split(path.sep);
    for (const [index, part] of relative.entries()) {
      current = path.join(current, part);
      let info;
      try {
        info = fs.lstatSync(current);
      } catch (error) {
        if (error.code === 'ENOENT' && kind === 'edit') return { target };
        throw error;
      }
      if (pathKey(fs.realpathSync.native(current)) !== current || info.isSymbolicLink()) return { reason: 'path_alias' };
      if (index === relative.length - 1 ? !info.isFile() || info.nlink !== 1 : !info.isDirectory()) {
        return { reason: 'path_type' };
      }
    }
    return { target };
  } catch {
    return { reason: 'path' };
  }
}

function toolTarget(args, policy, kind, extra = []) {
  const values = [args?.Path, args?.AbsolutePath, ...extra].filter(value => value !== undefined);
  if (!values.length) return { reason: 'path' };
  const targets = values.map(value => fileTarget(value, policy, kind));
  const denied = targets.find(item => item.reason);
  if (denied) return denied;
  return targets.every(item => item.target === targets[0].target) ? targets[0] : { reason: 'path_mismatch' };
}

function evaluate(input, policy, event) {
  const valid = typeof input.conversationId === 'string' && input.conversationId === policy.session
    && Array.isArray(input.workspacePaths) && input.workspacePaths.length === 1
    && typeof input.workspacePaths[0] === 'string'
    && pathKey(fs.realpathSync.native(input.workspacePaths[0])) === pathKey(policy.workspace)
    && policy.revision === revision(__filename) && ['chat', 'edit'].includes(policy.kind);
  if (!valid) return event === 'pre' ? { terminationBehavior: 'terminate' } : { decision: 'deny' };

  const append = data => fs.appendFileSync(policy.evidence,
    JSON.stringify({ ...data, session: policy.session }) + '\n');
  if (event === 'pre' || event === 'post') {
    append(event === 'pre' ? { type: event, source, scope: 'global', probe: 'ok', root: policy.workspace,
      record_project: policy.record_project, revision: policy.revision, kind: policy.kind } : { type: event });
    return {};
  }
  const name = input.toolCall?.name;
  const tool = typeof name === 'string' && /^[a-z_]{1,48}$/.test(name) ? name : null;
  const kind = tools.get(tool);
  const result = kind ? toolTarget(input.toolCall.args, policy, kind) : { reason: 'tool' };
  const decision = result.target ? 'force_ask' : 'deny';
  append({ type: 'tool', tool, kind, decision, ...result });
  return { decision };
}

function runHook(event) {
  try {
    const policy = JSON.parse(fs.readFileSync(path.join(__dirname, 'modeldesk-policy.json'), 'utf8'));
    const input = JSON.parse(fs.readFileSync(0, 'utf8'));
    process.stdout.write(JSON.stringify(evaluate(input, policy, event)));
  } catch {
    process.stdout.write(JSON.stringify(event === 'pre' ? { terminationBehavior: 'terminate' } : { decision: 'deny' }));
  }
}

if (require.main === module) runHook(process.argv[2]);

module.exports = { evaluate, revision, runHook, source, toolTarget };
