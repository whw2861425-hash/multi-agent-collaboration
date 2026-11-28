# Antigravity 主脑与应用侧栏

本目录提供面向原生 Antigravity 的项目范围配置与工作区插件生成器 [`prepare_modeldesk.py`](prepare_modeldesk.py) 及使用指引。依据官方 Antigravity MCP 文档（[Antigravity CLI MCP](https://antigravity.google/docs/cli/mcp/)）与 MCP Apps 文档（[Antigravity MCP Apps](https://antigravity.google/docs/mcp-apps)），Antigravity 支持项目工作区 `.agents/mcp_config.json` 与工作区级插件 `.agents/plugins/<插件名>/`（含 `plugin.json` 与 `mcp_config.json`）；本入口直接复用工作台既有的 `.local-worker/brain_mcp_server.py --host antigravity` 以及公共候选、路由预览、派发、状态、交付、独立验收、整改、集成与计划接口。

本入口用于**把 Antigravity 作为主脑**，与工作台中的 Antigravity 隔离执行端（`antigravity_worker.py`）完全分离。不要把本配置或插件注册进任何隔离执行 worker。

## 前提与安全边界

- 已按 [安装与配置](../../docs/INSTALL.md) 准备好本机模型工作台及其 Python 虚拟环境（`.local-worker\venv\Scripts\python.exe`）。
- 初始化、列工具与 `brain_preflight` 不会启动服务。显式打开 App 侧栏可复用或启动本机工作台。只使用 CLI 主脑工具时，先运行 `.\打开模型工作台.ps1 -NoBrowser`。
- `prepare_modeldesk.py` 只核对用户传入的本机绝对工作台目录、Python 解释器和目标项目目录（支持 Windows 含空格路径）：
  - 默认（不传 `--output` / `--plugin-output`）只向标准输出打印 `mcpServers` JSON，不写入任何文件；
  - 传入 `--output` 时只创建那一个尚不存在的文件（已有文件返回退出码 `3`，拒绝覆盖）；
  - 传入 `--plugin-output` 时只创建那一个尚不存在的自包含工作区插件目录，并在其中写入 `plugin.json`、`mcp_config.json`、`assets/logo.svg`、`skills/model-desk-brain/SKILL.md` 与 `README.md`（已有目录或文件返回退出码 `3`，拒绝覆盖）；`--output` 与 `--plugin-output` 互斥。
- 它**不会**读取、覆盖或修改真实 Antigravity 全局设置（`~/.gemini` / `~/.antigravity`）或其他宿主/账号配置，不会启动服务，不会安装全局插件，也不会向隔离执行器注册任何 MCP。

## 生成项目范围 `mcp_config.json`

以下示例路径均为占位（含空格路径可直接工作），请替换为你本机的真实绝对路径。

### 1. 默认只读模式（未绑定会话：`unknown`）

未提供显式会话绑定时，生成配置固定使用 `--session-binding unknown`。此时主脑可以连接工作台、执行 `brain_preflight`、查看真实候选与路由预览、只读查询同项目历史，但所有变更工具（派发、验收、整改、集成、计划变更等）均保持拒绝：

```powershell
$workbench = 'D:\My Apps\Model Desk'
$python    = Join-Path $workbench '.local-worker\venv\Scripts\python.exe'
$project   = 'D:\My Projects\Demo App'

& $python (Join-Path $workbench 'integrations\antigravity\prepare_modeldesk.py') `
  --workbench $workbench `
  --python $python `
  --project $project
```

不传 `--output` 时，脚本不会写入任何文件，直接输出标准 `mcpServers` JSON，便于审查或手动合并进已有的工作区 `.agents/mcp_config.json` 或插件 `mcp_config.json`。

### 2. 显式用户责任绑定模式（`user_bound`）

需要由 Antigravity 发起派发、独立验收或整改时，必须同时显式传入 `--session-binding user_bound` 与专用 `--session-id`（以及可选的 `--owner`）。本入口不接受 `host_verified`：

```powershell
$workbench = 'D:\My Apps\Model Desk'
$python    = Join-Path $workbench '.local-worker\venv\Scripts\python.exe'
$project   = 'D:\My Projects\Demo App'
$agentsDir = Join-Path $project '.agents'

# 如目标项目尚无 .agents 目录，先由用户显式创建；若 mcp_config.json 已存在，生成器会拒绝覆盖
New-Item -ItemType Directory -Path $agentsDir -Force | Out-Null

& $python (Join-Path $workbench 'integrations\antigravity\prepare_modeldesk.py') `
  --workbench $workbench `
  --python $python `
  --project $project `
  --owner 'antigravity-main' `
  --session-binding user_bound `
  --session-id 'demo-app-session-1' `
  --panel-url 'http://127.0.0.1:8765' `
  --output (Join-Path $agentsDir 'mcp_config.json')
```

- 如果 `.agents/mcp_config.json` 已经存在（例如已有其他 MCP 服务），生成器返回退出码 `3` 并保留原文件；请省略 `--output` 生成 JSON，再手动将 `mcpServers.model_desk_brain` 条目合入原文件。
- 使用插件 `mcp_config.json` 时采用完全相同的 `mcpServers` JSON 结构；不要将包含本机绝对路径与本地责任绑定的文件提交到公共插件仓库。
- **不要把 `.agents/mcp_config.json` 或 `.agents/plugins/` 提交到项目 Git 仓库**（建议加入 `.git/info/exclude` 或 `.gitignore`）。除避免泄露本机绝对路径外，工作台的 Antigravity 隔离编辑执行端（`antigravity_worker.py`）也会在独立 Git worktree 中拒绝含未受控 `.agents/mcp_config.json` 或 `.agents/plugins` 的工作树，并始终在其独立执行 profile 中禁用 `mcp(*)`。

## 在 Antigravity App 打开模型工作台

Antigravity App 2.34 及以上支持对话侧栏。先在目标项目的 `.agents\plugins` 下生成工作区插件目录。

```powershell
$workbench = 'D:\My Apps\Model Desk'
$python = Join-Path $workbench '.local-worker\venv\Scripts\python.exe'
$project = 'D:\My Projects\Demo App'
$plugins = Join-Path $project '.agents\plugins'
New-Item -ItemType Directory -Path $plugins -Force | Out-Null

& $python (Join-Path $workbench 'integrations\antigravity\prepare_modeldesk.py') `
  --workbench $workbench --python $python --project $project `
  --plugin-output (Join-Path $plugins 'model-desk-brain')
```

生成器会创建自包含插件包：`plugin.json`、`mcp_config.json`、`assets/logo.svg`、`skills/model-desk-brain/SKILL.md` 与 `README.md`。插件仅注册到配置指定的项目，通过 `brain_host_adapters` 与 `workbench_mcp_app` 解耦运行，不依赖 Codex 或 DSH 模块。生成器拒绝覆盖已有目录，`--plugin-output` 不可与 `--output` 同时使用。本机生成的目录可加入 `.git/info/exclude`。

1. 在 Antigravity App 中打开目标项目的一条会话。若是刚加入的工作区插件，重开应用后进入该项目会话。
2. 在对话的 **⋯ → 插件 → 模型工作台** 打开侧栏。概览中的插件菜单和侧栏的 **+** 菜单也可以打开。也可让模型调用 `open_model_desk`。Antigravity 会按需读取工具定义，并可能在首次调用时弹出工具使用确认。
3. 在侧栏查看固定项目的任务和模型状态、预览路由。需要 Antigravity 主脑派发或验收时，可在插件生成参数中显式指定 `--session-binding user_bound --session-id <id>`，随后使用主脑 MCP 工具。

[Antigravity MCP Apps](https://antigravity.google/docs/mcp-apps) · [工作区插件安装](https://antigravity.google/docs/plugins?app=antigravity)

## 在原生 Antigravity 中的使用指引

1. **先显式启动工作台**：在工作台目录运行 `.\打开模型工作台.ps1`（或 `-NoBrowser`），在浏览器工作台确认项目目录、协作总开关、执行端卡片、执行模型与付费/预算设置。
2. **在目标项目打开原生 Antigravity**：确认 Antigravity 已加载该项目的 `.agents/plugins/<插件名>/` 工作区插件（或 `.agents/mcp_config.json`），发现 `model_desk_brain` 提供的固定主脑工具。在 CLI 中可通过 `/mcp` 打开原生连接面板核对工作区条目。
3. **首轮预检与真实候选说明**：首轮对话先调用 `brain_preflight`（不调用执行模型、不派发任务），并在首轮回复展示共享 `user_signal.text` 与真实候选：
   - `🟢 多 Agent 协作已就绪`（`state=ready`）：已连接、协作总开关开启、`user_bound` 已绑定且当前范围有可派发执行模型；
   - `🟡 协作已连接`（`state=no_executor`）：已连接且开关开启，但当前范围没有可派发模型；
   - `⚪ 协作已关闭`（`state=disabled`）：协作开关关闭，本轮不自动派发；
   - `🔴 协作未就绪`（`state=unavailable`）：未取得派发权限（例如默认 `unknown` 绑定）或无法读取开关。
4. **复用公共协作流程**：
   - 选型与预览：用 `brain_candidates` 查看真实候选，用 `brain_route_preview` 按显式 `model_id` 预检路由、连接证据、可用备选与并行/串行原因。
   - 异步派发：用 `brain_dispatch`（显式 `request_id` 与 1–20 条 `acceptance`）提交任务；同 `request_id` 同内容幂等复用，响应丢失时先调用 `brain_request_status` 核对，不换 ID 重派。
   - 读取与独立验收：用 `brain_status` / `brain_delivery` 只读查看进度与交付（不等待模型）。`completed` 不等于 `accepted`；主脑必须独立检查实际改动与测试证据后调用 `brain_review`，需要修正时至多调用一次 `brain_rework`。
   - 工作台重启后旧连接能力失效，需重新显式调用 `brain_connect` 或 `brain_preflight`。

## 会话身份与完成通知

- `user_bound` 是用户配置的责任归属。同一插件配置应用于该项目中使用它的会话，原生聊天身份核实仍待支持。
- 主脑通过 `brain_status` 或 `brain_delivery` 查询派发结果。Antigravity 原生完成通知与自动唤醒仍待支持。
- Antigravity CLI 使用文本 MCP 工具。需要编辑工作台设置时可在浏览器使用本机工作台。
