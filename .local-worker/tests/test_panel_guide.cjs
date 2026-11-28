'use strict';
/**
 * Static and offline VM assertions for workbench guide, onboarding banner,
 * actionable empty states, inline help tips, focus restoration and docs sync.
 *
 *   node --test .local-worker/tests/test_panel_guide.cjs
 */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const repoRoot = path.resolve(__dirname, '..', '..');
const panelDir = path.join(__dirname, '..', 'panel');
const htmlSource = fs.readFileSync(path.join(panelDir, 'index.html'), 'utf8');
const appSource = fs.readFileSync(path.join(panelDir, 'app.js'), 'utf8');
const cssSource = fs.readFileSync(path.join(panelDir, 'style.css'), 'utf8');
const usageDoc = fs.readFileSync(path.join(repoRoot, 'docs', 'USAGE.md'), 'utf8');

function extractTagById(html, id) {
  const re = new RegExp(`<([a-z0-9-]+)\\b[^>]*\\bid="${id}"[^>]*>`, 'i');
  const match = html.match(re);
  return match ? match[0] : null;
}

function extractSectionById(html, id) {
  const startRe = new RegExp(`<section\\b[^>]*\\bid="${id}"[^>]*>`, 'i');
  const startMatch = startRe.exec(html);
  if (!startMatch) return null;
  const start = startMatch.index;
  const end = html.indexOf('</section>', start);
  return end >= 0 ? html.slice(start, end + '</section>'.length) : null;
}

function extractDialogById(html, id) {
  const startRe = new RegExp(`<dialog\\b[^>]*\\bid="${id}"[^>]*>`, 'i');
  const startMatch = startRe.exec(html);
  if (!startMatch) return null;
  const start = startMatch.index;
  const end = html.indexOf('</dialog>', start);
  return end >= 0 ? html.slice(start, end + '</dialog>'.length) : null;
}

test('index.html has no duplicate id attributes and preserves core ids', () => {
  const seen = new Map();
  const duplicates = [];
  for (const match of htmlSource.matchAll(/\bid="([^"]+)"/g)) {
    const id = match[1];
    seen.set(id, (seen.get(id) || 0) + 1);
    if (seen.get(id) === 2) duplicates.push(id);
  }
  assert.deepEqual(duplicates, [], 'duplicate ids found: ' + duplicates.join(', '));

  for (const coreId of [
    'sync', 'theme-mode', 'font-scale', 'task-history-open', 'add-model', 'new-task',
    'project-view-name', 'project-view-switch', 'project-map-open', 'task-graph-open',
    'integration-queue-open', 'new-goal', 'execution-activity', 'usage-bar',
    'workflow-toggle', 'workflow-settings', 'workflow-error', 'goals-panel',
    'models', 'task-list', 'task-detail', 'endpoint-dialog', 'model-dialog',
    'agent-settings-dialog', 'task-dialog', 'workflow-dialog', 'confirm-dialog',
    'goal-dialog', 'stage-dialog', 'action-dialog', 'task-records-dialog',
    'task-records-confirm-dialog', 'toast',
  ]) {
    assert.ok(seen.has(coreId), `missing preserved core id: ${coreId}`);
  }
});

test('header guide entry and guide dialog include all six required sections and actions', () => {
  const guideBtn = extractTagById(htmlSource, 'guide-open');
  assert.ok(guideBtn, 'header must contain #guide-open button');
  assert.match(guideBtn, /\baria-label="[^"]+"/, '#guide-open must have aria-label');
  assert.match(guideBtn, /\btitle="[^"]+"/, '#guide-open must have title');
  assert.match(guideBtn, /\baria-controls="guide-dialog"/, '#guide-open must reference guide-dialog');

  const dialogHtml = extractDialogById(htmlSource, 'guide-dialog');
  assert.ok(dialogHtml, '#guide-dialog must exist');
  assert.match(dialogHtml, /\baria-labelledby="guide-dialog-title"/);
  assert.match(dialogHtml, /\bclass="[^"]*\bclose-dialog\b/);
  assert.ok(dialogHtml.includes('id="guide-restore-onboarding"'), 'guide dialog must offer restore-onboarding button');

  const requiredSections = [
    { id: 'guide-sec-quickstart', title: '30 秒上手' },
    { id: 'guide-sec-map', title: '界面地图' },
    { id: 'guide-sec-review', title: '任务与验收' },
    { id: 'guide-sec-budget', title: '预算与权限' },
    { id: 'guide-sec-dsh', title: 'DSH 主脑' },
    { id: 'guide-sec-faq', title: '常见问题' },
  ];
  for (const sec of requiredSections) {
    const sectionHtml = extractSectionById(dialogHtml, sec.id);
    assert.ok(sectionHtml, `missing guide section #${sec.id}`);
    assert.ok(sectionHtml.includes(`>${sec.title}<`), `section #${sec.id} must have title ${sec.title}`);
    assert.match(sectionHtml, /\bdata-guide-action="[^"]+"/, `section #${sec.id} must have at least one action button`);
  }

  // Truthful behavior assertions
  assert.match(dialogHtml, /completed\s*≠\s*accepted|执行完成不等于验收通过/);
  assert.match(dialogHtml, /预览选择 · 不调用模型/);
  assert.match(dialogHtml, /Git 仓库根目录/);
  assert.match(dialogHtml, /保持串行/);
  assert.match(dialogHtml, /DSH 主脑插件/);
  const dshHtml = extractSectionById(dialogHtml, 'guide-sec-dsh');
  assert.match(dshHtml, /点击入口时.*按需启动或复用/);
  assert.match(dshHtml, /导入插件与发现工具本身不会启动服务/);
});

test('onboarding banner, status legend and inline help cover required controls and aria attributes', () => {
  const onboardingHtml = extractSectionById(htmlSource, 'onboarding-guide');
  assert.ok(onboardingHtml, '#onboarding-guide section must exist');
  assert.ok(onboardingHtml.includes('id="onboarding-steps"'));
  assert.ok(onboardingHtml.includes('id="onboarding-dismiss"'));
  assert.match(onboardingHtml, /选择项目\s*→\s*配置执行端\s*→\s*分派任务/);

  assert.ok(htmlSource.includes('id="status-legend"'), '#status-legend must exist');
  assert.match(htmlSource, /id="status-legend"[\s\S]*执行完成 · 待验收[\s\S]*已独立验收/);

  const helpPairs = [
    ['task-route', 'help-btn-task-route', 'help-panel-task-route'],
    ['task-kind', 'help-btn-task-kind', 'help-panel-task-kind'],
    ['task-engine', 'help-btn-task-engine', 'help-panel-task-engine'],
    ['task-write-scope', 'help-btn-write-scope', 'help-panel-write-scope'],
    ['task-files', 'help-btn-task-files', 'help-panel-task-files'],
    ['task-test', 'help-btn-task-isolation', 'help-panel-task-isolation'],
    ['model-default-agent', 'help-btn-model-default-agent', 'help-panel-model-default-agent'],
    ['workflow-max-parallel', 'help-btn-workspace-isolation', 'help-panel-workspace-isolation'],
    ['workflow-enforce-budget', 'help-btn-workflow-budget', 'help-panel-workflow-budget'],
    ['workflow-enforce-calls', 'help-btn-workflow-calls', 'help-panel-workflow-calls'],
  ];
  for (const [controlId, btnId, panelId] of helpPairs) {
    const controlTag = extractTagById(htmlSource, controlId);
    assert.ok(controlTag, `control #${controlId} must exist`);
    assert.match(controlTag, /\baria-describedby="[^"]+"/, `control #${controlId} must have aria-describedby`);

    const btnTag = extractTagById(htmlSource, btnId);
    assert.ok(btnTag, `help button #${btnId} must exist`);
    assert.match(btnTag, /\btype="button"/, `help button #${btnId} must be type="button"`);
    assert.match(btnTag, /\bclass="[^"]*\bhelp-tip-btn\b/, `help button #${btnId} must have help-tip-btn class`);
    assert.match(btnTag, /\baria-expanded="false"/, `help button #${btnId} must initialize aria-expanded="false"`);
    assert.match(btnTag, new RegExp(`\\baria-controls="${panelId}"`), `help button #${btnId} must control #${panelId}`);
    assert.match(btnTag, /\btitle="[^"]+"/, `help button #${btnId} must have title`);

    const panelTag = extractTagById(htmlSource, panelId);
    assert.ok(panelTag, `help panel #${panelId} must exist`);
    assert.match(panelTag, /\bhidden\b/, `help panel #${panelId} must start hidden`);
  }
});

test('style.css defines guide, onboarding, empty-state and status-distinction styles without external dependencies', () => {
  assert.doesNotMatch(cssSource, /@import\s+url\s*\(|https?:\/\/fonts\.|cdn\./i, 'must not pull external fonts or CDN');
  for (const selector of [
    '#guide-dialog', '.onboarding-guide', '.status-legend', '.help-tip-btn',
    '.help-tip-panel', '.empty-actions', '.badge.completed-unverified', '.badge.accepted',
    '.primary-cta',
  ]) {
    assert.ok(cssSource.includes(selector), `style.css must style ${selector}`);
  }
});

test('app.js parses cleanly and satisfies guide, onboarding localStorage, empty CTA, inline help and focus restore behavior', async () => {
  assert.doesNotThrow(() => new vm.Script(appSource, { filename: 'panel/app.js' }), 'app.js must have valid JS syntax');

  class FakeEl {
    constructor(id, tag = 'div') {
      this.id = id;
      this.tagName = String(tag).toUpperCase();
      this.dataset = {};
      this.attrs = {};
      this.classSet = new Set();
      this.listeners = {};
      this.children = [];
      this.options = [{ textContent: '' }, { textContent: '' }];
      this.stubs = new Map();
      this._text = '';
      this._html = '';
      this._hidden = false;
      this.open = false;
      this.focusCount = 0;
      this.isConnected = true;
    }
    get textContent() { return this._text; }
    set textContent(v) { this._text = v == null ? '' : String(v); }
    get innerHTML() { return this._html; }
    set innerHTML(v) { this._html = v == null ? '' : String(v); }
    get hidden() { return this._hidden; }
    set hidden(v) { this._hidden = !!v; }
    get classList() {
      const self = this;
      return {
        add: (...names) => names.forEach(n => self.classSet.add(n)),
        remove: (...names) => names.forEach(n => self.classSet.delete(n)),
        toggle: (n, force) => {
          const on = force === undefined ? !self.classSet.has(n) : !!force;
          if (on) self.classSet.add(n); else self.classSet.delete(n);
          return on;
        },
        contains: n => self.classSet.has(n),
      };
    }
    setAttribute(k, v) { this.attrs[k] = String(v); }
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; }
    removeAttribute(k) { delete this.attrs[k]; }
    hasAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k); }
    addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); }
    removeEventListener() {}
    dispatch(event) {
      const ev = Object.assign({ target: this, preventDefault() {}, stopPropagation() {} }, event);
      (this.listeners[ev.type] || []).forEach(fn => fn(ev));
    }
    querySelector(sel) {
      if (!this.stubs.has(sel)) this.stubs.set(sel, new FakeEl('', 'div'));
      return this.stubs.get(sel);
    }
    querySelectorAll() { return []; }
    replaceChildren(...nodes) { this.children = nodes.slice(); }
    append(child) { this.children.push(child); }
    closest() { return null; }
    contains() { return false; }
    reset() {}
    focus() { this.focusCount += 1; }
    scrollIntoView() {}
    showModal() { this.open = true; }
    close() {
      const wasOpen = this.open;
      this.open = false;
      if (wasOpen) this.dispatch({ type: 'close' });
    }
  }

  function createVm({ initialView = { mode: 'unbound', project: null }, models = [], tasks = [] } = {}) {
    const elements = new Map();
    const el = id => {
      if (!elements.has(id)) elements.set(id, new FakeEl(id));
      return elements.get(id);
    };
    const store = new Map();
    const localStorage = {
      getItem: k => (store.has(k) ? store.get(k) : null),
      setItem: (k, v) => store.set(k, String(v)),
      removeItem: k => store.delete(k),
      clear: () => store.clear(),
    };
    const docListeners = {};
    const document = {
      hidden: false,
      activeElement: null,
      documentElement: new FakeEl('#html', 'html'),
      body: new FakeEl('#body', 'body'),
      getElementById: el,
      createElement: tag => new FakeEl('', tag),
      querySelector: () => null,
      querySelectorAll: () => [],
      addEventListener(type, fn) { (docListeners[type] = docListeners[type] || []).push(fn); },
      removeEventListener() {},
      dispatch(event) {
        const ev = Object.assign({ preventDefault() {}, stopPropagation() {} }, event);
        (docListeners[ev.type] || []).forEach(fn => fn(ev));
      },
    };
    const window = {
      location: { search: '', href: 'http://127.0.0.1:8765/', pathname: '/' },
      history: { replaceState() {} },
      matchMedia: () => ({ matches: false, addEventListener() {} }),
      modelDeskInitialView: initialView,
      confirm: () => false,
      addEventListener() {},
      removeEventListener() {},
    };
    const fetchMock = async url => {
      const p = String(url).split('?')[0];
      const ok = body => ({ ok: true, status: 200, json: async () => body });
      if (p === '/api/session') return ok({ token: 'tok' });
      if (p === '/api/projects') return ok({ projects: [], recent_projects: [] });
      if (p === '/api/db/space') return ok({ databases: [{ scope: 'project', initialized: false, exists: false, writable: true }] });
      if (p === '/api/tree') return ok({ goals: [], stats: {} });
      if (p === '/api/state') {
        return ok({
          view: initialView,
          server_time: '2026-11-27T12:00:00Z',
          models,
          default_model: models[0]?.id || null,
          tasks,
          execution_agents: { dsh: { name: 'DeepSeek Harness' }, pi: { name: 'Pi Agent' } },
          workflow: {
            enabled: false, paid_allowed: false, enforce_paid_budget: true,
            enforce_model_call_limit: true, task_budget_cny: 1, daily_budget_cny: 5,
            max_model_calls: 5, max_parallel_tasks: 1, daily: { settled_cny: 0, has_actual: false },
          },
          codex_usage: { status: 'ready', buckets: [] },
        });
      }
      return ok({});
    };
    const timers = [];
    const context = {
      window, document, localStorage, sessionStorage: localStorage,
      fetch: fetchMock,
      setTimeout: fn => { timers.push(fn); return timers.length; },
      clearTimeout() {},
      setInterval: () => 1,
      clearInterval() {},
      Date, URL, URLSearchParams, btoa, unescape, console,
      HTMLDetailsElement: class HTMLDetailsElement {},
      Option: class Option { constructor(t, v) { this.text = t; this.value = v; } },
      Event: class Event { constructor(t) { this.type = t; } },
      CustomEvent: class CustomEvent { constructor(t, init) { this.type = t; Object.assign(this, init || {}); } },
    };
    vm.createContext(context);
    const exportsObj = vm.runInContext(
      appSource + ';({ runGuideAction, openGuideDialog, dismissOnboarding, restoreOnboarding, toggleHelpTip, renderTasks, renderModels, state: () => state })',
      context,
      { filename: 'panel/app.js' }
    );
    const flush = async () => { for (let i = 0; i < 15; i += 1) await new Promise(r => setImmediate(r)); };
    return { el, localStorage, document, exportsObj, flush };
  }

  // 1) Unbound + empty models + empty tasks: onboarding visible, empty CTAs present
  const h = createVm();
  await h.flush();
  assert.equal(h.el('onboarding-guide').hidden, false, 'onboarding banner must show when unbound/empty');
  assert.match(h.el('onboarding-steps').innerHTML, /选择项目/);
  assert.match(h.el('onboarding-steps').innerHTML, /配置执行端/);
  assert.match(h.el('onboarding-steps').innerHTML, /分派任务/);
  assert.match(h.el('onboarding-steps').innerHTML, /data-onboarding-action="select-project"/);
  assert.match(h.el('task-list').innerHTML, /尚未选择项目/);
  assert.match(h.el('task-list').innerHTML, /data-empty-action="select-project"/);
  assert.match(h.el('models').innerHTML, /data-empty-action="add-model"/);

  // 2) Dismiss onboarding -> persists to localStorage and hides banner
  h.el('onboarding-dismiss').onclick();
  assert.equal(h.localStorage.getItem('model-desk.onboarding-dismissed'), '1');
  assert.equal(h.el('onboarding-guide').hidden, true);

  // 3) Open guide dialog & close restores focus to trigger button
  const guideTrigger = h.el('guide-open');
  guideTrigger.focusCount = 0;
  guideTrigger.onclick();
  assert.equal(h.el('guide-dialog').open, true, 'guide-open must open #guide-dialog');
  h.el('guide-dialog').close();
  assert.equal(guideTrigger.focusCount, 1, 'closing guide-dialog must restore focus to trigger button');

  // 4) Restore onboarding from guide clears localStorage and shows banner again
  guideTrigger.onclick();
  h.exportsObj.runGuideAction('restore-onboarding');
  assert.equal(h.el('guide-dialog').open, false, 'guide action must close guide dialog');
  assert.equal(h.localStorage.getItem('model-desk.onboarding-dismissed'), null);
  assert.equal(h.el('onboarding-guide').hidden, false, 'restoring onboarding must show banner');

  // 5) Guide action with unmet precondition (unbound -> new-task) explains via toast, never silent
  h.el('toast').textContent = '';
  h.el('project-view-switch').focusCount = 0;
  h.exportsObj.runGuideAction('new-task');
  assert.match(h.el('toast').textContent, /选择项目/);
  assert.equal(h.el('toast').classList.contains('error'), true);
  assert.ok(h.el('project-view-switch').focusCount >= 1, 'must focus project selector when unbound');

  // 6) Inline help ? button toggles aria-expanded and controlled panel
  const helpBtn = h.el('help-btn-task-route');
  helpBtn.classList.add('help-tip-btn');
  helpBtn.setAttribute('aria-controls', 'help-panel-task-route');
  helpBtn.setAttribute('aria-expanded', 'false');
  const helpPanel = h.el('help-panel-task-route');
  helpPanel.hidden = true;
  h.document.dispatch({ type: 'click', target: { closest: sel => (sel === '.help-tip-btn' ? helpBtn : null) } });
  assert.equal(helpPanel.hidden, false);
  assert.equal(helpBtn.getAttribute('aria-expanded'), 'true');
  h.document.dispatch({ type: 'click', target: { closest: sel => (sel === '.help-tip-btn' ? helpBtn : null) } });
  assert.equal(helpPanel.hidden, true);
  assert.equal(helpBtn.getAttribute('aria-expanded'), 'false');

  // 7) Bound project with completed-unreviewed vs accepted tasks distinguishes states
  const h2 = createVm({
    initialView: { mode: 'project', project: 'C:\\proj\\demo' },
    models: [{ id: 'm1', name: '本地模型', model: 'qwen', provider: 'local', api_base: 'http://127.0.0.1:1234/v1', enabled: true }],
    tasks: [
      { id: 't1', title: '未验收任务', kind: 'edit', status: 'completed', phase: '执行完成', source: 'panel', engine: 'dsh', model_id: 'm1', model_name: '本地模型', review: null },
      { id: 't2', title: '已验收任务', kind: 'edit', status: 'completed', phase: '执行完成', source: 'panel', engine: 'dsh', model_id: 'm1', model_name: '本地模型', review: { state: 'accepted', label: '独立验收通过' } },
    ],
  });
  await h2.flush();
  const listHtml = h2.el('task-list').innerHTML;
  assert.match(listHtml, /completed-unverified/, 'completed without acceptance must use unverified badge class');
  assert.match(listHtml, /执行完成 · 待验收/, 'completed without acceptance must state pending acceptance');
  assert.match(listHtml, /\baccepted\b/, 'independently accepted task must carry accepted badge class');
  assert.match(listHtml, /已完成/, 'independently accepted task must keep 已完成 text');
});

test('docs/USAGE.md contains beginner UI guide matching panel behavior', () => {
  assert.ok(usageDoc.includes('## 界面操作说明（新手）'), 'docs/USAGE.md must include 界面操作说明（新手）');
  assert.match(usageDoc, /选择项目/);
  assert.match(usageDoc, /配置执行端/);
  assert.match(usageDoc, /分派任务/);
  assert.match(usageDoc, /独立验收/);
  assert.match(usageDoc, /completed[\s\S]*≠[\s\S]*accepted/);
});
