import json
from contextlib import asynccontextmanager
from importlib.resources import files
from typing import Protocol

from loguru import logger
from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from psycopg import Error as DatabaseError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from vigil_kb.auth import BearerAuth, access_context
from vigil_kb.config import Settings
from vigil_kb.models import AccessContext, ChunkInput, KnowledgeError, SearchInput


class ReadOnlyKnowledge(Protocol):
    async def health(self) -> dict: ...

    async def search(self, context: AccessContext, request: SearchInput) -> dict: ...

    async def get_chunk(self, context: AccessContext, chunk_id: str) -> dict: ...


def tool_contract() -> list[dict]:
    path = files("vigil_kb").joinpath("contracts", "mcp_schema.json")
    return json.loads(path.read_text(encoding="utf-8"))["tools"]


def create_app(settings: Settings, service: ReadOnlyKnowledge) -> Starlette:
    server = Server("vigil-kb", version="0.1.0")
    tools = [
        types.Tool(**item, annotations=types.ToolAnnotations(readOnlyHint=True))
        for item in tool_contract()
    ]

    @server.list_tools()
    async def list_tools() -> list[types.Tool]:
        return tools

    @server.call_tool()
    async def call_tool(name: str, arguments: dict) -> dict:
        context = access_context.get()
        try:
            if name == "knowledge_search":
                return await service.search(context, SearchInput.model_validate(arguments))
            if name == "knowledge_get_chunk":
                return await service.get_chunk(
                    context, ChunkInput.model_validate(arguments).chunk_id
                )
        except (DatabaseError, KnowledgeError) as exc:
            logger.warning("知识库工具 {} 执行失败（{}）", name, type(exc).__name__)
            raise KnowledgeError("知识库暂时无法完成查询") from None
        raise KnowledgeError("未知知识库工具")

    manager = StreamableHTTPSessionManager(
        app=server,
        stateless=True,
        json_response=True,
        max_request_body_size=64 * 1024,
        security_settings=TransportSecuritySettings(
            allowed_hosts=list(settings.allowed_hosts),
            allowed_origins=list(settings.allowed_origins),
        ),
    )

    async def healthz(request: Request) -> JSONResponse:
        try:
            result = await service.health()
        except (DatabaseError, KnowledgeError):
            result = {"status": "not_ready"}
        return JSONResponse(result, status_code=200 if result["status"] == "ok" else 503)

    @asynccontextmanager
    async def lifespan(app: Starlette):
        async with manager.run():
            yield

    app = Starlette(
        routes=[
            Route("/healthz", healthz, methods=["GET"]),
            Route("/mcp", BearerAuth(manager.handle_request, settings.tokens)),
        ],
        lifespan=lifespan,
    )
    app.router.redirect_slashes = False
    return app
