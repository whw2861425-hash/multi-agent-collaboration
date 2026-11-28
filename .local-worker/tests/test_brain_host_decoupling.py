"""Offline decoupling and 3-host standalone plugin regression tests.

Verifies that DSH, Codex and Antigravity are decoupled at the host-adapter and
UI layers, share the host-neutral main-brain core, and each can independently
run preflight, candidate discovery, route preview, dispatch, delivery inspection,
independent review, and rework via standalone plugin configurations.
"""
from __future__ import annotations

import ast
import contextlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
if str(HERE / "tests") not in sys.path:
    sys.path.insert(0, str(HERE / "tests"))

import brain_context
import brain_gateway
import brain_host_adapters
import brain_mcp_server
import delegation_policy
import dsh_brain_desktop
import model_registry as registry
import panel_server
from test_brain_mcp_server import StdioClient, payload, text

CODEX_PREPARER = HERE.parent / "integrations" / "codex-brain" / "prepare_codex_brain.py"
ANTIGRAVITY_PREPARER = HERE.parent / "integrations" / "antigravity" / "prepare_modeldesk.py"
CODEX_UI_CAPS = {
    "extensions": {
        "io.modelcontextprotocol/ui": {"mimeTypes": ["text/html;profile=mcp-app"]},
        "openai/ui": {"entrypoints": ["global", "thread"]},
    }
}
AGY_UI_CAPS = {
    "extensions": {
        "io.modelcontextprotocol/ui": {"mimeTypes": ["text/html;profile=mcp-app"]},
        "com.google.antigravity/ui": {"entrypoints": ["aux_pane", "global"]},
    }
}


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _imported_names(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                names.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module.split(".")[0])
    return names


class HostDecouplingArchitectureTests(unittest.TestCase):
    def test_no_cross_host_module_imports(self):
        agy_imports = _imported_names(HERE / "antigravity_mcp_app.py")
        codex_app_imports = _imported_names(HERE / "codex_brain_app.py")
        wb_imports = _imported_names(HERE / "workbench_mcp_app.py")
        brain_mcp_imports = _imported_names(HERE / "brain_mcp_server.py")

        self.assertNotIn("codex_mcp_server", agy_imports)
        self.assertNotIn("codex_usage", agy_imports)
        self.assertNotIn("dsh_notify", agy_imports)

        self.assertNotIn("codex_mcp_server", codex_app_imports)
        self.assertNotIn("antigravity_mcp_app", codex_app_imports)
        self.assertNotIn("dsh_notify", codex_app_imports)

        self.assertNotIn("codex_mcp_server", wb_imports)
        self.assertNotIn("codex_usage", wb_imports)
        self.assertNotIn("antigravity_mcp_app", wb_imports)
        self.assertNotIn("dsh_notify", wb_imports)

        self.assertNotIn("antigravity_mcp_app", brain_mcp_imports)
        self.assertNotIn("codex_brain_app", brain_mcp_imports)
        self.assertNotIn("codex_mcp_server", brain_mcp_imports)
        self.assertNotIn("dsh_notify", brain_mcp_imports)

    def test_host_adapter_registry_and_fail_closed_completion_channel(self):
        adapters = {a.host: a for a in brain_host_adapters.list_adapters()}
        self.assertEqual(set(adapters), {"dsh", "codex", "antigravity"})
        self.assertTrue(adapters["dsh"].supports_wakeup)
        self.assertFalse(adapters["dsh"].supports_ui_app)
        self.assertFalse(adapters["codex"].supports_wakeup)
        self.assertTrue(adapters["codex"].supports_ui_app)
        self.assertFalse(adapters["antigravity"].supports_wakeup)
        self.assertTrue(adapters["antigravity"].supports_ui_app)

        generic = brain_host_adapters.get_adapter("future-host")
        self.assertFalse(generic.supports_wakeup)
        self.assertFalse(generic.supports_ui_app)

        with self.assertRaises(brain_context.ContextError):
            brain_host_adapters.configure_context(None)

        self.assertIn("brain_host_adapters.py", dsh_brain_desktop.RUNTIME_FILES)
        self.assertEqual(
            (HERE / "dsh_brain_desktop.py").read_bytes(),
            (HERE.parent / "integrations" / "dsh-brain" / "dsh_brain_desktop.py").read_bytes(),
        )

        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / "proj"
            project.mkdir()
            for host in ("codex", "antigravity"):
                ctx = brain_context.build_context(
                    project=str(project),
                    host=host,
                    owner=f"{host}-main",
                    role="brain",
                    session_binding="user_bound",
                    operator_session=f"{host}-s1",
                )
                with mock.patch.dict(os.environ, {"MODEL_DESK_COMPLETION_HOST": "dsh"}, clear=False):
                    with self.assertRaises(brain_context.ContextError):
                        brain_host_adapters.configure_context(ctx)

            # Verify brain_mcp_server.main() catches completion-host mismatch with exit code 2 (no raw traceback).
            stderr_buf = io.StringIO()
            with mock.patch.dict(os.environ, {"MODEL_DESK_COMPLETION_HOST": "dsh"}, clear=False), \
                 contextlib.redirect_stderr(stderr_buf):
                with self.assertRaises(SystemExit) as exited:
                    brain_mcp_server.main([
                        "--project", str(project),
                        "--host", "codex",
                        "--owner", "codex-main",
                        "--role", "brain",
                    ])
            self.assertEqual(exited.exception.code, 2)
            self.assertIn("主脑 MCP 启动配置无效", stderr_buf.getvalue())
            self.assertNotIn("Traceback", stderr_buf.getvalue())


class _PanelFixture(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def _reply(self, data):
        raw = json.dumps(data).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        self.server.calls.append(("GET", self.path))
        if self.path == "/api/ready":
            self._reply({"service": "model-desk", "ready": True, "workspace": str(HERE.parent)})
        elif self.path == "/api/session":
            self._reply({"token": "codex-app-private-token"})
        else:
            self._reply({"viewHeader": self.headers.get("X-Model-Desk-View")})

    def do_POST(self):
        if self.headers.get("X-Panel-Token") != "codex-app-private-token":
            self.send_error(403)
            return
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.calls.append(("POST", self.path, body.get("project")))
        self._reply({"accepted": True, "project": body.get("project")})


class CodexBrainAppNegotiationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.project = Path(tmp.name) / "codex proj"
        self.project.mkdir()
        self.other = Path(tmp.name) / "other proj"
        self.other.mkdir()
        self.panel = ThreadingHTTPServer(("127.0.0.1", 0), _PanelFixture)
        self.panel.calls = []
        threading.Thread(target=self.panel.serve_forever, daemon=True).start()
        self.addCleanup(self.panel.server_close)
        self.addCleanup(self.panel.shutdown)

    def _connect(self, caps, *, host="codex"):
        client = StdioClient([
            "--project", str(self.project),
            "--host", host,
            "--owner", f"{host}-main",
            "--role", "brain",
            "--session-binding", "user_bound",
            "--session-id", f"{host}-session-1",
            "--panel-url", f"http://127.0.0.1:{self.panel.server_address[1]}",
        ])
        self.addCleanup(client.close)
        init = client.request("initialize", {
            "protocolVersion": "2025-11-25",
            "capabilities": caps,
            "clientInfo": {"name": "Codex fixture", "version": "1.0.0"},
        })
        self.assertNotIn("error", init)
        client.notify("notifications/initialized")
        return client

    def test_codex_host_negotiates_openai_ui_and_rejects_antigravity_caps(self):
        client = self._connect(CODEX_UI_CAPS, host="codex")
        tools = {t["name"]: t for t in client.list_tools()}
        self.assertIn("brain_dispatch", tools)
        self.assertIn("brain_review", tools)
        self.assertIn("open_model_desk", tools)
        self.assertIn("panel_request", tools)
        self.assertEqual(tools["open_model_desk"]["_meta"]["openai/ui"]["entrypoints"], [
            {"type": "global"}, {"type": "thread"},
        ])
        contents = client.request("resources/read", {"uri": "ui://model-desk/workbench-v2"})["result"]["contents"][0]
        self.assertIn('"hostName": "Codex"', contents["text"])
        self.assertIn('"readOnly": true', contents["text"])
        self.assertEqual(self.panel.calls, [])

        opened = client.request("tools/call", {"name": "open_model_desk", "arguments": {}})["result"]
        self.assertFalse(opened.get("isError", False))
        self.assertEqual(payload(opened)["view"]["project"], str(self.project))
        denied = client.request("tools/call", {
            "name": "panel_request",
            "arguments": {"path": "/api/tasks", "method": "POST", "body": {}},
        })["result"]
        self.assertTrue(denied["isError"])

        # Cross-host UI caps (Antigravity caps or missing entrypoints on Codex host) must not mount UI tools.
        for bad_caps in (
            AGY_UI_CAPS,
            {"extensions": {"io.modelcontextprotocol/ui": {}, "openai/ui": {}}},
        ):
            mismatched = self._connect(bad_caps, host="codex")
            names = {t["name"] for t in mismatched.list_tools()}
            self.assertIn("brain_dispatch", names)
            self.assertNotIn("open_model_desk", names)
            self.assertNotIn("panel_request", names)


class ThreeHostPluginWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.codex_prep = _load_module("codex_prepare", CODEX_PREPARER)
        self.agy_prep = _load_module("antigravity_prepare", ANTIGRAVITY_PREPARER)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_codex_preparer_outputs_plugin_bundle_and_enforces_boundaries(self):
        wb = self.root / "My Workbench"
        (wb / ".local-worker").mkdir(parents=True)
        (wb / ".local-worker" / "brain_mcp_server.py").write_text("# fixture\n", encoding="utf-8")
        py_exe = self.root / "My Python" / "python.exe"
        py_exe.parent.mkdir(parents=True)
        py_exe.write_text("fixture\n", encoding="utf-8")
        proj = self.root / "My Project"
        proj.mkdir()
        plugins_dir = proj / ".codex-plugins"
        plugins_dir.mkdir()
        plugin_dir = plugins_dir / "model-desk-codex-brain"

        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = self.codex_prep.main([
                "--workbench", str(wb),
                "--python", str(py_exe),
                "--project", str(proj),
                "--session-binding", "user_bound",
                "--session-id", "codex-chat-1",
                "--plugin-output", str(plugin_dir),
            ])
        self.assertEqual(code, 0)
        summary = json.loads(stdout.getvalue())
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["host"], "codex")
        self.assertTrue(summary["mutations_allowed"])
        expected_files = {
            plugin_dir / ".codex-plugin" / "plugin.json",
            plugin_dir / ".mcp.json",
            plugin_dir / "codex_mcp.toml",
            plugin_dir / "skills" / "model-desk-brain" / "SKILL.md",
            plugin_dir / "README.md",
        }
        for path in expected_files:
            self.assertTrue(path.is_file(), f"missing {path}")
            raw = path.read_bytes()
            self.assertTrue(raw.endswith(b"\n"))
            self.assertNotIn(b"\r\n", raw)

        manifest = json.loads((plugin_dir / ".codex-plugin" / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["mcpServers"], "./.mcp.json")
        self.assertEqual(manifest["skills"], "./skills/")
        cfg = json.loads((plugin_dir / manifest["mcpServers"]).read_text(encoding="utf-8"))
        args = cfg["mcpServers"]["model_desk_brain"]["args"]
        self.assertEqual(args[args.index("--host") + 1], "codex")
        self.assertEqual(args[args.index("--role") + 1], "brain")
        self.assertEqual(args[args.index("--session-binding") + 1], "user_bound")
        self.assertEqual(args[args.index("--session-id") + 1], "codex-chat-1")

        # Existing plugin directory must be refused with exit code 3.
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            dup_code = self.codex_prep.main([
                "--workbench", str(wb),
                "--python", str(py_exe),
                "--project", str(proj),
                "--plugin-output", str(plugin_dir),
            ])
        self.assertEqual(dup_code, 3)

        # Forbidden global dirs and host_verified must be refused.
        codex_global = self.root / ".codex"
        codex_global.mkdir()
        for bad in (
            {"plugin_output": str(codex_global / "model-desk")},
            {"plugin_output": str(plugins_dir / "hv"), "session_binding": "host_verified", "session_id": "s1"},
            {"plugin_output": str(plugins_dir / "ub"), "session_binding": "user_bound"},
        ):
            with self.assertRaises(self.codex_prep.ConfigError):
                self.codex_prep.generate(workbench=str(wb), python=str(py_exe), project=str(proj), **bad)

        # Partial write failure rolls back every file and subdirectory.
        rollback_dir = plugins_dir / "rollback-test"
        real_fdopen = self.codex_prep.os.fdopen
        calls = 0

        def fail_on_fourth(*a, **kw):
            nonlocal calls
            calls += 1
            if calls == 4:
                raise OSError("simulated fourth write failure")
            return real_fdopen(*a, **kw)

        with mock.patch.object(self.codex_prep.os, "fdopen", side_effect=fail_on_fourth):
            with self.assertRaises(OSError):
                self.codex_prep.generate(
                    workbench=str(wb), python=str(py_exe), project=str(proj),
                    plugin_output=str(rollback_dir),
                )
        self.assertFalse(rollback_dir.exists())

    def test_three_hosts_dispatch_review_rework_and_isolate_ownership(self):
        project = self.root / "shared project"
        project.mkdir()
        unrelated_cwd = self.root / "unrelated cwd"
        unrelated_cwd.mkdir()
        registry_home = self.root / "wb-data"
        registry_home.mkdir()
        saved = registry.HERE, registry.REGISTRY, registry.RUNS
        registry.HERE = registry_home
        registry.REGISTRY = registry_home / "models.json"
        registry.RUNS = registry_home / "runs"
        registry.write_json(registry_home / "workflow.json", {"enabled": True})
        registry.write_json(
            registry.REGISTRY,
            {
                "default_model": "mock",
                "models": [
                    {
                        "id": "mock",
                        "name": "Mock",
                        "provider": "local",
                        "model": "mock",
                        "enabled": True,
                        "max_input_tokens": 32768,
                        "max_output_tokens": 4096,
                        "preferred_tasks": [],
                        "max_task_complexity": "simple",
                    }
                ],
            },
        )
        brain_gateway._CAPABILITIES.clear()
        submitted = []
        patches = [
            mock.patch.object(
                panel_server.dsh_worker,
                "availability",
                return_value={"ready": True, "message": ""},
            ),
            mock.patch.object(
                panel_server.EXECUTOR,
                "submit",
                side_effect=lambda fn, task_id: submitted.append(task_id),
            ),
        ]
        for patch in patches:
            patch.start()

        server = ThreadingHTTPServer(("127.0.0.1", 0), panel_server.Handler)
        server.daemon_threads = True
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        panel_url = f"http://127.0.0.1:{server.server_address[1]}"

        def cleanup():
            server.shutdown()
            server.server_close()
            server_thread.join(timeout=5)
            for patch in reversed(patches):
                patch.stop()
            brain_gateway._CAPABILITIES.clear()
            registry.HERE, registry.REGISTRY, registry.RUNS = saved

        self.addCleanup(cleanup)

        codex_cfg = self.codex_prep.build_config(
            workbench=str(HERE.parent),
            python=sys.executable,
            project=str(project),
            owner="codex-main",
            session_binding="user_bound",
            session_id="codex-s1",
            panel_url=panel_url,
        )
        agy_cfg = self.agy_prep.build_config(
            workbench=str(HERE.parent),
            python=sys.executable,
            project=str(project),
            owner="antigravity-main",
            session_binding="user_bound",
            session_id="agy-s1",
            panel_url=panel_url,
        )
        dsh_args = [
            "--project", str(project),
            "--host", "dsh",
            "--owner", "dsh-main",
            "--role", "brain",
            "--session-binding", "user_bound",
            "--session-id", "dsh-s1",
            "--panel-url", panel_url,
        ]
        host_args = {
            "dsh": dsh_args,
            "codex": codex_cfg["mcpServers"]["model_desk_brain"]["args"][1:],
            "antigravity": agy_cfg["mcpServers"]["model_desk_brain"]["args"][1:],
        }

        import task_finalization

        dispatched_tasks = {}
        clients = {}
        for host, args in host_args.items():
            client = StdioClient(args, cwd=unrelated_cwd, registry_home=registry_home)
            self.addCleanup(client.close)
            client.initialize()
            clients[host] = client

        for host, client in clients.items():
            pre = client.call("brain_preflight")
            self.assertFalse(pre.get("isError", False), (host, text(pre)))
            self.assertEqual(payload(pre)["user_signal"]["state"], "ready")

            cands = client.call("brain_candidates")
            self.assertFalse(cands.get("isError", False))
            self.assertIn("mock", payload(cands)["selectable_model_ids"])

            preview = client.call(
                "brain_route_preview",
                {"model_id": "mock", "prompt": f"preview from {host}", "kind": "edit"},
            )
            self.assertFalse(preview.get("isError", False), (host, text(preview)))

            disp = client.call(
                "brain_dispatch",
                {
                    "request_id": f"req-{host}-1",
                    "prompt": f"hello from {host}",
                    "model_id": "mock",
                    "kind": "edit",
                    "files": ["a.py"],
                    "acceptance": ["独立核对输出"],
                },
            )
            self.assertFalse(disp.get("isError", False), (host, text(disp)))
            task_id = payload(disp)["task"]["task_id"]
            dispatched_tasks[host] = task_id

            run = registry.task_dir(task_id, str(project))
            registry.patch_task(run, status="completed", phase="已完成", ended_at=registry.now())
            (run / "answer.txt").write_text(f"{host} mock deliverable", encoding="utf-8")
            delegation_policy.record_executor(
                run,
                {
                    "completed": True,
                    "changed_files": ["a.py"],
                    "test": {"exit_code": 0, "output": "ok"},
                },
            )
            task_finalization.settle(run)

            status_res = client.call("brain_status", {"task_id": task_id})
            self.assertFalse(status_res.get("isError", False))

            deliv = client.call("brain_delivery", {"task_id": task_id})
            self.assertFalse(deliv.get("isError", False))
            self.assertEqual(payload(deliv)["delivery_state"], "executor_completed_unaccepted")

            review = client.call(
                "brain_review",
                {
                    "request_id": f"rev-{host}-1",
                    "task_id": task_id,
                    "action": "accept",
                    "criteria": [
                        {
                            "id": "c1",
                            "status": "pass",
                            "evidence": [
                                {"source": "reviewer_inspection", "detail": f"{host} checked"}
                            ],
                        }
                    ],
                },
            )
            self.assertFalse(review.get("isError", False), (host, text(review)))
            self.assertEqual(payload(review)["receipt"]["summary"]["state"], delegation_policy.ACCEPTED)

        # Cross-host ownership isolation: Antigravity & DSH cannot review Codex's task,
        # while same-project history read returns project_read_only.
        for peer in ("antigravity", "dsh"):
            cross_read = clients[peer].call("brain_status", {"task_id": dispatched_tasks["codex"]})
            self.assertFalse(cross_read.get("isError", False))
            self.assertEqual(payload(cross_read)["access"]["mode"], "project_read_only")

            cross_review = clients[peer].call(
                "brain_review",
                {
                    "request_id": f"cross-rev-{peer}",
                    "task_id": dispatched_tasks["codex"],
                    "action": "block",
                    "notes": "unauthorized cross-host review",
                },
            )
            self.assertTrue(cross_review.get("isError", False))


if __name__ == "__main__":
    unittest.main()
