#!/usr/bin/env node
'use strict';

const fs = require('node:fs');
const path = require('node:path');
const { spawnSync } = require('node:child_process');

const PACKAGE_ROOT = path.resolve(__dirname, '..');
const INSTALLER = path.join(PACKAGE_ROOT, 'dsh_brain_desktop.py');
const CLIENT_BUNDLE = path.join(PACKAGE_ROOT, 'client.mjs');
const PKG_PATH = path.join(PACKAGE_ROOT, 'package.json');
const COMMANDS = new Set(['prepare', 'check', 'install', 'uninstall', 'reconcile-absent']);
const SOURCE_ONLY = new Set(['prepare', 'install', 'reconcile-absent']);
const SOURCE_MARKER = '"__MODEL_DESK_PANEL_ORIGIN__"';
const WORKBENCH_COMMANDS = new Set(['prepare', 'install', 'check']);

function readPackageMeta() {
  try {
    const data = JSON.parse(fs.readFileSync(PKG_PATH, 'utf8').replace(/^\uFEFF/, ''));
    return {
      name: typeof data.name === 'string' && data.name ? data.name : 'model-desk-dsh-brain',
      version: typeof data.version === 'string' && data.version ? data.version : '0.0.0',
    };
  } catch {
    return { name: 'model-desk-dsh-brain', version: '0.0.0' };
  }
}

function usageText() {
  return [
    '用法：node tools/cli.cjs <command> [options]',
    '',
    '可用命令：',
    '  prepare            从源码准备本机安装资料（需要 --workbench <绝对目录> 与 --python <绝对文件>）',
    '  check              预检已准备/已安装的 DSH 插件（需要 --directory <绝对目录>）',
    '  install            执行安装（需要 --directory <绝对目录>）',
    '  uninstall          按原收据卸载（需要 --directory <绝对目录>）',
    '  reconcile-absent   核查首次失败后插件确实未安装（需要 --directory <绝对目录>）',
    '',
    '通用选项：',
    '  --help, -h         显示本帮助并退出',
    '  --version, -V      显示插件包版本并退出',
    '',
    '说明：prepare/install/reconcile-absent 只能从源码包运行；已安装副本只允许 check/uninstall。',
    '本入口不自动重试、不启动服务、不调用 registry；install/uninstall 的环境变量由安装器按收据写入或清除。',
  ].join('\n');
}

function sourceCheckout() {
  try {
    return fs.readFileSync(CLIENT_BUNDLE).includes(Buffer.from(SOURCE_MARKER));
  } catch {
    fail('插件包缺少 client.mjs，无法确认源码/已安装身份；未自动重试。', 2);
  }
}

function fail(message, code = 2) {
  process.stderr.write(`${message}\n`);
  process.exit(code);
}

function isAbsolutePath(value) {
  if (typeof value !== 'string' || !value.trim() || value.includes('\0')) {
    return false;
  }
  if (process.platform === 'win32') {
    return /^[A-Za-z]:[\\/]/.test(value) || value.startsWith('\\\\');
  }
  return path.isAbsolute(value);
}

function isExplicitDir(value) {
  if (!isAbsolutePath(value)) {
    return false;
  }
  try {
    return fs.statSync(value).isDirectory();
  } catch {
    return false;
  }
}

function isExplicitFile(value) {
  if (!isAbsolutePath(value)) {
    return false;
  }
  try {
    return fs.statSync(value).isFile();
  } catch {
    return false;
  }
}

function readOption(argv, flag) {
  let found = false;
  let value = '';
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    if (arg === '--') {
      break;
    }
    if (arg === flag) {
      found = true;
      if (i + 1 < argv.length && !argv[i + 1].startsWith('--')) {
        value = argv[i + 1];
        i += 1;
      } else {
        value = '';
      }
    } else if (arg.startsWith(`${flag}=`)) {
      found = true;
      value = arg.slice(flag.length + 1);
    }
  }
  return found ? value : null;
}

function hasHelpFlag(argv) {
  for (const arg of argv) {
    if (arg === '--') {
      break;
    }
    if (arg === '--help' || arg === '-h') {
      return true;
    }
  }
  return false;
}

function readPlan(directory) {
  const planPath = path.join(directory, 'plan.json');
  let raw;
  try {
    const stat = fs.lstatSync(planPath);
    if (!stat.isFile()) {
      fail('安装计划 plan.json 缺失或无效；不猜测路径，未自动重试。', 2);
    }
    raw = fs.readFileSync(planPath, 'utf8');
  } catch {
    fail('安装计划 plan.json 缺失或不可读；不猜测路径，未自动重试。', 2);
  }
  let plan;
  try {
    plan = JSON.parse(raw.replace(/^\uFEFF/, ''));
  } catch {
    fail('安装计划 plan.json 已损坏或不是有效 JSON；不猜测路径，未自动重试。', 2);
  }
  if (!plan || typeof plan !== 'object' || Array.isArray(plan)) {
    fail('安装计划 plan.json 格式无效；不猜测路径，未自动重试。', 2);
  }
  if (plan.schema !== 1) {
    fail('安装计划 plan.json 的 schema 不受支持；不猜测路径，未自动重试。', 2);
  }
  const artifacts = plan.artifacts;
  if (!artifacts || typeof artifacts !== 'object' || Array.isArray(artifacts)
      || Object.keys(artifacts).sort().join(',') !== 'config.json,plugin.tgz') {
    fail('安装计划 plan.json 缺少匹配的产物清单；不猜测路径，未自动重试。', 2);
  }
  for (const key of ['dsh_home', 'dsh_exe', 'panel_url']) {
    if (typeof plan[key] !== 'string' || !plan[key]) {
      fail(`安装计划 plan.json 缺少有效的 ${key}；不猜测路径，未自动重试。`, 2);
    }
  }
  if (!isAbsolutePath(plan.dsh_home) || !isAbsolutePath(plan.dsh_exe)) {
    fail('安装计划 plan.json 的 DSH 路径不是绝对路径；不猜测路径，未自动重试。', 2);
  }
  if (!plan.host || typeof plan.host !== 'object' || Array.isArray(plan.host)) {
    fail('安装计划 plan.json 缺少有效的宿主信息；不猜测路径，未自动重试。', 2);
  }
  if (typeof plan.workbench !== 'string' || typeof plan.python !== 'string') {
    fail('安装计划 plan.json 缺少 workbench/python 记录；不猜测路径，未自动重试。', 2);
  }
  if (typeof plan.python !== 'string' || !isExplicitFile(plan.python)) {
    fail('安装计划 plan.json 缺少有效的绝对 python 文件；不猜测路径，未自动重试。', 2);
  }
  return plan;
}

function buildChildEnv(localWorker) {
  const env = { ...process.env };
  const existingKey = Object.keys(env).find((key) => key.toUpperCase() === 'PYTHONPATH');
  const existing = existingKey ? env[existingKey] : '';
  if (existingKey && existingKey !== 'PYTHONPATH') {
    delete env[existingKey];
  }
  env.PYTHONPATH = existing ? `${localWorker}${path.delimiter}${existing}` : localWorker;
  return env;
}

function main() {
  const rawArgs = process.argv.slice(2);
  if (rawArgs.length === 0) {
    fail(usageText(), 2);
  }

  const first = rawArgs[0];
  if (first === '--help' || first === '-h') {
    process.stdout.write(`${usageText()}\n`);
    process.exit(0);
  }
  if (first === '--version' || first === '-V') {
    const meta = readPackageMeta();
    process.stdout.write(`${meta.name} ${meta.version}\n`);
    process.exit(0);
  }
  if (!COMMANDS.has(first)) {
    fail(`不支持的命令。可用命令：prepare | check | install | uninstall | reconcile-absent`, 2);
  }
  if (SOURCE_ONLY.has(first) && !sourceCheckout()) {
    fail('已安装副本只能执行 check 或 uninstall；prepare/install 只能从源码包运行。', 2);
  }

  const subArgs = rawArgs.slice(1);
  if (hasHelpFlag(subArgs)) {
    process.stdout.write(`${usageText()}\n`);
    process.exit(0);
  }

  if (!isExplicitFile(INSTALLER)) {
    fail('插件包内缺少 dsh_brain_desktop.py；未自动重试。', 2);
  }

  let workbench;
  let pythonPath;

  if (first === 'prepare') {
    workbench = readOption(subArgs, '--workbench');
    pythonPath = readOption(subArgs, '--python');
    if (!isExplicitDir(workbench)) {
      fail('prepare 需要有效的 --workbench <绝对目录>；不猜测路径，未自动重试。', 2);
    }
    if (!isExplicitFile(pythonPath)) {
      fail('prepare 需要有效的 --python <绝对文件>；不猜测路径，未自动重试。', 2);
    }
  } else {
    const directory = readOption(subArgs, '--directory');
    if (!isExplicitDir(directory)) {
      fail(`${first} 需要有效的 --directory <绝对目录>；不猜测路径，未自动重试。`, 2);
    }
    const plan = readPlan(directory);
    workbench = plan.workbench;
    pythonPath = plan.python;
  }

  let localWorker = '';
  if (typeof workbench === 'string' && isAbsolutePath(workbench)) {
    const candidate = path.join(workbench, '.local-worker');
    if (isExplicitDir(candidate)) {
      localWorker = candidate;
    }
  }
  if (WORKBENCH_COMMANDS.has(first) && !localWorker) {
    fail(`${first} 需要完整工作台的 .local-worker 目录；不猜测路径，未自动重试。`, 2);
  }

  const result = spawnSync(pythonPath, [INSTALLER, ...rawArgs], {
    shell: false,
    stdio: 'inherit',
    env: localWorker ? buildChildEnv(localWorker) : { ...process.env },
    windowsHide: true,
  });

  if (result.error) {
    fail('无法启动 Python 安装器；请核对 python 路径。未自动重试。', 1);
  }
  if (typeof result.status === 'number') {
    process.exit(result.status);
  }
  process.exit(1);
}

main();
