"""通过正式入库路径验证两个 PDF，回查烟测前捕获的 Markdown 块。"""

import re
from pathlib import Path

from .common import MD_DOCUMENTS, MD_ENV, PDF_ENV, Object, require
from .management import Manager, in_inventory, source_name
from .mcp_client import Checks, Clients

PDF_CASES = {
    "kb-003": ("runbook", "首页 500 商品页正常 ListProducts 排查步骤", "ListProducts"),
    "kb-005": ("business_knowledge", "支付失败率上升 通知交易值班 OC-005", "OC-005"),
}
OFFICE_CASES = (
    "kb-001-service-map.xlsx",
    "kb-002-operation-constraints.docx",
    "kb-004-incident-redis-proxy.docx",
)
PAGE_LOCATION = re.compile(r"(?:page|\bp\.?\s*)\s*[:#-]?\s*[1-9]\d*|第?\s*[1-9]\d*\s*页", re.I)


async def rejected_ingest(
    manager: Manager,
    checks: Checks,
    path: Path,
    environment: str,
    document_id: str,
    reason: str,
) -> None:
    require(path.is_file(), "缺少用于验证拒绝入库的输入文件")
    before = await manager.call(
        "ingest_footprint", document_id=document_id, environment=environment
    )
    result = await manager.call(
        "reject_ingest",
        path=str(path.resolve()),
        document_id=document_id,
        environment=environment,
    )
    after = await manager.call("ingest_footprint", document_id=document_id, environment=environment)
    require(result.get("rejection_code") == reason, "管理入口未证实预期的入库拒绝原因")
    counts = {"documents": 0, "versions": 0, "chunks": 0, "embeddings": 0}
    require(before.get("counts") == counts == after.get("counts"), "拒绝入库发现残留数据")
    checks.artifacts.record(
        case="ingest/rejected",
        document_id=document_id,
        environment=environment,
        rejection_code=result["rejection_code"],
        before=before["counts"],
        after=after["counts"],
    )


async def pdf_smoke(clients: Clients, manager: Manager, checks: Checks, directory: Path) -> Object:
    paths = {key: (directory / MD_DOCUMENTS[key]).with_suffix(".pdf") for key in PDF_CASES}
    require(all(path.is_file() for path in paths.values()), "缺少 kb-003 或 kb-005 本机 PDF")
    await manager.preflight()
    documents = await manager.markdown_inventory()
    require(await manager.inventory(PDF_ENV) == [], "PDF 烟测作用域必须为空")
    originals = {}
    async with clients.connect("md") as md:
        for key, (_, query, marker) in PDF_CASES.items():
            case = f"md/before/{key}"
            hits, _ = await checks.search(md, case, query, top_k=20)
            require(all(in_inventory(hit, documents, MD_ENV) for hit in hits), f"{case} 作用域异常")
            originals[key] = [
                hit for hit in hits if hit["document_id"] == key and marker in hit["content"]
            ]
            require(originals[key], f"{case} 未找到待保全的原 Markdown 块")
            await checks.read_all(md, case, hits)

    pdf_versions = {}
    for key, (kind, _, _) in PDF_CASES.items():
        identity = f"pdf-smoke-{key}"
        pdf_versions[identity] = await manager.ingest(
            path=str(paths[key].resolve()),
            document_id=identity,
            environment=PDF_ENV,
            knowledge_type=kind,
            publish=True,
        )

    inventory = await manager.inventory(PDF_ENV)
    versions = {doc["document_id"]: doc for doc in inventory}
    require(
        len(inventory) == len(PDF_CASES) and versions.keys() == pdf_versions.keys(),
        "PDF 作用域版本清单不符",
    )
    async with clients.connect("pdf") as pdf:
        for key, (kind, query, marker) in PDF_CASES.items():
            case = f"pdf/{key}"
            identity = f"pdf-smoke-{key}"
            version = versions[identity]
            require(
                version["version_id"] == pdf_versions[identity]["version_id"]
                and version["state"] == "published"
                and source_name(version["source"]) == paths[key].name,
                f"{case} PDF 入库来源或当前版本不符",
            )
            hits, _ = await checks.search(pdf, case, query, top_k=20, knowledge_types=[kind])
            require(all(in_inventory(hit, versions, PDF_ENV) for hit in hits), f"{case} 作用域异常")
            require(
                any(
                    hit["document_id"] == identity
                    and marker in hit["content"]
                    and PAGE_LOCATION.search(hit["section_or_page"])
                    for hit in hits
                ),
                f"{case} 未命中包含指定原文及页码的 PDF 块",
            )
            await checks.read_all(pdf, case, hits)

    require(await manager.markdown_inventory() == documents, "PDF 烟测改动了原 Markdown 版本")
    async with clients.connect("md") as md:
        for key, hits in originals.items():
            await checks.read_all(md, f"md/after/{key}", hits)
        for version in pdf_versions.values():
            await checks.unreachable(md, "pdf/hidden_from_md", version["chunk_id"], "access_denied")
    for number, filename in enumerate(OFFICE_CASES, start=1):
        await rejected_ingest(
            manager,
            checks,
            directory / filename,
            PDF_ENV,
            f"pdf-smoke-office-{number}",
            "unsupported_format",
        )
    return {
        "passed": True,
        "pdf_documents": len(versions),
        "original_markdown_documents_verified": len(originals),
        "unsupported_formats_rejected": len(OFFICE_CASES),
        "citations": checks.citations(),
    }
