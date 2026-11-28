"""Codex Model Desk MCP Apps backend.

Thin Codex-specific MCP entrypoint over the host-neutral ``workbench_mcp_app``
module.  Adds Codex thread-directory metadata lookup (``read_thread_project``)
and ``openai/ui`` entrypoints while keeping every existing public symbol and
monkeypatch target backward-compatible.

Importing this module, initializing the transport, listing tools or reading the
resource NEVER starts the panel, dispatches workers, reads stored model keys or
changes settings.
"""
from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import threading
import time
from pathlib import Path

import anyio
from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.lowlevel.helper_types import ReadResourceContents
from mcp.server.stdio import stdio_server

from codex_usage import find_codex
import panel_startup
import project_scope
import workbench_mcp_app as _app
from workbench_mcp_app import (
    API_BASE,
    API_HOST,
    API_PORT,
    BRIDGE_SCRIPT,
    DEFAULT_DUMMY_TOKEN,
    HERE,
    HTTP_TIMEOUT,
    LAUNCHER,
    MAX_BODY_BYTES,
    PANEL_DIR,
    PANEL_META as _PANEL_META,
    PanelError,
    RESOURCE_URI,
    ROOT,
    STARTUP_TIMEOUT,
    TOOL_MAP,
    TOOL_OPEN,
    TOOL_PANEL,
    UI_META,
    UI_MIME,
    _NoRedirect,
    _STARTUP_LOCK,
    _TOKEN,
    _TOKEN_LOCK,
    _decode,
    _escape_script,
    _opener,
    _panel_base_url,
    build_workbench_html,
    panel_endpoint,
    read_project_map,
    read_workbench,
    resource_definitions,
    session_rejected,
    single_root_view,
    validate_request,
)


def find_pwsh() -> str:
    return _app.find_pwsh()


def http_call(method: str, path: str, body=None, token: str | None = None, timeout: int = HTTP_TIMEOUT, view=None):
    return _app.http_call(method, path, body=body, token=token, timeout=timeout, view=view)


def panel_token(force: bool = False, rejected_token: str | None = None) -> str:
    return _app.panel_token(force=force, rejected_token=rejected_token, _http_call=http_call)


def service_workspace(timeout=panel_startup.PROBE_BUDGET):
    return _app.service_workspace(timeout=timeout)


def _start_service(timeout=panel_startup.LAUNCH_BUDGET) -> None:
    _app._start_service(timeout=timeout, _find_pwsh=find_pwsh)


def ensure_service(timeout: int | None = None) -> bool:
    return _app.ensure_service(timeout=timeout, _workspace=service_workspace, _start=_start_service)


def panel_call(path, method, body=None, view=None) -> dict:
    return _app.panel_call(
        path,
        method,
        body=body,
        view=view,
        _http_call=http_call,
        _panel_token=panel_token,
        _ensure_service=ensure_service,
    )


def open_desk(view=None) -> dict:
    return _app.open_desk(view=view, _ensure_service=ensure_service)


# ----------------------------------------------------------- Codex thread lookup

_THREAD_ID = re.compile(r"^[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$")


def thread_metadata_view(thread_id, thread):
    """Only metadata for the exact host-supplied local thread may supply cwd."""
    if not isinstance(thread, dict) or thread.get("id") != thread_id:
        return None
    environments = thread.get("environments")
    if environments is not None:
        if (
            not isinstance(environments, list)
            or len(environments) != 1
            or not isinstance(environments[0], dict)
            or environments[0].get("environmentId") != "local"
        ):
            return None
        directory = environments[0].get("cwd")
        if thread.get("cwd") is not None:
            try:
                if project_scope.project_key(directory) != project_scope.project_key(thread["cwd"]):
                    return None
            except ValueError:
                return None
    else:
        directory = thread.get("cwd")
    try:
        return project_scope.parse_view({"mode": "project", "project": directory})
    except ValueError:
        return None


def read_thread_project(thread_id):
    """Read directory metadata only: no thread start/resume, turn or model request."""
    process = subprocess.Popen(
        [find_codex(), "app-server", "--stdio"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    messages = queue.Queue(maxsize=16)

    def read_stdout():
        try:
            for line in process.stdout:
                try:
                    message = json.loads(line)
                    if isinstance(message, dict) and message.get("id") in (1, 2):
                        messages.put_nowait(message)
                except (ValueError, queue.Full):
                    continue
        except (OSError, ValueError):
            pass
        finally:
            try:
                messages.put_nowait(None)
            except queue.Full:
                pass

    reader = threading.Thread(target=read_stdout, daemon=True)
    reader.start()
    deadline = time.monotonic() + 10

    def send(message):
        process.stdin.write(json.dumps(message) + "\n")
        process.stdin.flush()

    def receive(request_id):
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Thread metadata lookup timed out")
            message = messages.get(timeout=remaining)
            if message is None:
                raise OSError("Thread metadata reader exited")
            if message.get("id") == request_id:
                if "error" in message or not isinstance(message.get("result"), dict):
                    raise ValueError("Thread metadata unavailable")
                return message["result"]

    try:
        send({
            "id": 1,
            "method": "initialize",
            "params": {
                "clientInfo": {"name": "model_desk_project", "version": "1"},
                "capabilities": {"experimentalApi": True},
            },
        })
        receive(1)
        send({"method": "initialized", "params": {}})
        send({
            "id": 2,
            "method": "thread/read",
            "params": {"threadId": thread_id, "includeTurns": False},
        })
        return thread_metadata_view(thread_id, receive(2).get("thread"))
    finally:
        try:
            process.stdin.close()
        except OSError:
            pass
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)
        reader.join(timeout=1)
        process.stdout.close()


async def opening_view(server, arguments):
    """Explicit directory, host thread metadata, then a unique advertised root."""
    if arguments.get("project") is not None:
        return project_scope.parse_view({"mode": "project", "project": arguments["project"]})
    try:
        meta = server.request_context.meta
        meta = meta if isinstance(meta, dict) else meta.model_dump()
    except (AttributeError, LookupError):
        meta = {}
    if not isinstance(meta, dict):
        meta = {}
    if "threadId" in meta:
        thread_id = meta["threadId"]
        if not isinstance(thread_id, str) or not _THREAD_ID.fullmatch(thread_id):
            return project_scope.parse_view(None)
        try:
            view = await anyio.to_thread.run_sync(lambda: read_thread_project(thread_id))
            return view if view is not None else project_scope.parse_view(None)
        except Exception:
            return project_scope.parse_view(None)
    try:
        session = server.request_context.session
        if not session.check_client_capability(types.ClientCapabilities(roots={})):
            return project_scope.parse_view(None)
        with anyio.fail_after(2):
            roots = (await session.list_roots()).roots
    except Exception:
        return project_scope.parse_view(None)
    view = single_root_view(roots)
    return view if view is not None else project_scope.parse_view(None)


_OPEN_META = {
    "ui": {"resourceUri": RESOURCE_URI, "visibility": ["model", "app"]},
    "openai/ui": {"entrypoints": [{"type": "global"}, {"type": "thread"}]},
    "openai/outputTemplate": RESOURCE_URI,
}


def tool_definitions() -> list[types.Tool]:
    return [
        types.Tool(
            name=TOOL_OPEN,
            title="模型工作台",
            description="在本机打开模型工作台：复用已运行的服务，必要时启动本地服务，随后显示工作台界面。",
            inputSchema={
                "type": "object",
                "properties": {
                    "project": {
                        "type": "string",
                        "description": "明确的本机项目绝对目录；未提供时优先使用宿主当前聊天的目录元数据，再尝试唯一 MCP root，均不可用时在面板选择",
                    }
                },
                "additionalProperties": False,
            },
            annotations=types.ToolAnnotations(
                title="模型工作台",
                destructiveHint=False,
                idempotentHint=True,
                openWorldHint=False,
            ),
            _meta=_OPEN_META,
        ),
        _app.panel_proxy_tool_definition(),
        types.Tool(
            name=TOOL_MAP,
            title="查询项目代码地图",
            description=(
                "只读查询明确项目的文件、符号、静态 Python 导入和相关测试；"
                "不启动工作台、不执行代码或模型。项目不明时拒绝，不使用其他标签的项目。"
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "project": {
                        "type": "string",
                        "description": "明确的本机项目绝对目录；省略时只解析当前聊天目录或唯一 MCP root",
                    },
                    "file": {"type": "string", "description": "项目内相对代码文件，查看本文件及直接邻居"},
                    "query": {"type": "string", "maxLength": 160},
                    "refresh": {"type": "boolean"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 300},
                },
                "additionalProperties": False,
            },
            annotations=types.ToolAnnotations(
                title="查询项目代码地图",
                readOnlyHint=True,
                destructiveHint=False,
                idempotentHint=True,
                openWorldHint=False,
            ),
        ),
    ]


def build_server() -> Server:
    server = Server("model-desk")

    @server.list_tools()
    async def _list_tools() -> list[types.Tool]:
        return tool_definitions()

    @server.list_resources()
    async def _list_resources() -> list[types.Resource]:
        return resource_definitions()

    @server.read_resource()
    async def _read_resource(uri) -> list[ReadResourceContents]:
        if str(uri).rstrip("/") not in {RESOURCE_URI, "ui://model-desk/workbench-v1"}:
            raise ValueError("未知的工作台资源。")
        return await anyio.to_thread.run_sync(read_workbench)

    @server.call_tool()
    async def _call_tool(name: str, arguments: dict):
        arguments = arguments or {}
        if name == TOOL_MAP:
            try:
                if not isinstance(arguments, dict) or set(arguments) - {
                    "project",
                    "file",
                    "query",
                    "refresh",
                    "limit",
                }:
                    raise ValueError("项目地图参数不正确")
                view = await opening_view(server, arguments)
                result = await anyio.to_thread.run_sync(lambda: read_project_map(view, arguments))
                return types.CallToolResult(
                    content=[
                        types.TextContent(type="text", text="已返回项目代码地图；静态导航不代表测试通过。"),
                        types.TextContent(type="text", text=json.dumps(result, ensure_ascii=False)),
                    ],
                    structuredContent=result,
                )
            except (PanelError, ValueError, OSError) as error:
                message = str(error) if isinstance(error, (PanelError, ValueError)) else "项目地图暂不可读"
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=message)],
                    isError=True,
                )
        if name == TOOL_OPEN:
            try:
                view = await opening_view(server, arguments)
                return await anyio.to_thread.run_sync(lambda: open_desk(view))
            except (PanelError, ValueError) as error:
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=str(error))],
                    isError=True,
                )
        if name == TOOL_PANEL:
            try:
                result = await anyio.to_thread.run_sync(
                    lambda: panel_call(
                        arguments.get("path"),
                        arguments.get("method"),
                        arguments.get("body"),
                        arguments.get("view"),
                    )
                )
            except (PanelError, ValueError) as error:
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=str(error))],
                    isError=True,
                )
            return types.CallToolResult(
                content=[types.TextContent(type="text", text="工作台接口响应。")],
                structuredContent=result,
            )
        return types.CallToolResult(
            content=[types.TextContent(type="text", text="未知的工作台工具。")],
            isError=True,
        )

    return server


async def serve() -> None:
    server = build_server()
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


def main() -> None:
    anyio.run(serve)


if __name__ == "__main__":
    main()
