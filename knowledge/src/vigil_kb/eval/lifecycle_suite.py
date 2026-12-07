"""验证版本切换、删除和换模型并发，要求管理面提供实测观测。"""

import asyncio
import re
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

from .common import LIFECYCLE_ENV, Object, require
from .management import Manager
from .mcp_client import Checks, Clients
from .scenarios import Document

INDEX_SQL = re.compile(r"^\s*CREATE\s+(?:UNIQUE\s+)?INDEX\s+CONCURRENTLY\b", re.I)


async def verify_version_lifecycle(
    clients: Clients,
    manager: Manager,
    checks: Checks,
    fixtures: Path,
    run_id: str,
) -> None:
    identity = f"eval-{run_id}-versions"
    old = Document(
        fixtures / "lifecycle-v1.md", "评测橙灯版本一", identity, LIFECYCLE_ENV, identity
    )
    new = replace(old, path=fixtures / "lifecycle-v2.md", marker="评测橙灯版本二")
    async with clients.connect("lifecycle") as client:
        first = await old.ingest(manager, publish=True)
        old_hit = await old.visible(client, checks, "version/before", first)
        second = await new.ingest(manager, publish=True)
        require(
            first["version_id"] != second["version_id"],
            "再次发布未生成独立版本",
        )
        new_hit = await new.visible(client, checks, "version/after", second)
        hits, _ = await checks.search(client, "version/old-query", old.marker, service=old.service)
        require(
            all(
                hit["document_id"] == identity
                and hit["version_id"] == second["version_id"]
                and hit["environment"] == LIFECYCLE_ENV
                and old.marker not in hit["content"]
                for hit in hits
            ),
            "原版本查询仍召回旧版本或旧正文",
        )
        await checks.read_all(client, "version/old-query", hits)
        await checks.unreachable(client, "version/old", old_hit["chunk_id"], "stale_version")
        await manager.call("delete", document_id=identity, environment=LIFECYCLE_ENV)
        await new.hidden(client, checks, "version/deleted", new_hit["chunk_id"], "deleted")


async def observe_backfill(
    manager: Manager,
    checks: Checks,
    case: str,
    rebuild_id: str,
    active_id: str,
    target_id: str,
) -> None:
    observation = await manager.call("rebuild_state", rebuild_id=rebuild_id)
    require(
        observation.get("state") == "backfilling"
        and observation.get("active_set_id") == active_id
        and observation.get("target_set_id") == target_id
        and observation.get("barrier") == "held",
        "并发发布前后必须实测旧集合仍活跃，目标集合的回填阶段仍被锁定",
    )
    checks.artifacts.record(
        case=case,
        rebuild_id=rebuild_id,
        **{key: observation[key] for key in ("state", "active_set_id", "target_set_id", "barrier")},
    )


async def verify_trace(manager: Manager, probe: str, expected: Object) -> Object:
    trace = await manager.call("search_trace", probe=probe)
    require(
        trace.get("probe") == probe
        and trace.get("pinned_set_id") == expected["id"]
        and trace.get("embedding_set_id") == expected["id"]
        and trace.get("candidate_set_ids") == [expected["id"]]
        and trace.get("query_dimensions") == expected["dimensions"]
        and trace.get("candidate_dimensions") == [expected["dimensions"]],
        "请求级观测显示向量集合或维度混用，或缺少所需观测",
    )
    return {
        key: trace[key]
        for key in (
            "probe",
            "pinned_set_id",
            "embedding_set_id",
            "candidate_set_ids",
            "query_dimensions",
            "candidate_dimensions",
        )
    }


async def verify_cutover(
    clients: Clients,
    manager: Manager,
    checks: Checks,
    document: Document,
    receipt: Object,
    rebuild_id: str,
    old: Object,
    new: Object,
) -> None:
    old_probe, new_probe = uuid4().hex, uuid4().hex
    async with (
        clients.connect("lifecycle", probe=old_probe) as old_client,
        clients.connect("lifecycle", probe=new_probe) as new_client,
    ):
        await manager.call("arm_search_gate", probe=old_probe, followup_probe=new_probe)
        async with asyncio.TaskGroup() as tasks:
            crossing = tasks.create_task(
                document.visible(old_client, checks, "rebuild/crossing", receipt)
            )
            try:
                pinned = await manager.call("await_search_gate", probe=old_probe)
                require(
                    pinned.get("probe") == old_probe
                    and pinned.get("pinned_set_id") == old["id"]
                    and pinned.get("state") == "held"
                    and not crossing.done(),
                    "切换前没有真实 MCP 查询停在旧集合的固定点",
                )
                checks.artifacts.record(
                    case="rebuild/search-held",
                    probe=pinned["probe"],
                    pinned_set_id=pinned["pinned_set_id"],
                    state=pinned["state"],
                )
                await manager.call("switch", rebuild_id=rebuild_id, target_set_id=new["id"])
                active = (await manager.preflight())["active_set"]
                require(all(active[key] == new[key] for key in new), "活跃集合未切换到新模型")
                await document.visible(new_client, checks, "rebuild/after", receipt)
                new_trace = await verify_trace(manager, new_probe, new)
                require(not crossing.done(), "旧集合查询提前完成，无法证明与切换重叠")
            finally:
                await manager.call("release_search_gate", probe=old_probe)
    old_trace = await verify_trace(manager, old_probe, old)
    checks.artifacts.record(case="rebuild/cutover", old_trace=old_trace, new_trace=new_trace)


async def verify_rebuild(
    clients: Clients,
    manager: Manager,
    checks: Checks,
    document: Document,
    model: str,
) -> None:
    old = (await manager.preflight())["active_set"]
    started = await manager.call("begin_rebuild", model=model)
    rebuild_id = started.get("rebuild_id")
    target = started.get("target_set")
    require(
        isinstance(rebuild_id, str)
        and rebuild_id
        and isinstance(target, dict)
        and isinstance(target.get("id"), str)
        and target["id"]
        and target["id"] != old["id"]
        and target.get("model") == model
        and type(target.get("dimensions")) is int
        and target["dimensions"] > 0
        and target["dimensions"] != old["dimensions"],
        "换模型须取得真实回填任务和不同维度的新集合",
    )
    await observe_backfill(
        manager, checks, "rebuild/before-publish", rebuild_id, old["id"], target["id"]
    )
    receipt = await document.ingest(manager, publish=True)
    await observe_backfill(
        manager, checks, "rebuild/after-publish", rebuild_id, old["id"], target["id"]
    )
    async with clients.connect("lifecycle") as client:
        await document.visible(client, checks, "rebuild/during", receipt)
    completed = await manager.call("finish_backfill", rebuild_id=rebuild_id)
    versions = completed.get("covered_published_versions")
    require(
        completed.get("missing_published_versions") == []
        and isinstance(versions, list)
        and receipt["version_id"] in versions,
        "新集合回填缺少期间发布的版本，或缺少数据库覆盖证据",
    )
    checks.artifacts.record(
        case="rebuild/coverage",
        target_set_id=target["id"],
        published_during_backfill=receipt["version_id"],
        covered_published_versions=versions,
        missing_published_versions=completed["missing_published_versions"],
    )
    # inspect 只要求 id、dimensions。其余适配器字段不影响活跃集合比较。
    target = {key: target[key] for key in ("id", "dimensions")}
    old = {key: old[key] for key in ("id", "dimensions")}
    await verify_cutover(clients, manager, checks, document, receipt, rebuild_id, old, target)


async def lifecycle(
    clients: Clients,
    manager: Manager,
    checks: Checks,
    fixtures: Path,
    model: str,
) -> Object:
    await manager.preflight()
    for filename in ("lifecycle-v1.md", "lifecycle-v2.md", "lifecycle-during.md"):
        require((fixtures / filename).is_file(), "缺少生命周期合成夹具")
    capabilities = (await manager.call("lifecycle_capabilities")).get("operations")
    require(
        isinstance(capabilities, list)
        and all(
            name in capabilities
            for name in (
                "begin_rebuild",
                "rebuild_state",
                "finish_backfill",
                "arm_search_gate",
                "await_search_gate",
                "release_search_gate",
                "switch",
                "search_trace",
                "build_indexes",
            )
        ),
        "生命周期适配器缺少回填控制、请求观测或并发索引实测入口",
    )
    run_id = uuid4().hex[:12]
    await verify_version_lifecycle(clients, manager, checks, fixtures, run_id)
    identity = f"eval-{run_id}-rebuild"
    document = Document(
        fixtures / "lifecycle-during.md",
        "评测黄灯并发发布",
        identity,
        LIFECYCLE_ENV,
        identity,
    )
    await verify_rebuild(clients, manager, checks, document, model)
    result = await manager.call("build_indexes")
    indexes = result.get("indexes")
    require(
        isinstance(indexes, list)
        and indexes
        and all(
            isinstance(index, dict)
            and isinstance(index.get("sql"), str)
            and INDEX_SQL.search(index["sql"])
            and index.get("ready") is True
            and index.get("valid") is True
            for index in indexes
        ),
        "缺少实际 CREATE INDEX CONCURRENTLY 或索引有效性证据",
    )
    for index in indexes:
        checks.artifacts.record(case="indexes/concurrent", sql=index["sql"], ready=True, valid=True)
    return {
        "passed": True,
        "stale_version_rejected": True,
        "deleted_version_rejected": True,
        "publish_during_backfill_verified": True,
        "cutover_searches_verified": 2,
        "concurrent_indexes_verified": len(indexes),
        "citations": checks.citations(),
    }
