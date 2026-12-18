"""Compatibility imports for the original programmatic migration entry points."""

from .migration.checks import check_candidate
from .migration.cli import add_migrate_parser, migrate_repo_cli
from .migration.runner import resume_migration, run_migration

__all__ = ["add_migrate_parser", "check_candidate", "migrate_repo_cli", "resume_migration", "run_migration"]
