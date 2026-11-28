# Codex 独立主脑插件

本目录提供与 DSH、Antigravity 及旧全局 CLI 规则解耦的 **Codex 独立主脑插件生成器** [`prepare_codex_brain.py`](prepare_codex_brain.py)。它直接复用宿主中立的 `.local-worker/brain_mcp_server.py --host codex --role brain`，使 Codex 无需依赖全局 `~/.codex/AGENTS.md` 或 CLI 脚本即可通过独立插件完成：

- 首轮预检与状态信号（`brain_preflight`）
- 真实候选与路由预览（`brain_candidates`、`brain_route_preview`）
- 异步任务派发与幂等查询（`brain_dispatch`、`brain_request_status`）
- 状态/交付读取与独立验收/一次整改（`brain_status`、`brain_delivery`、`brain_review`、`brain_rework`）
- 多阶段计划与多分支集成验收（`brain_plan`、`brain_integrate`、`brain_accept_integration`、`brain_finalize`）
- 可选的协商式内联只读工作台视图（当 Codex 客户端协商 `openai/ui` MCP Apps 能力时自动挂载 `codex_brain_app`）

## 与旧入口的关系

- 原有 `.local-worker/codex_mcp_server.py`（全局可切换项目工作台界面）与既有 CLI 规则模板保持兼容，互不覆盖。
- 本插件仅面向固定项目的 Codex 主脑协作，不依赖 DSH 或 Antigravity 模块，也不修改 `~/.codex/config.toml` 或 `~/.codex/AGENTS.md`。

## 生成独立插件包

### 1. 默认只读模式（`unknown`）

```powershell
$workbench = 'D:\My Apps\Model Desk'
$python    = Join-Path $workbench '.local-worker\venv\Scripts\python.exe'
$project   = 'D:\My Projects\Demo App'

& $python (Join-Path $workbench 'integrations\codex-brain\prepare_codex_brain.py') `
  --workbench $workbench `
  --python $python `
  --project $project
```

不传 `--output` / `--plugin-output` 时仅向标准输出打印 JSON 与 Codex TOML 片段，不写入任何文件。

### 2. 生成可派发与独立验收的完整插件目录（`user_bound`）

```powershell
$workbench = 'D:\My Apps\Model Desk'
$python    = Join-Path $workbench '.local-worker\venv\Scripts\python.exe'
$project   = 'D:\My Projects\Demo App'
$plugins   = Join-Path $project '.codex-plugins'
New-Item -ItemType Directory -Path $plugins -Force | Out-Null

& $python (Join-Path $workbench 'integrations\codex-brain\prepare_codex_brain.py') `
  --workbench $workbench `
  --python $python `
  --project $project `
  --owner 'codex-main' `
  --session-binding user_bound `
  --session-id 'demo-app-codex-1' `
  --panel-url 'http://127.0.0.1:8765' `
  --plugin-output (Join-Path $plugins 'model-desk-codex-brain')
```

生成的目录包含五个文件。

- `.codex-plugin/plugin.json` 声明插件及其技能和 MCP 配置路径。
- `.mcp.json` 由 Codex 加载插件时读取并注册主脑 MCP 服务。
- `codex_mcp.toml` 供单独配置 MCP 服务使用。
- `skills/model-desk-brain/SKILL.md`：主脑协作与独立验收指引
- `README.md`：本机接入说明

将输出目录加入 Codex 的本地插件市场后安装。旧版生成目录请重新生成到新位置，再更新市场条目的路径。

## 安全边界

- 拒绝覆盖已有文件或目录（退出码 `3`），拒绝写入 `.model-desk`、`.codex`、`.gemini`、`.antigravity`。
- 初始化与列工具不启动工作台后台；先显式运行 `.\打开模型工作台.ps1 -NoBrowser`，再通过 `brain_preflight` / `brain_connect` 连接。
- 请将生成的本机插件目录加入 `.git/info/exclude`，切勿提交到 Git 仓库。
- 当前独立主脑插件使用显式 `user_bound` 责任绑定，不伪造宿主原生会话核实，也不暴露未验证的原生完成唤醒（`brain_wait` / `brain_wakeup_probe`）。
