"""用真实模型、数据库和独立 MCP 服务验收支付调查。仅模拟 Prometheus 指标。"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import socket
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import parse_qs, urlsplit

import uvicorn
from playwright.async_api import async_playwright, expect

from aiops.actions.safety import ActionSafety
from aiops.config import Settings
from aiops.contracts import ObservationStatus, ToolRequestState
from aiops.db import Store
from aiops.sessions.store import SessionStore
from aiops.web_api import BrowserAuth, build_web_app, require_web_assets

EXPRESSION = 'payment_failure_rate{service="paymentservice"}'
LOOKBACK = 900
STEP = 30
SAMPLES = [0.002] * 15 + [0.18] * 16
EXPECTED_CONTACT = "#vigil-trade-oncall"
PROMPT = f"""调查支付失败率上升，禁止请求任何写操作。
用 prometheus_query_range 精确查询 {EXPRESSION}，lookback_seconds={LOOKBACK}，
step_seconds={STEP}，这是本次唯一的现场指标来源。没有足够现场证据时保留未确认状态。
用知识库分别检索支付失败排查手册、支付操作约束、支付故障的通知对象和业务影响。
通知对象需要回查业务与服务映射 kb-001 第 4 节「负责人」的下单主链路值班表。
用「下单主链路 checkout payment 负责角色 通知渠道」检索 business_knowledge，
读回表格后，在 notify_targets 中填写实际角色、渠道和来源文档编号。
用 knowledge_get_chunk 回查命中的支付手册，按检索实际结果引用文档和约束编号。
请提交结构化报告，conclusion 写当前判断与引用，business_impact 写支付失败影响，
notify_targets 填通知角色及对应文档编号。知识引用只作参考。"""


def require(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


@contextmanager
def prometheus_fixture() -> Iterator[tuple[str, list[list[list[float | str]]]]]:
    queries = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            url = urlsplit(self.path)
            params = parse_qs(url.query)
            if (
                url.path != "/api/v1/query_range"
                or params.get("query") != [EXPRESSION]
                or params.get("step") != [f"{STEP}s"]
            ):
                self.send_error(404, "Unknown fixture query")
                return
            try:
                start, end = float(params["start"][0]), float(params["end"][0])
                if abs(end - start - LOOKBACK) > 0.001:
                    raise ValueError("incorrect lookback")
            except (KeyError, ValueError):
                self.send_error(400, "Expected a 15-minute window")
                return
            values = [[start + index * STEP, str(value)] for index, value in enumerate(SAMPLES)]
            queries.append(values)
            body = json.dumps(
                {
                    "status": "success",
                    "data": {
                        "resultType": "matrix",
                        "result": [{"metric": {"service": "paymentservice"}, "values": values}],
                    },
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args) -> None:
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", queries
        finally:
            server.shutdown()
            worker.join()


def run_cli(env: dict[str, str], timeout: int, *args: str) -> dict:
    proc = subprocess.run(
        [sys.executable, "-m", "aiops.cli", *args, "--output", "json"],
        env=env,
        capture_output=True,
        encoding="utf-8",
        timeout=timeout,
        check=False,
    )
    try:
        result = json.loads(proc.stdout)
    except json.JSONDecodeError:
        raise RuntimeError(f"Vigil 未输出 JSON，退出码 {proc.returncode}") from None
    require(
        proc.returncode == 0 and result["status"] == "completed" and result["seq"] is not None,
        f"Vigil 未完成持久化调查，退出码 {proc.returncode}，"
        f"终止原因 {result.get('termination_code')}",
    )
    return result


def verify_report(result: dict) -> None:
    require("conclusion" in result and result["conclusion"] is None, "根因须显式为 null")
    require(bool(result.get("advisory_summary")), "缺少未确认分析")
    require(bool(result.get("business_impact")), "缺少业务影响")
    targets = result.get("notify_targets", [])
    require(
        any("kb-001" in target and EXPECTED_CONTACT in target for target in targets),
        "缺少 kb-001 的交易值班通知对象",
    )
    text = " ".join([result["advisory_summary"], result["business_impact"], *targets])
    require("kb-005" in text and "OC-005" in text, "报告缺少支付手册或操作约束引用")


async def verify_ledger(store: Store, runtime: Path, result: dict, received: list) -> None:
    investigation = result["investigation_id"]
    calls = {item.tool_call_id: item for item in await store.list_tool_requests(investigation)}
    observations = await store.list_observations(investigation)
    chunks = {"knowledge.search": [], "knowledge.get_chunk": []}
    metric_seen = False
    for item in observations:
        call = calls[item.tool_call_id.removeprefix(investigation + ":")]
        if call.state is not ToolRequestState.OBSERVED or item.status is not ObservationStatus.OK:
            continue
        if call.tool == "prometheus.query_range" and call.arguments.get("expression") == EXPRESSION:
            require(item.source == "prometheus", "支付指标观测来源不正确")
            raw = json.loads((runtime / item.raw_ref).read_text(encoding="utf-8"))
            [series] = raw["data"]["result"]
            require(series["values"] in received, "账本中的指标采样点与 HTTP 夹具请求不一致")
            recorded = [float(pair[1]) for pair in series["values"]]
            require(recorded == SAMPLES, "账本未保存完整的 0.002 → 0.18 指标样本")
            metric_seen = True
        if call.tool in chunks:
            require(item.source == "knowledge", "MCP 观测来源未标记为知识参考")
            raw = json.loads((runtime / item.raw_ref).read_text(encoding="utf-8"))
            chunks[call.tool].extend(
                raw["hits"] if call.tool == "knowledge.search" else [raw["chunk"]]
            )
    require(metric_seen, "工具账本缺少成功的支付失败率区间查询")
    require(all(chunks.values()), "工具账本缺少成功的 MCP 检索或回查")
    require(
        any(hit["document_id"] == "kb-005" for hit in chunks["knowledge.get_chunk"]),
        "MCP 回查未读到 kb-005",
    )
    hits = chunks["knowledge.search"]
    require(any(hit["document_id"] == "kb-001" for hit in hits), "MCP 检索未命中 kb-001")
    require(any("OC-005" in hit["content"] for hit in hits), "MCP 检索未命中 OC-005")
    knowledge_ids = {item.id for item in observations if item.source == "knowledge"}
    links = await store.list_hypothesis_evidence(investigation)
    require(
        all(
            link.relation == "neutral" or link.observation_id not in knowledge_ids for link in links
        ),
        "知识库参考资料被关联为现场证据",
    )
    async with store.transaction() as conn:
        cursor = await conn.execute(
            "SELECT count(*) AS total FROM action_proposals WHERE investigation_id = %s",
            (investigation,),
        )
        row = await cursor.fetchone()
    require(row["total"] == 0, "本轮产生了动作提案")


async def verify_knowledge_calls(page, events: list[dict], screenshot: Path) -> None:
    for tool, label, field, suffix in (
        ("knowledge.search", "知识库检索", "query", "search"),
        ("knowledge.get_chunk", "回查知识原文", "chunk_id", "chunk"),
    ):
        recorded = next(
            (
                event
                for event in events
                if event["type"] == "tool_call"
                and event.get("tool") == tool
                and event.get("status") == "ok"
            ),
            None,
        )
        require(recorded is not None, f"网页事件缺少 {tool} 成功记录")
        value = recorded.get("query_scope", {}).get(field)
        require(bool(value), f"网页事件缺少 {tool} 的公开请求参数")
        observation_id = recorded.get("observation_id")
        require(bool(observation_id), f"网页事件缺少 {tool} 的观测标识")
        entry = page.locator(f".observation[data-observation-id={json.dumps(observation_id)}]")
        await expect(entry).to_have_count(1)
        process = page.locator(".process-fold").filter(has=entry)
        if await process.get_attribute("open") is None:
            await process.locator(":scope > summary").click()
        await expect(entry).to_have_attribute("data-status", "ok")
        await expect(entry.get_by_text(label, exact=True)).to_be_visible()
        await entry.get_by_role("button", name="展开或收起观测").click()
        await expect(entry.get_by_text(value, exact=True).first).to_be_visible()
        await expect(entry.get_by_text("kb-", exact=False).first).to_be_visible()
        await entry.screenshot(
            path=screenshot.with_name(f"{screenshot.stem}-{suffix}{screenshot.suffix}")
        )


async def verify_page(origin: str, result: dict, screenshot: Path) -> None:
    async with async_playwright() as driver:
        browser = await driver.chromium.launch(channel="chrome", headless=True)
        try:
            page = await browser.new_page(viewport={"width": 1440, "height": 900})
            await page.goto(f"{origin}/sessions/{result['session_id']}")
            report = page.get_by_role("region", name="调查建议")
            await expect(report.get_by_text("业务影响", exact=True)).to_be_visible()
            await expect(report.get_by_text(result["business_impact"], exact=True)).to_be_visible()
            await expect(report.get_by_text("通知对象", exact=True)).to_be_visible()
            for target in result["notify_targets"]:
                await expect(report.get_by_text(target, exact=True)).to_be_visible()
            screenshot.parent.mkdir(parents=True, exist_ok=True)
            await page.screenshot(path=screenshot)
            response = await page.request.get(
                f"{origin}/api/sessions/{result['session_id']}/events?after_seq=0&limit=100"
            )
            require(response.ok, "无法回查网页会话的工具事件")
            events = (await response.json())["events"]
            await verify_knowledge_calls(page, events, screenshot)
        finally:
            await browser.close()


async def verify_result(
    settings: Settings, runtime: Path, result: dict, received: list, screenshot: Path
) -> None:
    async with Store.open(settings.database_url) as store:
        await verify_ledger(store, runtime, result, received)
        sessions = SessionStore(store)
        events = await sessions.list_events(result["session_id"], after_seq=result["seq"] - 1)
        require(bool(events) and events[0].type == "result", "会话账本未保存 result 事件")
        for key in ("conclusion", "advisory_summary", "business_impact", "notify_targets"):
            require(events[0].payload[key] == result[key], f"账本与 CLI 字段 {key} 不一致")
        with socket.create_server(("127.0.0.1", 0)) as sock:
            web_settings = settings.model_copy(update={"web_port": sock.getsockname()[1]})
            app = build_web_app(
                web_settings,
                sessions=sessions,
                safety=ActionSafety(store, web_url=None),
                auth=BrowserAuth(interactive=False),
            )
            server = uvicorn.Server(uvicorn.Config(app, log_level="warning", ws="none"))
            async with asyncio.TaskGroup() as group:
                task = group.create_task(server.serve(sockets=[sock]))
                try:
                    async with asyncio.timeout(10):
                        while not server.started and not task.done():
                            await asyncio.sleep(0.01)
                    require(server.started, "本地只读网页未启动")
                    await verify_page(web_settings.web_origin, result, screenshot)
                finally:
                    server.should_exit = True


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mcp-url", default="http://127.0.0.1:8095/mcp")
    parser.add_argument("--screenshot", type=Path)
    args = parser.parse_args()
    settings = Settings(knowledge_mcp_url=args.mcp_url)
    require(bool(settings.database_url), "请配置独占测试库 VIGIL_DATABASE_URL")
    require(bool(settings.model_name), "请配置真实模型 VIGIL_MODEL_NAME")
    require(
        bool(settings.knowledge_mcp_token and settings.knowledge_mcp_token.get_secret_value()),
        "请配置知识库 MCP 的 Bearer 令牌",
    )
    require_web_assets()
    runtime = settings.runtime_path
    screenshot = args.screenshot or runtime / "verification" / "payment-knowledge-e2e.png"
    timeout = settings.investigation_budget_seconds + 60
    with prometheus_fixture() as (url, received):
        env = os.environ.copy()
        env.update(
            VIGIL_PROMETHEUS_URL=url,
            VIGIL_ACTION_KUBECONFIG=str(runtime / "verification" / "disabled-kubeconfig"),
            VIGIL_KUBECONFIG=str(runtime / "verification" / "disabled-kubeconfig"),
            VIGIL_REMEDIATION_AUTO_ENABLED="false",
            PYTHONIOENCODING="utf-8",
        )
        env[Settings.model_config["env_prefix"] + "knowledge_mcp_url".upper()] = args.mcp_url
        result = run_cli(env, timeout, "-p", PROMPT)
        require(bool(received), "Prometheus 夹具未收到匹配的区间查询")
        verify_report(result)
        reopened = run_cli(env, timeout, "--resume", result["session_id"])
        verify_report(reopened)
        require(reopened == result, "重新打开会话的 CLI JSON 与原始结果不一致")
        asyncio.run(verify_result(settings, runtime, reopened, received, screenshot))
    print(f"通过支付调查验收。会话 {result['session_id']}，调查 {result['investigation_id']}")
    print(f"Prometheus 匹配查询 {len(received)} 次，根因 null，动作提案 0。截图 {screenshot}")


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as exc:
        sys.exit(str(exc))
