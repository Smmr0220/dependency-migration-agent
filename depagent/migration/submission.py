"""Input shared by the local migration commands and the task service."""

from pathlib import Path

from pydantic import BaseModel, Field

from .dependencies import DependencyUpgrade
from .repository import DEFAULT_GOAL, LEGACY_GOAL, RepositoryTask


class TaskSubmission(BaseModel, extra="forbid"):
    """The task fields accepted from a JSON file, CLI flags or an HTTP request."""

    repository: Path
    ref: str = Field(default="HEAD", min_length=1)
    editable: Path
    goal: str | None = Field(default=None, min_length=1)
    old_python: Path
    target_python: Path
    target_version: str | None = None
    upgrades: list[DependencyUpgrade] | None = None
    check: list[str] = Field(min_length=1)
    dependency_paths: list[Path] = Field(default_factory=list)
    timeout_seconds: int = Field(default=120, gt=0)
    max_calls: int = Field(default=60, gt=0)
    repeatable_check: bool = False
    completion_review: bool = False

    def repository_task(self):
        if self.upgrades == []:
            raise ValueError("Supply at least one distribution in upgrades")
        return RepositoryTask.from_inputs(
            repository=self.repository, ref=self.ref, editable=self.editable,
            goal=self.goal or (DEFAULT_GOAL if self.upgrades else LEGACY_GOAL), upgrades=self.upgrades or (),
            old_python=self.old_python, target_python=self.target_python, target_version=self.target_version,
            check=self.check, dependency_paths=self.dependency_paths, timeout_seconds=self.timeout_seconds,
        )

    def prepare(self):
        task = self.repository_task()
        task.validate_registration()
        return task
