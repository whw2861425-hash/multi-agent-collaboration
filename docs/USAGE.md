# 使用说明

本文件补充 `README.md` 里的日常操作，重点说明新手界面操作流程、每模型默认执行 Agent、精简目标进度和离线检查。

在 DSH 原生聊天里使用主脑协作，请先看 [DSH 安装与使用](DSH_USAGE.md)；安装计划、更新/卸载和异常通知也在该指南中。开发历史及逐次证据另保留在 [DSH 实现记录](DSH_BRAIN_PLUGIN.md)。

在 Antigravity 中接入最小可移植主脑 MCP 入口（支持项目工作区 `.agents/mcp_config.json` 与插件 `mcp_config.json`），请看 [Antigravity 主脑 MCP 接入指引](../integrations/antigravity/README.md) 与配置生成器 `integrations/antigravity/prepare_modeldesk.py`。该入口复用 `brain_mcp_server.py --host antigravity` 与共享 `brain_preflight.user_signal` 首轮说明真实候选；默认 `unknown` 只读并拒绝变更，显式 `user_bound` 按项目与责任约束生效，不修改真实 Antigravity 设置、不自动启动服务、不注册进隔离执行器；原生聊天身份、通知和内联显示尚无实际证据，真实 CLI/GUI 测试另行处理。

## 界面操作说明（新手）

第一次打开本地面板（`.local-worker/panel`）时，可以随时点击右上角 **「使用说明」** 打开内置指南（含 30 秒上手、界面地图、任务与验收、预算与权限、DSH 主脑、常见问题，各节均可一键跳到对应操作区）。

### 四步快速上手

1. **选择项目**：点击顶部 **「选择项目」**，在系统文件夹选择器里选中本机真实项目目录。工作台不会猜测服务目录，任务记录按项目分别保存在该项目下的 `.model-desk`。
2. **配置执行端与模型**：在 **「执行端」** 区启用需要的执行端，点击 **「＋ 添加模型」** 配置本地自建服务或线上 API 模型；原生登录账户执行端（WorkBuddy / ZCode / Codex / Antigravity）在卡片的 **「参数设置 → 模型与连接」** 中配置模型。其中 Codex 与 Antigravity 支持在同一执行端同时登记多个原生模型（Codex 明确输入如 `Sol` / `Astra` 等模型 ID 并诚实标记账户是否已验证；Antigravity 从本机真实目录选择 Gemini 与 Claude 等型号），无需每次切换卡片当前模型即可分别手动派发和参与自动候选。
3. **分派任务**：点击右上角主按钮 **「＋ 分派任务」**，可选用 **「只读调查」「代码修改」「测试」** 可调整模板起草任务（套用模板不会覆盖你已改过的提示词，也不会悄悄放宽文件清单、权限约束或续接条件），填写目标、保留行为与验收条件。如需提前确认候选模型与权限，可展开 **「任务要求与路由预览」** 点击 **「预览选择 · 不调用模型」**（仅本地只读判断，展示选择结果、每个相关候选的可选/排除原因、实际解析的模型与执行 Agent、任务访问权限及无候选具体原因，不发起模型请求、不派发、不替换模型、不自动重试）。
4. **等待与独立验收**：在 **「任务动态」** 查看执行进度、回复、改动文件与日志。注意 **执行完成（`completed`）≠ 验收通过（`accepted`）**——执行器结束后，仍需由主脑或人工检查实际改动与测试结果，再完成独立验收。

### 界面分区与空状态引导

- **新手三步引导条**：首次打开，或当前未选项目、无可用模型、无任务时，页面顶部协作栏下方会显示三步引导条与快捷按钮；点击 **「关闭引导」** 后状态保存在本机浏览器 `localStorage`，之后可在 **「使用说明」** 底部点击 **「重新显示新手引导条」** 恢复。
- **空状态快捷入口**：未选项目、无模型或当前筛选无任务时，列表区会说明原因并提供直接操作按钮，避免空白卡住。
- **任务状态图例**：任务列表上方提供状态区分提示，明确区分 **「执行中」**、**「等待 / 待恢复」**、**「执行完成 · 待验收」**、**「已独立验收」** 与 **「失败 / 退回」**。
- **顶部额度 / 余额条**：标准 / Codex 视图显示 GPT / Codex 共享额度；从 DSH 右侧栏入口打开（`?host=dsh`）时显示 DSH 官方登录账户余额快照，与执行模型 API Key 余额分开。DSH 右侧栏入口需已安装插件；点击后由插件按需启动或复用同目录工作台，导入插件本身不启动服务。

### 分派与预算的常见选项（界面内均有 `?` 提示）

- **任务模板（只读调查 / 代码修改 / 测试）**：分派窗口顶部提供三个可调整模板，仅作为可继续修改的起步参数与提示词骨架。套用模板时保留用户已改过的提示词、文件清单、严格文件约束（`declared_files`）、手动选择的只读模式（`chat`）与续接原任务的全部锁定条件，不会静默覆盖或放宽权限，也不改手动模型或执行 Agent 绑定。
- **路由预览（只读）**：共享 `/api/route-preview` 与主脑 `brain_route_preview` 沿用既有路由排序与校验规则，在正常与失败分支均给出选择结果、已观察连接状态、通过全部硬校验的只读可用备选、共享资源与当前容量的串行/并行原因、每个相关候选的可选/排除原因、实际解析出的模型与执行 Agent、任务访问权限及无候选时的具体原因：
  - **已观察连接状态**：复用 `connectivity_verdict` 的 900 秒失败新鲜度与过期规则，以及已有历史任务的连接类故障分类；仅展示系统已经观察到的连接检查、本地通道或历史任务事实，未测试或未实测远端均如实保留“未知”，不新增模型推测、网络探测或全局熔断。
  - **只读可用备选**：所有备选均须通过现有的范围、端点开关、就绪状态、预算、付费/原生硬上限授权、能力复杂度、连接新鲜度与工作区校验，超限或硬拒绝候选不会露为可用备选；手动指定、续接与整改始终保持原绑定，不静默备用切换、不自动重发、不改写费用选项。
  - **共享资源与并行容量解释**：在路由预览与执行端“就绪诊断”页签统一展示当前全局并发上限（默认 1）、已占用容量与占用任务、同账号/同后端共享互斥原因（如 Codex 与 Antigravity 同账号多模型串行、同公开后端地址互斥、开启金额上限时付费任务串行、未隔离编辑独占项目锁），同时明确标示其他独立端点与隔离 Git 工作区保留的可并行语义，不放宽共享账户互斥或改动并发默认。
  - Codex 与 Antigravity 已勾选参与自动候选的多个原生模型会同时纳入评估并展示具体模型身份与排除原因。
- **Codex / Antigravity 同端点多原生模型**：
  - 在卡片的 **「参数设置 → 模型与连接」** 中，可连续登记多个原生模型，分别用于手动派发或勾选「参与自动候选」，不用每次切换卡片当前模型。卡片同时展示当前模型与参与自动候选的模型身份。
  - **Codex 账户验证诚实标注**：支持明确输入 `Sol`、`Astra`、`gpt-5.4` 等模型 ID 登记；新登记模型默认标注为 **「账户未验证」**（本地 CLI 登录与 MXC 预检不验证当前 ChatGPT 账户是否可用该模型），仅在真实 Codex 任务成功返回完成终态后更新为 **「账户已验证」**。
  - **Antigravity 真实目录选择与每模型思考强度**：可选型号及思考强度档位全部来自本机 Antigravity CLI 隔离空会话真实目录（不按型号硬编码，目录缺失或未提供选项时明确展示为未知或不可配置）。在模型登记区与已登记模型行旁均可查看支持档位并按模型单独保存显式档位或 **「原生默认」**；设置随控制器模型/任务快照冻结，新配置不影响已排队任务。执行显式档位前会通过 ACP 回执核实模型与档位，未通过则在发送前退出并关闭会话；任务详情与可信观测分别显示任务请求档位与 ACP 实际回执。
  - 保留原有手动默认模型、端点开关、每模型默认 Agent、已排队任务快照、预算与既有访问权限；其他执行端（Pi / DSH / WorkBuddy / ZCode）与旧配置/旧任务保持向后兼容。原生账户授权、文件保护与逐任务费用未知语义保持不变。
- **自动路由 vs 手动指定**：开启顶部 **「多 Agent 协作」** 后可使用自动路由，按能力预设、范围与预算选择候选；手动指定则固定发给所选模型。
- **任务类型 `chat` / `edit`**：`chat`（咨询 / 分析）保持只读、不改项目文件；`edit`（修改项目文件）允许执行端修改代码并可附带测试命令。
- 用官方 DeepSeek 模型发起新的 DSH 只读任务时，可在 `dispatch_task.py` 传入 `--thinking-level off` 或 `--thinking-level low`，也可在主脑的 `brain_route_preview` 和 `brain_dispatch` 传入 `thinking_level`。任务记录保存选定的档位，续接和整改沿用原任务的选择。模型的默认档位和输出上限仍由模型配置管理。仅收到思考内容或空正文的 DSH 只读任务会显示失败。
- **文件约束与「预期交付文件」**：`edit` 任务默认按执行端权限自主执行（预期交付文件可留空）；切到 **「仅允许修改指定文件」** 时须逐行填写允许改动的相对路径。
- **执行 Agent（模型默认 vs 本次覆盖）**：推荐保持 **「使用模型默认（推荐）」**，仅在本次任务需临时切换执行器时显式指定。
- **预算与请求次数上限**：在 **「预算与权限」** 中，「允许使用付费模型」、金额上限、请求次数上限分别独立控制；未返回 usage 的请求记为 **「待核对」** 而不会伪造成 ¥0.00。
- **工作区隔离与并发上限**：默认同时执行任务上限为 1（串行）。开启多任务并行时，编辑任务的工作区隔离要求项目是 Git 仓库根目录且可解析 `HEAD` 基线，否则保持串行（不自动 `git init`）；独立 worktree 不隔离端口或数据库等外部资源。

## 每模型默认执行 Agent

每个执行模型可以在自己的配置里保存 `default_agent`：

- `follow_global`：没有模型偏好时继承全局 `execution_agent`（旧模型行缺少该字段时同样继承）。
- `dsh`：这个模型的新任务默认交给 DeepSeek Harness。
- `pi`：这个模型的新任务默认交给 Pi Agent。

新任务的解析顺序固定为：

1. 本次任务显式指定（例如 `--engine dsh`、任务表单里明确选择）；
2. 所选模型的 `default_agent`；
3. 全局回退 `execution_agent`。

自动路由会对每个最终模型候选分别执行这个顺序，然后用解析出的 Agent 检查可用性和付费边界。无效或不可用的偏好会被拒绝，不会静默改用其他模型、执行器或提供方。

面板提供两个入口：

- 协作栏的「模型 / 执行 Agent / 保存」快捷入口：只保存所选模型这一个字段，一次请求只提交 `{default_agent}`。
- 模型编辑器的「默认执行 Agent」：保存模型时同样只改这个字段；如果连接配置没有变化，保存请求只带 `default_agent`。

「各执行 Agent 参数设置」只调整适配器参数（例如 DSH 运行预设），不决定谁执行。全局回退仍保留在后台以兼容旧配置，但面板不再提供容易误解的全局选择器。

已有任务保持 `task.json` 里记录的 Agent：

- 排队中、运行中、已完成任务不会被新偏好重新路由；
- 续接、整改、会话复用和恢复任务保留原 Agent / 模型 / 项目；
- 需要切换 Agent 时创建新任务，而不是修改运行中的任务。

Pi 不加载 DSH 预设、扩展、MCP 或子代理授权。

## 目标进度与历史目标

- 首页只在存在进行中目标时显示进度区；默认是一行折叠摘要，只统计进行中目标的阶段。
- 摘要区分「执行中」「执行完成待验收」「待前置验收」「待恢复」「失败/受阻」等状态；执行器完成不等于独立验收通过。
- 展开状态在自动轮询时保留；切换项目、目标全部结束或重新进入时按项目重置。
- 已完成 / 已取消目标不再常驻首页；在「任务记录管理」的「历史目标与阶段（只读查看）」里查看阶段、任务、交接和验收记录。
- 历史目标只读，不会归档、删除、改状态或派发任务；原有记录删除仍需预览和二次确认。
- 读取失败、HTTP 错误或返回结构异常会显示为明确的未知状态，不会显示成「没有目标」或「全部完成」。
- 「＋ 新建目标」始终可用；未绑定项目时会提示先选择项目。

## 离线与浏览器检查

所有回归检查默认离线，只使用临时记录、mock 提供方和假 HTTP 数据，不调用真实模型、不发送真实桌面消息、不启动服务。

### Python 检查

在仓库根目录执行：

```powershell
.\.local-worker\venv\Scripts\python.exe -m unittest discover -s .local-worker\tests -p "test_*.py"
```

只跑与本次改动相关的检查时，可显式列出模块：

```powershell
.\.local-worker\venv\Scripts\python.exe .\.local-worker\tests\test_opensource_bootstrap.py
.\.local-worker\venv\Scripts\python.exe -m unittest discover -s .local-worker\tests -t .local-worker\tests -p "test_model_agent_defaults.py"
.\.local-worker\venv\Scripts\python.exe -m unittest discover -s .local-worker\tests -t .local-worker\tests -p "test_execution_engines.py"
.\.local-worker\venv\Scripts\python.exe -m unittest discover -s .local-worker\tests -t .local-worker\tests -p "test_brain_gateway.py"
.\.local-worker\venv\Scripts\python.exe -m unittest discover -s .local-worker\tests -t .local-worker\tests -p "test_brain_mcp_server.py"
```

以上命令均在仓库根目录执行。部分既有集成检查会读取用户安装的 DSH 预设或检查执行器依赖，需先按安装说明配置运行时；缺件时会明确失败，不能把完整回归描述为全部通过。单元与浏览器检查不发送真实推理请求。

### 浏览器检查

浏览器检查使用已有的 Playwright 安装，**不把 Playwright 加入项目生产依赖**。依赖查找顺序：

1. `MODEL_DESK_PLAYWRIGHT`：Playwright 模块或包的绝对路径；
2. `MODEL_DESK_NODE_MODULES`：包含 `playwright` 的 `node_modules` 目录；
3. 标准 `require('playwright')` 解析，包括 `NODE_PATH`。

例如，使用你自己的 Node 依赖目录：

```powershell
$env:NODE_PATH = 'D:\path\to\node_modules'
node .local-worker\tests\test_model_agent_defaults_ui.cjs
node .local-worker\tests\model-agent-entry-checks\check_model_agent_entry_ui.cjs
node .local-worker\tests\model-agent-entry-checks\check_entry_refresh_failure.cjs
node .local-worker\tests\goals-progress-checks\check_goals_progress.cjs
node .local-worker\tests\check_task_history.cjs
node .local-worker\tests\check_project_views.cjs
node .local-worker\tests\panel-observability.cjs
node .local-worker\tests\test_panel_lifecycle.cjs
node .local-worker\tests\test_endpoint_cards.cjs
```

浏览器通道可通过 `MODEL_DESK_BROWSER_CHANNEL` 选择；不设置时检查会先尝试调用方给的通道，再尝试本机可用的 Chromium/Edge 回退。可用值例如 `msedge`、`chrome`，或 `chromium` 表示 Playwright 自带的 Chromium。

浏览器检查默认只访问本地 mock 或进程内拦截，不会连接真实工作台。`panel-observability.cjs` 额外提供一次手工只读诊断：只有显式设置 `MODEL_DESK_LIVE_READONLY=1` 时才会 GET 运行中面板的 `/api/state`。这个只读探测是手工诊断，不是离线回归证据；`check_live_readonly.cjs`、`check-live-ui.cjs` 等旧 live 脚本同样不纳入离线回归。

生成的报告和截图写入 `.local-worker\tests\` 下被 `.gitignore` 忽略的 `*-report.json` / `*.png` 证据路径，不进入源码提交。
