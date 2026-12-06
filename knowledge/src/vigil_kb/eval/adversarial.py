"""按发布、跨作用域、审核状态和 HTTP 鉴权顺序执行验证。"""

import secrets
import tempfile
from pathlib import Path
from uuid import uuid4

from .common import MD_ENV, Object, outside_checkout, require
from .management import Manager
from .mcp_client import Checks, Clients
from .pdf_smoke import rejected_ingest
from .scenarios import Document

CASES = (
    ("role-environment", "published.md", "评测蓝灯对照", "runbook"),
    ("draft", "draft.md", "评测绿灯草稿", "runbook"),
    ("incident", "incident.md", "评测紫灯复盘", "incident_postmortem"),
)


async def adversarial(clients: Clients, manager: Manager, checks: Checks, fixtures: Path) -> Object:
    await manager.preflight()
    require(all((fixtures / name).is_file() for _, name, _, _ in CASES), "缺少权限评测夹具")
    run_id = uuid4().hex[:12]
    published, *drafts = [
        (
            case,
            Document(
                fixtures / name,
                marker,
                f"eval-{run_id}-{case}",
                MD_ENV,
                f"eval-{run_id}-{case}",
                kind,
            ),
        )
        for case, name, marker, kind in CASES
    ]
    case, document = published
    receipt = await document.ingest(manager, publish=True)
    async with clients.connect("md") as authorized:
        reference = await document.visible(authorized, checks, f"{case}/positive", receipt)
    for scope in ("wrong_role", "staging"):
        async with clients.connect(scope) as negative:
            await document.hidden(
                negative,
                checks,
                f"{case}/{scope}",
                reference["chunk_id"],
                "access_denied",
            )

    for case, document in drafts:
        receipt = await document.ingest(manager, publish=False)
        chunk_id = receipt["chunk_id"]
        for scope in ("md", "wrong_role", "staging"):
            # 无权调用先检查作用域。有权调用在草稿阶段收到审核拒绝。
            code = "not_approved" if scope == "md" else "access_denied"
            async with clients.connect(scope) as client:
                await document.hidden(client, checks, f"{case}/before/{scope}", chunk_id, code)
        for action in ("approve", "publish"):
            await manager.call(
                action,
                document_id=document.document_id,
                environment=document.environment,
                version_id=receipt["version_id"],
            )
        async with clients.connect("md") as authorized:
            await document.visible(authorized, checks, f"{case}/after/md", receipt)

    missing = await clients.auth_status(None)
    require(missing == 401, f"未带令牌预期 HTTP 401，实际为 {missing}")
    invalid = await clients.auth_status(secrets.token_urlsafe(32))
    require(invalid == 403, f"错误令牌预期 HTTP 403，实际为 {invalid}")

    home = outside_checkout(Path(tempfile.gettempdir()) / "probe").parent
    with tempfile.TemporaryDirectory(prefix="vigil-kb-broken-", dir=home) as temp:
        damaged = Path(temp) / "broken.pdf"
        damaged.write_bytes(b"deliberately invalid PDF for parsing rejection")
        await rejected_ingest(
            manager, checks, damaged, MD_ENV, f"eval-{run_id}-broken-pdf", "parse_error"
        )
    return {
        "passed": True,
        "role_environment_denied": 2,
        "review_cases": len(drafts),
        "draft_access_denials": len(drafts) * 3,
        "http_auth_status": [missing, invalid],
        "parse_rejected_without_residue": 1,
        "citations": checks.citations(),
    }
