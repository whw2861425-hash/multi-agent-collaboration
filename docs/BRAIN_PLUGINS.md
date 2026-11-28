# 三个主脑的解耦插件

工作台支持 Codex、DSH、Antigravity 三种原生主脑。三者各自提供独立插件，互不依赖：一个插件未安装或被禁用，不影响另外两个。主脑插件只接入主脑侧，不注册进任何隔离执行 worker。

## 总览

| 主脑宿主 | 插件目录 | 入口 | 安装目标 | 权限模式 | 当前状态 |
| --- | --- | --- | --- | --- | --- |
| Codex | `integrations/codex-brain/` | `prepare_codex_brain.py` | 项目下 `.codex-plugins/<插件目录>`，加入 Codex 本地插件市场后安装 | 默认只读 `unknown`；显式 `--session-binding user_bound` 才可派发/验收/整改 | 源码候选：生成器与结构检查通过，真实安装需本机确认 |
| DSH | `integrations/dsh-brain/` | `tools/cli.cjs` 或 `.local-worker/dsh_brain_desktop.py` | DSH desktop 主脑 profile 与一条 User 环境值 `MODEL_DESK_DSH_BRAIN_CONFIG`（不装进 DSH/Pi 执行器） | 无配置时未启用；启用后由当前原生会话派生 `user_bound` 绑定，派发仍受工作台协作开关门禁 | 0.2.20 源码包：离线检查通过，真实重装与原生 GUI 未在本环境执行 |
| Antigravity | `integrations/antigravity/` | `prepare_modeldesk.py` | 项目 `.agents/mcp_config.json` 或 `.agents/plugins/<name>/` 工作区插件 | 默认只读 `unknown`；显式 `--session-binding user_bound` 才可派发/验收/整改 | 源码候选：生成器与结构检查通过，真实安装需本机确认 |

## 架构：一个中立核心，三个适配层

三个插件共享工作台宿主中立的核心，不互相依赖对方的全局规则、CLI 配置或模块。

- **宿主中立核心**（`.local-worker/`）：`brain_mcp_server.py` 提供独立 stdio MCP 入口与固定主脑工具；`brain_host_adapters.py` 统一注册各宿主适配器；`workbench_mcp_app.py` 打包公共工作台 UI 与回环代理。候选、路由预览、派发、请求幂等、状态/交付读取、独立验收、整改、集成与计划复用同一套 `brain_gateway` / `brain_requests` / `delegation_policy` 与项目记录隔离。
- **三个适配层**（`integrations/`）：每个插件目录维护自己的宿主适配与打包/配置生成器，只通过 `--host codex|dsh|antigravity` 区分接入宿主。

三者独立安装、独立配置、独立启用，不共享全局规则：Codex 插件不依赖也不修改 `~/.codex` 全局规则与 `config.toml`；DSH 插件只写自己的 desktop 主脑 profile 与唯一一条配置环境值，不改其他插件或通用全局规则；Antigravity 插件只写项目 `.agents/`，不触碰 `~/.gemini` / `~/.antigravity`。跨宿主不可冒用所有权验收或整改他人任务。

## 各插件安装与使用

先显式启动工作台（安装、初始化与列工具都不启动任何服务；Codex / Antigravity 的预检只连接已运行的工作台）：

```powershell
.\打开模型工作台.ps1 -NoBrowser
```

以下命令中的路径均为占位，请替换为你本机的真实绝对路径。

### Codex

用 `prepare_codex_brain.py` 生成独立 MCP 插件目录（不传 `--plugin-output` 时只向标准输出打印 JSON 与 TOML 片段，不写文件）：

```powershell
& <工作台>\.local-worker\venv\Scripts\python.exe `
  <工作台>\integrations\codex-brain\prepare_codex_brain.py `
  --workbench <工作台> --python <Python路径> --project <项目> `
  --owner <主脑名> --session-binding user_bound --session-id <会话ID> `
  --panel-url http://127.0.0.1:8765 `
  --plugin-output <项目>\.codex-plugins\model-desk-codex-brain
```

把生成的目录加入 Codex 本地插件市场后安装；不带 `--session-binding` 时为只读 `unknown`。生成目录不要提交到 Git。详见 [Codex 插件 README](../integrations/codex-brain/README.md)。

### DSH

从仓库源码用 `tools/cli.cjs`（或 `.local-worker/dsh_brain_desktop.py`）依次 prepare / check / install；安装前等待执行任务结束并完全退出 DSH：

```powershell
node integrations/dsh-brain/tools/cli.cjs prepare --output <资料目录> `
  --workbench <工作台> --python <Python路径> --executable <DSH可执行文件> --home <DSH_HOME>
node <插件目录>/tools/cli.cjs check --directory <资料目录>
node <插件目录>/tools/cli.cjs install --directory <资料目录>
```

`prepare` 只能从仓库源码运行；已安装插件副本自带的 CLI 只用于 `check` / `uninstall`；不得在 DSH 侧栏内执行安装、升级或卸载。资料目录中的 `plan.json`、收据等需保留，不应公开发布。安装、升级与卸载细节见 [DSH 使用说明](DSH_USAGE.md) 与 [DSH 插件 README](../integrations/dsh-brain/README.md)。

### Antigravity

用 `prepare_modeldesk.py` 生成项目 `.agents/mcp_config.json` 或自包含工作区插件（两者互斥，均拒绝覆盖已有文件）：

```powershell
& <工作台>\.local-worker\venv\Scripts\python.exe `
  <工作台>\integrations\antigravity\prepare_modeldesk.py `
  --workbench <工作台> --python <Python路径> --project <项目> `
  --owner <主脑名> --session-binding user_bound --session-id <会话ID> `
  --output <项目>\.agents\mcp_config.json
  # 或改为 --plugin-output <项目>\.agents\plugins\model-desk-brain
```

在 Antigravity App 的对话 ⋯ → 插件菜单打开侧栏；不带 `--session-binding` 时为只读 `unknown`。不要把含本机绝对路径与责任绑定的 `.agents/` 配置提交到项目 Git（建议加入 `.git/info/exclude`）。详见 [Antigravity 插件 README](../integrations/antigravity/README.md)。

## 安全边界

- **默认只读，变更需显式绑定**：Codex / Antigravity 生成配置默认 `unknown`——未显式绑定时，派发、验收、整改、集成、计划变更等全部拒绝，只允许连接、预检、查看候选与路由预览、只读查询同项目历史，显式 `--session-binding user_bound` 才开启变更。DSH 插件没有 `unknown` 生成模式：无配置时保持未启用；启用后由当前原生会话派生 `user_bound` 绑定，首个绑定固定，会话或项目漂移即拒绝。
- **`user_bound` 是显式用户绑定**：Codex / Antigravity 需要用户在生成配置时显式传入专用 `--session-id`；DSH 不从配置读取会话归属，由当前原生会话在运行时派生。三者都不接受 `host_verified`，不伪称宿主已核实会话身份。
- **不自动启动服务**：安装、加载、初始化与列工具都不启动任何服务；Codex / Antigravity 的预检只连接已运行的工作台，需要先显式运行 `.\打开模型工作台.ps1 -NoBrowser`。DSH 插件按其 README 约定，新会话首次预检可在工作台后台未运行时先确保本机面板服务启动（不启动执行模型、不派发任务）；DSH 侧栏只打开工作台页面，不执行安装。
- **不修改其他宿主/通用全局规则**：Codex 插件不写 `~/.codex` 全局规则与 `config.toml`；Antigravity 插件只写项目 `.agents/`，不触碰 `~/.gemini` / `~/.antigravity`；DSH 安装器只按收据写自己的 desktop profile 与唯一 User 环境值 `MODEL_DESK_DSH_BRAIN_CONFIG`（卸载按收据清除），不改其他插件或通用全局设置；三者都不注册进任何隔离执行 worker。
- **不写入密钥与运行时记录**：拒绝覆盖已有目标——Codex / Antigravity 生成器以退出码 `3` 失败，DSH 安装器（`prepare` / `install`，`tools/cli.cjs` 原样转发该退出码）以退出码 `1` 失败；各入口都拒绝写入 `.model-desk` 等记录目录，不读取认证文件；生成的本机插件目录与配置不应提交或公开发布。
- **失败不重试**：响应丢失或结果未知时不换 `request_id` 重派；幂等回执只能取回原结果，未知不追认为成功。
- **`completed` 不等于 `accepted`**：执行器报告完成只是执行状态；主脑必须独立检查实际改动与证据后调用 `brain_review`，需要修正时至多一次 `brain_rework`。

## 验证状态与限制

- **DSH**：0.2.20 源码包，离线检查（安装资料准备、配置生成、CLI 转发与包结构核对）通过；真实重装与原生 GUI 未在本环境执行，安装后的侧栏可见性与本机账户权限需使用者自行确认。
- **Codex / Antigravity**：生成器与生成结构检查为源码候选；离线检查不代表真实宿主安装、插件市场或工作区插件可见性已实测通过。
- 离线检查不能当作实机通过；「原生入口/侧栏可见性」需使用者在自己的界面里确认。共享行为与各宿主适配边界见 [跨宿主功能清单](CROSS_HOST_FEATURES.md)，通用核心首版边界见 [多主脑通用接口](MAIN_BRAIN_CORE.md)。

三个插件的详细说明与最新状态见各自 README：[Codex](../integrations/codex-brain/README.md) · [DSH](../integrations/dsh-brain/README.md) · [Antigravity](../integrations/antigravity/README.md)。DSH 安装、升级与卸载命令见 [DSH 使用说明](DSH_USAGE.md)。
