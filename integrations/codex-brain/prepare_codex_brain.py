"""Generate decoupled, project-scoped Codex main-brain MCP / plugin bundles.

Validates explicit local absolute paths (including Windows paths with spaces)
and either prints Codex MCP configuration (JSON + TOML) to stdout, exclusively
creates one ``--output`` file (``.toml`` or ``.json``), or exclusively creates
one standalone plugin directory via ``--plugin-output`` containing:

* ``.codex-plugin/plugin.json``
* ``.mcp.json``
* ``codex_mcp.toml``
* ``skills/model-desk-brain/SKILL.md``
* ``README.md``

Reuses ``brain_mcp_server.py --host codex --role brain`` and the shared broker
interfaces.  Never modifies ``~/.codex``, ``~/.gemini`` or ``.model-desk``,
never overwrites existing files/directories, never starts services, and never
registers into isolated execution workers.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import sys
from urllib.parse import urlsplit

HOST = "codex"
ROLE = "brain"
DEFAULT_SERVER_NAME = "model_desk_brain"
DEFAULT_PLUGIN_NAME = "model-desk-codex-brain"
PLUGIN_VERSION = "0.1.1"
PLUGIN_DESCRIPTION = (
    "Codex 独立主脑协作插件：通过宿主中立 MCP 完成预检、路由预览、异步派发、交付读取与独立验收。"
)
DEFAULT_OWNER = "codex-main"
DEFAULT_LAUNCHER = "codex-brain-plugin"
DEFAULT_PANEL_URL = "http://127.0.0.1:8765"
SESSION_BINDINGS = ("unknown", "user_bound")

SERVER_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
PLUGIN_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
OWNER_ID_RE = re.compile(r"^[^\s/\\\x00-\x1f]{1,128}$")
SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@+-]{0,127}$")
URL_LIKE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]*://")
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
FORBIDDEN_PROJECT_PARTS = frozenset({".model-desk"})
FORBIDDEN_OUTPUT_PARTS = frozenset({".model-desk", ".codex", ".gemini", ".antigravity"})


class ConfigError(ValueError):
    """A user-facing configuration error; never carries secrets or credentials."""


def _has_forbidden_part(path: Path, forbidden: frozenset[str]) -> bool:
    return any(part.lower() in forbidden for part in path.parts)


def _check_absolute_text(value: str, label: str) -> str:
    if not isinstance(value, str) or not value or not value.strip():
        raise ConfigError(f"{label} 需要是显式绝对路径")
    if any(ch in value for ch in "\x00\r\n"):
        raise ConfigError(f"{label} 不能包含空字符或换行")
    if "://" in value or URL_LIKE_RE.match(value):
        raise ConfigError(f"{label} 必须是本机路径，不能是 URL")
    if not os.path.isabs(value):
        raise ConfigError(f"{label} 需要是显式绝对路径")
    if os.name == "nt" and not os.path.splitdrive(value)[0]:
        raise ConfigError(f"{label} 需要包含明确盘符或 UNC 根，不能沿用当前驱动器")
    return value


def _validate_workbench(value: str) -> tuple[str, str]:
    text = _check_absolute_text(value, "workbench")
    if not os.path.isdir(text):
        raise ConfigError("workbench 目录不存在或不是目录")
    root = Path(os.path.realpath(text))
    if not root.is_dir():
        raise ConfigError("workbench 目录解析后不是目录")
    if _has_forbidden_part(root, FORBIDDEN_PROJECT_PARTS):
        raise ConfigError("workbench 不能位于工作台记录目录 .model-desk 中")
    server = root / ".local-worker" / "brain_mcp_server.py"
    if not server.is_file():
        raise ConfigError("workbench 目录下缺少 .local-worker/brain_mcp_server.py")
    return str(root), str(server.resolve(strict=True))


def _validate_python(value: str) -> str:
    text = _check_absolute_text(value, "python")
    if not os.path.isfile(text):
        raise ConfigError("python 指向的可执行文件不存在")
    return os.path.normpath(text)


def _validate_project(value: str) -> str:
    text = _check_absolute_text(value, "project")
    if _has_forbidden_part(Path(text), FORBIDDEN_PROJECT_PARTS):
        raise ConfigError("project 不能位于工作台记录目录 .model-desk 中")
    if not os.path.isdir(text):
        raise ConfigError("project 目录不存在或不是目录")
    resolved = os.path.realpath(text)
    if not os.path.isdir(resolved):
        raise ConfigError("project 目录解析后不是目录")
    if _has_forbidden_part(Path(resolved), FORBIDDEN_PROJECT_PARTS):
        raise ConfigError("project 不能通过链接指向工作台记录目录 .model-desk")
    return resolved


def _validate_panel_url(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError("panel_url 需要是本机回环 HTTP 地址")
    text = value.strip()
    parsed = urlsplit(text)
    if parsed.scheme != "http":
        raise ConfigError("panel_url 只允许 http:// 回环地址")
    if parsed.username or parsed.password:
        raise ConfigError("panel_url 不能包含账号或密码")
    try:
        host = (parsed.hostname or "").strip("[]").lower()
        raw_port = parsed.port
    except ValueError:
        raise ConfigError("panel_url 端口或格式不正确") from None
    if host not in LOOPBACK_HOSTS:
        raise ConfigError("panel_url 只允许 127.0.0.1 / localhost / ::1")
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise ConfigError("panel_url 只能是主机与端口，不能带路径、查询或片段")
    port = 80 if raw_port is None else raw_port
    if not 1 <= port <= 65535:
        raise ConfigError("panel_url 端口不正确")
    display_host = f"[{host}]" if ":" in host else host
    return f"http://{display_host}:{port}"


def _validate_session(session_binding: str, session_id: str | None) -> tuple[str, str | None]:
    if session_binding == "host_verified":
        raise ConfigError(
            "独立配置生成入口不伪造宿主原生会话核实，禁止声明 host_verified；"
            "请使用 unknown 或显式 user_bound"
        )
    if session_binding not in SESSION_BINDINGS:
        raise ConfigError("session_binding 只能是 unknown 或 user_bound")
    if session_binding == "unknown":
        if session_id is not None and session_id != "":
            raise ConfigError("提供 --session-id 时必须显式声明 --session-binding user_bound")
        return "unknown", None
    if not isinstance(session_id, str) or not SAFE_ID_RE.fullmatch(session_id):
        raise ConfigError("user_bound 需要提供合法的显式 --session-id（1-128 位字母、数字或 _.:@+-）")
    return "user_bound", session_id


def _validate_timeout(timeout: int | None) -> int | None:
    if timeout is None:
        return None
    if isinstance(timeout, bool) or not isinstance(timeout, int) or not 1 <= timeout <= 120:
        raise ConfigError("timeout 需要是 1 到 120 之间的整数秒")
    return timeout


def _validate_output(value: str) -> Path:
    text = _check_absolute_text(value, "output")
    path = Path(text)
    if _has_forbidden_part(path, FORBIDDEN_OUTPUT_PARTS):
        raise ConfigError("output 不能写入 .model-desk 或宿主全局配置目录")
    parent = path.parent
    if not parent.is_dir():
        raise ConfigError("output 的父目录必须已经存在")
    resolved_parent = parent.resolve(strict=True)
    if _has_forbidden_part(resolved_parent, FORBIDDEN_OUTPUT_PARTS):
        raise ConfigError("output 不能通过链接写入 .model-desk 或宿主全局配置目录")
    if os.path.lexists(path):
        raise FileExistsError(f"输出文件已存在，拒绝覆盖：{path}")
    return path


def _validate_plugin_output(value: str) -> Path:
    text = _check_absolute_text(value, "plugin_output")
    path = Path(text)
    if path.parent == path or ".." in path.parts:
        raise ConfigError("plugin_output 需要是规范的新子目录绝对路径，不能包含 ..")
    if _has_forbidden_part(path, FORBIDDEN_OUTPUT_PARTS):
        raise ConfigError("plugin_output 不能写入 .model-desk 或宿主全局配置目录")
    parent = path.parent
    if not parent.is_dir():
        raise ConfigError("plugin_output 的父目录必须已经存在")
    resolved_parent = parent.resolve(strict=True)
    if _has_forbidden_part(resolved_parent, FORBIDDEN_OUTPUT_PARTS):
        raise ConfigError("plugin_output 不能通过链接写入 .model-desk 或宿主全局配置目录")
    if os.path.lexists(path):
        raise FileExistsError(f"输出目录已存在，拒绝覆盖：{path}")
    return path


def _toml_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def render_codex_toml(config: dict, server_name: str = DEFAULT_SERVER_NAME) -> str:
    entry = config["mcpServers"][server_name]
    args_lines = ",\n".join(f"  {_toml_string(item)}" for item in entry["args"])
    return (
        f"[mcp_servers.{server_name}]\n"
        f"command = {_toml_string(entry['command'])}\n"
        f"args = [\n{args_lines}\n]\n"
    )


def build_plugin_manifest(
    *,
    plugin_name: str = DEFAULT_PLUGIN_NAME,
    version: str = PLUGIN_VERSION,
    description: str = PLUGIN_DESCRIPTION,
) -> dict:
    if not isinstance(plugin_name, str) or len(plugin_name) > 64 or not PLUGIN_NAME_RE.fullmatch(plugin_name):
        raise ConfigError("plugin_name 需要是最多 64 个字符的小写字母或数字，可用单个连字符分隔")
    if not isinstance(version, str) or not version.strip():
        raise ConfigError("version 需要是非空版本号字符串")
    if not isinstance(description, str) or not description.strip():
        raise ConfigError("description 需要是非空说明字符串")
    return {
        "name": plugin_name,
        "version": version.strip(),
        "description": description.strip(),
        "skills": "./skills/",
        "mcpServers": "./.mcp.json",
        "interface": {"displayName": "模型工作台（Codex 主脑）"},
    }


def build_skill_markdown(server_name: str = DEFAULT_SERVER_NAME) -> str:
    return (
        "---\n"
        "name: model-desk-brain\n"
        "description: Codex 独立主脑插件协作流程：预检状态信号、路由预览、异步派发、交付核对与独立验收。\n"
        "---\n\n"
        "# Model Desk Codex 主脑协作指引\n\n"
        f"本插件通过 `{server_name}`（`brain_mcp_server.py --host codex`）与本机模型工作台解耦对接，不依赖 DSH 或 Antigravity。\n\n"
        "1. **首轮预检**：首轮对话先调用 `brain_preflight`（不调用执行模型、不派发任务），展示共享 `user_signal.text` 与真实候选。\n"
        "2. **选型与预览**：用 `brain_candidates` 查看真实范围与默认执行 Agent，用 `brain_route_preview` 按显式 `model_id` 预检路由与预算门禁。\n"
        "3. **异步派发**：使用 `brain_dispatch`（显式 `request_id` 与 1-20 条 `acceptance`）；同 `request_id` 同内容幂等，响应丢失时先调用 `brain_request_status` 核对，不换 ID 重派。\n"
        "4. **只读查询与独立验收**：用 `brain_status` / `brain_delivery` 查看执行进度与成果；`completed` 不等于 `accepted`。主脑必须独立检查实际改动与测试证据后调用 `brain_review`（逐条提交证据），需要修正时至多调用一次 `brain_rework`。\n"
        "5. **计划与集成**：多阶段任务与多分支集成继续复用 `brain_plan`、`brain_integrate`、`brain_accept_integration` 与 `brain_finalize`。\n"
        "6. **安全边界**：未绑定会话（`unknown`）只允许只读查询，变更工具保持拒绝；不要把本机生成的插件目录提交至公共 Git 仓库。\n"
    )


def build_readme_markdown(
    *,
    plugin_name: str,
    server_name: str,
    session_binding: str,
) -> str:
    mode_note = (
        "当前配置为显式 `user_bound` 责任绑定，可执行派发、独立验收、整改与集成操作。"
        if session_binding == "user_bound"
        else "当前配置为默认 `unknown` 只读模式，所有变更工具（派发/验收/整改等）保持拒绝。"
    )
    return (
        f"# {plugin_name}\n\n"
        f"本目录由 `integrations/codex-brain/prepare_codex_brain.py` 生成，用于将 Codex 作为独立主脑接入本机模型工作台（MCP 服务名：`{server_name}`）。\n\n"
        f"- {mode_note}\n"
        "- 从 Codex 本机插件目录加载此插件时，Codex 从 `.mcp.json` 注册 MCP 服务。单独配置 MCP 时可使用 `codex_mcp.toml`。\n"
        "- 首次调用 `brain_preflight` 前，请先显式运行工作台启动脚本（例如 `.\\打开模型工作台.ps1 -NoBrowser`）。\n"
        "- 完整工作流指引见 `skills/model-desk-brain/SKILL.md`。\n"
        "- 请勿将包含本机绝对路径与责任会话绑定的目录提交至 Git 仓库。\n"
    )


def build_config(
    *,
    workbench: str,
    python: str,
    project: str,
    owner: str = DEFAULT_OWNER,
    server_name: str = DEFAULT_SERVER_NAME,
    panel_url: str = DEFAULT_PANEL_URL,
    session_binding: str = "unknown",
    session_id: str | None = None,
    launcher: str = DEFAULT_LAUNCHER,
    timeout: int | None = None,
) -> dict:
    if not isinstance(server_name, str) or not SERVER_NAME_RE.fullmatch(server_name):
        raise ConfigError("server_name 需要是 1 到 32 位字母、数字、下划线或连字符")
    if not isinstance(owner, str) or not OWNER_ID_RE.fullmatch(owner):
        raise ConfigError("owner 标识格式不正确")
    if not isinstance(launcher, str) or not SAFE_ID_RE.fullmatch(launcher):
        raise ConfigError("launcher 标识格式不正确")

    _workbench_root, brain_mcp_server = _validate_workbench(workbench)
    python_path = _validate_python(python)
    resolved_project = _validate_project(project)
    normalized_panel_url = _validate_panel_url(panel_url)
    binding, bound_session_id = _validate_session(session_binding, session_id)
    validated_timeout = _validate_timeout(timeout)

    args = [
        brain_mcp_server,
        "--project",
        resolved_project,
        "--host",
        HOST,
        "--owner",
        owner,
        "--role",
        ROLE,
        "--session-binding",
        binding,
    ]
    if bound_session_id is not None:
        args.extend(["--session-id", bound_session_id])
    args.extend(["--launcher", launcher, "--panel-url", normalized_panel_url])
    if validated_timeout is not None:
        args.extend(["--timeout", str(validated_timeout)])

    return {
        "mcpServers": {
            server_name: {
                "command": python_path,
                "args": args,
            }
        }
    }


def _write_exclusive_bytes(path: Path, payload: bytes) -> int:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    descriptor = None
    created = False
    try:
        descriptor = os.open(path, flags, 0o600)
        created = True
        with os.fdopen(descriptor, "wb") as stream:
            descriptor = None
            stream.write(payload)
    except FileExistsError:
        raise
    except Exception:
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError:
                pass
        if created:
            try:
                path.unlink()
            except OSError:
                pass
        raise
    return len(payload)


def write_config(config: dict, output: str, *, server_name: str = DEFAULT_SERVER_NAME) -> dict:
    path = _validate_output(output)
    if path.suffix.lower() == ".toml":
        payload = render_codex_toml(config, server_name).encode("utf-8")
    else:
        payload = (json.dumps(config, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    written_bytes = _write_exclusive_bytes(path, payload)
    return {"output": str(path), "bytes": written_bytes}


def write_plugin(
    manifest: dict,
    config: dict,
    plugin_output: str,
    *,
    server_name: str = DEFAULT_SERVER_NAME,
    session_binding: str = "unknown",
) -> dict:
    plugin_dir = _validate_plugin_output(plugin_output)
    files_spec = [
        ("plugin_json", plugin_dir / ".codex-plugin" / "plugin.json", (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")),
        ("mcp_config", plugin_dir / ".mcp.json", (json.dumps(config, ensure_ascii=False, indent=2) + "\n").encode("utf-8")),
        ("codex_toml", plugin_dir / "codex_mcp.toml", render_codex_toml(config, server_name).encode("utf-8")),
        ("skill_md", plugin_dir / "skills" / "model-desk-brain" / "SKILL.md", build_skill_markdown(server_name).encode("utf-8")),
        ("readme_md", plugin_dir / "README.md", build_readme_markdown(
            plugin_name=manifest["name"],
            server_name=server_name,
            session_binding=session_binding,
        ).encode("utf-8")),
    ]
    created_dirs: list[Path] = []
    created_files: list[Path] = []
    written_files: dict[str, str] = {}
    written_bytes: dict[str, int] = {}
    try:
        try:
            os.mkdir(plugin_dir)
        except FileExistsError:
            raise FileExistsError(f"输出目录已存在，拒绝覆盖：{plugin_dir}") from None
        created_dirs.append(plugin_dir)
        for rel_dir in (plugin_dir / ".codex-plugin", plugin_dir / "skills", plugin_dir / "skills" / "model-desk-brain"):
            os.mkdir(rel_dir)
            created_dirs.append(rel_dir)
        for key, file_path, payload in files_spec:
            size = _write_exclusive_bytes(file_path, payload)
            created_files.append(file_path)
            written_files[key] = str(file_path)
            written_bytes[key] = size
    except Exception:
        for file_path in reversed(created_files):
            try:
                file_path.unlink()
            except OSError:
                pass
        for directory in reversed(created_dirs):
            try:
                directory.rmdir()
            except OSError:
                pass
        raise
    written_bytes["total"] = sum(written_bytes.values())
    return {
        "plugin_output": str(plugin_dir),
        "files": written_files,
        "bytes": written_bytes,
    }


def generate(
    *,
    workbench: str,
    python: str,
    project: str,
    output: str | None = None,
    plugin_output: str | None = None,
    plugin_name: str = DEFAULT_PLUGIN_NAME,
    owner: str = DEFAULT_OWNER,
    server_name: str = DEFAULT_SERVER_NAME,
    panel_url: str = DEFAULT_PANEL_URL,
    session_binding: str = "unknown",
    session_id: str | None = None,
    launcher: str = DEFAULT_LAUNCHER,
    timeout: int | None = None,
) -> dict:
    if output is not None and plugin_output is not None:
        raise ConfigError("--output 与 --plugin-output 不能同时使用，请二选一")
    if plugin_output is None and plugin_name != DEFAULT_PLUGIN_NAME:
        raise ConfigError("提供 --plugin-name 时必须配合 --plugin-output")
    manifest = build_plugin_manifest(plugin_name=plugin_name) if plugin_output is not None else None
    config = build_config(
        workbench=workbench,
        python=python,
        project=project,
        owner=owner,
        server_name=server_name,
        panel_url=panel_url,
        session_binding=session_binding,
        session_id=session_id,
        launcher=launcher,
        timeout=timeout,
    )
    toml_text = render_codex_toml(config, server_name)
    mutations_allowed = session_binding == "user_bound"
    if output is not None:
        written = write_config(config, output, server_name=server_name)
        return {
            "ok": True,
            "output": written["output"],
            "bytes": written["bytes"],
            "server_name": server_name,
            "host": HOST,
            "session_binding": session_binding,
            "mutations_allowed": mutations_allowed,
            "next": (
                "请先显式启动本机模型工作台，再在目标项目加载该 Codex 主脑 MCP 配置并首轮调用 brain_preflight；"
                "不要把含本机路径的配置提交进 Git，本工具未修改真实 Codex 全局设置。"
            ),
        }
    if plugin_output is not None:
        assert manifest is not None
        written = write_plugin(
            manifest,
            config,
            plugin_output,
            server_name=server_name,
            session_binding=session_binding,
        )
        return {
            "ok": True,
            "output": None,
            "plugin_output": written["plugin_output"],
            "plugin_name": manifest["name"],
            "files": written["files"],
            "bytes": written["bytes"],
            "server_name": server_name,
            "host": HOST,
            "session_binding": session_binding,
            "mutations_allowed": mutations_allowed,
            "next": (
                "请先显式启动本机模型工作台，再在 Codex 中加载生成的独立主脑插件配置并首轮调用 brain_preflight；"
                "不要把含本机路径的插件目录提交进 Git，本工具未修改真实 Codex 全局设置。"
            ),
        }
    return {
        "ok": True,
        "output": None,
        "server_name": server_name,
        "host": HOST,
        "session_binding": session_binding,
        "mutations_allowed": mutations_allowed,
        "config": config,
        "codex_toml": toml_text,
    }


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description=(
            "生成项目范围的 Codex 独立主脑 MCP 配置或插件目录；"
            "复用 brain_mcp_server.py --host codex，与 DSH、Antigravity 及旧 CLI 规则解耦。"
        ),
    )
    parser.add_argument("--workbench", required=True, help="显式本机模型工作台根目录的绝对路径")
    parser.add_argument("--python", required=True, help="显式本机 Python 解释器的绝对路径")
    parser.add_argument("--project", required=True, help="显式目标项目目录的绝对路径")
    parser.add_argument("--output", default=None, help="可选；独占创建的 .toml 或 .json 配置文件绝对路径")
    parser.add_argument("--plugin-output", default=None, help="可选；独占创建的独立插件目录绝对路径")
    parser.add_argument("--plugin-name", default=DEFAULT_PLUGIN_NAME, help="可选；写入 plugin.json 的插件标识")
    parser.add_argument("--owner", default=DEFAULT_OWNER, help="不可变的主脑拥有者标识（默认 codex-main）")
    parser.add_argument("--server-name", default=DEFAULT_SERVER_NAME, help="MCP 服务器键名（默认 model_desk_brain）")
    parser.add_argument("--panel-url", default=DEFAULT_PANEL_URL, help="已运行本机工作台的回环 HTTP 地址")
    parser.add_argument(
        "--session-binding",
        default="unknown",
        choices=SESSION_BINDINGS,
        help="会话责任归属：默认 unknown（变更工具拒绝）；显式 user_bound 须配合 --session-id",
    )
    parser.add_argument("--session-id", default=None, help="显式用户绑定的专用会话标识")
    parser.add_argument("--launcher", default=DEFAULT_LAUNCHER, help="启动入口标识（默认 codex-brain-plugin）")
    parser.add_argument("--timeout", type=int, default=None, help="可选；单次本机 HTTP 超时秒数（1-120）")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
    args = parse_args(argv)
    try:
        result = generate(
            workbench=args.workbench,
            python=args.python,
            project=args.project,
            output=args.output,
            plugin_output=args.plugin_output,
            plugin_name=args.plugin_name,
            owner=args.owner,
            server_name=args.server_name,
            panel_url=args.panel_url,
            session_binding=args.session_binding,
            session_id=args.session_id,
            launcher=args.launcher,
            timeout=args.timeout,
        )
    except FileExistsError as error:
        print(str(error), file=sys.stderr)
        return 3
    except ConfigError as error:
        print(str(error), file=sys.stderr)
        return 2
    except OSError as error:
        print(f"写入输出失败：{error}", file=sys.stderr)
        return 1
    if args.output is None and args.plugin_output is None:
        print(json.dumps({"config": result["config"], "codex_toml": result["codex_toml"]}, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
