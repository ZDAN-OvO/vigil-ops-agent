import argparse
import asyncio
import json
from pathlib import Path
from uuid import UUID

import httpx
import uvicorn
from loguru import logger
from psycopg import Error as DatabaseError
from pydantic import ValidationError

from vigil_kb.config import Settings
from vigil_kb.db import Database
from vigil_kb.eval.cli import execute as execute_eval
from vigil_kb.eval.cli import register_commands as register_eval_commands
from vigil_kb.indexes import build_indexes
from vigil_kb.lifecycle import Lifecycle
from vigil_kb.mcp_server import create_app
from vigil_kb.models import DocumentMetadata, EmbeddingSpec, KnowledgeError, KnowledgeType
from vigil_kb.providers.embedding import HTTPEmbedder
from vigil_kb.providers.rerank import HTTPReranker
from vigil_kb.retrieval import KnowledgeService
from vigil_kb.store import Store


def argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="vigil-kb", description="独立知识库服务与管理工具")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve", help="启动 HTTP MCP 只读服务")
    commands.add_parser("migrate", help="执行知识库迁移")
    commands.add_parser("build-indexes", help="并发创建或修复检索索引")
    commands.add_parser("status", help="查看迁移和向量集合状态")
    ingest = commands.add_parser("ingest", help="解析原始文件并写入草稿版本")
    ingest.add_argument("file", type=Path)
    for field in ("document-id", "tenant-id", "environment"):
        ingest.add_argument(f"--{field}", required=True)
    ingest.add_argument("--role", dest="acl_roles", action="append", required=True)
    ingest.add_argument("--knowledge-type", choices=list(KnowledgeType), required=True)
    for field in ("source", "service", "owner", "effective-from", "effective-to"):
        ingest.add_argument(f"--{field}")
    for command in ("approve", "publish"):
        commands.add_parser(command).add_argument("version_id", type=UUID)
    delete = commands.add_parser("delete", help="删除文档并停止召回")
    delete.add_argument("--tenant-id", required=True)
    delete.add_argument("document_id")
    rebuild = commands.add_parser("rebuild-embeddings", help="回填向量集合并按需切换")
    rebuild.add_argument("--model")
    rebuild.add_argument("--dim", type=int)
    rebuild.add_argument("--preprocess-version", default="v1", choices=("v1", "v2"))
    rebuild.add_argument("--provider", default="default")
    rebuild.add_argument("--no-switch", action="store_true")
    rebuild.add_argument("--set-id", type=UUID, help="恢复已存在的回填任务，忽略新建集合参数")
    switch = commands.add_parser("switch-embedding-set", help="校验回填覆盖并切换")
    switch.add_argument("set_id", type=UUID)
    cancel = commands.add_parser("abort-backfill", help="放弃候选集合并停止后续发布双写")
    cancel.add_argument("set_id", type=UUID)
    register_eval_commands(commands.add_parser("eval", help="运行独立知识库评测"))
    return parser


def output(data: dict) -> None:
    print(json.dumps(data, ensure_ascii=False, default=str), flush=True)


async def run(args: argparse.Namespace, settings: Settings) -> None:
    db = Database(settings.database_url.get_secret_value())
    store = Store(db)
    if args.command == "migrate":
        output({"applied": await db.migrate()})
        return
    if args.command == "build-indexes":
        output({"indexes": await build_indexes(db)})
        return
    if args.command == "status":
        output({**await db.health(), "embedding_sets": await store.set_status()})
        return

    async with httpx.AsyncClient(timeout=settings.provider_timeout) as client:
        embedder = HTTPEmbedder(settings, client)
        lifecycle = Lifecycle(store, embedder, settings)
        match args.command:
            case "serve":
                service = KnowledgeService(
                    store, embedder, HTTPReranker(settings, client), settings
                )
                app = create_app(settings, service)
                server = uvicorn.Server(
                    uvicorn.Config(app, host=settings.host, port=settings.port, proxy_headers=False)
                )
                await server.serve()
                if not server.started:
                    raise KnowledgeError("知识库服务未能启动")
            case "ingest":
                metadata = DocumentMetadata.model_validate(
                    {
                        name: getattr(args, name)
                        for name in DocumentMetadata.model_fields
                        if name != "source"
                    }
                    | {"source": args.source or args.file.name}
                )
                version_id = await lifecycle.ingest(args.file, metadata)
                output({"version_id": version_id, "review_status": "draft"})
            case "approve":
                await lifecycle.approve(args.version_id)
                output({"version_id": args.version_id, "review_status": "approved"})
            case "publish":
                await lifecycle.publish(args.version_id)
                output({"version_id": args.version_id, "status": "published"})
            case "delete":
                await lifecycle.delete(args.tenant_id, args.document_id)
                output({"document_id": args.document_id, "status": "deleted"})
            case "rebuild-embeddings":
                target, versions = args.set_id, None
                if target is None:
                    target, versions = await lifecycle.start_backfill(
                        EmbeddingSpec(
                            args.model or settings.embedding_model,
                            settings.embedding_dim if args.dim is None else args.dim,
                            args.preprocess_version,
                            args.provider,
                        )
                    )
                    logger.info("向量集合 {} 开始回填", target)
                count = await lifecycle.backfill(target, versions)
                if not args.no_switch:
                    await lifecycle.switch_active_set(target)
                output(
                    {
                        "embedding_set_id": target,
                        "chunks_backfilled": count,
                        "switched": not args.no_switch,
                    }
                )
            case "switch-embedding-set":
                await lifecycle.switch_active_set(args.set_id)
                output({"embedding_set_id": args.set_id, "status": "active"})
            case "abort-backfill":
                await lifecycle.abort_backfill(args.set_id)
                output({"embedding_set_id": args.set_id, "status": "retired"})


def main() -> None:
    args = argument_parser().parse_args()
    if args.command == "eval":
        raise SystemExit(execute_eval(args))
    try:
        # psycopg 异步连接在 Windows 也需要 selector。
        asyncio.run(run(args, Settings()), loop_factory=asyncio.SelectorEventLoop)
    except ValidationError as exc:
        errors = "；".join(
            ".".join(map(str, error["loc"])) + " " + error["msg"]
            for error in exc.errors(include_input=False)
        )
        logger.error("配置或参数错误（{}）", errors)
        raise SystemExit(2) from None
    except KnowledgeError as exc:
        logger.error("{}", str(exc))
        raise SystemExit(1) from None
    except DatabaseError as exc:
        logger.error("知识库数据库操作失败（{}）", type(exc).__name__)
        raise SystemExit(1) from None
