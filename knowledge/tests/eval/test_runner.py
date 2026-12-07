import asyncio
import json
from contextlib import asynccontextmanager

import pytest

from vigil_kb.eval.calibrate import bounds, calibrate
from vigil_kb.eval.common import MD_DOCUMENTS, Artifacts, EvaluationError
from vigil_kb.eval.mcp_client import Checks
from vigil_kb.eval.runner import SECTIONS, load_questions, summarize


def test_hit_and_section_counts_are_distinct(corpus, hit_factory):
    questions = load_questions(corpus)
    rows = []
    for i, question in enumerate(questions, 1):
        hits = []
        if question.expected:
            doc = question.expected[0]
            heading = "其他章节" if question.id == "q08" else SECTIONS[question.id][doc][0]
            hits = [hit_factory(doc, section_or_page=heading)]
        rows.append((question, hits, float(i)))
    report = summarize(rows)
    assert report["passed"] is True
    assert report["hit_at_5"] == 12
    assert report["section_hit_at_5"] == 11
    assert report["q08_oncall_section_hit_at_5"] is False
    assert report["mcp_search_ms"] == {"p50": 8.5, "p95": 16.0}
    rows[11][1][0]["content"] = "这一段只有标题"
    assert summarize(rows)["passed"] is False
    rows[11][1][0]["content"] = "canary 小流量"
    rows[-1][1].append(hit_factory())
    assert summarize(rows)["no_answer_false_recall"] == 1
    assert summarize(rows)["passed"] is False


def test_missing_question_is_preflight_failure(corpus):
    path = corpus / "ground-truth" / "eval-questions.json"
    rows = json.loads(path.read_text(encoding="utf-8"))
    rows["questions"].pop()
    path.write_text(json.dumps(rows), encoding="utf-8")
    with pytest.raises(EvaluationError, match="16 题"):
        load_questions(corpus)


@pytest.mark.parametrize("last_negative, expected", [(0.36, (0.36, 0.6)), (0.6, None)])
def test_calibration_intersects_three_rounds(corpus, hit_factory, last_negative, expected):
    questions = {question.query: question for question in load_questions(corpus)}
    latest = {}
    calls = []

    class Client:
        async def search(self, query, *, top_k):
            assert top_k == 5
            question = questions[query]
            calls.append(question.id)
            round_idx = (len(calls) - 1) // 16
            if question.expected:
                doc = question.expected[0]
                score = (0.7, 0.6, 0.65)[round_idx]
                heading = SECTIONS[question.id][doc][0]
            else:
                doc = "kb-006"
                score = (0.3, 0.35, last_negative)[round_idx]
                heading = "intro"
            hit = hit_factory(doc, source=MD_DOCUMENTS[doc], score=score, section_or_page=heading)
            latest[hit["chunk_id"]] = hit
            return {"status": "ok", "hits": [hit]}

        async def chunk(self, chunk_id):
            return {"status": "ok", "chunk": latest[chunk_id]}

    class Clients:
        @asynccontextmanager
        async def connect(self, scope):
            assert scope == "md"
            yield Client()

    class Manager:
        async def preflight(self):
            return {
                "threshold_policy": "per_hit_gte",
                "search_threshold": 0,
                "reranker_score_floor": 0,
                "active_set": {"id": "set", "dimensions": 2},
            }

        async def markdown_inventory(self):
            return {
                doc: {"source": source, "version_id": f"{doc}-v1"}
                for doc, source in MD_DOCUMENTS.items()
            }

    output = corpus / "calibration.jsonl"
    with Artifacts("calibrate", output, []) as artifacts:
        result = asyncio.run(calibrate(Clients(), Manager(), Checks(artifacts), corpus))
    assert calls == (list(SECTIONS) + ["q13", "q14", "q15", "q16"]) * 3
    assert len(calls) == 48
    assert result["passed"] == (expected is not None)
    assert result["safe_interval"] == (
        None
        if expected is None
        else {"lower_exclusive": expected[0], "upper_inclusive": expected[1]}
    )
    assert result["citations"]["verified"] == 48
    assert len(output.read_text(encoding="utf-8").splitlines()) == 96


def test_top_score_gate_keeps_low_scoring_relevant_candidates(corpus, hit_factory):
    rows = []
    for question in load_questions(corpus):
        hits = [hit_factory("other", score=0.9 if question.expected else 0.5)]
        if question.expected:
            doc = question.expected[0]
            hits.append(hit_factory(doc, score=0.4, section_or_page=SECTIONS[question.id][doc][0]))
        rows.append((question, hits, 1.0))
    assert bounds(rows, "top_score_gte") == {"lower_exclusive": 0.5, "upper_inclusive": 0.9}
    assert bounds(rows, "per_hit_gte") == {"lower_exclusive": 0.5, "upper_inclusive": 0.4}
