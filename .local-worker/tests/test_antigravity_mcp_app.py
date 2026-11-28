"""Native Antigravity MCP Apps handshake tests with a temporary loopback fixture."""
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import tempfile
import threading
import unittest

from test_brain_mcp_server import StdioClient, HERE, payload, text
import project_scope

APP_CAPS = {'extensions': {
    'io.modelcontextprotocol/ui': {'mimeTypes': ['text/html;profile=mcp-app']},
    'com.google.antigravity/ui': {'entrypoints': ['aux_pane', 'global']},
}}
RESOURCE = 'ui://model-desk/workbench-v2'
PROBE_TOKEN = 'app-test-token-private'


class PanelFixture(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def reply(self, data):
        content = json.dumps(data).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def do_GET(self):
        view = self.headers.get('X-Model-Desk-View')
        self.server.calls.append(('GET', self.path, view))
        if self.path == '/api/ready':
            self.reply({'service': 'model-desk', 'ready': True, 'workspace': str(HERE.parent)})
        elif self.path == '/api/session':
            self.reply({'token': PROBE_TOKEN})
        else:
            self.reply({'viewHeader': view})

    def do_POST(self):
        token = self.headers.get('X-Panel-Token')
        if token != PROBE_TOKEN:
            self.send_error(403)
            return
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        self.server.calls.append(('POST', self.path, body.get('project')))
        self.reply({'accepted': True, 'project': body.get('project')})


class AntigravityWorkbenchTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.project = Path(folder.name) / 'project with spaces'
        self.project.mkdir()
        self.other = Path(folder.name) / 'other project'
        self.other.mkdir()
        self.panel = ThreadingHTTPServer(('127.0.0.1', 0), PanelFixture)
        self.panel.calls = []
        threading.Thread(target=self.panel.serve_forever, daemon=True).start()
        self.addCleanup(self.panel.server_close)
        self.addCleanup(self.panel.shutdown)

    def connect(self, capabilities, *, bound=False, host='antigravity'):
        arguments = [
            '--project', str(self.project), '--host', host, '--owner', 'owner', '--role', 'brain',
            '--panel-url', f'http://127.0.0.1:{self.panel.server_address[1]}',
        ]
        if bound:
            arguments.extend(['--session-binding', 'user_bound', '--session-id', 'explicit-session'])
        client = StdioClient(arguments)
        self.addCleanup(client.close)
        initialized = client.request('initialize', {
            'protocolVersion': '2025-11-25', 'capabilities': capabilities,
            'clientInfo': {'name': 'Antigravity App fixture', 'version': '2.36.0'},
        })
        self.assertNotIn('error', initialized)
        client.notify('notifications/initialized')
        return client

    def call(self, client, name, **arguments):
        data = client.request('tools/call', {'name': name, 'arguments': arguments})
        self.assertNotIn('error', data)
        return data['result']

    def test_manual_menu_discovers_and_mounts_the_project_workbench(self):
        client = self.connect(APP_CAPS)
        tools = {tool['name']: tool for tool in client.list_tools()}
        self.assertIn('brain_preflight', tools)
        self.assertEqual(tools['open_model_desk']['_meta']['ui']['resourceUri'], RESOURCE)
        self.assertEqual(tools['open_model_desk']['_meta']['com.google.antigravity/ui']['entrypoints'],
                         [{'type': 'aux_pane', 'title': '模型工作台'}])
        self.assertEqual(tools['panel_request']['_meta']['ui']['visibility'], ['app'])
        resources = client.request('resources/list')['result']['resources']
        self.assertEqual(resources[0]['uri'], RESOURCE)
        contents = client.request('resources/read', {'uri': RESOURCE})['result']['contents'][0]
        self.assertEqual(contents['mimeType'], 'text/html;profile=mcp-app')
        self.assertIn('window.modelDeskAppContext', contents['text'])
        self.assertIn('"hostName": "Antigravity"', contents['text'])
        self.assertIn('"readOnly": true', contents['text'])
        self.assertIn('ui/initialize', contents['text'])
        self.assertNotIn(PROBE_TOKEN, contents['text'])
        self.assertEqual(self.panel.calls, [])

        invalid = self.call(client, 'panel_request', path='/api/state', method='GET')
        self.assertTrue(invalid['isError'])
        opened = self.call(client, 'open_model_desk')
        self.assertTrue(payload(opened)['ready'])
        self.assertEqual(payload(opened)['view']['project'], str(self.project))
        session = self.call(client, 'panel_request', path='/api/session', method='GET')
        self.assertNotIn(PROBE_TOKEN, json.dumps(session))
        state = self.call(client, 'panel_request', path='/api/state', method='GET')
        view = project_scope.parse_view({'mode': 'project', 'project': str(self.project)})
        self.assertEqual(payload(state)['data']['viewHeader'], project_scope.encode_view_header(view))

    def test_non_app_clients_cannot_call_the_panel_proxy(self):
        for caps, host in (({}, 'antigravity'), (APP_CAPS, 'dsh')):
            client = self.connect(caps, host=host)
            names = {tool['name'] for tool in client.list_tools()}
            self.assertIn('brain_preflight', names)
            self.assertFalse({'panel_request', 'open_model_desk'} & names)
            self.assertTrue(self.call(client, 'panel_request', path='/api/state', method='GET')['isError'])
        self.assertEqual(self.panel.calls, [])

    def test_proxy_cannot_mutate_or_rebind_the_project(self):
        client = self.connect(APP_CAPS)
        self.assertFalse(self.call(client, 'open_model_desk').get('isError', False))
        preview = self.call(client, 'panel_request', path='/api/route-preview', method='POST', body={})
        self.assertEqual(payload(preview)['data']['project'], str(self.project))
        mutation = self.call(client, 'panel_request', path='/api/tasks', method='POST', body={})
        self.assertIn('仅可查看和预览', text(mutation))
        other_view = {'mode': 'project', 'project': str(self.other)}
        for view in (other_view, {'mode': 'all', 'project': None}):
            refused = self.call(client, 'panel_request', path='/api/state', method='GET', view=view)
            self.assertTrue(refused['isError'])
        for path in ('/api/projects', '/api/reviews'):
            self.assertTrue(self.call(client, 'panel_request', path=path, method='GET')['isError'])
        self.assertFalse(any(call[:2] == ('POST', '/api/tasks') for call in self.panel.calls))

    def test_user_binding_does_not_grant_panel_mutation_permissions(self):
        client = self.connect(APP_CAPS, bound=True)
        self.call(client, 'open_model_desk')
        denied = self.call(client, 'panel_request', path='/api/route-preview', method='POST',
                           body={'project': str(self.other)})
        self.assertTrue(denied['isError'])
        for path in ('/api/tasks', '/api/models', '/api/workflow'):
            mutation = self.call(client, 'panel_request', path=path, method='POST', body={})
            self.assertTrue(mutation['isError'])
        self.assertFalse(any(call[0] == 'POST' for call in self.panel.calls))
