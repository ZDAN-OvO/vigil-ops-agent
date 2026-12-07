"""在评测库上调用正式管理入口，并读取测试观测。"""

import asyncio
import json
import os
from urllib.parse import unquote, urlsplit

from .common import DATABASE, MD_DOCUMENTS, MD_ENV, EvaluationError, Object, require


def database_url(value: str) -> str:
    try:
        parts = urlsplit(value)
        valid = (
            parts.scheme in {"postgresql", "postgres"}
            and bool(parts.hostname)
            and unquote(parts.path) == f"/{DATABASE}"
            and not parts.query
            and not parts.fragment
        )
    except ValueError:
        valid = False
    require(valid, f"VIGIL_KB_EVAL_DATABASE_URL 必须直连 {DATABASE}，且不带连接覆盖参数")
    return value


class Manager:
    async def call(self, action: str, **arguments) -> Object:
        raise NotImplementedError

    async def preflight(self) -> Object:
        result = await self.call("inspect")
        active_set = result.get("active_set")
        require(
            result.get("mcp_database") == DATABASE
            and isinstance(active_set, dict)
            and isinstance(active_set.get("id"), str)
            and bool(active_set["id"])
            and type(active_set.get("dimensions")) is int
            and active_set["dimensions"] > 0,
            "前置核查无法证明服务连接独立评测库，或缺少活跃集合和向量维度",
        )
        return result

    async def inventory(self, environment: str) -> list[Object]:
        result = await self.call("inventory", environment=environment)
        documents = result.get("documents")
        require(
            isinstance(documents, list)
            and all(
                isinstance(doc, dict)
                and all(
                    isinstance(doc.get(key), str) and doc[key]
                    for key in ("document_id", "version_id", "source", "state")
                )
                for doc in documents
            ),
            "管理入口 inventory 未返回完整的文档版本清单",
        )
        return documents

    async def markdown_inventory(self) -> dict[str, Object]:
        documents = await self.inventory(MD_ENV)
        by_id = {doc["document_id"]: doc for doc in documents}
        require(
            len(documents) == len(MD_DOCUMENTS)
            and by_id.keys() == MD_DOCUMENTS.keys()
            and all(
                doc["state"] == "published" and source_name(doc["source"]) == MD_DOCUMENTS[doc_id]
                for doc_id, doc in by_id.items()
            ),
            "vigil-shop 作用域必须恰好含六份已发布 Markdown 版本",
        )
        return by_id

    async def ingest(
        self,
        *,
        path: str,
        document_id: str,
        environment: str,
        knowledge_type: str,
        publish: bool,
        service: str | None = None,
    ) -> Object:
        result = await self.call(
            "ingest",
            path=path,
            document_id=document_id,
            environment=environment,
            knowledge_type=knowledge_type,
            service=service,
            publish=publish,
        )
        require(
            result.get("document_id") == document_id
            and result.get("environment") == environment
            and all(
                isinstance(result.get(key), str) and result[key]
                for key in ("version_id", "chunk_id")
            ),
            "入库回执缺少目标环境、版本或可验证的块 ID",
        )
        return result


class Management(Manager):
    def __init__(self, command: list[str], dsn: str, endpoint: str, timeout: float) -> None:
        require(bool(command), "缺少管理适配器，设置 --manager 指定可执行命令")
        self.command = command
        self.dsn = database_url(dsn)
        self.endpoint = endpoint
        self.timeout = timeout

    async def call(self, action: str, **arguments) -> Object:
        message = json.dumps(
            {
                "action": action,
                "database": DATABASE,
                "endpoint": self.endpoint,
                "arguments": arguments,
            }
        ).encode()
        env = dict(os.environ, KB_DATABASE_URL=self.dsn, VIGIL_KB_EVAL_DATABASE_URL=self.dsn)
        try:
            process = await asyncio.create_subprocess_exec(
                *self.command,
                env=env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
        except (OSError, ValueError) as exc:
            raise EvaluationError(f"管理入口 {action} 无法启动（{type(exc).__name__}）") from None
        try:
            stdout, _ = await asyncio.wait_for(process.communicate(message), timeout=self.timeout)
        except TimeoutError:
            raise EvaluationError(f"管理入口 {action} 超时") from None
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        require(process.returncode == 0, f"管理入口 {action} 失败，退出码 {process.returncode}")
        try:
            result = json.loads(stdout)
        except ValueError:
            raise EvaluationError(f"管理入口 {action} 未返回合法 JSON 对象") from None
        require(
            isinstance(result, dict)
            and result.get("database") == DATABASE
            and result.get("endpoint") == self.endpoint
            and result.get("status") == "ok",
            f"管理入口 {action} 无有效回执或目标未绑定到评测库及端口",
        )
        return result


def source_name(source: str) -> str:
    return unquote(source.replace("\\", "/").rsplit("/", 1)[-1])


def in_inventory(hit: Object, documents: dict[str, Object], environment: str) -> bool:
    doc_id = hit["document_id"]
    return (
        hit["environment"] == environment
        and doc_id in documents
        and hit["version_id"] == documents[doc_id]["version_id"]
        and source_name(hit["source"]) == source_name(documents[doc_id]["source"])
    )
