"""Score the frozen development queries against the phase 4.1 retriever, offline."""

import argparse
import json
import sqlite3
from contextlib import closing
from hashlib import sha256
from pathlib import Path

from corecoder.migration import docs as migration_docs

QUERY_SET = Path(__file__).resolve().parent / "retrieval" / "queries.json"

OUTCOMES = {
    "hit": "标注章节进入前三",
    "miss": "标注章节未进入前三",
    "partial_hit": "找到部分依据，仍缺项目的具体改法",
    "partial_miss": "未找到已标注的部分依据",
    "empty": "返回空",
    "unrelated_candidates": "返回了不能回答业务问题的章节",
    "wrong_version": "返回了其他版本的章节",
}


def grade(query, hits):
    """Score a completed search. Only the evaluator sees the reference chapters."""
    if len(hits) > 3:
        raise ValueError("Retriever exceeded the three-section limit")
    rank = next((hit["rank"] for hit in hits if hit["chunk_id"] in query["expected_chunks"]), None)
    kind = query["kind"]
    if kind in {"answerable", "regression"}:
        outcome = "hit" if rank is not None else "miss"
    elif kind == "partial":
        outcome = "partial_hit" if rank is not None else "partial_miss"
    elif kind == "no_rule":
        outcome = "unrelated_candidates" if hits else "empty"
    elif kind == "missing_version":
        outcome = "wrong_version" if hits else "empty"
    else:
        raise ValueError(f"Unknown question kind {kind!r}")
    return {
        **query,
        "hits": [{key: hit[key] for key in ("rank", "chunk_id", "title", "source_url")} for hit in hits],
        "expected_rank": rank,
        "outcome": outcome,
    }


def summarize(rows):
    def count(kind, outcome):
        group = [row for row in rows if row["kind"] == kind]
        return {"count": sum(row["outcome"] == outcome for row in group), "total": len(group)}

    return {
        "new_answerable_hit_at_3": count("answerable", "hit"),
        "partial_evidence_found": count("partial", "partial_hit"),
        "no_rule_with_unrelated_candidates": count("no_rule", "unrelated_candidates"),
        "missing_version_with_leaked_candidates": count("missing_version", "wrong_version"),
        "old_regression_hit_at_3": count("regression", "hit"),
    }


def evaluate():
    data = QUERY_SET.read_bytes()
    suite = json.loads(data)
    if suite["guide_sha256"] != migration_docs.GUIDE_SHA256:
        raise ValueError("The annotations and the retriever use different guide snapshots")
    rows = []
    with closing(sqlite3.connect(":memory:")) as db:
        section_count = migration_docs.index_guide(db)
        for query in suite["queries"]:
            hits = migration_docs.search_sections(db, query["version"], query["terms"])
            rows.append(grade(query, hits))
    return {
        "split": suite["split"],
        "query_set_sha256": sha256(data).hexdigest(),
        "retriever_sha256": sha256(Path(migration_docs.__file__).read_bytes()).hexdigest(),
        "guide_sha256": migration_docs.GUIDE_SHA256,
        "guide_url": migration_docs.GUIDE_URL,
        "sqlite_version": sqlite3.sqlite_version,
        "indexed_sections": section_count,
        "summary": summarize(rows),
        "queries": rows,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="Print the full report with exact chapter citations")
    args = parser.parse_args()
    report = evaluate()
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return
    for row in report["queries"]:
        print(row["question"])
        print(f"  {OUTCOMES[row['outcome']]}（返回 {len(row['hits'])} 条）")
        for hit in row["hits"]:
            marker = "  ← 人工标注章节" if hit["rank"] == row["expected_rank"] else ""
            print(f"  {hit['rank']}. {hit['title']}{marker}")
    metric = report["summary"]["new_answerable_hit_at_3"]
    print(f"有完整答案的新题，正确小节进入前三  {metric['count']}/{metric['total']}。边界题和旧题单列。")


if __name__ == "__main__":
    main()
