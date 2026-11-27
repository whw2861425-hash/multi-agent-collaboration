'use strict';

// Offline presentation checks for the DSH host-account top bar. The real
// app.js helper block is loaded in a VM; no panel, DSH, account or model is
// started and no real balance is read.

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const ROOT = path.resolve(__dirname, '..', '..');
const APP = fs.readFileSync(path.join(ROOT, '.local-worker', 'panel', 'app.js'), 'utf8');
const HTML = fs.readFileSync(path.join(ROOT, '.local-worker', 'panel', 'index.html'), 'utf8');
const CLIENT = fs.readFileSync(path.join(ROOT, 'integrations', 'dsh-brain', 'client.mjs'), 'utf8');

const start = APP.indexOf('function hostAccountTime');
const end = APP.indexOf('function renderHostAccount');
assert.ok(start >= 0 && end > start, 'host account presentation helpers must exist');
const source = APP.slice(start, end) + '\nmodule.exports = { hostAccountPresentation };';
const context = { module: { exports: {} }, Intl, Date };
vm.createContext(context);
vm.runInContext(source, context, { filename: 'panel/app.js#host-account' });
const { hostAccountPresentation } = context.module.exports;
const FRESH = Date.parse('2026-10-18T15:31:00Z');

test('ready DSH balance shows official source, amount and update time', () => {
  const view = hostAccountPresentation({
    status: 'ready',
    fetched_at: '2026-10-18T15:30:00Z',
    wallets: [
      { kind: 'normal', currency: 'CNY', balance: '12.34' },
      { kind: 'bonus', currency: 'USD', balance: '1.00' },
    ],
  }, FRESH);
  assert.equal(view.title, 'DSH 登录账户余额');
  assert.equal(view.rows.length, 2);
  assert.equal(view.rows[0].label, '账户余额（人民币）');
  assert.equal(view.rows[0].value, '¥12.34');
  assert.equal(view.rows[1].label, '赠送余额（美元）');
  assert.equal(view.rows[1].value, '$1.00');
  assert.match(view.statusText, /更新/);
  assert.match(view.sourceText, /DSH 官方登录账户/);
  assert.doesNotMatch(view.sourceText, /account\.getBalance/);
  assert.match(view.sourceText, /与执行模型 API 账户分开/);
  assert.match(view.refreshNote, /只读取最近同步/);
  assert.equal(view.error, '');
});

test('unknown, signed-out, expired and error states stay unknown and clear amounts', () => {
  for (const [account, pattern] of [
    [{ status: 'signed-out' }, /未登录/],
    [{ status: 'unavailable' }, /余额暂不可用/],
    [{ status: 'expired', fetched_at: '2026-10-18T15:30:00Z', wallets: [] }, /账户状态已过期/],
    [{ status: 'error', error: '官方余额接口失败', wallets: [] }, /读取失败/],
    [{ status: 'updating' }, /正在读取/],
  ]) {
    const view = hostAccountPresentation(account, FRESH);
    assert.equal(view.rows.length, 0, JSON.stringify(account));
    assert.match(view.message, pattern);
    assert.equal(view.title, 'DSH 登录账户余额');
  }
  const signedOut = hostAccountPresentation({
    status: 'signed-out',
    wallets: [{ kind: 'normal', currency: 'CNY', balance: '99.00' }],
  }, FRESH);
  assert.equal(signedOut.rows.length, 0, 'non-ready states never render a stale wallet');
});

test('stale ready data is labelled as last data, not current', () => {
  const view = hostAccountPresentation({
    status: 'ready',
    stale: true,
    fetched_at: '2026-10-18T15:30:00Z',
    wallets: [{ kind: 'normal', currency: 'CNY', balance: '5.00' }],
  }, FRESH);
  assert.match(view.statusText, /上次数据/);
  assert.equal(view.rows.length, 1);
});

test('expired startup snapshot does not show a current registration or stale amounts', () => {
  const view = hostAccountPresentation({
    status: 'unavailable', fetched_at: '2026-10-18T15:00:00Z',
    error: 'DSH 官方账户服务尚未就绪，正在等待服务注册；未显示旧余额。',
  }, FRESH);
  assert.match(view.statusText, /已过期/);
  assert.match(view.message, /打开 DSH 并登录/);
  assert.deepEqual(Array.from(view.rows), []);
  assert.equal(view.error, '');
});

test('panel presents one DSH balance view and keeps the native sidebar URL contract', () => {
  assert.match(HTML, /id="usage-title"/);
  assert.match(HTML, /id="usage-source"/);
  assert.match(HTML, /id="project-global-note"/);
  assert.match(HTML, /<title>模型工作台<\/title>/);
  assert.doesNotMatch(APP, /viewQuery\.get\('host'\)/);
  assert.match(APP, /function renderHostAccount\(\)/);
  assert.match(APP, /state\.host_account=\(await api\('\/api\/state'\)\)\.host_account/);
  assert.match(CLIENT, /HOST_CONTEXT = 'dsh'/);
  assert.match(CLIENT, /searchParams\.set\('host', HOST_CONTEXT\)/);
  assert.doesNotMatch(CLIENT, /X-Panel-Token|fetch\(/);
});

test('DSH balance renders in the header and Codex quota in the executor card', () => {
  const elements = new Map();
  const element = id => {
    if (!elements.has(id)) elements.set(id, { setAttribute() {} });
    return elements.get(id);
  };
  const sandbox = {
    codexUsagePending: false,
    state: { codex_usage: { status: 'ready', updated_at: new Date().toISOString(),
      buckets: [{ name: 'Codex', windows: [{ remaining_percent: 62.5, window_minutes: 300 }] }] },
      host_account: { status: 'ready', fetched_at: new Date().toISOString(),
        wallets: [{kind:'normal', currency:'CNY', balance:'12.34'}] } },
    $: element,
    setMarkup: (el, html) => { el.html = html; },
    escapeText: value => String(value),
    usageWindowLabel: () => '5 小时',
    usageResetTime: () => '重置时间',
  };
  const from = APP.indexOf('function hostAccountTime');
  const to = APP.indexOf('// Global execution-model scope', from);
  vm.runInNewContext(APP.slice(from, to) + '\nrenderHostAccount();', sandbox);
  assert.equal(element('usage-title').textContent, 'DSH 登录账户余额');
  assert.match(element('usage-windows').html, /12\.34/);
  assert.doesNotMatch(element('usage-windows').html, /62.5%/);
  assert.equal(element('usage-source').hidden, false);
  const card=sandbox.renderCodexWallet(sandbox.state.codex_usage);
  assert.match(card, /剩余 62.5%/);
  assert.match(card, /<progress value="62.5"/);
  const pastReset = { remaining_percent: 62.5, resets_at: 100, window_minutes: 300 };
  const usage = { status: 'ready', updated_at: new Date(99_000).toISOString(),
    buckets: [{ name: 'Codex', windows: [pastReset] }] };
  assert.equal(sandbox.codexQuotaPresentation(usage, 100_000).rows[0].percent, null);
  assert.equal(sandbox.codexQuotaPresentation(usage, 1_000_000).rows.length, 0);
});
