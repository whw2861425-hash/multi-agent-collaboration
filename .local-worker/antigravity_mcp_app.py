"""Project-bound Model Desk MCP App for a negotiated Antigravity side pane."""
from __future__ import annotations

import workbench_mcp_app as panel
from workbench_mcp_app import PanelError, ProjectWorkbenchApp

APP_EXTENSION = "io.modelcontextprotocol/ui"
HOST_EXTENSION = "com.google.antigravity/ui"
OPEN = panel.TOOL_OPEN
PROXY = panel.TOOL_PANEL
RESOURCE = panel.RESOURCE_URI
READ_POST = panel.READ_POST


def supports_antigravity_ui(session) -> bool:
    """Negotiate the App protocol; client capabilities do not verify chat identity."""
    params = getattr(session, "client_params", None)
    capabilities = getattr(params, "capabilities", None)
    extensions = (getattr(capabilities, "model_extra", None) or {}).get("extensions")
    if not isinstance(extensions, dict):
        return False
    host = extensions.get(HOST_EXTENSION)
    entrypoints = host.get("entrypoints") if isinstance(host, dict) else None
    return (
        isinstance(extensions.get(APP_EXTENSION), dict)
        and isinstance(entrypoints, list)
        and "aux_pane" in entrypoints
    )


class WorkbenchApp(ProjectWorkbenchApp):
    def __init__(self, context, panel_url: str):
        super().__init__(
            context,
            panel_url,
            host_name="Antigravity",
            open_description="在 Antigravity 当前对话的侧栏打开此项目的模型工作台。",
            open_meta={
                "ui": {"resourceUri": RESOURCE, "visibility": ["model", "app"]},
                HOST_EXTENSION: {"entrypoints": [{"type": "aux_pane", "title": "模型工作台"}]},
            },
            open_ready_text="模型工作台已就绪，可在此对话的侧栏查看。",
            bound_error_text="项目由 Antigravity 插件配置绑定。",
        )
