"""Imports shared by the tutorials that also run against the archived phase 5.5 source tree."""

import json
from functools import lru_cache
from importlib.util import find_spec
from pathlib import Path

if find_spec("corecoder.migration") is None:
    from corecoder.check_logs import CheckLogs
    from corecoder.direct_migration import EDIT, MORE, DirectMigration, source_ranges
    from corecoder.migration_context import InputBudgetExceeded, RequestBudget, numbered_rows
    from corecoder.repo_checks import RepositoryTask

    from corecoder.migrate_repo import run_migration
else:
    from corecoder.migration.agent import EDIT, MORE
    from corecoder.migration.agent import DirectMigration as CurrentMigration
    from corecoder.migration.context import InputBudgetExceeded, RequestBudget, numbered_rows
    from corecoder.migration.repository import RepositoryTask
    from corecoder.migration.runner import run_migration
    from corecoder.tools.apply_source_edits import source_ranges
    from corecoder.tools.read_check_log import CheckLogs

    @lru_cache(maxsize=1)
    def frozen_prompt():
        path = Path(__file__).with_name("request-baseline-5.2.json")
        request = json.loads(path.read_bytes())["cases"]["normal"]["requests"][0]
        docs = next(t["function"] for t in request["tools"] if t["function"]["name"] == "search_migration_docs")
        return request["messages"][0]["content"], docs["description"]

    class DirectMigration(CurrentMigration):
        """Keep the wording and task layout fixed when replaying a historical context experiment."""

        read_page_limit = 100

        def __init__(self, llm, sources, version, goal, emit, **kwargs):
            super().__init__(llm, sources, version, goal, emit, **kwargs)
            self._system, docs_description = frozen_prompt()
            self.task_description = {"goal": goal, "target_pydantic": version}
            docs = self._tool_by_name["search_migration_docs"]
            suffix = " For a concrete API,"  # Added in the later installed-declaration experiment.
            _, sep, extra = docs.description.partition(suffix)
            docs.description = docs_description + sep + extra

__all__ = [
    "EDIT", "MORE", "CheckLogs", "DirectMigration", "InputBudgetExceeded", "RepositoryTask",
    "RequestBudget", "numbered_rows", "run_migration", "source_ranges",
]
