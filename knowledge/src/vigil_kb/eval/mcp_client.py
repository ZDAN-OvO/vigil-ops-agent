"""通过官方 MCP 客户端执行 Streamable HTTP 请求。"""

import asyncio
import json
from collections import Counter
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from time import perf_counter
from typing import Any

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.types import TextContent

from .common import Artifacts, EvaluationError, Object, finite, require

TEXT_FIELDS = {
    "content",
    "document_id",
    "version_id",
    "chunk_id",
    "source",
    "section_or_page",
    "environment",
}
HIT_FIELDS = TEXT_FIELDS | {
    "knowledge_type",
    "effective_from",
    "effective_to",
    "review_status",
    "score",
    "retrieved_at",
    "evidence_eligible",
}
DOC_TYPES = {"business_knowledge", "operation_constraint", "runbook", "incident_postmortem"}
DENIALS = {
    "not_found",
    "access_denied",
    "deleted",
    "stale_version",
    "not_approved",
    "not_effective",
}


def timestamp(value: object) -> bool:
    if not isinstance(value, str) or "T" not in value:
        return False
    try:
        return datetime.fromisoformat(value).tzinfo is not None
    except ValueError:
        return False


def valid_hit(item: object) -> bool:
    return (
        isinstance(item, dict)
        and item.keys() == HIT_FIELDS
        and all(isinstance(item[key], str) and item[key].strip() for key in TEXT_FIELDS)
        and isinstance(item["knowledge_type"], str)
        and item["knowledge_type"] in DOC_TYPES
        and item["review_status"] == "approved"
        and item["evidence_eligible"] is False
        and finite(item["score"])
        and timestamp(item["retrieved_at"])
        and all(
            item[key] is None or timestamp(item[key]) for key in ("effective_from", "effective_to")
        )
    )


def validate_search(result: Object, top_k: int) -> list[Object]:
    require(result.keys() == {"status", "hits"}, "knowledge_search 响应字段与契约不符")
    hits = result["hits"]
    require(isinstance(hits, list) and len(hits) <= top_k, "knowledge_search 返回条数无效")
    require(result["status"] == ("ok" if hits else "no_match"), "检索状态与命中列表不符")
    require(all(valid_hit(hit) for hit in hits), "检索命中字段与契约不符")
    require(len({hit["chunk_id"] for hit in hits}) == len(hits), "同次检索返回重复块")
    return hits


def validate_chunk(result: Object) -> None:
    if result.get("status") == "ok":
        require(
            result.keys() == {"status", "chunk"} and valid_hit(result["chunk"]),
            "回查块字段与契约不符",
        )
    else:
        require(
            result.keys() == {"status", "code", "chunk"}
            and result["status"] == "denied"
            and isinstance(result["code"], str)
            and result["code"] in DENIALS
            and result["chunk"] is None,
            "回查拒绝码或响应字段与契约不符",
        )


class MCP:
    def __init__(self, session: ClientSession, timeout: float) -> None:
        self.session = session
        self.timeout = timeout

    async def _call(self, name: str, arguments: Object) -> Object:
        try:
            async with asyncio.timeout(self.timeout):
                result = await self.session.call_tool(name, arguments)
        except Exception as exc:
            raise EvaluationError(f"{name} 调用失败（{type(exc).__name__}）") from None
        require(not result.isError, f"{name} 返回 MCP 工具错误")
        payload = result.structuredContent
        if payload is None:
            require(
                len(result.content) == 1 and isinstance(result.content[0], TextContent),
                f"{name} 缺少 JSON 内容",
            )
            try:
                payload = json.loads(result.content[0].text)
            except ValueError:
                raise EvaluationError(f"{name} 的文本结果不是合法 JSON") from None
        require(isinstance(payload, dict), f"{name} 的 JSON 结果须为对象")
        return payload

    async def search(self, query: str, *, top_k: int, **filters: Any) -> Object:
        return await self._call("knowledge_search", {"query": query, "top_k": top_k, **filters})

    async def chunk(self, chunk_id: str) -> Object:
        return await self._call("knowledge_get_chunk", {"chunk_id": chunk_id})


def auth_headers(token: str | None) -> dict[str, str]:
    return {} if token is None else {"Authorization": f"Bearer {token}"}


class Clients:
    def __init__(self, url: str, tokens: dict[str, str], timeout: float) -> None:
        self.url = url
        self.tokens = tokens
        self.timeout = timeout

    @asynccontextmanager
    async def connect(self, scope: str, *, probe: str | None = None) -> AsyncIterator[MCP]:
        headers = auth_headers(self.tokens[scope])
        if probe is not None:
            headers["X-Vigil-Eval-Probe"] = probe
        failures: list[str] = []

        async def check_response(response: httpx.Response) -> None:
            if not response.is_success and not (
                response.request.method == "GET" and response.status_code == 405
            ):
                failures.append(f"HTTP {response.status_code}")
                response.raise_for_status()

        async def check_request(request: httpx.Request) -> None:
            if "Last-Event-ID" in request.headers:
                failures.append("SSE 续传")
                raise EvaluationError("评测期间 MCP 流中断")

        try:
            async with (
                httpx.AsyncClient(
                    headers=headers,
                    trust_env=False,
                    timeout=self.timeout,
                    event_hooks={"response": [check_response], "request": [check_request]},
                ) as http,
                streamable_http_client(self.url, http_client=http) as (receive, send, _),
                ClientSession(receive, send) as session,
            ):
                async with asyncio.timeout(self.timeout):
                    await session.initialize()
                yield MCP(session, self.timeout)
            require(not failures, f"MCP 会话出现非预期传输结果（{'、'.join(failures)}）")
        except ExceptionGroup as exc:
            require(not failures, f"MCP 会话出现非预期传输结果（{'、'.join(failures)}）")
            evaluation = exc.subgroup(EvaluationError)
            if evaluation is not None:
                while isinstance(evaluation, ExceptionGroup):
                    evaluation = evaluation.exceptions[0]
                raise evaluation from None
            raise EvaluationError("MCP 会话传输失败") from None
        except EvaluationError:
            raise
        except Exception as exc:
            raise EvaluationError(f"MCP 会话失败（{type(exc).__name__}）") from None

    async def auth_status(self, token: str | None) -> int:
        body = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "vigil-kb-eval", "version": "1"},
            },
        }
        headers = {"Accept": "application/json, text/event-stream", **auth_headers(token)}
        try:
            async with httpx.AsyncClient(trust_env=False, timeout=self.timeout) as http:
                async with http.stream("POST", self.url, json=body, headers=headers) as response:
                    return response.status_code
        except httpx.HTTPError as exc:
            raise EvaluationError(f"鉴权请求传输失败（{type(exc).__name__}）") from None


class Checks:
    def __init__(self, artifacts: Artifacts) -> None:
        self.artifacts = artifacts
        self.searched = 0
        self.read_back = 0
        self.pending: Counter[tuple[str, str, str]] = Counter()

    async def search(
        self,
        client: MCP,
        case: str,
        query: str,
        *,
        top_k: int = 5,
        **filters: Any,
    ) -> tuple[list[Object], float]:
        started = perf_counter()
        result = await client.search(query, top_k=top_k, **filters)
        elapsed = (perf_counter() - started) * 1000
        hits = validate_search(result, top_k)
        self.artifacts.record(case=case, query=query, latency_ms=elapsed, result=result)
        self.searched += len(hits)
        self.pending.update((case, hit["version_id"], hit["chunk_id"]) for hit in hits)
        return hits, elapsed

    async def read(self, client: MCP, case: str, hit: Object) -> None:
        result = await client.chunk(hit["chunk_id"])
        validate_chunk(result)
        self.artifacts.record(case=case, operation="get_chunk", result=result)
        stable = HIT_FIELDS - {"score", "retrieved_at"}
        require(
            result["status"] == "ok" and all(result["chunk"][key] == hit[key] for key in stable),
            f"{case} 的引用无法回查，或版本、定位、原文等字段不一致",
        )
        reference = (case, hit["version_id"], hit["chunk_id"])
        if self.pending[reference]:
            self.pending[reference] -= 1
            self.read_back += 1

    async def read_all(self, client: MCP, case: str, hits: list[Object]) -> None:
        for hit in hits:
            await self.read(client, case, hit)

    async def unreachable(self, client: MCP, case: str, chunk_id: str, code: str) -> None:
        result = await client.chunk(chunk_id)
        validate_chunk(result)
        self.artifacts.record(case=case, operation="get_chunk", result=result)
        require(
            result["status"] == "denied" and result["code"] == code,
            f"{case} 未返回预期的业务拒绝码 {code}",
        )

    def citations(self) -> Object:
        require(self.searched > 0, "检索样本为空，无法核验引用")
        require(self.read_back == self.searched, "有命中引用未完成回查")
        return {"returned": self.searched, "verified": self.read_back, "rate": 1.0}
