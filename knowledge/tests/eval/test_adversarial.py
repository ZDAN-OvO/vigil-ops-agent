import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from vigil_kb.eval.adversarial import adversarial
from vigil_kb.eval.common import EvaluationError
from vigil_kb.eval.scenarios import Document


@pytest.mark.parametrize("missing_positive", [False, True])
def test_permission_matrix_requires_positive_then_denials_and_review_transitions(
    monkeypatch,
    missing_positive,
):
    events = []
    evidence = []

    async def ingest(doc, _manager, *, publish):
        stage = "published" if publish else "draft"
        events.append((doc.marker, stage))
        return {"version_id": doc.document_id, "chunk_id": f"{doc.document_id}-c"}

    async def visible(doc, scope, _checks, case, receipt):
        assert scope == "md"
        events.append(case)
        if missing_positive:
            raise EvaluationError("正向对照未命中")
        return {"chunk_id": f"{receipt['version_id']}-c"}

    async def hidden(doc, _scope, _checks, case, chunk_id, code):
        assert chunk_id == f"{doc.document_id}-c"
        events.append((case, code))

    class Clients:
        @asynccontextmanager
        async def connect(self, scope):
            yield scope

        async def auth_status(self, token):
            return 401 if token is None else 403

    class Manager:
        async def preflight(self):
            pass

        async def call(self, action, **args):
            if action == "ingest_footprint":
                return {"counts": {"documents": 0, "versions": 0, "chunks": 0, "embeddings": 0}}
            if action == "reject_ingest":
                return {"rejection_code": "parse_error"}
            events.append((args["document_id"].rsplit("-", 1)[-1], action))

    class Checks:
        artifacts = SimpleNamespace(record=lambda **row: evidence.append(row))

        def citations(self):
            return {"rate": 1}

    monkeypatch.setattr(Document, "ingest", ingest)
    monkeypatch.setattr(Document, "visible", visible)
    monkeypatch.setattr(Document, "hidden", hidden)
    fixtures = Path(__file__).resolve().parents[1] / "fixtures" / "eval"
    evaluation = adversarial(Clients(), Manager(), Checks(), fixtures)
    if missing_positive:
        with pytest.raises(EvaluationError, match="正向对照"):
            asyncio.run(evaluation)
        assert events == [("评测蓝灯对照", "published"), "role-environment/positive"]
        return

    assert asyncio.run(evaluation)["passed"] is True
    counts = {"documents": 0, "versions": 0, "chunks": 0, "embeddings": 0}
    assert evidence[0]["rejection_code"] == "parse_error"
    assert evidence[0]["before"] == evidence[0]["after"] == counts
    assert events[:4] == [
        ("评测蓝灯对照", "published"),
        "role-environment/positive",
        ("role-environment/wrong_role", "access_denied"),
        ("role-environment/staging", "access_denied"),
    ]
    for case, start, marker in [("draft", 4, "评测绿灯草稿"), ("incident", 11, "评测紫灯复盘")]:
        assert events[start : start + 7] == [
            (marker, "draft"),
            (f"{case}/before/md", "not_approved"),
            (f"{case}/before/wrong_role", "access_denied"),
            (f"{case}/before/staging", "access_denied"),
            (case, "approve"),
            (case, "publish"),
            f"{case}/after/md",
        ]
