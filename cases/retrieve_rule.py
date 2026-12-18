"""Replay the first public GeoJSON failure against the versioned migration guide."""

import argparse
import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path

from verify import CASES, REGISTRY

from corecoder.migration.docs import GUIDE_SHA256, GUIDE_URL, index_guide, search_sections

CASE = "geojson-pydantic"
TRACE = CASES / CASE / "generic-baseline" / "trace.jsonl"
# Human annotation from the phase 4 plan. Consulted only after retrieval.
EXPECTED_CHUNK = "pydantic/2.0.2/migration:L111"


def first_import_error(trace: Path) -> tuple[int, str, list[str]]:
    """Read the first public check, taking the two search terms from its exception."""
    with trace.open(encoding="utf-8") as events:
        for line_number, raw_event in enumerate(events, start=1):
            event = json.loads(raw_event)
            if event["event"] != "tool_result" or event.get("name") != "run_public_checks":
                continue
            report = json.loads(event["result"])
            if (report["status"], report["stage"]) != ("failed", "import"):
                raise ValueError("The first public check did not fail during import")
            exception = report["detail"].rstrip().split("\n")[-1]
            failure = re.fullmatch(r"ImportError: cannot import name '([^']+)' from '([^']+)'(?: \(.*\))?", exception)
            if not failure:
                raise ValueError(f"This exercise expects a missing-name ImportError, got {exception!r}")
            symbol, module = failure.groups()
            return line_number, exception, [module, symbol]
    raise ValueError("The trace contains no public check result")


def replay() -> dict:
    version = json.loads(REGISTRY.read_text(encoding="utf-8"))["environments"]["v2"]["pydantic"]
    line_number, exception, terms = first_import_error(TRACE)
    with closing(sqlite3.connect(":memory:")) as db:
        section_count = index_guide(db)
        results = search_sections(db, version, terms)
    expected_rank = next((hit["rank"] for hit in results if hit["chunk_id"] == EXPECTED_CHUNK), None)
    return {
        "case": CASE,
        "public_trace": str(TRACE.relative_to(CASES.parent)),
        "trace_line": line_number,
        "exception": exception,
        "target_version": version,
        "query_terms": terms,
        "guide_url": GUIDE_URL,
        "guide_sha256": GUIDE_SHA256,
        "indexed_sections": section_count,
        "results": results,
        "expected_chunk": EXPECTED_CHUNK,
        "expected_rank": expected_rank,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="Print the complete reproducible evidence as JSON")
    args = parser.parse_args()
    report = replay()
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"公开检查  {report['public_trace']} 第 {report['trace_line']} 行")
        print(f"异常  {report['exception']}")
        print(f"查询词  {' | '.join(report['query_terms'])}")
        print(f"目标版本  {report['target_version']}    索引小节  {report['indexed_sections']}")
        print(f"返回  {len(report['results'])} 条（最多 3 条）")
        for hit in report["results"]:
            print(f"第 {hit['rank']} 名  {hit['title']}  [{hit['chunk_id']}]")
            print(hit["text"].split("\n\n", 1)[0])
            print(hit["source_url"])
        rank = report["expected_rank"]
        print(f"人工标注小节的实际名次  {rank if rank is not None else '未进入前三'}")
    return 0 if report["expected_rank"] is not None else 1


if __name__ == "__main__":
    raise SystemExit(main())
