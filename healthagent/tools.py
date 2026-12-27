"""Project-scoped tool registry for the Healthchecks Agent."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable

from django.core.exceptions import ValidationError
from django.db import transaction

from checks.models import Check, Project


class ToolError(Exception):
    """A recoverable tool error that is returned to the model as JSON."""

    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    parameters: dict[str, Any]
    handler: Callable[[dict[str, Any]], dict[str, Any]]
    writes: bool = False

    def openai_definition(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }

    def mcp_definition(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "inputSchema": self.parameters,
        }


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def state_code(check: Check) -> str:
    """Stable English state code for tools; the UI has Chinese labels."""
    if check.paused_at is not None:
        return "paused"
    if check.last_ping is None:
        return "waiting"
    if check.down_since is not None:
        return "down"
    return "up"


def check_summary(check: Check) -> dict[str, Any]:
    return {
        "id": check.pk,
        "name": check.name,
        "state": state_code(check),
        "period_minutes": check.period,
        "grace_minutes": check.grace,
        "cron": check.cron or None,
        "last_ping": _iso(check.last_ping),
        "down_since": _iso(check.down_since),
        "alert_after": _iso(check.alert_after),
    }


def _check_type(value: Any, expected: str) -> bool:
    if expected == "string":
        return isinstance(value, str)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "object":
        return isinstance(value, dict)
    return True


def validate_arguments(schema: dict[str, Any], arguments: Any) -> None:
    """Validate the small JSON-schema subset used by our tool definitions."""
    if not isinstance(arguments, dict):
        raise ToolError("invalid_arguments", "arguments must be a JSON object")
    properties = schema.get("properties", {})
    unknown = sorted(set(arguments) - set(properties))
    if unknown:
        raise ToolError("invalid_arguments", "unknown argument(s): " + ", ".join(unknown))
    for name in schema.get("required", []):
        if name not in arguments:
            raise ToolError("invalid_arguments", f"missing required argument: {name}")
    for name, value in arguments.items():
        rule = properties[name]
        expected = rule.get("type")
        if expected and not _check_type(value, expected):
            raise ToolError("invalid_arguments", f"argument {name} must be {expected}")
        if "enum" in rule and value not in rule["enum"]:
            raise ToolError("invalid_arguments", f"argument {name} must be one of {rule['enum']}")
        if isinstance(value, int) and not isinstance(value, bool):
            if "minimum" in rule and value < rule["minimum"]:
                raise ToolError("invalid_arguments", f"argument {name} must be >= {rule['minimum']}")
            if "maximum" in rule and value > rule["maximum"]:
                raise ToolError("invalid_arguments", f"argument {name} must be <= {rule['maximum']}")
        if isinstance(value, str) and "maxLength" in rule and len(value) > rule["maxLength"]:
            raise ToolError("invalid_arguments", f"argument {name} is too long")


class ToolRegistry:
    """A registry bound to one Project; no tool can see another project's rows."""

    def __init__(self, project: Project, allow_writes: bool = False):
        self.project = project
        self.allow_writes = allow_writes
        self._tools: dict[str, Tool] = {}
        self._register_defaults()

    def _register(self, name: str, description: str, parameters: dict[str, Any],
                  handler: Callable[[dict[str, Any]], dict[str, Any]], *,
                  writes: bool = False) -> None:
        self._tools[name] = Tool(name, description, parameters, handler, writes)

    def _register_defaults(self) -> None:
        self._register(
            "list_checks",
            "List checks in the current project. Returns id, name, state, schedule and deadline. "
            "Use this before answering any status question. Optional state filter.",
            {
                "type": "object",
                "properties": {
                    "state": {
                        "type": "string",
                        "enum": ["waiting", "up", "down", "paused"],
                        "description": "Optional state filter.",
                    },
                },
                "additionalProperties": False,
            },
            self._list_checks,
        )
        self._register(
            "get_check",
            "Get one check's detail, recent state transitions and heartbeat count. Use after list_checks.",
            {
                "type": "object",
                "properties": {"check_id": {"type": "integer", "minimum": 1}},
                "required": ["check_id"],
                "additionalProperties": False,
            },
            self._get_check,
        )
        self._register(
            "create_check",
            "Create a new fixed-interval check in the current project. Only call after an explicit user request.",
            {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "maxLength": 120},
                    "period_minutes": {"type": "integer", "minimum": 1, "maximum": 10080},
                    "grace_minutes": {"type": "integer", "minimum": 0, "maximum": 10080},
                },
                "required": ["name"],
                "additionalProperties": False,
            },
            self._create_check,
            writes=True,
        )
        self._register(
            "ping_check",
            "Record a heartbeat for a check now (simulates a scheduled job finishing successfully). "
            "Only call after an explicit user request.",
            {
                "type": "object",
                "properties": {"check_id": {"type": "integer", "minimum": 1}},
                "required": ["check_id"],
                "additionalProperties": False,
            },
            self._ping_check,
            writes=True,
        )
        self._register(
            "pause_check",
            "Pause monitoring for one check. Only call after an explicit user request.",
            {
                "type": "object",
                "properties": {"check_id": {"type": "integer", "minimum": 1}},
                "required": ["check_id"],
                "additionalProperties": False,
            },
            self._pause_check,
            writes=True,
        )
        self._register(
            "resume_check",
            "Resume a paused check. Only call after an explicit user request.",
            {
                "type": "object",
                "properties": {"check_id": {"type": "integer", "minimum": 1}},
                "required": ["check_id"],
                "additionalProperties": False,
            },
            self._resume_check,
            writes=True,
        )

    @property
    def names(self) -> list[str]:
        return list(self._tools)

    def openai_tools(self) -> list[dict[str, Any]]:
        names = [name for name, tool in self._tools.items() if self.allow_writes or not tool.writes]
        return [self._tools[name].openai_definition() for name in names]

    def mcp_tools(self) -> list[dict[str, Any]]:
        names = [name for name, tool in self._tools.items() if self.allow_writes or not tool.writes]
        return [self._tools[name].mcp_definition() for name in names]

    def call(self, name: str, arguments: Any = None) -> dict[str, Any]:
        """Return {ok: true, result} or a model-readable {ok: false, error}."""
        tool = self._tools.get(name)
        if tool is None or (tool.writes and not self.allow_writes):
            return {"ok": False, "error": {
                "code": "unknown_tool",
                "message": f"unknown or disabled tool: {name}",
            }}
        if arguments is None:
            arguments = {}
        try:
            validate_arguments(tool.parameters, arguments)
            result = tool.handler(arguments)
            return {"ok": True, "result": result}
        except ToolError as exc:
            return {"ok": False, "error": {"code": exc.code, "message": str(exc)}}
        except Exception as exc:  # never let a tool crash the Agent loop
            return {"ok": False, "error": {"code": "internal_error", "message": str(exc)}}

    def _require_check(self, check_id: int) -> Check:
        check = Check.objects.filter(pk=check_id, project_id=self.project.pk).first()
        if check is None:
            raise ToolError("not_found", f"check {check_id} was not found in this project")
        return check

    def _list_checks(self, args: dict[str, Any]) -> dict[str, Any]:
        wanted_state = args.get("state")
        checks = list(Check.objects.filter(project_id=self.project.pk).order_by("id"))
        if wanted_state:
            checks = [check for check in checks if state_code(check) == wanted_state]
        return {
            "project": {"id": self.project.pk, "name": self.project.name},
            "count": len(checks),
            "checks": [check_summary(check) for check in checks],
        }

    def _get_check(self, args: dict[str, Any]) -> dict[str, Any]:
        check = self._require_check(args["check_id"])
        flips = check.flips.order_by("-occurred_at")[:5]
        return {
            "check": check_summary(check),
            "ping_count": check.pings.count(),
            "recent_flips": [{"kind": flip.kind, "occurred_at": _iso(flip.occurred_at)} for flip in flips],
        }

    def _create_check(self, args: dict[str, Any]) -> dict[str, Any]:
        name = args["name"].strip()
        if not name:
            raise ToolError("invalid_arguments", "name must not be empty")
        check = Check(
            project=self.project,
            name=name,
            period=args.get("period_minutes", 60),
            grace=args.get("grace_minutes", 10),
        )
        try:
            with transaction.atomic():
                check.full_clean()
                check.save()
        except ValidationError as exc:
            raise ToolError("validation_error", "; ".join(
                f"{key}: {' '.join(value)}" for key, value in exc.message_dict.items()
            )) from exc
        return {"check": check_summary(check)}

    def _ping_check(self, args: dict[str, Any]) -> dict[str, Any]:
        check = self._require_check(args["check_id"])
        check.record_ping()
        return {"check": check_summary(check)}

    def _pause_check(self, args: dict[str, Any]) -> dict[str, Any]:
        check = self._require_check(args["check_id"])
        was_paused = check.paused_at is not None
        check.set_paused(True)
        return {"changed": not was_paused, "check": check_summary(check)}

    def _resume_check(self, args: dict[str, Any]) -> dict[str, Any]:
        check = self._require_check(args["check_id"])
        was_paused = check.paused_at is not None
        check.set_paused(False)
        return {"changed": was_paused, "check": check_summary(check)}


def build_registry(project: Project, allow_writes: bool = True) -> ToolRegistry:
    return ToolRegistry(project, allow_writes=allow_writes)