"""Scoring logic of the multi-paper retrieval evaluation; no database or model."""

import pytest

from scripts.rag_eval import gold_chunks, normalise, summarise


def chunk(identity: str, text: str, page: int = 1) -> dict[str, object]:
    return {"id": identity, "text": text, "page_number": page}


def test_gold_matching_ignores_case_and_line_wrapping():
    chunks = [
        chunk("a", "We employ h = 8 parallel\nattention layers, or heads."),
        chunk("b", "Attention heads are discussed elsewhere."),
    ]
    assert gold_chunks({"contains_all": ["h = 8 parallel attention"]}, chunks) == {"a"}
    assert normalise("  Multi-Head\n  Attention ") == "multi-head attention"


def test_hyphenated_line_breaks_still_match():
    chunks = [chunk("a", "the warm-\nup steps were 4000")]
    assert gold_chunks({"contains_all": ["warmup steps"]}, chunks) == {"a"}


def test_a_case_without_gold_evidence_fails_closed():
    with pytest.raises(ValueError, match="no-gold"):
        gold_chunks({"id": "no-gold", "contains_all": ["absent phrase"]}, [chunk("a", "text")])


def test_summary_reports_recall_at_k_and_mrr_by_type():
    results = [
        {"type": "paraphrase", "rank": 1},
        {"type": "paraphrase", "rank": 7},
        {"type": "exact", "rank": None},
        {"type": "exact", "rank": 2},
    ]
    summary = summarise(results)
    assert summary["all"] == {
        "questions": 4, "recall@1": 0.25, "recall@5": 0.5, "recall@10": 0.75,
        "mrr": pytest.approx((1 + 1 / 7 + 0 + 1 / 2) / 4),
    }
    assert summary["exact"]["recall@5"] == 0.5
    assert summary["paraphrase"]["questions"] == 2


def test_alternative_anchor_sets_each_count_as_gold():
    # A second passage can answer the question too (LoRA: pages 6 and 10).
    chunks = [chunk("a", "we only apply LoRA to Wq and Wv"), chunk("b", "adapting both Wq and Wv is best"),
              chunk("c", "unrelated")]
    case = {"contains_all": ["only apply lora"], "or_contains_all": [["adapting both"]]}
    assert gold_chunks(case, chunks) == {"a", "b"}
