"""管理用例中的合成夹具与检索断言。"""

from dataclasses import dataclass
from pathlib import Path

from .common import Object, require
from .management import Manager
from .mcp_client import MCP, Checks


@dataclass(frozen=True)
class Document:
    path: Path
    marker: str
    document_id: str
    environment: str
    service: str
    kind: str = "runbook"

    async def ingest(self, manager: Manager, *, publish: bool) -> Object:
        require(self.path.is_file(), "缺少合成 Markdown 夹具")
        return await manager.ingest(
            path=str(self.path.resolve()),
            document_id=self.document_id,
            environment=self.environment,
            knowledge_type=self.kind,
            service=self.service,
            publish=publish,
        )

    async def visible(self, client: MCP, checks: Checks, case: str, version: Object) -> Object:
        hits, _ = await checks.search(client, case, self.marker, service=self.service)
        require(
            bool(hits)
            and all(
                hit["document_id"] == self.document_id
                and hit["environment"] == self.environment
                and hit["knowledge_type"] == self.kind
                and hit["version_id"] == version["version_id"]
                for hit in hits
            ),
            f"{case} 未命中目标版本，或返回其他版本及作用域",
        )
        target = next((hit for hit in hits if self.marker in hit["content"]), None)
        require(target is not None, f"{case} 当前版本缺少目标夹具原文")
        await checks.read_all(client, case, hits)
        return target

    async def hidden(
        self, client: MCP, checks: Checks, case: str, chunk_id: str, code: str
    ) -> None:
        hits, _ = await checks.search(client, case, self.marker, service=self.service)
        require(not hits, f"{case} 应拒答，但检索返回命中")
        await checks.unreachable(client, case, chunk_id, code)
