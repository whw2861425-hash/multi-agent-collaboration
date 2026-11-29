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
  if (!inside(target, workspace) || (target === workspace && kind !== 'execute')) return { reason: 'outside_workspace' };
  if ((policy.deny_paths ?? []).some(root => inside(target, pathKey(root)))) return { reason: 'protected_path' };
  if (policy.kind === 'chat' && (kind !== 'read' || !policy.files.includes(target))) return { reason: 'read_only' };
  if (kind === 'edit' && ((policy.readonly ?? []).some(file => pathKey(path.resolve(workspace, file)) === target)
      || (Array.isArray(policy.writable) && !policy.writable.some(file => pathKey(path.resolve(workspace, file)) === target)))) {
    return { reason: 'write_scope' };
  }
  try {
    if (target === workspace) {
      return pathKey(fs.realpathSync.native(workspace)) === workspace && fs.statSync(workspace).isDirectory()
        ? { target } : { reason: 'path_type' };
    }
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
      const directory = info.isDirectory();
      if (index === relative.length - 1
        ? !(kind === 'execute' && directory) && (!info.isFile() || info.nlink !== 1)
        : !directory) {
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

const commandFields = new Map([
  ['CommandLine', value => typeof value === 'string' && value.trim().length > 0],
  ['toolSummary', value => typeof value === 'string'],
  ['WaitMsBeforeAsync', value => Number.isSafeInteger(value) && value >= 0],
  ['Cwd', value => typeof value === 'string'],
  ['SafeToAutoRun', value => typeof value === 'boolean'],
  ['BypassSandbox', value => typeof value === 'boolean'],
  ['IsDaemon', value => typeof value === 'boolean'],
  ['NotificationTimeoutSeconds', value => Number.isSafeInteger(value) && value >= 0],
]);
const gitOptions = new Map([
  ['status', /^(?:-s|-b|--short|--branch|--porcelain(?:=v[12])?|--untracked-files=(?:no|normal|all))$/],
  ['diff', /^(?:--cached|--staged|--stat|--shortstat|--name-only|--name-status|--check|--no-ext-diff|--no-textconv|--summary)$/],
  ['log', /^(?:--oneline|--stat|--name-only|--name-status|--no-ext-diff|--no-textconv|--decorate|--no-decorate|--all|--graph|-\d+|--max-count=\d+)$/],
  ['show', /^(?:--oneline|--stat|--name-only|--name-status|--no-ext-diff|--no-textconv|--summary|--no-patch)$/],
  ['rev-parse', /^(?:--verify|--short(?:=\d+)?|--show-toplevel|--is-inside-work-tree|--abbrev-ref)$/],
  ['ls-files', /^(?:-z|--cached|--others|--exclude-standard|--modified|--deleted|--stage)$/],
]);

function shape(value, fields) {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
    && Object.entries(value).every(([key, item]) => fields.get(key)?.(item));
}

const progressFields = new Map([
  ['Steps', Array.isArray],
  ['steps', Array.isArray],
]);
const stepFields = new Map(
  ['Title', 'title', 'Step', 'step', 'Name', 'name', 'Description', 'description', 'Status', 'status']
    .map(key => [key, value => typeof value === 'string']),
);

function isProgress(args) {
  if (!shape(args, progressFields) || Object.keys(args).length !== 1) return false;
  return (args.Steps ?? args.steps).every(item => shape(item, stepFields) && Object.keys(item).length > 0);
}

function commandPath(value, base, policy) {
  if (!value || /^(?:[\\/]{2}|~|-|:)/.test(value) || value.includes('..')
    || value.split(/[\\/]/).some(part => /[. ]$/.test(part) && part !== '.')) return {};
  if (process.platform === 'win32') {
    if (/^(?:[\\/]|[a-z]:(?![\\/]))/i.test(value) || /:/.test(value.replace(/^[a-z]:/i, ''))) return {};
  } else if (/[\\:]/.test(value)) {
    return {};
  }
  if (!/^[\p{L}\p{N} ._+/@:\\-]+$/u.test(value)) return {};
  return fileTarget(path.resolve(base, value), policy, 'execute');
}

function commandArguments(tokens, cwd, policy) {
  const [program, mode, ...rest] = tokens.map(token => token.value);
  const hasPath = value => Boolean(commandPath(value, cwd, policy).target);
  if (program === 'node') {
    if (mode === '--check' && rest.length === 1) return hasPath(rest[0]) ? null : 'command_path';
    if (mode === '--test') return rest.every(hasPath) ? null : 'command_path';
    return 'command_not_allowed';
  }
  if (program === 'git' && gitOptions.has(mode)) {
    let pathsOnly = false;
    for (const arg of rest) {
      if (!pathsOnly && arg === '--') {
        pathsOnly = true;
      } else if (!pathsOnly && arg.startsWith('-')) {
        if (!gitOptions.get(mode).test(arg)) return 'command_not_allowed';
      } else if (!hasPath(arg)) {
        // Revision names cannot contain separators or Git's path syntax here.
        if (pathsOnly || !['diff', 'log', 'show', 'rev-parse'].includes(mode)
          || !/^[a-z0-9][a-z0-9_-]*(?:~\d*)?$/i.test(arg)) return 'command_path';
      }
    }
    return null;
  }
  const [module, ...args] = rest;
  if (!['python', 'py'].includes(program) || mode !== '-m' || !['unittest', 'pytest'].includes(module)) {
    return 'command_not_allowed';
  }
  const unittest = module === 'unittest';
  const flags = unittest ? /^(?:-v|-q|-f|-c|-b|--verbose|--quiet|--failfast|--catch|--buffer)$/
    : /^(?:-v+|-q+|-x|-s|--collect-only|--disable-warnings|--maxfail=\d+|--tb=(?:auto|long|short|line|native|no))$/;
  const discover = unittest && args[0] === 'discover';
  for (let index = discover ? 1 : 0; index < args.length; index += 1) {
    const arg = args[index];
    if (flags.test(arg)) continue;
    if (discover && /^(?:-s|-t|--start-directory|--top-level-directory)$/.test(arg)) {
      if (!hasPath(args[++index])) return 'command_path';
    } else if (discover && /^(?:-p|--pattern)$/.test(arg)) {
      const pattern = tokens[index + 4];
      if (!pattern?.quoted || !/^[a-z0-9_.*?-]+$/i.test(pattern.value)) return 'command_not_allowed';
      index += 1;
    } else if (!unittest && (arg === '-k' || arg === '-m')) {
      if (!/^[a-z0-9_ ]+$/i.test(args[++index] ?? '')) return 'command_not_allowed';
    } else if (arg.startsWith('-')) {
      return 'command_not_allowed';
    } else if (unittest) {
      if (discover || (!hasPath(arg) && !/^[a-z_]\w*(?:\.[a-z_]\w*)*$/i.test(arg))) return 'command_path';
    } else {
      const [file, ...selectors] = arg.split('::');
      if (!hasPath(file) || !selectors.every(selector => /^[a-z_]\w*$/i.test(selector))) return 'command_path';
    }
  }
  return null;
}

function commandTarget(args, policy) {
  if (policy.kind !== 'edit') return { reason: 'read_only' };
  if (!shape(args, commandFields) || !Object.hasOwn(args, 'CommandLine')) {
    return { reason: 'command' };
  }
  const hasRealFields = Object.hasOwn(args, 'toolSummary') && Object.hasOwn(args, 'WaitMsBeforeAsync');
  const hasLegacyCwd = Object.hasOwn(args, 'Cwd')
    && !Object.hasOwn(args, 'toolSummary') && !Object.hasOwn(args, 'WaitMsBeforeAsync');
  if (!hasRealFields && !hasLegacyCwd) return { reason: 'command' };
  if (args.BypassSandbox === true) return { reason: 'command_sandbox' };
  if (args.IsDaemon === true) return { reason: 'command_daemon' };
  const command = args.CommandLine;
  const cwd = Object.hasOwn(args, 'Cwd') ? args.Cwd : policy.workspace;
  if (!command || command.length > 8192) return { reason: 'command' };
  // Parse a small direct-argument grammar shared by the hook and the bridge.
  // Only a whole argument may be double-quoted. No shell expansion is allowed.
  if (/[^\p{L}\p{N} ._+/@:\\=~*?"-]/u.test(command)) return { reason: 'command_shell' };
  const tokens = [...command.matchAll(/(?:^| +)(?:"([^"]+)"|([^ "]+))(?= |$)/g)]
    .map((match, index, matches) => ({
      value: match[1] ?? match[2], quoted: match[1] !== undefined,
      contiguous: match.index === (index ? matches[index - 1].index + matches[index - 1][0].length : 0),
      end: match.index + match[0].length,
    }));
  if (!tokens.length || !tokens.every(token => token.contiguous) || tokens.at(-1).end !== command.trimEnd().length
    || tokens[0].quoted || tokens.some(token => token.quoted && token.value.endsWith('\\'))
    || (process.platform !== 'win32' && command.includes('\\'))) return { reason: 'command_shell' };
  if (typeof cwd !== 'string' || !path.isAbsolute(cwd)) return { reason: 'command_path' };
  const { target: base } = commandPath(cwd, policy.workspace, policy);
  if (!base || !fs.statSync(base).isDirectory()) return { reason: 'command_path' };
  const reason = commandArguments(tokens, base, policy);
  if (reason) return { reason };
  // Preserve the exact command and working directory binding without logging the command.
  const digest = createHash('sha256').update(JSON.stringify([command, base])).digest('hex');
  return { target: 'command:' + digest };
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
  const kind = tool === 'run_command' ? 'execute' : tool === 'update_steps' ? 'progress' : tools.get(tool);
  const args = input.toolCall?.args;
  const progress = tool === 'update_steps' && isProgress(args);
  const result = tool === 'update_steps' ? (progress ? {} : { reason: 'progress' })
    : kind === 'execute' ? commandTarget(args, policy)
    : kind ? toolTarget(args, policy, kind) : { reason: 'tool' };
  const decision = progress ? 'allow' : result.target ? 'force_ask' : 'deny';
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

module.exports = { commandTarget, evaluate, revision, runHook, source, toolTarget };
