"""Expose the pinned guide and, for a registered target environment, its installed API declarations."""

import json
import re
import sqlite3
from contextlib import closing
from typing import ClassVar

from ..migration.declarations import InstalledDeclarations
from ..migration.dependencies import legacy_upgrade
from ..migration.docs import GUIDE_URL, GUIDE_VERSION, index_guide, search_sections
from .base import Tool


def mentions(hit, symbol):
    return re.search(r"(?<!\w)" + re.escape(symbol) + r"(?!\w)", hit["title"] + "\n" + hit["text"])


class SearchMigrationDocs(Tool):
    name = "search_migration_docs"
    description = (
        "Look up the migration guide for a dependency in this task's target environment. "
        "Search by API names or short terms from the observed error. Check whether a returned passage supports your conclusion."
    )
    parameters: ClassVar[dict] = {
        "type": "object",
        "properties": {
            "query": {
                "type": "array",
                "items": {"type": "string", "minLength": 1},
                "minItems": 1,
                "description": "One or more literal search terms, each as a separate string.",
            }
        },
        "required": ["query"],
        "additionalProperties": False,
    }

    def __init__(self, target_version=None, *, target_python=None, upgrades=()):
        self.upgrades = {u.package: u for u in upgrades or (legacy_upgrade(target_version),)}
        self.legacy = not upgrades
        self.declarations = {u.package: InstalledDeclarations(target_python, u.package, u.target_version)
                             for u in self.upgrades.values()} if target_python else {}
        if len(self.upgrades) > 1:
            self.parameters = dict(self.parameters,
                                   properties=self.parameters["properties"] | {"package": {"type": "string", "enum": list(self.upgrades)}},
                                   required=["query", "package"])
        if target_python:
            self.description += " For a concrete API, use Class.method to also look up the installed declaration."

    def execute(self, query: list[str], package: str | None = None) -> str:
        if not isinstance(query, list) or not query or not all(isinstance(term, str) and term.strip() for term in query):
            raise ValueError("query must be a non-empty list of non-blank search terms")
        if package is None and len(self.upgrades) == 1:
            package = next(iter(self.upgrades))
        if package not in self.upgrades:
            raise ValueError("Select a distribution from this task: " + ", ".join(self.upgrades))
        upgrade = self.upgrades[package]
        hits = []
        has_guide = upgrade.guide is not None or (package == "pydantic" and upgrade.target_version == GUIDE_VERSION)
        if has_guide:
            with closing(sqlite3.connect(":memory:")) as db:
                index_guide(db, upgrade=upgrade if upgrade.guide else None)
                hits = search_sections(db, upgrade.target_version, query, package=package, source_url=upgrade.guide_url or GUIDE_URL)
        declarations = self.declarations.get(package)
        if declarations:
            names = [term.strip().removesuffix("()") for term in query]
            names = [name for name in names if all(part.isidentifier() for part in name.split("."))]
            qualified = [name for name in names if "." in name]
            members = [name for name in qualified if name.rsplit(".", 2)[-2][:1].isupper()]
            if members:
                # A guide hit for a broad term like "ValidationError" does not answer a named method lookup.
                hits = [hit for hit in hits if any(mentions(hit, member) for member in members)]
            elif not qualified:
                # A model may give the method and its owner as separate terms. Only join them if that declaration exists.
                owners = [name for name in names if name[0].isupper()]
                missing = [name for name in names if name[0].islower() and not any(mentions(hit, name) for hit in hits)]
                pairs = [f"{owner}.{method}" for owner in owners for method in missing]
                if pairs:
                    hits = declarations.search(pairs) or hits
            if not hits and names:
                hits = declarations.search(members or qualified or names)
        result = {"target_version": upgrade.target_version, "sections": hits}
        if not self.legacy:
            result.update(package=package, guide_available=has_guide)
        return json.dumps(result, ensure_ascii=False)
