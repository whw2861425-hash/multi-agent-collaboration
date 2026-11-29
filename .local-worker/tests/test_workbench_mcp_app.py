"""Offline validation tests for the host-neutral workbench MCP App proxy.

Only request-path whitelisting is exercised; importing the module, listing
tools or reading the UI resource never starts the panel service.  The real
``mcp`` package is used when the workbench environment provides it; otherwise a
minimal attribute stub keeps these pure-regex checks runnable offline without
installing anything.
"""
from pathlib import Path
import sys
import types as types_module
import unittest

HERE = Path(__file__).resolve().parents[1]
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

try:
    import mcp  # noqa: F401
except ImportError:
    mcp_stub = types_module.ModuleType('mcp')
    types_stub = types_module.ModuleType('mcp.types')
    for name in ('Tool', 'Resource', 'TextContent', 'CallToolResult', 'ToolAnnotations'):
        setattr(types_stub, name, type(name, (), {}))
    server_stub = types_module.ModuleType('mcp.server')
    lowlevel_stub = types_module.ModuleType('mcp.server.lowlevel')
    helper_stub = types_module.ModuleType('mcp.server.lowlevel.helper_types')
    helper_stub.ReadResourceContents = type('ReadResourceContents', (), {})
    server_stub.lowlevel = lowlevel_stub
    lowlevel_stub.helper_types = helper_stub
    mcp_stub.types = types_stub
    mcp_stub.server = server_stub
    sys.modules.update({'mcp': mcp_stub, 'mcp.types': types_stub, 'mcp.server': server_stub,
                        'mcp.server.lowlevel': lowlevel_stub,
                        'mcp.server.lowlevel.helper_types': helper_stub})

import workbench_mcp_app as app


class ValidateRequestTests(unittest.TestCase):
    def test_dotted_model_ids_build_legal_routes(self):
        for path in ('/api/models/codex-gpt-5.4/save', '/api/models/codex-gpt-5.4/delete',
                     '/api/models/codex-gpt-5.4/test', '/api/models/codex-gpt-5.4/default',
                     '/api/models/codex-gpt-5.4/balance', '/api/models/codex-gpt-5.4/thinking'):
            self.assertEqual(app.validate_request(path, 'POST'), path)

    def test_agent_default_route_is_whitelisted_not_404(self):
        for path in ('/api/models/codex-gpt-5.4/agent-default', '/api/models/modeldesk/agent-default',
                     '/api/models/agy_gemini-3.pro/agent-default'):
            self.assertEqual(app.validate_request(path, 'POST'), path)

    def test_parent_current_and_empty_segments_stay_rejected(self):
        for path in ('/api/tasks/../cancel', '/api/tasks/a/../cancel', '/api/goals/..',
                     '/api/goals/.', '/api/tasks/./cancel', '/api/tasks//cancel',
                     '/api/tasks//', '/api/models//agent-default'):
            with self.assertRaises(app.PanelError, msg=path):
                app.validate_request(path, 'POST')

    def test_traversal_escape_characters_stay_rejected(self):
        for path in ('/api/tasks/..%2Fcancel', '/api/tasks/x\\y/cancel', '/api/tasks/x y/cancel',
                     '/api/tasks/x?y/cancel', '/api/tasks/x#y/cancel'):
            with self.assertRaises(app.PanelError, msg=path):
                app.validate_request(path, 'POST')

    def test_existing_routes_keep_their_shapes(self):
        self.assertEqual(app.validate_request('/api/tasks/task-1/log', 'GET'), '/api/tasks/task-1/log')
        self.assertEqual(app.validate_request('/api/goals/goal-1/plan', 'GET'), '/api/goals/goal-1/plan')
        self.assertEqual(app.validate_request('/api/stages/stage-1', 'GET'), '/api/stages/stage-1')
        self.assertEqual(app.validate_request('/api/execution-endpoints/antigravity', 'POST'),
                         '/api/execution-endpoints/antigravity')
        # Leading hyphen segments were valid before the relaxation and stay valid.
        self.assertEqual(app.validate_request('/api/tasks/-legacy/cancel', 'POST'),
                         '/api/tasks/-legacy/cancel')
        with self.assertRaises(app.PanelError):
            app.validate_request('/api/tasks/..', 'GET')
        with self.assertRaises(app.PanelError):
            app.validate_request('/api/unknown', 'GET')


if __name__ == '__main__':
    unittest.main()
