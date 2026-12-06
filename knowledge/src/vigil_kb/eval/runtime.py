"""为一条评测命令启动专属的正式 HTTP MCP 应用。"""

import asyncio
import socket
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

import httpx
import uvicorn

from vigil_kb.config import Settings, TokenBinding
from vigil_kb.lifecycle import Lifecycle
from vigil_kb.mcp_server import create_app
from vigil_kb.models import EmbeddingSpec
from vigil_kb.providers.embedding import HTTPEmbedder
from vigil_kb.providers.rerank import HTTPReranker
from vigil_kb.retrieval import KnowledgeService

from .adapter import ROLE, TENANT, LocalManager
from .common import LIFECYCLE_ENV, MD_ENV, PDF_ENV, require, validate_endpoint
from .management import database_url
from .observation import EvalDatabase, ObservedEmbedder, ObservedStore, ProbedApp

TOKEN_BINDINGS = {
    "md": (ROLE, MD_ENV),
    "pdf": (ROLE, PDF_ENV),
    "wrong_role": ("observer", MD_ENV),
    "staging": (ROLE, "staging"),
    "lifecycle": (ROLE, LIFECYCLE_ENV),
}


class EvalServer(uvicorn.Server):
    def __init__(self, app):
        super().__init__(
            uvicorn.Config(
                app,
                interface="asgi3",
                lifespan="on",
                proxy_headers=False,
                log_config=None,
                access_log=False,
                timeout_graceful_shutdown=5,
                ws="none",
            )
        )
        self.ready = asyncio.Event()

    async def startup(self, sockets=None) -> None:
        await super().startup(sockets=sockets)
        if self.started:
            self.ready.set()


@asynccontextmanager
async def local_runtime(
    dsn: str,
    endpoint: str,
    tokens: dict[str, str],
    *,
    http_timeout: float,
    management_timeout: float,
    target_spec: EmbeddingSpec | None,
    score_floor: float | None,
):
    validate_endpoint(endpoint)
    url = urlsplit(endpoint)
    settings = Settings(
        database_url=database_url(dsn),
        host=url.hostname,
        port=url.port,
        allowed_hosts=(url.netloc,),
        tokens=tuple(
            TokenBinding(
                token=token,
                tenant_id=TENANT,
                acl_roles=(TOKEN_BINDINGS[scope][0],),
                allowed_environments=(TOKEN_BINDINGS[scope][1],),
            )
            for scope, token in tokens.items()
        ),
    )
    settings = settings.model_copy(
        update={"mineru_timeout": min(settings.mineru_timeout, management_timeout)}
    )
    db = EvalDatabase(settings.database_url.get_secret_value())
    # 先独占端口，确保不会将管理操作与一个已存在的 MCP 服务配对。
    family = socket.AF_INET6 if url.hostname == "::1" else socket.AF_INET
    with socket.socket(family) as listener:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind((url.hostname, url.port))
        listener.listen()
        async with (
            httpx.AsyncClient(timeout=settings.provider_timeout) as models,
            httpx.AsyncClient(timeout=http_timeout, trust_env=False) as http,
        ):
            store = ObservedStore(db, http_timeout)
            provider = HTTPEmbedder(settings, models)
            if target_spec is not None:
                require(
                    target_spec.provider in provider.providers, "目标向量模型使用了未配置的提供方"
                )
            embedder = ObservedEmbedder(provider, management_timeout)
            reranker = HTTPReranker(settings, models)
            lifecycle = Lifecycle(store, embedder, settings)
            manager = LocalManager(
                lifecycle,
                store,
                endpoint,
                http,
                management_timeout,
                target_spec,
                score_floor,
            )
            service = KnowledgeService(store, embedder, reranker, settings)
            server = EvalServer(ProbedApp(create_app(settings, service), manager.probes))
            task = asyncio.create_task(server.serve(sockets=[listener]))
            try:
                async with asyncio.timeout(http_timeout), asyncio.TaskGroup() as tasks:
                    ready = tasks.create_task(server.ready.wait())
                    await asyncio.wait({ready, task}, return_when=asyncio.FIRST_COMPLETED)
                    ready.cancel()
                require(server.started and not task.done(), "独立评测 MCP 没有成功启动")
                yield manager
            finally:
                try:
                    await manager.close()
                finally:
                    server.should_exit = True
                    await task
