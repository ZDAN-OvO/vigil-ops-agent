"""独立知识库的 Streamable HTTP MCP 客户端。"""

from __future__ import annotations

import asyncio
from typing import Annotated, Literal

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, field_validator

from aiops.contracts import ToolError

KnowledgeType = Literal[
    "business_knowledge", "operation_constraint", "runbook", "incident_postmortem"
]
KnowledgeTool = Literal["knowledge_search", "knowledge_get_chunk"]
DenialCode = Literal[
    "not_found", "access_denied", "deleted", "stale_version", "not_approved", "not_effective"
]
Nonempty = Annotated[str, StringConstraints(min_length=1)]


class KnowledgeHit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    document_id: Nonempty
    version_id: Nonempty
    chunk_id: Nonempty
    source: Nonempty
    section_or_page: Nonempty
    knowledge_type: KnowledgeType
    environment: Nonempty
    effective_from: AwareDatetime | None
    effective_to: AwareDatetime | None
    review_status: Literal["approved"]
    score: float = Field(strict=True, allow_inf_nan=False)
    retrieved_at: AwareDatetime
    evidence_eligible: Literal[False]
    content: Nonempty

    @field_validator("evidence_eligible", mode="before")
    @classmethod
    def validate_evidence_eligible(cls, value):
        if value is not False:
            raise ValueError("知识库命中必须标记为不可作为证据")
        return value


class SearchHit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["ok"]
    hits: list[KnowledgeHit] = Field(min_length=1)


class SearchNoMatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["no_match"]
    hits: list[KnowledgeHit] = Field(max_length=0)


class ChunkFound(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["ok"]
    chunk: KnowledgeHit


class ChunkDenied(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["denied"]
    code: DenialCode
    chunk: None


class KnowledgeMCPClient:
    def __init__(self, url: str, token: str, *, timeout_seconds: float) -> None:
        self._url = url
        self._headers = {"Authorization": f"Bearer {token}"} if token else {}
        self._timeout_seconds = timeout_seconds

    async def call(
        self, tool: KnowledgeTool, arguments: dict, *, remaining: float
    ) -> dict | ToolError:
        timeout = min(self._timeout_seconds, remaining)
        try:
            # 连接、握手、调用与关闭共享只读工具的剩余时间。
            async with (
                asyncio.timeout(timeout),
                httpx.AsyncClient(headers=self._headers, timeout=None) as http_client,
                streamable_http_client(self._url, http_client=http_client) as (reader, writer, _),
                ClientSession(reader, writer) as session,
            ):
                await session.initialize()
                result = await session.call_tool(tool, arguments=arguments)
        except TimeoutError:
            return ToolError(code="timeout", message="知识库请求超时", retryable=True)
        except Exception:
            # 协议诊断可能夹带查询、文档或认证信息，模型只收到固定文案。
            return ToolError(code="knowledge_unavailable", message="知识库暂不可用", retryable=True)

        payload = result.structuredContent
        if result.isError or payload is None:
            return ToolError(
                code="knowledge_mcp_error", message="知识库未返回可用结果", retryable=False
            )
        status = payload.get("status")
        if tool == "knowledge_search":
            model = SearchNoMatch if status == "no_match" else SearchHit
        else:
            model = ChunkDenied if status == "denied" else ChunkFound
        try:
            parsed = model.model_validate(payload)
            if isinstance(parsed, ChunkFound) and parsed.chunk.chunk_id != arguments["chunk_id"]:
                raise ValueError("回查结果 ID 不匹配")
        except ValueError:
            return ToolError(
                code="knowledge_invalid_result", message="知识库返回格式无效", retryable=False
            )
        return parsed.model_dump(mode="json")
