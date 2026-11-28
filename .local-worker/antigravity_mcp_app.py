"""Project-bound Model Desk MCP App for a negotiated Antigravity side pane."""
from __future__ import annotations

from urllib.parse import urlencode

from mcp import types

import codex_mcp_server as panel
from codex_mcp_server import PanelError
import project_scope

APP_EXTENSION = 'io.modelcontextprotocol/ui'
HOST_EXTENSION = 'com.google.antigravity/ui'
OPEN = panel.TOOL_OPEN
PROXY = panel.TOOL_PANEL
RESOURCE = panel.RESOURCE_URI
READ_POST = frozenset({'/api/route-preview', '/api/project-map'})


def supports_antigravity_ui(session):
    """Negotiate the App protocol; client capabilities do not verify chat identity."""
    params = getattr(session, 'client_params', None)
    capabilities = getattr(params, 'capabilities', None)
    extensions = (getattr(capabilities, 'model_extra', None) or {}).get('extensions')
    if not isinstance(extensions, dict):
        return False
    host = extensions.get(HOST_EXTENSION)
    entrypoints = host.get('entrypoints') if isinstance(host, dict) else None
    return (isinstance(extensions.get(APP_EXTENSION), dict)
            and isinstance(entrypoints, list) and 'aux_pane' in entrypoints)


class WorkbenchApp:
    def __init__(self, context, panel_url):
        self.project = context.project
        self.view = {'mode': 'project', 'project': self.project}
        self.url = panel_url
        self.ready = False

    def tools(self):
        # The CLI ignores UI visibility. Its capabilities never cause this proxy
        # to be listed, and direct calls are also denied by the caller.
        proxy = next(tool for tool in panel.tool_definitions() if tool.name == PROXY)
        return [
            types.Tool(
                name=OPEN, title='打开模型工作台',
                description='在 Antigravity 当前对话的侧栏打开此项目的模型工作台。',
                inputSchema={'type': 'object', 'properties': {}, 'additionalProperties': False},
                annotations=types.ToolAnnotations(destructiveHint=False, idempotentHint=True, openWorldHint=False),
                _meta={'ui': {'resourceUri': RESOURCE, 'visibility': ['model', 'app']},
                       HOST_EXTENSION: {'entrypoints': [{'type': 'aux_pane', 'title': '模型工作台'}]}},
            ),
            proxy,
        ]

    def open(self, arguments):
        if arguments:
            raise ValueError('项目由 Antigravity 插件配置绑定。')
        with panel.panel_endpoint(self.url):
            result = panel.open_desk(self.view)
        self.ready = True
        result['url'] = self.url + '/?' + urlencode({'project': self.project})
        return types.CallToolResult(
            content=[types.TextContent(type='text', text='模型工作台已就绪，可在此对话的侧栏查看。')],
            structuredContent=result,
        )

    def resources(self):
        return panel.resource_definitions()

    def read_resource(self):
        return panel.read_workbench(app_context={
            'hostName': 'Antigravity', 'view': self.view, 'readOnly': True,
        })

    def proxy(self, arguments):
        if not self.ready:
            raise ValueError('请先打开模型工作台。')
        method = arguments.get('method')
        path = panel.validate_request(arguments.get('path'), method)
        method = method.upper()
        if path in {'/api/projects', '/api/reviews'} or path.startswith('/api/projects/'):
            raise ValueError('此入口仅显示插件绑定的项目。')
        requested = project_scope.parse_view(arguments.get('view'))
        if (requested['mode'] == 'all' or (requested['mode'] == 'project' and
                project_scope.project_key(requested['project']) != project_scope.project_key(self.project))):
            raise ValueError('此工作台不能切换到其他项目。')
        body = arguments.get('body')
        if method == 'POST':
            if path not in READ_POST:
                raise ValueError('应用侧栏仅可查看和预览。')
            if body is not None and not isinstance(body, dict):
                raise ValueError('请求体必须是 JSON 对象。')
            body = dict(body or {})
            if 'project' in body and body['project'] and (
                    project_scope.project_key(body['project']) != project_scope.project_key(self.project)):
                raise ValueError('请求项目必须与插件绑定项目一致。')
            if path == '/api/route-preview':
                body['project'] = self.project
        with panel.panel_endpoint(self.url):
            response = panel.panel_call(path, method, body, self.view)
        return types.CallToolResult(
            content=[types.TextContent(type='text', text='工作台接口响应。')],
            structuredContent=response,
        )
