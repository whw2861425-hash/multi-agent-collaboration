"""Host-neutral MCP Apps workbench layer (UI bundle + whitelisted loopback proxy).

Shared by Codex, Antigravity and any future main-brain host adapter without
introducing cross-host dependencies.

Importing this module, listing tools or reading the UI resource NEVER starts
the panel service, dispatches workers, reads stored model keys or changes
settings.  Only an explicit ``open_desk`` call or the UI's ``/api/session``
request starts or reuses the local loopback service.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import json
from pathlib import Path
import re
import threading
from urllib.error import HTTPError
from urllib.parse import urlencode, urlparse
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener, url2pathname

from mcp import types
from mcp.server.lowlevel.helper_types import ReadResourceContents

import execution_engines
import panel_startup
from panel_service import startup_environment
import project_scope

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
PANEL_DIR = HERE / "panel"
LAUNCHER = ROOT / "打开模型工作台.ps1"
BRIDGE_SCRIPT = "codex-bridge.js"

API_HOST = "127.0.0.1"
API_PORT = 8765
API_BASE = f"http://{API_HOST}:{API_PORT}"
_APP_PANEL_URL = ContextVar("workbench_app_panel_url", default=None)

RESOURCE_URI = "ui://model-desk/workbench-v2"
UI_MIME = "text/html;profile=mcp-app"

TOOL_OPEN = "open_model_desk"
TOOL_PANEL = "panel_request"
TOOL_MAP = "query_project_map"

MAX_BODY_BYTES = 200_000
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
HTTP_TIMEOUT = 15
STARTUP_TIMEOUT = panel_startup.STARTUP_BUDGET
DEFAULT_DUMMY_TOKEN = "mcp-bridge"

UI_META = {
    "ui": {
        "prefersBorder": False,
        "csp": {"connectDomains": [], "resourceDomains": [], "frameDomains": []},
    }
}
PANEL_META = {"ui": {"visibility": ["app"]}}
READ_POST = frozenset({"/api/route-preview", "/api/project-map"})


class PanelError(Exception):
    """A safe, user-facing failure that never carries secrets or raw dumps."""


@contextmanager
def panel_endpoint(base_url):
    """Bind the panel client to a trusted loopback URL for this App request."""
    from brain_transport import normalize_base_url

    reset = _APP_PANEL_URL.set(normalize_base_url(base_url))
    try:
        yield
    finally:
        _APP_PANEL_URL.reset(reset)


def _panel_base_url():
    return _APP_PANEL_URL.get() or API_BASE


def find_pwsh() -> str:
    """Absolute native PowerShell used to start the existing launcher."""
    from powershell_runtime import find_pwsh as resolve

    try:
        return resolve()
    except ValueError as error:
        raise PanelError(str(error)) from None


# --------------------------------------------------------------------- validation

# Dots stay allowed inside one segment (model ids like "codex-gpt-5.4"); a
# "." or ".." segment (followed by "/" or the path end) cannot match, an empty
# segment needs no character, and slashes/backslashes stay impossible in the
# character class.
_SAFE_SEGMENT = r"(?!\.\.?(?:/|$))[A-Za-z0-9_.-]+"
_SAFE_PATH = re.compile(r"/api/[A-Za-z0-9_./-]+")
_GET_EXACT = frozenset({
    "/api/state", "/api/workflow", "/api/codex-usage", "/api/session", "/api/reviews",
    "/api/goals", "/api/stages", "/api/recovery", "/api/executor/capabilities",
    "/api/tree", "/api/observability", "/api/projects", "/api/task-records",
    "/api/db/space", "/api/integrations",
})
_INTEGRATION_NAME = r"[A-Za-z0-9][A-Za-z0-9._-]{0,39}"
_GET_INTEGRATION = re.compile(rf"^/api/integrations/{_INTEGRATION_NAME}$")
_GET_GOAL = re.compile(rf"^/api/goals/{_SAFE_SEGMENT}(?:/plan)?$")
_GET_STAGE = re.compile(rf"^/api/stages/{_SAFE_SEGMENT}$")
_GET_TASK = re.compile(rf"^/api/tasks/{_SAFE_SEGMENT}(/log|/review|/handover|/observability)?$")
_GET_PICK = re.compile(r"^/api/projects/pick/[0-9a-f]{32}$")
_POST_EXACT = frozenset({
    "/api/workflow", "/api/codex-usage/refresh", "/api/route-preview",
    "/api/models", "/api/discover", "/api/tasks", "/api/goals", "/api/stages", "/api/projects/pick",
    "/api/task-records/preview", "/api/task-records/delete", "/api/projects/remember",
    "/api/db/compact", "/api/project-map", "/api/integrations",
})
_POST_INTEGRATION = re.compile(rf"^/api/integrations/{_INTEGRATION_NAME}/(resume|cancel|reconcile)$")
_POST_MODEL = re.compile(
    rf"^/api/models/{_SAFE_SEGMENT}/(save|delete|test|default|balance|thinking|agent-default)$")
_POST_ENDPOINT = re.compile(
    r"^/api/execution-endpoints/(" + "|".join(map(re.escape, execution_engines.AGENTS)) + r")$"
)
_POST_CANCEL = re.compile(rf"^/api/tasks/{_SAFE_SEGMENT}/cancel$")
_POST_RECOVER = re.compile(rf"^/api/tasks/{_SAFE_SEGMENT}/recover$")
_POST_REVIEW = re.compile(rf"^/api/tasks/{_SAFE_SEGMENT}/review$")
_POST_GOAL = re.compile(
    rf"^/api/goals/{_SAFE_SEGMENT}/(?:status|plan/(?:view|preview|approve|pause|resume|revoke|signal))$"
)
_POST_STAGE = re.compile(rf"^/api/stages/{_SAFE_SEGMENT}/(dispatch|cancel|requeue|sync)$")
_POST_TASK_EXTRA = re.compile(rf"^/api/tasks/{_SAFE_SEGMENT}/(handover|reference)$")


def validate_request(path, method) -> str:
    """Return a whitelisted loopback path, or raise for anything else."""
    if not isinstance(method, str) or method.upper() not in ("GET", "POST"):
        raise PanelError("只允许 GET 或 POST 请求。")
    if not isinstance(path, str) or not path:
        raise PanelError("接口路径格式不正确。")
    if any(token in path for token in ("?", "#", "%", "\\", " ", "\t", "\n", "\r")):
        raise PanelError("接口路径不允许查询、片段或转义字符。")
    if not path.startswith("/api/") or "//" in path:
        raise PanelError("只支持工作台内部的相对接口路径。")
    if not _SAFE_PATH.fullmatch(path):
        raise PanelError("接口路径包含不支持的字符。")
    if ".." in path.split("/"):
        raise PanelError("接口路径不允许上级跳转。")
    if method.upper() == "GET":
        allowed = (
            path in _GET_EXACT
            or bool(_GET_TASK.fullmatch(path))
            or bool(_GET_GOAL.fullmatch(path))
            or bool(_GET_STAGE.fullmatch(path))
            or bool(_GET_PICK.fullmatch(path))
            or bool(_GET_INTEGRATION.fullmatch(path))
        )
    else:
        allowed = (
            path in _POST_EXACT
            or bool(_POST_ENDPOINT.fullmatch(path))
            or bool(_POST_MODEL.fullmatch(path))
            or bool(_POST_CANCEL.fullmatch(path))
            or bool(_POST_RECOVER.fullmatch(path))
            or bool(_POST_REVIEW.fullmatch(path))
            or bool(_POST_GOAL.fullmatch(path))
            or bool(_POST_STAGE.fullmatch(path))
            or bool(_POST_TASK_EXTRA.fullmatch(path))
            or bool(_POST_INTEGRATION.fullmatch(path))
        )
    if not allowed:
        raise PanelError("该接口不在工作台允许范围内。")
    return path


# ------------------------------------------------------------------- panel access

class _NoRedirect(HTTPRedirectHandler):
    """Never follow a redirect; the panel is a fixed loopback endpoint."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: A002
        return None


def _opener():
    return build_opener(ProxyHandler({}), _NoRedirect)


def _decode(raw: bytes) -> dict:
    try:
        data = json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        return {"error": "模型工作台返回了无法解析的响应。"}
    return data if isinstance(data, dict) else {"error": "模型工作台返回了意外的响应结构。"}


def http_call(method: str, path: str, body=None, token: str | None = None, timeout: int = HTTP_TIMEOUT, view=None):
    """Call the panel API on the fixed loopback endpoint. No redirect, no retry."""
    payload = None
    headers = {}
    if view is not None:
        headers["X-Model-Desk-View"] = project_scope.encode_view_header(view)
    if body is not None:
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    if token:
        headers["X-Panel-Token"] = token
    request = Request(_panel_base_url() + path, data=payload, headers=headers, method=method)
    try:
        with _opener().open(request, timeout=timeout) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise PanelError("模型工作台返回响应过大，已拒绝。")
            return response.status, _decode(raw)
    except HTTPError as error:
        return error.code, _decode(error.read(65536))
    except (OSError, ValueError) as error:
        raise PanelError("无法连接模型工作台服务，请先打开模型工作台。") from error


_TOKEN_LOCK = threading.Lock()
_TOKEN: dict[str, str | None] = {"value": None}


def panel_token(force: bool = False, rejected_token: str | None = None, *, _http_call=None) -> str:
    """Internal only: the real panel session token never reaches the UI."""
    caller = _http_call or http_call
    with _TOKEN_LOCK:
        endpoint = _panel_base_url()
        if _TOKEN.get("endpoint", API_BASE) != endpoint:
            _TOKEN.update(endpoint=endpoint, value=None)
        if _TOKEN["value"] and (
            not force or (rejected_token is not None and _TOKEN["value"] != rejected_token)
        ):
            return _TOKEN["value"]
        try:
            status, data = caller("GET", "/api/session")
        except PanelError:
            raise PanelError("模型工作台服务未就绪，请先打开模型工作台。") from None
        token = data.get("token") if isinstance(data, dict) else None
        if status != 200 or not isinstance(token, str) or not token:
            raise PanelError("模型工作台未返回会话凭据，请重新打开模型工作台。")
        _TOKEN["value"] = token
        return token


def service_workspace(timeout=panel_startup.PROBE_BUDGET):
    return panel_startup.workspace(_panel_base_url(), timeout=timeout)


_STARTUP_LOCK = threading.Lock()


def _start_service(timeout=panel_startup.LAUNCH_BUDGET, *, _find_pwsh=None) -> None:
    """Run the existing launcher once, without an external browser."""
    resolver = _find_pwsh or find_pwsh
    panel_startup.launch(ROOT, resolver(), LAUNCHER, _panel_base_url(), timeout, startup_environment())


def ensure_service(timeout: int | None = None, *, _workspace=None, _start=None) -> bool:
    """Reuse a running panel for this workspace, otherwise start it explicitly."""
    ws_probe = _workspace or service_workspace
    starter = _start or _start_service
    try:
        panel_startup.ensure(
            ROOT,
            _STARTUP_LOCK,
            ws_probe,
            starter,
            STARTUP_TIMEOUT if timeout is None else timeout,
        )
        return True
    except panel_startup.StartupError as error:
        raise PanelError(str(error)) from None


def session_rejected(status, data):
    """Recognise only the pre-handler session refusal (including older panels)."""
    if status != 403 or not isinstance(data, dict):
        return False
    return data.get("code") == "panel_session_expired" or data == {"error": "请刷新面板后重试"}


def panel_call(
    path,
    method,
    body=None,
    view=None,
    *,
    _http_call=None,
    _panel_token=None,
    _ensure_service=None,
) -> dict:
    """Proxy a whitelisted call; refresh a rejected pre-handler credential once."""
    caller = _http_call or http_call
    token_getter = _panel_token or (lambda force=False, rejected_token=None: panel_token(
        force=force, rejected_token=rejected_token, _http_call=caller
    ))
    ensurer = _ensure_service or ensure_service
    method = method.upper() if isinstance(method, str) else method
    path = validate_request(path, method)
    view_args = {} if view is None else {"view": project_scope.parse_view(view)}
    if method == "GET" and path == "/api/session":
        if not ensurer():
            return {"status": 503, "data": {"error": "模型工作台服务未能启动，请手动运行启动脚本。"}}
        with _TOKEN_LOCK:
            _TOKEN["value"] = None
        return {"status": 200, "data": {"token": DEFAULT_DUMMY_TOKEN}}
    if method == "GET":
        try:
            status, data = caller("GET", path, **view_args)
        except PanelError as error:
            return {"status": 503, "data": {"error": str(error)}}
        return {"status": status, "data": data}
    payload = {} if body is None else body
    if not isinstance(payload, dict):
        raise PanelError("请求体必须是 JSON 对象。")
    if len(json.dumps(payload, ensure_ascii=False).encode("utf-8")) > MAX_BODY_BYTES:
        raise PanelError("请求体过大，已拒绝。")
    try:
        token = token_getter()
        status, data = caller("POST", path, body=payload, token=token, **view_args)
        if session_rejected(status, data):
            token = token_getter(force=True, rejected_token=token)
            status, data = caller("POST", path, body=payload, token=token, **view_args)
    except PanelError as error:
        return {"status": 503, "data": {"error": str(error)}}
    return {"status": status, "data": data}


def open_desk(view=None, *, _ensure_service=None) -> dict:
    """Start (or reuse) the workbench for this workspace."""
    ensurer = _ensure_service or ensure_service
    if not ensurer():
        raise PanelError("模型工作台未能启动，请手动运行启动脚本检查。")
    return {
        "ready": True,
        "url": _panel_base_url(),
        "workspace": str(ROOT),
        "view": project_scope.parse_view(view),
        "ui_version": 2,
    }


def single_root_view(roots):
    """The one valid local file root, or None for missing/ambiguous/remote input."""
    if len(roots) != 1:
        return None
    try:
        uri = urlparse(str(roots[0].uri))
        if uri.scheme != "file" or uri.netloc not in ("", "localhost"):
            return None
        return project_scope.parse_view({"mode": "project", "project": url2pathname(uri.path)})
    except ValueError:
        return None


# ----------------------------------------------------------------------- UI bundle

def _escape_script(source: str) -> str:
    return re.sub(r"</(script)", r"<\\/\1", source, flags=re.IGNORECASE)


def build_workbench_html(panel_dir: Path | None = None, *, app_context=None) -> str:
    """Inline every local page asset on each resource read."""
    folder = Path(panel_dir) if panel_dir is not None else PANEL_DIR
    index = (folder / "index.html").read_text(encoding="utf-8")
    bridge_file = folder / BRIDGE_SCRIPT
    if not bridge_file.is_file():
        raise PanelError("工作台界面桥接脚本缺失，请检查 .local-worker/panel/codex-bridge.js。")
    bridge = bridge_file.read_text(encoding="utf-8")
    if app_context is not None:
        bridge = "window.modelDeskAppContext = " + json.dumps(app_context) + ";\n" + bridge
    link = re.compile(r'<link rel="stylesheet" href="/([a-z0-9-]+\.css)">')
    script = re.compile(r'<script src="/([a-z0-9-]+\.js)"></script>')
    styles = link.findall(index)
    scripts = script.findall(index)
    if (
        styles.count("style.css") != 1
        or scripts.count("app.js") != 1
        or len(styles) != len(set(styles))
        or len(scripts) != len(set(scripts))
    ):
        raise PanelError("工作台页面结构已变化，无法安全打包界面。")
    bridge_tag = "<script>\n" + _escape_script(bridge) + "\n</script>\n"

    def body(name: str) -> str:
        try:
            return (folder / name).read_text(encoding="utf-8")
        except OSError:
            raise PanelError("工作台界面资源缺失：" + name) from None

    index = link.sub(lambda match: "<style>\n" + body(match.group(1)) + "\n</style>", index)
    first_script = True

    def inline_script(match):
        nonlocal first_script
        prefix = bridge_tag if first_script else ""
        first_script = False
        return prefix + "<script>\n" + _escape_script(body(match.group(1))) + "\n</script>"

    return script.sub(inline_script, index)


def read_workbench(panel_dir: Path | None = None, *, app_context=None) -> list[ReadResourceContents]:
    html = build_workbench_html(panel_dir, app_context=app_context)
    return [ReadResourceContents(content=html, mime_type=UI_MIME, meta=UI_META)]


def resource_definitions() -> list[types.Resource]:
    return [
        types.Resource(
            name="model-desk-workbench",
            title="模型工作台",
            uri=RESOURCE_URI,
            description="模型工作台界面，由本机面板资源打包。",
            mimeType=UI_MIME,
            _meta=UI_META,
        )
    ]


def panel_proxy_tool_definition() -> types.Tool:
    return types.Tool(
        name=TOOL_PANEL,
        title="工作台接口代理",
        description="仅供模型工作台界面调用：按白名单转发工作台本机接口请求，界面不直接访问本机端口。",
        inputSchema={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "工作台内部接口路径"},
                "method": {"type": "string", "enum": ["GET", "POST"]},
                "body": {"type": "object", "description": "POST 请求体"},
                "view": {"type": "object", "description": "此面板实例的项目视图，默认未绑定"},
            },
            "required": ["path", "method"],
            "additionalProperties": False,
        },
        annotations=types.ToolAnnotations(
            title="工作台接口代理",
            destructiveHint=False,
            idempotentHint=False,
            openWorldHint=False,
        ),
        _meta=PANEL_META,
    )


def read_project_map(view, arguments):
    view = project_scope.parse_view(view)
    if view["mode"] != "project":
        raise ValueError("项目地图需要明确的当前项目目录；不会使用全局或其他标签的项目")
    import project_map

    return project_map.query(
        view["project"], **{key: value for key, value in arguments.items() if key != "project"}
    )


class ProjectWorkbenchApp:
    """Host-neutral project-bound read-only MCP App helper for main-brain plugins."""

    def __init__(
        self,
        context,
        panel_url: str,
        *,
        host_name: str,
        open_description: str,
        open_meta: dict,
        open_ready_text: str,
        bound_error_text: str,
    ):
        self.project = context.project
        self.view = {"mode": "project", "project": self.project}
        self.url = panel_url
        self.host_name = host_name
        self.open_description = open_description
        self.open_meta = open_meta
        self.open_ready_text = open_ready_text
        self.bound_error_text = bound_error_text
        self.ready = False

    def tools(self) -> list[types.Tool]:
        return [
            types.Tool(
                name=TOOL_OPEN,
                title="打开模型工作台",
                description=self.open_description,
                inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
                annotations=types.ToolAnnotations(
                    destructiveHint=False,
                    idempotentHint=True,
                    openWorldHint=False,
                ),
                _meta=self.open_meta,
            ),
            panel_proxy_tool_definition(),
        ]

    def open(self, arguments):
        if arguments:
            raise ValueError(f"本工具不接受参数；{self.bound_error_text}")
        with panel_endpoint(self.url):
            result = open_desk(self.view)
        self.ready = True
        result["url"] = self.url + "/?" + urlencode({"project": self.project})
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=self.open_ready_text)],
            structuredContent=result,
        )

    def resources(self) -> list[types.Resource]:
        return resource_definitions()

    def read_resource(self) -> list[ReadResourceContents]:
        return read_workbench(
            app_context={
                "hostName": self.host_name,
                "view": self.view,
                "readOnly": True,
            }
        )

    def proxy(self, arguments):
        if not self.ready:
            raise ValueError("请先打开模型工作台。")
        method = arguments.get("method")
        path = validate_request(arguments.get("path"), method)
        method = method.upper()
        if path in {"/api/projects", "/api/reviews"} or path.startswith("/api/projects/"):
            raise ValueError("此入口仅显示插件绑定的项目。")
        requested = project_scope.parse_view(arguments.get("view"))
        if requested["mode"] == "all" or (
            requested["mode"] == "project"
            and project_scope.project_key(requested["project"])
            != project_scope.project_key(self.project)
        ):
            raise ValueError("此工作台不能切换到其他项目。")
        body = arguments.get("body")
        if method == "POST":
            if path not in READ_POST:
                raise ValueError("应用侧栏仅可查看和预览。")
            if body is not None and not isinstance(body, dict):
                raise ValueError("请求体必须是 JSON 对象。")
            body = dict(body or {})
            if "project" in body and body["project"] and (
                project_scope.project_key(body["project"])
                != project_scope.project_key(self.project)
            ):
                raise ValueError("请求项目必须与插件绑定项目一致。")
            if path == "/api/route-preview":
                body["project"] = self.project
        with panel_endpoint(self.url):
            response = panel_call(path, method, body, self.view)
        return types.CallToolResult(
            content=[types.TextContent(type="text", text="工作台接口响应。")],
            structuredContent=response,
        )
