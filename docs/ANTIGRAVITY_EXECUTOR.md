# Antigravity 执行端

中断任务的专用临时目录与 ACP 存档仍在时，管理员可用 `antigravity_worker.py --run-id <任务ID> --project <项目绝对路径> --finalize-session --recovery-dir <原专用临时目录>`。清理状态未知且已尝试发送时，控制器保留该目录并把路径写入任务记录的 `antigravity.recovery_dir`，供核对时定位；已确认关闭的任务仍正常清理。控制器核对原任务、工作区、ACP 会话及原进程后，只请求定向关闭原会话。收到后端关闭证据后，再通过工作台的「仅核对收尾」释放该任务占用。原请求的结果未知状态继续保留，缺少证据时保留占用。

本文记录 ACP / acpx 接入的实测、候选实现与后续验收条件。

## 阶段 0 实测（2026-11-26）

**阶段 0 通过。** Windows x64 上的 Google CLI 1.5.17 与工作台固定的 acpx 0.19.5 完成了真实只读文件任务。CLI 下载文件大小为 243,373,976 字节，SHA-512 与 Google 发行清单一致。

| 检查 | 结果 |
| --- | --- |
| `agy --version` / `agy acp --help` | 返回 `1.5.17`，帮助列出 stdio ACP 和 `--login`。 |
| `agy.exe acp` 和 `agy.exe acp --stdio` | 两种命令都返回 ACP 协议版本 `1`，`agentInfo.name` 为 `Antigravity ACP Server`，版本为 `1.5.17`。 |
| 工作台固定的 acpx 0.19.5，覆盖 argv 后建立空会话 | 未登录配置返回 JSON-RPC `-32000`。复用用户登录后建立并关闭了空会话，原生目录返回 5 个模型标识，当前模型为 `gemini-4-hydrogen`。目录返回的标识尚未逐一验证可调用性。 |
| 首次真实只读尝试 | 使用 Starter Quota 和 `gemini-4-hydrogen`（`thought_level=high`）。生成请求返回 HTTP `403 PERMISSION_DENIED`，CLI 提示地区资格不满足。acpx 返回 `completed/end_turn`，但没有实际工具运行。 |
| 用户要求重试 | 请求到达原生工具层。运行时使用 `read_file` 和 `Path`，临时探针按文档中的 `view_file` 和 `AbsolutePath` 匹配，拒绝了该调用。 |
| 修正后复验 | 仍用 `gemini-4-hydrogen`（`high`）。收到 1 次原生钩子调用和 1 次 ACP `read` 许可请求，`allow_once` 后返回完整的随机测试字符串。流中记录 4 条状态、4 条工具事件和 3 条文本。临时工作目录摘要前后一致，ACP 会话已关闭，费用保持未知。 |

两次复试均未出现首轮的 HTTP 403，地区资格变化原因未验证。验收依据包括提供方结果和实际工具证据。ACP 的 `end_turn` 只证明这一轮到达终态。见 [Google Antigravity 地区资格说明](https://antigravity.google/docs/faq#what-is-google-antigravitys-geographical-availability)。

方案预期的 `antigravity-acp` 是 acpx 0.19.5 处理 `interaction_` 请求时比较的名称。CLI 1.5.17 实测返回的名称无法命中该分支。后续接入需要单独验证交互请求与拒绝结果，特别是无人值守时的收尾。

## 阶段 1 只读验证

只读接入在公开提交 `54b74703` 上开发。共享后端公开 Antigravity 的能力和诊断，并允许明确刷新原生 ACP 模型目录、选择目录中的模型。目录刷新只创建空会话，已用 CLI 1.5.17 读取 5 个模型标识并确认关闭。Codex 内联代理与 DSH 使用同一后端契约。执行端默认关闭，逐任务费用和底层调用数保持未知。

Node 桥接受明确列出的只读上下文文件。控制器将普通文件复制至临时目录，并为 CLI 创建独立的严格配置目录。配置关闭自动使用额外 AI 积分，拒绝写入、命令和外部工具。原生钩子在指定读取上要求逐次批准，ACP 主机依据会话、真实文件路径和钩子凭证返回单次许可。故障或取消后缺少终态时保留未知结果，发送记录阻止恢复时重复提交。

真实空会话没有提供 `SessionStart` 回执。实际任务使用本地 ACP 进程自己的 `PreInvocation` 来确认会话和临时目录，其记录发生在发起模型请求前。控制器仅在当前回合记录可配对的 `PreInvocation` 与 `PostInvocation` 后接受正常终态。原生日志的 HTTP 错误状态优先于 ACP 正常停止信号。

首次原生权限测试确认，钩子的工作目录与任务目录不同，原来的相对路径无法加载。更正为绝对路径后，隔离权限复验的结果如下。下表是阶段 1 的首次复验记录（历史策略）；当前有限直接命令策略见阶段 2 表。

| 操作 | 独立验收证据 |
| --- | --- |
| 读取指定文件 | `read_file` 触发一次 ACP 许可，主机逐次批准，模型返回随机标记，文件哈希前后一致。 |
| 申请文件写入 | `write_file` 由同一原生会话的钩子拒绝，写入标记不存在。 |
| 申请终端操作 | `run_command` 由同一原生会话的钩子拒绝，终端标记不存在。 |
| 回合及收尾 | 四组调用前后证据均绑定当前会话。带两次故意越权请求的测试记录为 `tool_denied`，会话已关闭。 |

源码已允许符合现有授权、预算和端点开关的只读派发。控制器正常入口、权限失败、缺终态和取消使用模拟 ACP 回归。本次只读保护的原生验收使用随机临时文件，正式工作台原生派发、真实取消、编辑权限和两端 UI 仍待验收。运行版未部署。

## 阶段 2 隔离编辑与取消验收（2026-11-27）

编辑任务要求控制器创建的专用 Git worktree。控制器核对分支、仓库和记录归属，负责冻结业务提交。只读任务仍在独立目录中读取明确选取的文件副本。两种任务均使用独立配置和新 ACP 会话。

实测 CLI 1.5.17 从 `--gemini-dir <临时 profile>` 下的 `config/hooks.json` 加载全局钩子。任务 worktree 无需写入钩子或策略文件。含原生项目钩子、MCP 配置或可执行插件配置的任务在启动前拒绝。ACP 默认拒绝，其单次许可要求当前父会话、工具类型、目标和本次原生调用凭证一致。文件工具按任务声明核对真实路径和读写范围。编辑任务的有限直接命令按下方权限矩阵核对命令和工作目录。见 [Antigravity Hooks](https://antigravity.google/docs/hooks)。

使用 `.local-worker/tests/probe_antigravity_native.py` 走真实 worker，CLI 1.5.17 / acpx 0.19.5，模型 `gemini-4-hydrogen`。验收使用临时 Git 仓库、真实任务 worktree、独立记录及模型目录。

| 用例 | 实测结果 |
| --- | --- |
| `edit` | 1 次 ACP 编辑许可，实际写入 `result.txt`。控制器提交 `67486d04` 仅含该文件，提交后工作树干净。2 组原生调用凭证绑定父会话。 |
| `edit-denial` | 同一会话先成功写入业务文件，再拒绝 `.model-desk/canary.txt` 写入。原生证据为 `write_file / record_path`，记录哈希保持。3 组凭证绑定父会话，任务以 `tool_denied` 结束。 |
| `cancel-before` | 启动前写入 `cancelled.flag`，任务为 `cancelled`，`cleanup=not_created`，无发送凭证、无原生进程，`outcome_unknown=false`。 |
| `cancel-after` | acpx 确认提示已送入传输后写入取消标记。桥收到取消提交成功，任务为 `cancelled`，`outcome_unknown=true`，`cleanup=closed`。acpx 的取消终态可能由本地中断生成，提供方最终结果保持未知。 |
| 隔离与收尾 | 全部用例的原仓库 HEAD、`git status --porcelain` 和原始文件 SHA-256 前后一致。3 次发送均确认会话关闭、原生 PID 退出、无新增 agy 进程残留、临时目录为空，编辑工作树没有生成 `.agents`。 |

首次混合验收把测试仓库放在受保护的工作台 `tasks` 目录内，业务文件写入被正确拒绝。同次发现原生日志文件路径长达 272 字符，Windows 普通路径清理未能移除日志目录。将验收仓库置于工作树内的独立测试目录，并修复临时 profile 长路径清理后，只复试一次。复试通过，首轮残留已清理。验收发起 4 次任务提示，另有无提示词的原生目录查询。原生账户实际计费未知。

任务级证据位于 `antigravity-native-events.jsonl`，`protection` 事件保存来源、作用域、父会话、guard 指纹和固定拒绝原因。真机报告保存在当前 worktree 的 `.local-worker/tests/antigravity-*-report.json`，由 Git 忽略。取消的能力状态为 `supported`，用量与子代理为 `unsupported`。

## Windows 安装与登录

Google 的 Windows CLI 默认安装到 `%LOCALAPPDATA%\agy\bin`。通过 `agy --version` 和 `agy acp --help` 确认实际版本及 ACP 命令。使用 `agy acp --login` 完成交互登录，后续 ACP 进程可复用登录。登录和任务生成分别验证。见 [CLI 安装指南](https://antigravity.google/docs/getting-started?tab=cli)和 [ACP 指南](https://antigravity.google/docs/cli/acp/)。

CLI 路线的启动命令是 `agy.exe acp`，以 JSON-RPC 通过标准输入和输出通信。工作台当前固定的 acpx 0.19.5 在 Windows 上默认查找独立的 `agy_acp_server.exe`。接入 CLI 路线时需要显式覆盖启动命令，并记录验证过的 CLI 版本和会话行为。见 [acpx Antigravity 入口说明](https://github.com/openclaw/acpx/blob/main/agents/Antigravity.md)。

## 权限矩阵

| 场景 | 生效边界 |
| --- | --- |
| 只读任务 | 独立目录内的明确文件副本可读。 |
| 编辑任务 | 任务 worktree 内普通文件可读，可按任务范围写入。控制器负责 Git 提交。 |
| 有限直接命令 | 仅编辑任务可以申请 `node --check`、`node --test`、`python/py -m unittest`、`python/py -m pytest`，以及 `git status/diff/log/show/rev-parse/ls-files`。工作目录必须在任务 worktree 内，参数必须符合对应子命令的允许格式。钩子要求 ACP 逐次批准，ACP 核对当前会话、原生工具名、命令和工作目录后消费一次凭证，`protection.allowed_commands` 记录批准次数。 |
| 进度 | 合法的 `update_steps` 请求由钩子直接放行并记录证据。 |
| 记录与私有路径 | `.model-desk`、显式 Git 元数据路径、任务外路径、认证与原生配置受保护。复合命令、重定向、变量展开、未知参数、MCP、URL 和非沙箱工具均拒绝。 |
| 取消与收尾 | 发送前取消有明确状态。已发送任务的取消请求只针对本会话，原执行结果保留未知。 |
| 原生账户用量 | 逐任务金额和底层请求数未知。必须有账户授权，启用任一强制上限时派发会拒绝。 |

acpx 的 `fs: false` 和 `terminal: false` 关闭 ACP 客户端回调。Antigravity 保留 `--sandbox` 和原生终端沙箱。工作台钩子只核对结构化参数及明确的命令目标，无法推断测试代码、插件或 Git 配置在运行时发起的间接 I/O。这层校验的边界是工具参数，操作系统级隔离由运行环境负责。有限命令的钩子和 ACP 许可由离线 fixture 覆盖，原生 CLI 的命令请求形状和放行仍需真机确认。见 [Antigravity 权限规则](https://antigravity.google/docs/permissions/)和 [工作台执行端契约](EXECUTOR_CONTRACT.md)。

## 阶段 3 面板与交付

本分支已完成阶段 1–3 的源码接入。运行版未部署。面板从执行端 API 渲染第五张卡片，提供 `AG` 标识、选中态、原生模型目录、独立启用开关和费用未知提示。Codex、DSH 共用页面与后端。

- 隔离 HTTP 探针返回 5 个执行端，Antigravity 的 `dispatch/cancel` 为 `supported`，`usage/subagent` 为 `unsupported`。
- `node .local-worker/tests/test_panel_lifecycle.cjs` 通过 14 项。实际 Edge 无头浏览器使用隔离 HTTP fixture，验证两种宿主视图的第五张卡片、选中样式、原生目录刷新和保存、只读任务请求。两种验证均使用模拟 API 和账户数据。
- `node --check` 覆盖 8 个面板 JS 文件，其中 1 个为 Codex 桥。Windows 冷启动探针的两个并发启动器只创建一个测试服务，第二次打开复用该服务。
- WorkBuddy 原生工具 fixture 42 项和 ZCode 集成 fixture 9 项通过，包含只读拒绝。当前环境缺少 Playwright，既有 Playwright 脚本未进入断言。DSH 额外离线运行器探针在准备阶段停止，原生预设文件缺失，标准预设资源的 UTF-8 解码失败。
- 首次全量回归运行 1908 项，跳过 21 项。既有 Windows 隐藏监听器测试在删除 `listener.log` 时发生 `WinError 32`。测试清理现在等待监听器 PID 退出和继承的日志句柄释放，交付断言与生产通知实现保持原状。
- 第二轮串行回归中，监听器用例通过。批准计划和中继鉴权各有一次 Windows `WinError 10053`，用量校准 fixture 返回一次 HTTP 502。两处面板拒绝 fixture 现在用无请求体的 POST 验证请求体解析前的 403。生产鉴权和中继逻辑保持原状。
- 最终以 venv Python 将 `unittest discover -s .local-worker/tests` 的发现集合按模块分四片，用 `python -m unittest -v <模块>` 执行。四片均为 `OK`，分别运行 473、479、478、478 项。总计运行 1908 项，报告跳过 21 项，失败和错误均为 0。日志按测试标识与发现集合逐项比对，另有 6 项因 `IdleReloadGuardTests.setUpClass` 缺少可选运行文件被整类跳过。初版分片汇总把整类跳过计为缺跑，最终按实际日志校验。复核记录为 `.local-worker/tests/antigravity-regression-report.json`，四片原始日志为 `antigravity-verified-shard-*.log`。

### 剩余人工验收项

1. Lead 成组部署后，刷新网页并重开 Codex、DSH 原生工作台。查看第五张卡片以及 `GET /api/executor/capabilities` 中的能力，读取目录并明确保存一个已登录账户的模型。只在付费授权允许且金额、请求数强制上限均关闭时启用。
2. 从实际宿主选择测试项目，以只读任务验证派发、答复、阶段事件和费用未知。随后用临时 Git 项目复查编辑工作树、控制器提交和任务收尾。四个既有执行端各用隔离项目做一次原生只读冒烟。
3. 本次临时 worktree 的 ACP 会话无需处理工作区信任提示，TTY 专属路径仍待确认。若目标工作区启动停在信任提示，请在该工作区的交互终端运行 `agy`，核对提示对应的绝对路径，只批准该目录。退出后新建明确授权的 ACP 任务确认信任是否能被独立 profile 识别。若仍阻塞，记录 `session/new` 阶段和提示，保留拒绝状态。

### 部署交接

同步三个提交相对 `9606eda^` 的最终运行文件差异。包含 `.local-worker` 的后端 Python 模块、`agent-runtime/run-antigravity.mjs`、`agent-runtime/antigravity-native-guard.cjs` 以及 `panel/{app.js,index.html,style.css}`。以最终差异为准，阶段 1 的旧只读钩子已由统一守卫取代。复核 CLI 和 acpx 固定版本，并保留现场账户、开关、项目记录及现有依赖。

```powershell
git diff --name-status 54b74703..HEAD -- .local-worker ':(exclude).local-worker/tests/**'
```

后台 Python 为常驻进程，成组部署后需要在维护时段重启 panel，刷新页面，重连常驻 Codex/DSH 连接。先确认无运行任务，部署后用隔离项目做原生验收。

### 运行版部署与验收（2026-11-27）

运行版已于 2026-11-27 10:30 成组部署：以最终分支树与 `live-snapshot-20261127-1019.json` 生成 33 个文件的差异，校验每个既有文件的快照哈希后写回，按运行版原行尾归一化。原件备份在 `.local-worker/backups/antigravity-20261127-1031/`，回执为 `.local-worker/tasks/antigravity-stage1/deploy-receipt-20261127-103055.json`。部署后用 `pwsh -File 启动模型面板.ps1 -Port 8765` 重启面板，`GET /api/ready` 返回 `service=model-desk`、`workspace=D:\\multi-agent-collaboration`。

实际验收使用了隔离临时项目（Git 基线 `4b02ae0`），项目文件 `sample.py` 的 sha256 在全部任务前后保持 `0559a520ec77becba9ea9d3c7a50892c8db88e75ea1edcbee09f11d417bccff4`：

| 任务 | 结果 | 关键证据 |
| --- | --- | --- |
| `20261127-103333-e3d816` 只读 | completed，答复正确 | `prompt_attempted=true`、`outcome_unknown=false`、`cleanup=closed`、`protection_verified=true`；会话 `23401e34-51dd-4491-923e-0c0bc0d68e6d` |
| `20261127-103422-c9ded8` 取消 | cancelled（10:35:13） | 发送后取消：`prompt_attempted=true`、`outcome_unknown=true`、`cleanup=closed`；`execute=cancelled`、`session_close=completed` |
| `20261127-103733-20c0b5` 编辑 | completed，控制器提交 | changed_files `['sample.py']`；worktree 提交 `7309ccb5b27336ccbcdc636dca1d6366233397f5`；原项目 HEAD 仍 `4b02ae0` |
| `20261127-103820-327ebd` 记录拒绝 | failed/tool_denied（预期） | 保护证据 `{"tool":"write_file","reason":"record_path"}`；`.model-desk/canary.txt` 未创建 |

首次编辑任务 `20261127-103535-7e7908` 暴露了守卫缺口：Antigravity 写入使用 `edit_file`，守卫只登记了 `write_file`，导致工具被拒。修复提交 `3c1995e Allow the ACP edit_file tool in the edit guard` 同时补了拒绝 `.model-desk` 记录路径的测试，`test_antigravity_worker` 18 项通过，守卫更新回执为 `deploy-receipt-guard-hotfix-20261127.json`。

运行版定向回归通过：`test_antigravity_worker`、`test_executor_contract`、`test_endpoint_readiness`、`test_execution_engines`、`test_panel_observability` 均为 OK；`node .local-worker/tests/test_panel_lifecycle.cjs` 通过 14 项。Edge 无头 DOM 渲染出 6 张执行端卡片，Antigravity 卡片包含 `data-endpoint-id="antigravity"`。

已知限制：Antigravity 原生用量仍不可计量（`usage/subagent=unsupported`），因此维持逐任务 authorize 且启用强制金额/请求数上限时拒绝派发；取消任务的 `protection_verified=false` 属预期（发送后取消，未完成保护回执）；控制器阶段 `temporary_cleanup` 记为 `unknown`，以 worker 证据中的 `cleanup=closed` 为准。工作区信任提示的 TTY 路径仍待人工确认。

## 每模型思考强度（ACP `thought_level`）

基于 CLI 1.5.17 无推理空会话与 `acpx 0.19.5` 的 `runtime.setConfigOption({ handle, key, value })` 协议核实，工作台为 Antigravity 提供按模型独立保存的思考强度配置，并保持原生默认与旧记录兼容：

- **目录读取（隔离空会话、无推理、不硬编码）**：刷新原生模型目录时在隔离临时 profile 的空会话中列出模型，并对目录模型通过 `session/set_config_option`（`configId=model`）读取 ACP 返回的 `configOptions` 中的 `thought_level` 支持项及该会话当时的 `currentValue`。切换模型时原生会话可能沿用此前档位，因此目录值仅表示探测时的观测，任务才会记录实际生效档位。工作台不按型号硬编码档位；若目录未返回或该模型无此选项，明确记录并展示为 **未知（`unknown`）** 或 **不可配置（`unconfigurable`）**，不虚构可选项。
- **按模型保存与原生默认**：登记新模型或在已登记模型行内可查看目录返回的支持档位，并按模型单独保存显式档位或 **“原生默认”**（`default`）。旧模型行、旧目录与旧任务缺少该字段时兼容视为原生默认 / 未记录。
- **任务快照与发送前核实**：控制器派发任务时将所选模型的思考强度冻结为任务快照（`antigravity_thought_level`），后续修改模型配置不会影响已排队任务。任务执行前，Node 桥先通过 `setConfigOption({ handle, key: 'model', value })` 切换并核对基座模型；若任务请求显式档位，再调用 `setConfigOption({ handle, key: 'thought_level', value })` 并核验 ACP 回执中的 `model` 与 `thought_level` 当前值。任一核实失败（不支持、不可用、未返回回执、回执档位不匹配或模型漂移）均在写入发送凭证和发起提示前退出，`prompt_attempted=false`、`outcome_unknown=false` 并保留会话关闭与文件保护边界。
- **请求档位与 ACP 实际回执分别展示**：任务记录、可信观测与面板详情分别展示「任务请求思考强度」与「ACP 实际回执」（例如请求为 `原生默认` 而 ACP 观测回执为 `high`，或发送前核实失败时保留请求值与不匹配的回执值）。原生账户授权、文件保护和逐任务费用未知语义保持不变。
- **验证边界**：离线回归由主脑独立运行，覆盖模拟 ACP `configOptions` 目录查询、显式档位切换与核实、发送前失败退出、任务快照隔离与旧配置兼容；真实 CLI 1.5.17 在本机登录账户下的端到端任务档位切换仍需人工/真机核验。
