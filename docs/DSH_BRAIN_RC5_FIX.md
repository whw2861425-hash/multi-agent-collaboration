# DSH 0.2.2-rc.5 主脑入口 404 修复（2026-11-27）

## 现象

点击 DSH 侧边栏「打开模型工作台」提示：

> 模型工作台未就绪：transport failure for /api/model-desk-dsh-brain/open: HTTP 404。可手动重试；无需启动 Codex。

工作台本身（`http://127.0.0.1:8765`）正常；该 404 发生在 DSH 插件侧的原生入口路由，不是面板服务。

## 根因

已安装的 `model-desk-dsh-brain` 0.2.19 构建于 2026-11-26 21:24，其 `index.cjs` 的 `hostReady()` 要求：

```js
ctx.agents && typeof ctx.agents.roots === 'function'
```

本机 DSH 0.2.2-rc.5 的 `dsh-agent/lib/index.js` 只提供 `register()` / `get(id)` / `list()`，没有 `roots`。于是插件在 `apply` 早期直接返回，`/api/model-desk-dsh-brain/open` 从未注册，侧栏点开必然 404。

源码在 2026-11-26 23:03 已修（`hostReady` 不再依赖 agents，新增 `agentsReady()` 接受 `list` 或 `roots`，并加 `ctx.inject(['agents'])` 兜底与巡扫），但一直是**未打包、未安装**状态（包和源码都仍声明 0.2.19）。

离线探针在真实 Cordis + Connection 公共代码下复现：旧包只在探针提供 `roots` 时通过；改为仅 `list/get` 时失败 `real Cordis registration, delayed=false / 0 !== 1`，与线上“路由数 0”一致。源码修复版在两种形态下都通过。

## 本次修复

- `integrations/dsh-brain/index.cjs`：恢复“既有会话同步挂载”语义——`bindExistingRoots` 改为 `async` 并在 `apply` 中 `await`；注入与 2 秒兜底路径也 await 绑定。否则修复后旧会话会短暂无工具，仓库插件测试 18 项因时序失败。
- `.local-worker/tests/test_dsh_brain_plugin.cjs`：把一条过时断言改成“roots() 抛错时仍保留 `agent/created` 监听”，与“后续会话可恢复绑定”的设计一致。
- 一键脚本 `修复DSH工作台入口.ps1` 先核对 DSH 已退出、旧收据归属和后台身份，再按旧收据卸载。脚本在 `%LOCALAPPDATA%\ToolConfigs\ModelDesk` 下新建准备目录，用官方 CLI 联网安装并核查结果，最后可选择启动 DSH。

## 离线验证

- 真实 Cordis 探针（`{roots,get}` 与 `{list,get}` 两种 agents 形态、两种启动顺序、依赖替换、新会话无 agent）：全部通过。
- `node --test .local-worker/tests/test_dsh_brain_plugin.cjs`：27/27 通过。
- `node .local-worker/tests/test_dsh_brain_sidebar.cjs`：13 项通过。
- Python：`test_dsh_brain_plugin.py` 12 通过 1 跳过；`test_dsh_brain_desktop.py` 45 通过。
- 打包演练：`dsh_brain_desktop.py prepare` 用假 home 生成 `plugin.tgz`(sha256 `a4bd98c6a8a44bec4f6df4b4a3ccb440b1ae5f08acb5220c57441a9fda49ee7a`)，解包后 `await bindExistingRoots(ctx)`、`agentsReady`、client 来源占位符替换均符合预期。

## 安装（需要完全退出 DSH）

```powershell
# 确认 DSH 已完全退出后，在 PowerShell 7 中执行
pwsh -NoProfile -File "D:\multi-agent-collaboration\修复DSH工作台入口.ps1"
```

- `-CheckOnly` 只检查前置条件并打印计划，不修改任何文件或注册表。`-NoStart` 会在安装确认后跳过启动 DSH。
- 脚本会使用旧安装收据 `%LOCALAPPDATA%\ToolConfigs\ModelDesk\dsh-brain-20261126-212437-88fc2feb` 卸载旧包；旧目录与收据保留，不覆盖。
- 安装前要求工作台正在运行且提供匹配的 `describe` / `/api/host-account` 接口（当前 8765 已满足）。
- 安装会写入用户环境变量 `MODEL_DESK_DSH_BRAIN_CONFIG`，不改 PATH、账号或其他插件；已运行的 DSH 不会继承，必须重启。
- 安装完成后可直接启动 DSH，点侧栏入口验证。

## 回滚

```powershell
D:\multi-agent-collaboration\.local-worker\venv\Scripts\python.exe D:\multi-agent-collaboration\.local-worker\dsh_brain_desktop.py uninstall --directory "%LOCALAPPDATA%\ToolConfigs\ModelDesk\dsh-brain-<时间戳>-fix"
```

卸载后即回到“无主脑插件”状态，不会恢复旧的 404 版本；旧收据保留为证据。

## 限制

- 本机已验证 rc.5；其他 DSH 版本需重新跑探针后再安装。
- 插件重装生效需要 DSH 完全退出并重开，会中断当前会话。
- 入口路由注册成功与否以重启后的实际点击为准；离线探针只能证明注册路径不再被禁用。
