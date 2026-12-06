import json

import pytest

from vigil_kb.eval.runner import SECTIONS


@pytest.fixture
def hit_factory():
    def hit(document_id="kb-006", **overrides):
        return {
            "content": "灰度 canary，小流量验证。",
            "document_id": document_id,
            "version_id": f"{document_id}-v1",
            "chunk_id": f"{document_id}-c1",
            "source": "kb-006-glossary.md",
            "section_or_page": "术语与同义词表",
            "knowledge_type": "business_knowledge",
            "environment": "vigil-shop",
            "effective_from": None,
            "effective_to": None,
            "review_status": "approved",
            "score": 0.72,
            "retrieved_at": "2026-12-06T10:00:00Z",
            "evidence_eligible": False,
            **overrides,
        }

    return hit


@pytest.fixture
def corpus(tmp_path):
    base = tmp_path / "ground-truth"
    base.mkdir()
    rows = []
    for i in range(1, 17):
        case = f"q{i:02}"
        docs = list(SECTIONS.get(case, {}))
        rows.append(
            {
                "id": case,
                "query": f"合成测试问题 {case}",
                "expected_docs": docs,
                "expected_facts": ["样例事实"] if docs else [],
            }
        )
    (base / "eval-questions.json").write_text(json.dumps({"questions": rows}), encoding="utf-8")
    return tmp_path
