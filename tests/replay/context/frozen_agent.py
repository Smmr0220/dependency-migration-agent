"""Replay the recorded prompt and tool wording against the current context implementation."""

import json
from functools import lru_cache

from replay import FIXTURES

from corecoder.migration.agent import DirectMigration as CurrentMigration


@lru_cache(maxsize=1)
def frozen_prompt():
    path = FIXTURES / "requests.json"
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
