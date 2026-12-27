"""Command-line entry points for the Healthchecks Agent tool-calling demo."""
from __future__ import annotations

import argparse
import json
import os
import sys


def _setup_django() -> None:
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "monitor.settings")
    import django
    django.setup()


def _project(project_id: int):
    from checks.models import Project
    project = Project.objects.filter(pk=project_id).first()
    if project is None:
        raise SystemExit(f"project {project_id} not found")
    return project


def _cmd_projects(_args) -> int:
    _setup_django()
    from checks.models import Check, Project
    for project in Project.objects.order_by("id"):
        count = Check.objects.filter(project=project).count()
        print(f"{project.pk}\t{project.name}\t{count} checks")
    return 0


def _cmd_tools(args) -> int:
    _setup_django()
    from .tools import ToolRegistry
    registry = ToolRegistry(_project(args.project_id), allow_writes=args.allow_write)
    for name in registry.names:
        if not args.allow_write and name in {"create_check", "ping_check", "pause_check", "resume_check"}:
            continue
        print(name)
    return 0


def _cmd_run(args) -> int:
    _setup_django()
    from .loop import AgentLoop, ModelError, OpenAICompatibleModel
    from .tools import ToolRegistry
    try:
        model = OpenAICompatibleModel.from_env()
    except ModelError as exc:
        print(f"{exc}. Set OPENAI_API_KEY (and optionally OPENAI_MODEL / OPENAI_BASE_URL).", file=sys.stderr)
        return 2
    registry = ToolRegistry(_project(args.project_id), allow_writes=args.allow_write)
    result = AgentLoop(model, registry, max_steps=args.max_steps).run(" ".join(args.message))
    print(result.answer)
    print(f"[steps={result.steps} finished={result.finished}]", file=sys.stderr)
    if args.trace:
        with open(args.trace, "w", encoding="utf-8") as handle:
            for event in result.trace:
                handle.write(json.dumps(event, ensure_ascii=False) + "\n")
    return 0 if result.finished else 3


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Healthchecks Agent tool-calling CLI")
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("projects", help="list Django projects and check counts")
    tools_parser = subparsers.add_parser("tools", help="list tools for a project")
    tools_parser.add_argument("--project-id", type=int, required=True)
    tools_parser.add_argument("--allow-write", action="store_true")
    run_parser = subparsers.add_parser("run", help="run one natural-language task")
    run_parser.add_argument("--project-id", type=int, required=True)
    run_parser.add_argument("--allow-write", action="store_true")
    run_parser.add_argument("--max-steps", type=int, default=8)
    run_parser.add_argument("--trace", help="write trace events as JSON lines")
    run_parser.add_argument("message", nargs="+")
    args = parser.parse_args(argv)

    if args.command == "projects":
        return _cmd_projects(args)
    if args.command == "tools":
        return _cmd_tools(args)
    return _cmd_run(args)


if __name__ == "__main__":
    raise SystemExit(main())
