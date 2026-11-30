"""Multi-paper retrieval evaluation over the real index and ranking SQL.

Run inside the api container (it needs the database and the embedder):
  python -m scripts.rag_eval --manifest MANIFEST.json --cases evals/rag_cases.json

The manifest names an evaluation project and its papers (see evals/README.md). Every
case is anchored to phrases that must occur in a current chunk of its paper; a case with
no such chunk fails the run instead of silently scoring zero. Each question is embedded
once and ranked under several fusion settings, for one paper and for the whole corpus.
"""

import argparse
import json
import re
from collections import defaultdict
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import get_settings
from app.modules.documents.chunks import CHUNKER_VERSION
from app.modules.documents.embeddings import provider_for
from app.modules.documents.indexing import current_index
from app.modules.documents.models import Document, EvidenceChunk
from app.modules.documents.reader import READER_VERSION
from app.modules.documents.search import RankingParams, rank_hybrid

CONFIGS: dict[str, RankingParams] = {
    "hybrid (production)": RankingParams(),
    "vector only": RankingParams(lexical_weight=0),
    "keyword only": RankingParams(semantic_weight=0),
    "hybrid, vector x2": RankingParams(semantic_weight=2),
    "hybrid, keyword x2": RankingParams(lexical_weight=2),
    "hybrid, rrf k=20": RankingParams(rrf_constant=20),
}
TOP_K = 10


def normalise(text: str) -> str:
    """Casefold, rejoin words hyphenated across lines, collapse whitespace."""
    text = re.sub(r"-\s*\n\s*", "", text)
    return " ".join(text.casefold().split())


def gold_chunks(case: dict[str, Any], chunks: list[dict[str, Any]]) -> set[str]:
    # Each anchor set identifies one passage that answers the question.
    anchor_sets = [case["contains_all"], *case.get("or_contains_all", [])]
    gold = {
        str(item["id"]) for item in chunks
        for anchors in anchor_sets
        if all(normalise(phrase) in normalise(str(item["text"])) for phrase in anchors)
    }
    if not gold:
        raise ValueError(f"Case {case.get('id', '?')} has no chunk containing its gold phrases")
    return gold


def _metrics(ranks: list[int | None]) -> dict[str, float | int]:
    total = len(ranks)

    def recall(k: int) -> float:
        return sum(rank is not None and rank <= k for rank in ranks) / total

    return {
        "questions": total, "recall@1": recall(1), "recall@5": recall(5),
        "recall@10": recall(10),
        "mrr": sum(1 / rank for rank in ranks if rank) / total,
    }


def summarise(results: list[dict[str, Any]]) -> dict[str, dict[str, float | int]]:
    groups: dict[str, list[int | None]] = defaultdict(list)
    for item in results:
        groups["all"].append(item["rank"])
        groups[item["type"]].append(item["rank"])
    return {name: _metrics(ranks) for name, ranks in groups.items()}


def _chunks(db: Session, document: Document) -> list[dict[str, Any]]:
    rows = db.execute(select(EvidenceChunk.id, EvidenceChunk.text, EvidenceChunk.page_number).where(
        EvidenceChunk.document_id == document.id,
        EvidenceChunk.source_sha256 == document.sha256,
        EvidenceChunk.reader_version == READER_VERSION,
        EvidenceChunk.chunker_version == CHUNKER_VERSION,
    )).all()
    return [{"id": row.id, "text": row.text, "page_number": row.page_number} for row in rows]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--cases", type=Path, required=True)
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    suite = json.loads(args.cases.read_text(encoding="utf-8"))
    settings = get_settings()
    engine = create_engine(settings.database_url.get_secret_value(), hide_parameters=True)
    factory = sessionmaker(engine, expire_on_commit=False)

    with factory() as db:
        papers: dict[str, dict[str, Any]] = {}
        for key, expected in suite["papers"].items():
            document = db.get(Document, UUID(manifest["documents"][key]["id"]))
            if document is None or document.sha256 != expected["sha256"]:
                raise SystemExit(f"Paper {key} is missing or is not the reviewed PDF")
            index = current_index(db, document, settings)
            if index is None or index.state != "ready":
                raise SystemExit(f"Paper {key} is not indexed with the current model")
            papers[key] = {"index": index.id, "chunks": _chunks(db, document)}
        cases = [{**case, "gold": gold_chunks(case, papers[case["paper"]]["chunks"])}
                 for case in suite["cases"]]

    # Every case is asked twice: generic wording, and naming its paper or method.
    variants = {"generic": "question", "named": "question_named"}
    with provider_for(settings) as provider:
        vectors = {(case["id"], v): provider.question(case[field])
                   for case in cases for v, field in variants.items()}

    report: dict[str, Any] = {
        "model": settings.embedding_model, "reader_version": READER_VERSION,
        "chunker_version": CHUNKER_VERSION, "cases": len(cases), "papers": len(papers),
        "results": {},
    }
    all_indexes = [paper["index"] for paper in papers.values()]
    misses: list[dict[str, Any]] = []
    with factory() as db:
        for name, params in CONFIGS.items():
            for scope in ("single paper", "whole corpus"):
                for variant, field in variants.items():
                    results = []
                    for case in cases:
                        indexes = ([papers[case["paper"]]["index"]] if scope == "single paper"
                                   else all_indexes)
                        hits = rank_hybrid(db, indexes, case[field], vectors[(case["id"], variant)],
                                           TOP_K, params)
                        rank = next((n for n, hit in enumerate(hits, 1)
                                     if hit.chunk_id in case["gold"]), None)
                        results.append({"type": case["type"], "rank": rank})
                        if name == "hybrid (production)" and (rank or 99) > 5:
                            misses.append({
                                "id": case["id"], "scope": scope, "variant": variant,
                                "question": case[field], "rank": rank,
                                "top": [f"{hit.page_number}:{normalise(hit.text)[:90]}"
                                        for hit in hits[:3]],
                            })
                    report["results"][f"{name} | {scope} | {variant}"] = summarise(results)
    report["production_misses"] = misses

    lines = [f"{'configuration | scope | wording':58} {'R@1':>5} {'R@5':>5} {'R@10':>5} {'MRR':>5}"]
    for label, groups in report["results"].items():
        m = groups["all"]
        lines.append(f"{label:58} {m['recall@1']:5.2f} {m['recall@5']:5.2f} "
                     f"{m['recall@10']:5.2f} {m['mrr']:5.2f}")
    print("\n".join(lines))
    if args.report:
        args.report.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    main()
