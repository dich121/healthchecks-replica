"""Small MCP-compatible JSON-RPC 2.0 stdio server for Healthchecks tools."""
from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any, TextIO

from . import __version__


class McpStdioServer:
    """Handles the MCP methods needed for tool discovery and tool calls."""

    SUPPORTED_PROTOCOLS = {"2024-11-05", "2025-03-26", "2025-06-18"}

    def __init__(self, registry: ToolRegistry):
        self.registry = registry

    @staticmethod
    def _error(request_id: Any, code: int, message: str) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}

    def handle(self, message: Any) -> dict[str, Any] | None:
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or not isinstance(message.get("method"), str):
            return self._error(message.get("id") if isinstance(message, dict) else None, -32600,
                              "Invalid Request")
        request_id = message.get("id")
        has_id = "id" in message
        method = message["method"]
        params = message.get("params") or {}

        if method == "initialize":
            if not isinstance(params, dict):
                return self._error(request_id, -32602, "initialize params must be an object")
            requested = params.get("protocolVersion")
            version = requested if requested in self.SUPPORTED_PROTOCOLS else "2024-11-05"
            return {
                "jsonrpc": "2.0", "id": request_id,
                "result": {
                    "protocolVersion": version,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "healthchecks-agent", "version": __version__},
                    "instructions": "Use the Healthchecks tools to inspect this project before answering. "
                        "Write tools are disabled unless the server was started with --allow-write.",
                },
            }
        if method == "notifications/initialized" or method == "notifications/cancelled":
            return None
        if method == "ping":
            return {"jsonrpc": "2.0", "id": request_id, "result": {}}
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": request_id,
                    "result": {"tools": self.registry.mcp_tools()}}
        if method == "tools/call":
            if not isinstance(params, dict) or not isinstance(params.get("name"), str):
                return self._error(request_id, -32602, "tools/call requires a tool name")
            arguments = params.get("arguments") or {}
            if not isinstance(arguments, dict):
                return self._error(request_id, -32602, "tool arguments must be an object")
            outcome = self.registry.call(params["name"], arguments)
            if outcome.get("ok"):
                return {"jsonrpc": "2.0", "id": request_id, "result": {
                    "content": [{"type": "text",
                                 "text": json.dumps(outcome["result"], ensure_ascii=False)}],
                    "isError": False,
                }}
            return {"jsonrpc": "2.0", "id": request_id, "result": {
                "content": [{"type": "text",
                             "text": json.dumps(outcome["error"], ensure_ascii=False)}],
                "isError": True,
            }}
        if not has_id:
            return None
        return self._error(request_id, -32601, f"Method not found: {method}")

    def serve(self, stdin: TextIO | None = None, stdout: TextIO | None = None) -> None:
        """Read newline-delimited JSON-RPC messages until EOF."""
        stdin = stdin or sys.stdin
        stdout = stdout or sys.stdout
        for line in stdin:
            if not line.strip():
                continue
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                response = self._error(None, -32700, "Parse error")
            else:
                response = self.handle(message)
            if response is not None:
                stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
                stdout.flush()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Healthchecks Agent MCP stdio server")
    parser.add_argument("--project-id", type=int, required=True, help="Django Project pk to expose")
    parser.add_argument("--allow-write", action="store_true",
                        help="Expose create/ping/pause/resume tools (default: read-only)")
    args = parser.parse_args(argv)

    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "monitor.settings")
    import django
    django.setup()
    from checks.models import Project
    from .tools import ToolRegistry

    project = Project.objects.filter(pk=args.project_id).first()
    if project is None:
        print(f"project {args.project_id} not found", file=sys.stderr)
        return 2
    # MCP stdio is UTF-8 even on Windows terminals with a legacy code page.
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    McpStdioServer(ToolRegistry(project, allow_writes=args.allow_write)).serve()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())