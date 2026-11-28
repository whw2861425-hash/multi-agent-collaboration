"""Project-bound Model Desk MCP App for a negotiated Codex main-brain plugin."""
from __future__ import annotations

import workbench_mcp_app as panel
from workbench_mcp_app import PanelError, ProjectWorkbenchApp

APP_EXTENSION = "io.modelcontextprotocol/ui"
HOST_EXTENSION = "openai/ui"
OPEN = panel.TOOL_OPEN
PROXY = panel.TOOL_PANEL
RESOURCE = panel.RESOURCE_URI
READ_POST = panel.READ_POST


def supports_codex_ui(session) -> bool:
    """Negotiate Codex MCP Apps UI support without trusting chat identity."""
    params = getattr(session, "client_params", None)
    capabilities = getattr(params, "capabilities", None)
    extensions = (getattr(capabilities, "model_extra", None) or {}).get("extensions")
    if not isinstance(extensions, dict):
        return False
    if not isinstance(extensions.get(APP_EXTENSION), dict):
        return False
    host = extensions.get(HOST_EXTENSION)
    entrypoints = host.get("entrypoints") if isinstance(host, dict) else None
    return isinstance(entrypoints, list) and bool({"thread", "global"} & set(entrypoints))


class WorkbenchApp(ProjectWorkbenchApp):
    def __init__(self, context, panel_url: str):
        super().__init__(
            context,
            panel_url,
            host_name="Codex",
            open_description="在 Codex 当前对话或应用面板中打开此项目的模型工作台。",
            open_meta={
                "ui": {"resourceUri": RESOURCE, "visibility": ["model", "app"]},
                HOST_EXTENSION: {"entrypoints": [{"type": "global"}, {"type": "thread"}]},
                "openai/outputTemplate": RESOURCE,
            },
            open_ready_text="模型工作台已就绪，可在 Codex 面板查看。",
            bound_error_text="项目由 Codex 主脑插件配置绑定。",
        )
