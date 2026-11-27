# Antigravity 第五执行端接入方案（路线 A：ACP / acpx）

状态：**方案，未实施**。本文只描述计划，仓库代码尚未改动。
依据：`docs/EXECUTOR_CONTRACT.md`、acpx 0.19.5 源码、Antigravity 官方文档（CLI headless / ACP / authenticate）。

阶段 0 的本机探测结果见 [Antigravity 执行端](ANTIGRAVITY_EXECUTOR.md)。

---

## 0. 目标与验收标准

目标：工作台出现第五个执行端 **Antigravity**，与 dsh / pi / workbuddy / zcode 同级：能派发、流式事件、取消、收尾、独立验收，权限与保护层不缺项，费用保持"未知"不估算。

验收（每一条都能直接执行）：

1. `GET /api/executor/capabilities` 返回 antigravity，且能力三元态与实现一致（不虚报）。
2. 面板端点区出现 Antigravity 卡片，可选择原生模型并派发一个**只读**任务，任务记录里能看到阶段事件。
3. 一个 edit 任务在 worktree 内完成；`.model-desk` 等记录写入被保护层拒绝；原项目隔离生效。
4. 取消：写 `cancelled.flag` 后 ACP 侧会话被取消，任务记录 `outcome_unknown` 语义正确，不误判成功。
5. `tests/` 全绿（当前 155 项）+ 四个既有端点各跑一次只读任务冒烟。

---

## 1. 这条路为什么成立（已核实的事实）

| 事实 | 证据位置 |
|---|---|
| 工作台自带的 acpx 0.19.5 注册表已含 antigravity | `.local-worker/agent-runtime/node_modules/acpx/dist/agent-registry-kHdpsK9F.js:436` |
| acpx 对 antigravity 有专属逻辑（`interaction_` 工具调用、`agentInfo.name === "antigravity-acp"`） | `node_modules/acpx/dist/queue-owner-runtime-DoijBCvt.js:3560` |
| 引擎 argv 可覆盖，无需改 node_modules | `run-dsh.mjs:38` `createAgentRegistry({overrides:{dsh:[...]}})` |
| 权限/进程生命周期已由 acpx 统一处理 | `run-dsh.mjs:41-52`（`permissionMode` / `nonInteractivePermissions` / `onPermissionRequest` / `processLifecycle.onSpawned`） |
| Antigravity CLI 提供 ACP 入口与 headless 两种外壳 | 官方 `/docs/cli/acp/`、`/docs/cli/headless/` |

要点：**不要在 `node_modules` 里打补丁**。acpx 是 pin 的第三方运行时（存在版本校验），所有适配必须走 `overrides` 与工作台自己的 worker。

---

## 2. 阶段划分（每阶段可独立验收、可停）

| 阶段 | 内容 | 预估 |
|---|---|---|
| 0 | 连通性验证（仓库外做，不改代码） | 0.5 天 |
| 1 | 只读执行端：ACP 桥 + worker + 契约/能力注册 | 1.5 天 |
| 2 | 编辑权限分层 + 记录保护 + native guard + 租约 | 1.5 天 |
| 3 | UI、文档、全量回归 | 1 天 |

---

## 3. 阶段 0：连通性验证（先证明，再动手）

### 3.1 安装与登录（一次性，人工）

1. 按官方 `/download` 或 `/docs/getting-started?tab=cli` 安装 Antigravity CLI，确保 `agy` 在 PATH。
2. 交互启动 `agy` 一次并完成登录（凭据进 Windows 凭据管理器，之后 headless 静默复用）。
   备选（不登录）：`~/.gemini/antigravity-cli/settings.json` 设 `{"modelProvider":"gemini"}` + 环境变量 `GEMINI_API_KEY`（两者必须同时设），或 ADC（`gcloud auth application-default login` + `AGY_ADC_AUTH=true`）。

### 3.2 自检三条

```
agy --version
agy acp --help      :: 确认存在 stdio 服务入口
agy -p "say hi" --output-format json
```

另记三件事（都影响实现，别省）：

- `AGY_DATA_DIR` 是否生效：它把会话数据（`brain/<conversation-id>/…`）搬到你指定的目录。我们的 worker 要按任务设置它，才能把一次任务的 transcript 关进 run 目录当证据（见 §9）。
- 在**一个新的 worktree**（不是 `D:\multi-agent-collaboration` 自身）里跑一次，看是否弹 workspace trust 对话框、以什么形式出现；同时确认 `.agents/hooks.json` 与 `settings.json` 的 `permissions.deny` 规则是否真的拦住了写操作。
- 未登录/额度不足时的退出码与 stderr 文本，直接抄进 `endpoint_readiness.py` 的原因分类。

### 3.3 ACP 握手探针（仓库外，`D:\tmp\agy-probe.mjs`）

用工作台同一份 acpx，只覆盖 argv，发一次只读任务，观察三件事：

- `init` 的 `agentInfo.name` 是否为 `antigravity-acp`；
- `onPermissionRequest` 是否被调用（说明权限通道通）；
- `startTurn` 是否拿到 `result.json` 同形的 outcome。

```
import {createAcpRuntime, createAgentRegistry, createFileSessionStore} from 'acpx/runtime';
const runtime=createAcpRuntime({
  cwd:'D:/tmp/agy-probe-work',
  agentRegistry:createAgentRegistry({overrides:{antigravity:['agy','acp']}}),
  sessionStore:createFileSessionStore({stateDir:'D:/tmp/agy-probe-state'}),
  permissionMode:'approve-reads', nonInteractivePermissions:'deny',
  fs:false, terminal:false, timeoutMs:120000
});
```

**判定与分支**

- 通 → 进入阶段 1，argv 形态记入文档。
- argv 不对 → 依次试 `agy acp --stdio`、`agy_acp_server.exe`（acpx 注册表 Windows 默认）、`acpx --agent "<命令>"` 逃生口。
- 全不通 → 切路线 B（headless stream-json），阶段 1/2 的 worker 与契约层改动 90% 可复用。

产出：`docs/ANTIGRAVITY_EXECUTOR.md` 起草 + 实测 argv 记录。

---

## 4. 阶段 1：只读执行端

### 4.1 新增 `agent-runtime/run-antigravity.mjs`

以 `run-dsh.mjs`（122 行）为骨架裁剪：

保留：job.json 读取、`emit` NDJSON、`createAcpRuntime`、`startTurn`、`cancelled.flag` 轮询、结果落盘。
去掉：relay provider patch、subagent ledger、recordProof 校验（阶段 2 再加回）。

```js
agentRegistry: createAgentRegistry({overrides:{antigravity:[AGY_EXE,'acp']}}),
permissionMode: job.kind==='edit' ? 'approve-all' : 'approve-reads',
nonInteractivePermissions: 'deny',
onPermissionRequest: async request => {
  const tool = request.raw.toolCall;
  const readTool = ['read','glob','grep','list'].includes(tool?.title);
  if (job.kind !== 'edit' && !readTool && !['read','search','think'].includes(request.inferredKind)) {
    return {outcome:'reject_once'};
  }
  return {outcome:'allow_once'};
}
```

（阶段 1 先只放行只读；edit 任务一律拒绝，等阶段 2 再开。）

### 4.2 新增 `.local-worker/antigravity_worker.py`

```python
def run_task(job): ...          # 建 run 目录、写 job.json、spawn node run-antigravity.mjs、转发事件、收尾
def _run_task(...): ...         # 同进程复用入口（契约 delegate 要求真实属性存在）
```

参照 `zcode_worker.py` 的结构：run 目录、`cancelled.flag`、`execution_result`、`registry.patch_task` 事件桥、`native_events.jsonl`。

### 4.3 注册改动（逐处）

| 文件 | 位置 | 改动 |
|---|---|---|
| `executor_adapter.py` | `:137` / `:183` | `IMPLEMENTED_ENGINES` 追加 `'antigravity'` |
| `executor_adapter.py` | 各注册块（参照 `:147-183` 的 workbuddy/zcode） | `ENGINE_METHODS/BINDINGS/DELEGATES/NOTES` 增加 `antigravity`：`usage`/`subagent` 先 `STATE_UNSUPPORTED`，`dispatch` DELEGATED→`antigravity_worker.run_task` |
| `executor_contract.py` | `DESCRIPTIONS`（zcode 条目后） | 新增 `'antigravity'`：`worker`、`runtime`、`session{id_prefix:'modeldesk-agy-', native_state_field:'antigravity', resume:'none'}`、`evidence{native_events.jsonl,native_job,native_proof}`、`isolation`、`recovery` |
| `panel_server.py` | `:3083` | `WORKER_SCRIPTS` 追加 `"antigravity_worker.py"`（不加则进程归属判定不认它） |
| `runtime_paths.py` | 顶部常量区 | `AGY_ENV='MODEL_DESK_AGY'`、`agy()` 探测（显式环境变量 → PATH → 常见安装位置），找不到返回 `UNSET`，与 DSH/PI 同样"不替换、不自作主张" |
| `endpoint_readiness.py` | `:96` native 集合 + `REASONS` | 加 `'antigravity'`；新增两类原因：CLI 未安装、未登录 |

### 4.4 测试

- 新增 `tests/test_antigravity_worker.py`：契约存在、dispatch 委托名真实、只读任务放行/写任务拒绝、cancelled.flag → 取消。
- 扩展 `tests/test_executor_contract.py` 的引擎集合断言（它现在会因第五端而失败，属预期）。
- 受影响的既有测试：`test_task_dispatch.py`、`test_endpoint_readiness.py`、`test_execution_result.py`、`test_approved_plan.py`、`test_delegation_policy.py`（含引擎枚举/组合断言），需同步更新期望值。

---

## 5. 阶段 2：权限分层与保护层

1. **编辑权限**：`kind==='edit'` 才 `approve-all`；否则 `approve-reads` 且非只读请求一律 `reject_once`。
2. **记录保护**：把 `run-dsh.mjs:10-36` 的 `verifyRecordProtection` 移植进 `run-antigravity.mjs`，身份字段改 antigravity 专有（`source='model-desk-record-protection'`、`scope='global'`、绑定父会话 id）。
3. **访问策略**：`endpoint_access.py:11` `PRIVATE_HOME_DIRS` 加 `'.antigravity'`、`'.gemini'`（配置目录）；`:15` 受保护文件名列表加 `'antigravity.json'`、`'antigravity-catalog.json'`。
4. **native guard**：阶段 0 若发现 agy 有原生 hook/白名单通道，按 `workbuddy-native-guard.cjs` 的形态写 `antigravity-native-guard.cjs`；没有则明确记录"仅有 ACP 权限层，无原生 hook"，不假装有。
5. **租约**：`task_leases.py` 需要第五端 lease 字段；跑上游的并行/生命周期相关测试确认不冲突。

---

## 6. 阶段 3：UI、文档、回归

| 文件 | 改动 |
|---|---|
| `panel/app.js:88` | `native` 数组加 `'antigravity'` |
| `panel/app.js:99` | 缩写映射加 `antigravity:'AG'` |
| `panel/app.js:239` | `providerNames` 加 `antigravity:'Antigravity 原生账户'` |
| `panel/app.js:478` | `engineNames` 加 `antigravity:'Antigravity'` |
| `panel/app.js:483` | `MODEL_AGENT_VALUES` 加 `'antigravity'` |
| `panel/app.js:600` | usage 文案分支纳入 antigravity（"原生额度用量未返回 · 费用未知"） |
| `panel/index.html` + `style.css` | 第五张端点卡片与选中态 |
| `docs/ANTIGRAVITY_EXECUTOR.md` | 新建：安装、登录、argv 实测、权限矩阵、限制 |
| `docs/EXECUTOR_CONTRACT.md` | 执行端表格加一行 |
| `README.md` / `CHANGELOG.md` | 安装说明与更新条目 |

回归：`tests/` 全量 + 7 个 JS bundle `node --check` + 四端只读冒烟 + 面板冷启动（`probe_panel_cold_start.py`）。

---

## 7. 风险与回退

| 风险 | 处理 |
|---|---|
| `agy acp` 的实际 argv 形态不确定（注册表写的是 `agy_acp_server.exe`） | 阶段 0 直接用探针定死；三条备选 argv + `--agent` 逃生口 |
| 权限交互导致任务挂起 | `nonInteractivePermissions:'deny'` + 单个任务 timeout，绝不让面板任务无限等待 |
| 费用不可计量 | `usage` 保持 `STATE_UNSUPPORTED`，不估算（与 workbuddy/zcode 口径一致） |
| 首次在 worktree 里运行会弹 workspace/folder-trust 对话框，无人值守会卡住 | 阶段 0 观察它以什么形式出现（ACP permission 还是 TTY 选项）；`nonInteractivePermissions:'deny'` 下必须显式给出"信任本 worktree"的预置，不能靠猜（参考工程 dudu 用屏幕文本匹配来答这类对话框，见 §9） |
| 上下文将满时的行为未知（agy 有原生 hooks，但没有可配置的自动压缩阈值） | 由控制器显式决策（新会话 + 交接 / 续接），对齐 `executor_contract.resend_decision`；不假设存在自动压缩 |
| 版本漂移（agy 升级改变协议） | `runtime_paths.py` pin 已验证版本；升级必须"验证过才接受" |
| 上游再发版把五端注册表结构改了 | 改动集中在注册表与新增文件，不动 `run-dsh.mjs` 与既有四端路径，便于 rebase |
| Google 账户额度/条款 | 用你自己的账户额度；自动化调用量控制在测试范围内 |

---

## 8. 与"路线 B（headless stream-json）"的关系

路线 B 用 `agy -p ... --output-format stream-json`，单进程单任务（`conversation_id` 续聊）。它不需要 ACP 服务器二进制，但权限只能一刀切（`--dangerously-skip-permissions`），事件粒度只有 start/中间/end。

**建议**：以路线 A 为主，阶段 0 若 ACP 不通则改用 B；两者共用同一个 `antigravity_worker.py` 与契约条目，只换 `run-antigravity.mjs` 的内部实现，所以阶段 1 之后的改动不会白做。


---

## 9. 参考工程：catundercar/dudu 的实测结论（2026-11-26 核对）

dudu（MIT，Python 3.9+，0.1.0，创建于 2026-11-12）是同一问题域的另一个实现：一个 PM 会话 + 若干 worker（各自 worktree）+ 持久 ledger + "只把等你处理的事推给你"的 deliverer。它**支持把 Antigravity 当 worker**，但走的是和我们不同的路：把 `agy` 当作 Herdr 桌面 app 里的**终端程序**，往里打字、读屏幕。它的价值不在代码可抄，而在以下几条 `agy` 的**行为事实**，这些是我们在 ACP 路线上必须自己处理、否则会踩的坑。

### 9.1 agy 的落盘布局（可直接用于证据收集）

`mods/pm-dash/skill/scripts/pmlib/events/agy_watch.py` 的文件头写得很明确：

- 数据根：`AGY_DATA_DIR`，默认 `~/.gemini/antigravity-cli`
- 每轮对话实时写入：`<agy_dir>/brain/<conversation-id>/.system_generated/logs/transcript_full.jsonl`，另有精简版 `transcript.jsonl`
- workspace 索引：`<agy_dir>/conversation_summaries.db`（SQLite，按 workspace URI 索引）

对我们的用处：**按任务设 `AGY_DATA_DIR`**（类似我们对 acpx 的 `state_dir`），一次任务的会话数据就落在 run 目录里，`transcript_full.jsonl` 可作为"这条会话确实在跑、跑了什么"的原生证据。但注意契约里"无第二事件通道"的约束——transcript 只作为**证据**写入 `native_events.jsonl` 旁证，不作为任务事件的来源；任务事件仍只来自 ACP/headless 的回包。

### 9.2 hooks 与自动压缩：dudu 的文档说错了一半（已按实测更正）

dudu 的 `references/config.md` 与 `references/pm-playbook.md` 声称 `agy` 不提供 `PreCompact` 钩子、也无可配置的自动压缩阈值，所以长会话只能手动换会话；还说它没有 `UserPromptSubmit` / `Stop` 钩子，只能靠轮询 transcript（其 watcher 默认 1.5s）加终端状态判断轮次结束。

**实测更正（2026-11-26，本仓库 `tasks/antigravity-stage1/worktree` 里的原生适配草稿证明了这一点）**：`agy` 确实有原生 hooks，并且配置写在项目内 `.agents/hooks.json`：

- `PreToolUse`（可用 `matcher: "*"`）+ `PreInvocation` + `PostInvocation` 三类；
- hook 进程从 stdin 收到 `conversationId`、`workspacePaths`、`toolCall{name,args}`，可以返回 `{decision:"force_ask"}`、`{decision:"deny"}` 或 `{terminationBehavior:"terminate"}`；
- 与 hooks 并列的还有配置级权限：`settings.json` 里 `toolPermission: "strict"`、`allowNonWorkspaceAccess: false`、`enableTerminalSandbox: true`、`permissions.deny: ["write_file(*)","command(*)","mcp(*)","read_url(*)","execute_url(*)","unsandboxed(*)"]`。

所以正确结论是：**agy 的权限是可以被程序化约束的（hooks + permissions 规则），不是只能靠屏幕文本猜**；dudu 之所以退回到屏幕解析，是它的终端模型选择，不是 agy 的局限。仍然未知的只有一件事：**上下文自动压缩是否有可配置阈值**——没有证据表明有，所以仍按"上下文耗尽是一等结局、由 `resend_decision` 显式决定新会话或续接"处理。

对我们的用处：第五端的权限分层应当优先用 agy 原生 hooks（`force_ask` 留给用户、`deny` 兜底写操作、`terminate` 用于身份不匹配），并把 hook 事件写成 `native_events.jsonl` 旁证；ACP 的 `onPermissionRequest` 作为第二道。这正是"阶段 2"该做的做法，草稿里已经按这个思路写了 `antigravity-readonly-guard.cjs`。

### 9.3 workspace trust 对话框是真实存在的拦截点

dudu 的 `pmlib/terminals/screen.py` 专门维护了一份对话框文本清单去自动回答，第一组就是文件夹/工作区信任（`trust this folder`、`trust the contents of this directory`、`trust this workspace`、`do you trust` …），注释里明确写了这些是 Claude Code、codex、**agy** 都会问的；还有一份"绝不能自动回答"的黑名单（涉及 `rm -rf`、`sudo`、`git push/reset`、权限/命令确认等一律交回人）。

对我们的用处：

- 我们的面板任务无人盯着，**首次在一个新 worktree 里跑一定可能撞上信任提示**。阶段 0 就要看它在 ACP 里以什么形态出现——如果走 permission 请求，那就是一次结构化的 `onPermissionRequest`，我们给"信任本任务 worktree"的显式策略即可；如果它只走 TTY，那路线 A 必须保证 `nonInteractivePermissions: 'deny'` 下不会挂死，而是明确失败并给出可操作的结论。
- 反向结论：**我们选 ACP/headless 而不是"往 TUI 里打字"是对的**。dudu 不得不维护屏幕文本解析才能安全地自动答题，那是脆弱的一层；ACP 的权限回包是结构化通道，能把这层脆弱性消掉。

### 9.4 卡住（stall）的分类值得抄

dudu 的 deliverer 对"没有 hooks 的 agent"（pi、agy）的停摆判定是这样分的（`references/herdr-tui.md`）：终端退出/被移除；停在提示上（blocked）；报错（error）；**结束了一轮但没汇报**；仍在启动（3 分钟内不判）。每类都等一个 5 秒宽限，且只报一次；无法判断时给"分类结论"而不是甩原始屏幕。

对我们的用处：这正是我们 `outcome_unknown` / `stall` 需要的行为规格。第五端的 worker 应当把"进程退出但没拿到 result"映射成 `outcome_unknown`（不是失败、也不是成功），并写清是哪一类停摆，供面板给出一句话结论。这条建议同时适用于现有四端，属于顺手可做的对齐。

### 9.5 它**没有**证明的事（避免过度外推）

- dudu 没有通过 CLI/ACP 驱动 agy，它是往 Herdr 终端里打字；所以它不能证明 `agy acp` 的 argv 形态，也不能证明 headless 的 `stream-json` 行为。这些仍要由阶段 0 的探针来定。
- dudu 的 `pm.py session` 桥对 agy 报告 "not supported"，那是它自己终端模型的限制，不是 agy 不能续接——`agy` 官方提供 `--continue` / `--conversation <id>`。
- dudu 不给 agy 显示上下文用量（其项目视图对 agy worker 省略 context 列），与我们"usage 保持 unsupported、不估算"的口径一致，可作为又一条旁证。

### 9.6 架构层可借鉴的一条

dudu 的 ledger 事件类型（`claim` / `start` / `dispatch` / `review` / `escalate` / `rotate` / `stall` / `report`）与我们 `task_status` + `execution_result` 的词汇表高度同构，但多了一个我们没有显式表达的 **`rotate`**（换会话继续同一任务）与 **`stall`**（停摆分类）。第五端落地时，建议顺带把这两类在任务状态视图里显式化——它们现在隐含在 `resend_decision` 和 `outcome_unknown` 里，加了以后面板能直接说"这个任务换了会话继续"或"它停在权限提示上"。
