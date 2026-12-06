import asyncio
from contextlib import asynccontextmanager

import pytest

from vigil_kb.eval.common import MD_DOCUMENTS, Artifacts, EvaluationError
from vigil_kb.eval.mcp_client import Checks
from vigil_kb.eval.pdf_smoke import OFFICE_CASES, PDF_CASES, pdf_smoke


@pytest.mark.parametrize("overwrite", [False, True])
def test_pdf_uses_separate_ids_and_detects_markdown_overwrite(tmp_path, hit_factory, overwrite):
    md = {
        doc: {"version_id": f"{doc}-v1", "source": file, "state": "published"}
        for doc, file in MD_DOCUMENTS.items()
    }
    pdf = {}
    captured = {}
    ingested = []
    for key in PDF_CASES:
        (tmp_path / MD_DOCUMENTS[key]).with_suffix(".pdf").touch()
    for filename in OFFICE_CASES:
        (tmp_path / filename).touch()

    class Manager:
        async def preflight(self):
            pass

        async def markdown_inventory(self):
            return {doc: state.copy() for doc, state in md.items()}

        async def inventory(self, environment):
            assert environment == "pdf-smoke"
            return list(pdf.values())

        async def ingest(self, *, path, document_id, environment, knowledge_type, publish):
            assert environment == "pdf-smoke" and publish is True
            assert document_id.startswith("pdf-smoke-kb-")
            key = document_id.removeprefix("pdf-smoke-")
            assert knowledge_type == PDF_CASES[key][0]
            ingested.append(document_id)
            state = {
                "document_id": document_id,
                "version_id": f"{document_id}-v1",
                "source": path,
                "state": "published",
                "chunk_id": f"{document_id}-c1",
            }
            pdf[document_id] = state
            if overwrite:
                md[key]["version_id"] = state["version_id"]
            return state

        async def call(self, action, **args):
            assert args["environment"] == "pdf-smoke"
            if action == "ingest_footprint":
                return {"counts": {"documents": 0, "versions": 0, "chunks": 0, "embeddings": 0}}
            assert action == "reject_ingest"
            return {"rejection_code": "unsupported_format"}

    class Client:
        def __init__(self, scope):
            self.scope = scope

        async def search(self, query, **_filters):
            key, kind, marker = next(
                (key, kind, marker)
                for key, (kind, text, marker) in PDF_CASES.items()
                if text == query
            )
            env, doc, state, loc = "vigil-shop", key, md[key], "排查步骤"
            if self.scope == "pdf":
                doc, env, loc = f"pdf-smoke-{key}", "pdf-smoke", "page:1"
                state = pdf[doc]
            hit = hit_factory(
                doc,
                version_id=state["version_id"],
                source=state["source"],
                content=marker,
                knowledge_type=kind,
                environment=env,
                section_or_page=loc,
            )
            captured[hit["chunk_id"]] = hit
            return {"status": "ok", "hits": [hit]}

        async def chunk(self, chunk_id):
            if self.scope == "md" and chunk_id.startswith("pdf-smoke-"):
                return {"status": "denied", "code": "access_denied", "chunk": None}
            return {"status": "ok", "chunk": captured[chunk_id]}

    class Clients:
        @asynccontextmanager
        async def connect(self, scope):
            yield Client(scope)

    with Artifacts("pdf-smoke", tmp_path / "pdf.jsonl", []) as artifacts:
        evaluation = pdf_smoke(Clients(), Manager(), Checks(artifacts), tmp_path)
        if overwrite:
            with pytest.raises(EvaluationError, match="改动了原 Markdown"):
                asyncio.run(evaluation)
        else:
            report = asyncio.run(evaluation)
            assert report["passed"] and report["original_markdown_documents_verified"] == 2
            assert report["unsupported_formats_rejected"] == len(OFFICE_CASES)
            assert report["citations"]["verified"] == 4
    assert ingested == ["pdf-smoke-kb-003", "pdf-smoke-kb-005"]
