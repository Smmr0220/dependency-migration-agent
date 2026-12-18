"""Register repository checks, migration, recovery and local service commands."""

import argparse
import json
import sqlite3
import subprocess
from pathlib import Path

from ..config import Config


def add_commands(commands):
    add_check_repo_parser(commands)
    add_migrate_parser(commands)
    service = commands.add_parser("serve-migrations", help="Serve the local migration task API")
    service.add_argument("--port", type=int, default=8001, help="Loopback HTTP port (default: 8001)")
    worker = commands.add_parser("migration-worker", help="Execute queued migrations from the local task registry")
    worker.add_argument("--once", action="store_true", help="Reconcile interrupted jobs and process at most one queued job")
    for command in (service, worker):
        command.add_argument("--state-dir", type=Path, default=Path.home() / ".depagent" / "migration-service",
                             help="Directory shared by the API and its worker")
        command.set_defaults(handler=service_cli)


def add_task_arguments(command):
    command.set_defaults(task_parser=command)
    source = command.add_mutually_exclusive_group(required=True)
    source.add_argument("repository", nargs="?", type=Path, help="Local Git repository for an inline task")
    source.add_argument("--task", type=Path, metavar="FILE", help="Read a JSON task in the POST /tasks format")
    inline = command.add_argument_group("inline task fields", argument_default=argparse.SUPPRESS)
    inline.add_argument("--ref", help="Commit, tag or branch (default: HEAD)")
    inline.add_argument("--old-python", type=Path, help="Required. Python in the original environment")
    inline.add_argument("--target-python", type=Path, help="Required. Python in the upgraded environment")
    inline.add_argument("--upgrade", dest="upgrades", nargs=3, action="append", metavar=("PACKAGE", "OLD", "NEW"),
                        help="Distribution and its installed old and target versions (repeatable)")
    inline.add_argument("--target-version", help="Exact target version for a legacy Pydantic V1 to V2 task")
    inline.add_argument("--editable", type=Path, help="Required. Source directory or Python file inside the repository")
    inline.add_argument("--goal", help="Required business behavior")
    inline.add_argument("--dependency-path", dest="dependency_paths", type=Path, action="append",
                        help="Additional installed dependencies directory (repeatable)")
    inline.add_argument("--timeout", dest="timeout_seconds", type=int, help="Seconds per check (default: 120)")
    inline.add_argument("--check", nargs=argparse.REMAINDER, metavar="ARG",
                        help="Required. Test command and arguments, last on the command line")


def add_check_repo_parser(commands):
    check = commands.add_parser("check-repo", help="Run the repository checks in both environments")
    check.add_argument("--patch", type=Path, help="Verify this candidate patch in the target environment")
    check.set_defaults(handler=check_repo_cli)
    add_task_arguments(check)


def add_migrate_parser(commands):
    migrate = commands.add_parser("migrate-repo", help="Run the migration Agent for one repository",
                                  epilog="Example: depagent migrate-repo --task TASK.json --output NEW_DIR")
    migrate.add_argument("--output", type=Path, required=True, help="New directory for the working copy, patch and report")
    migrate.add_argument("--max-calls", type=int, default=argparse.SUPPRESS, help="Maximum model turns (default: 60)")
    migrate.add_argument("--repeatable-check", action="store_true", default=argparse.SUPPRESS,
                         help="The check can safely run again after an interrupted attempt")
    migrate.add_argument("--completion-review", action="store_true", default=argparse.SUPPRESS,
                         help="Review other dependency uses once after an edit passes the public checks")
    migrate.set_defaults(handler=migrate_repo_cli)
    add_task_arguments(migrate)
    resume = commands.add_parser("resume-migration", help="Continue an interrupted local migration")
    resume.add_argument("output", type=Path, help="Existing migration task directory")
    resume.set_defaults(handler=migrate_repo_cli)


def read_submission(args):
    from .submission import TaskSubmission

    fields = {name: value for name, value in vars(args).items() if name in TaskSubmission.__annotations__ and value is not None}
    try:
        if args.task is not None:
            if fields:
                raise ValueError("--task supplies the entire task. Remove inline fields: " + ", ".join(sorted(fields)))
            fields = json.loads(args.task.read_bytes())
            if not isinstance(fields, dict):
                raise ValueError("--task must contain one JSON object")
        elif "upgrades" in fields:
            fields["upgrades"] = [dict(zip(("package", "old_version", "target_version"), item)) for item in fields["upgrades"]]
        return TaskSubmission(**fields)
    except (OSError, ValueError) as exc:
        args.task_parser.error(str(exc))


def check_repo_cli(args):
    from .repository import check_repository

    return check_repository(read_submission(args), args.patch)


def migrate_repo_cli(args):
    from .runner import configured_model, resume_migration, run_migration

    config = Config.from_env()

    def model(settings):
        return configured_model(config, settings, model_name=args.model, base_url=args.base_url, api_key=args.api_key)

    try:
        if args.command == "resume-migration":
            report = resume_migration(args.output, model)
        else:
            submission = read_submission(args)
            task = submission.repository_task()
            options = {"context_window": config.max_context_tokens, "repeatable_check": submission.repeatable_check}
            if submission.completion_review:
                options["completion_review"] = True
            report = run_migration(task, args.output, submission.max_calls, model({}), **options)
    except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
        print(str(exc))
        return 2
    filename = "recovery.json" if report["stop_reason"] == "needs_review" else "summary.json"
    print(f"{report['stop_reason']} | {args.output / filename}")
    if "detail" in report:
        print(report["detail"])
    return 0 if report["stop_reason"] == "checks_passed" else 1


def service_cli(args):
    from .service.registry import service_config

    config = service_config()
    config.model = args.model or config.model
    config.base_url = args.base_url or config.base_url
    config.api_key = args.api_key or config.api_key
    if args.command == "migration-worker":
        from .run import RunBusy
        from .service.worker import run_service_worker

        try:
            run_service_worker(args.state_dir, config, once=args.once)
        except RunBusy as exc:
            raise SystemExit(str(exc)) from exc
        return
    try:
        import uvicorn

        from .service.api import create_app
    except ModuleNotFoundError as exc:
        if exc.name not in {"fastapi", "uvicorn"}:
            raise
        raise SystemExit("Install the service dependencies with: python -m pip install -e '.[service]'") from exc
    if not 0 <= args.port <= 65535:
        raise SystemExit("--port must be between 0 and 65535")
    uvicorn.run(create_app(args.state_dir, config), host="127.0.0.1", port=args.port)
