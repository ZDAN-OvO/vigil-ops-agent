import argparse
import asyncio
import json
import os
from secrets import token_urlsafe
from urllib.parse import urlsplit

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from vigil_kb.mcp_server import tool_contract

QUERY = "星环支付出现支付失败时先检查什么，通知谁？验收标识 XINGHUAN-KB-SMOKE"


def verify(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


async def smoke(endpoint: str, token: str, document_id: str) -> dict:
    parsed = urlsplit(endpoint)
    health_url = f"{parsed.scheme}://{parsed.netloc}/healthz"
    request = {
        "json": {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        "headers": {"Accept": "application/json, text/event-stream"},
    }
    async with httpx.AsyncClient(trust_env=False, timeout=60) as http:
        health = await http.get(health_url)
        verify(health.status_code == 200, f"健康检查失败（HTTP {health.status_code}）")
        readiness = health.json()
        verify(
            readiness["migrations"] and readiness["active_embedding_set_id"],
            "迁移或活跃向量集合缺失",
        )
        unauthenticated = await http.post(endpoint, **request)
        verify(unauthenticated.status_code == 401, "缺少令牌时应返回 HTTP 401")
        invalid_headers = {
            **request["headers"],
            "Authorization": f"Bearer invalid.{token_urlsafe()}",
        }
        invalid = await http.post(endpoint, json=request["json"], headers=invalid_headers)
        verify(invalid.status_code == 403, "非法令牌应返回 HTTP 403")
        http.headers["Authorization"] = f"Bearer {token}"
        async with streamable_http_client(
            endpoint, http_client=http, terminate_on_close=False
        ) as transport:
            async with ClientSession(transport[0], transport[1]) as mcp:
                server = await mcp.initialize()
                verify(server.serverInfo.name == "vigil-kb", "握手返回非知识库服务")
                tools = await mcp.list_tools()
                verify(
                    [
                        tool.model_dump(
                            include={"name", "description", "inputSchema", "outputSchema"}
                        )
                        for tool in tools.tools
                    ]
                    == tool_contract(),
                    "工具列表或输入输出契约发生变化",
                )
                result = await mcp.call_tool(
                    "knowledge_search",
                    {
                        "query": QUERY,
                        "service": "xinghuan-payment-smoke",
                        "top_k": 5,
                    },
                )
                verify(
                    not result.isError and result.structuredContent is not None,
                    "知识检索工具调用失败",
                )
                verify(result.structuredContent["status"] == "ok", "知识检索返回拒答")
                hit = next(
                    (
                        item
                        for item in result.structuredContent["hits"]
                        if item["document_id"] == document_id
                    ),
                    None,
                )
                verify(hit is not None, "未命中预期验证文档")
                verify("XINGHUAN-KB-SMOKE" in hit["content"], "验证文档正文不含烟测标识")
                verify(hit["evidence_eligible"] is False, "知识命中错误标记为现场证据")
                saved = await mcp.call_tool("knowledge_get_chunk", {"chunk_id": hit["chunk_id"]})
                verify(
                    not saved.isError and saved.structuredContent is not None, "回查工具调用失败"
                )
                verify(saved.structuredContent["status"] == "ok", "新命中块回查被拒绝")
                chunk = saved.structuredContent["chunk"]
                verify(
                    all(
                        value == chunk[key]
                        for key, value in hit.items()
                        if key not in {"score", "retrieved_at"}
                    ),
                    "回查结果与命中的原文、来源或作用域不一致",
                )
    return {
        "status": "ok",
        "health_http": health.status_code,
        "unauthenticated_http": unauthenticated.status_code,
        "invalid_token_http": invalid.status_code,
        "protocol_version": server.protocolVersion,
        "tools": [tool.name for tool in tools.tools],
        "migrations": readiness["migrations"],
        "active_embedding_set_id": readiness["active_embedding_set_id"],
        "hit": hit,
        "rechecked": True,
    }


def main():
    parser = argparse.ArgumentParser(description="从宿主机验证独立知识库 MCP 服务")
    parser.add_argument("--endpoint", default="http://127.0.0.1:8095/mcp")
    parser.add_argument("--document-id", required=True)
    args = parser.parse_args()
    token = os.environ.get("KB_SMOKE_TOKEN")
    if not token:
        parser.error("请从本机环境注入 KB_SMOKE_TOKEN")
    output = asyncio.run(smoke(args.endpoint, token, args.document_id))
    print(json.dumps(output, ensure_ascii=False))


if __name__ == "__main__":
    main()
