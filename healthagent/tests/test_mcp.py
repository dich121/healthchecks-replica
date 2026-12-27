import io
import json

from django.test import TestCase

from checks.models import Check, Project
from healthagent.mcp_server import McpStdioServer
from healthagent.tools import ToolRegistry


class McpServerTests(TestCase):
    def setUp(self):
        self.project = Project.objects.create(name="Agent 项目")
        self.check = Check.objects.create(project=self.project, name="backup")
        self.registry = ToolRegistry(self.project, allow_writes=True)
        self.server = McpStdioServer(self.registry)

    def test_initialize_returns_protocol_and_server_info(self):
        response = self.server.handle({
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                       "clientInfo": {"name": "test", "version": "1"}},
        })
        self.assertEqual(response["result"]["protocolVersion"], "2024-11-05")
        self.assertEqual(response["result"]["serverInfo"]["name"], "healthchecks-agent")
        self.assertIn("tools", response["result"]["capabilities"])
        self.assertIsNone(self.server.handle({
            "jsonrpc": "2.0", "method": "notifications/initialized"}))

    def test_tools_list_contains_six_tools(self):
        response = self.server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        tools = response["result"]["tools"]
        self.assertEqual({tool["name"] for tool in tools},
                         {"list_checks", "get_check", "create_check", "ping_check",
                          "pause_check", "resume_check"})
        list_tool = next(tool for tool in tools if tool["name"] == "list_checks")
        self.assertEqual(list_tool["inputSchema"]["type"], "object")

    def test_tools_call_returns_content_and_records_ping(self):
        response = self.server.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "ping_check", "arguments": {"check_id": self.check.pk}}})
        self.assertFalse(response["result"]["isError"])
        payload = json.loads(response["result"]["content"][0]["text"])
        self.assertEqual(payload["check"]["state"], "up")
        self.check.refresh_from_db()
        self.assertIsNotNone(self.check.last_ping)

    def test_tool_error_is_an_mcp_tool_result_with_is_error(self):
        response = self.server.handle({"jsonrpc": "2.0", "id": 4, "method": "tools/call",
            "params": {"name": "get_check", "arguments": {"check_id": 999999}}})
        self.assertTrue(response["result"]["isError"])
        error = json.loads(response["result"]["content"][0]["text"])
        self.assertEqual(error["code"], "not_found")
        unknown = self.server.handle({"jsonrpc": "2.0", "id": 5, "method": "nope"})
        self.assertEqual(unknown["error"]["code"], -32601)

    def test_read_only_registry_hides_write_tools_in_mcp(self):
        server = McpStdioServer(ToolRegistry(self.project, allow_writes=False))
        response = server.handle({"jsonrpc": "2.0", "id": 6, "method": "tools/list"})
        names = {tool["name"] for tool in response["result"]["tools"]}
        self.assertEqual(names, {"list_checks", "get_check"})

    def test_serve_reads_ndjson_and_writes_ndjson(self):
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
             "params": {"name": "list_checks", "arguments": {}}},
        ]
        stdin = io.StringIO("".join(json.dumps(item) + "\n" for item in requests))
        stdout = io.StringIO()
        self.server.serve(stdin, stdout)
        lines = [json.loads(line) for line in stdout.getvalue().splitlines()]
        self.assertEqual([line.get("id") for line in lines], [1, 2])
        self.assertFalse(lines[1]["result"]["isError"])
        self.assertIn("backup", lines[1]["result"]["content"][0]["text"])