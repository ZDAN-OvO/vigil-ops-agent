"""重复采样候选分数，求三轮阈值区间的交集。"""

from pathlib import Path

from .common import Object, finite, require
from .management import Manager
from .mcp_client import Checks, Clients
from .runner import Question, collect, load_questions


def bounds(
    rows: list[tuple[Question, list[Object], float]],
    policy: str,
) -> Object:
    positives = []
    negatives = []
    intro_scores = []
    for question, hits, _ in rows:
        require(bool(hits), f"{question.id} 候选被截断或为空，无法校准")
        require(
            all(
                first["score"] >= second["score"]
                for first, second in zip(hits, hits[1:], strict=False)
            ),
            f"{question.id} 候选未按重排得分降序返回",
        )
        top = hits[:5]
        if question.expected:
            scores = [hit["score"] for hit in top if question.document_hit([hit])]
            if scores:
                positives.append(top[0]["score"] if policy == "top_score_gte" else max(scores))
            if question.id == "q12":
                intro_scores = [hit["score"] for hit in top if question.intro_hit([hit])]
                if intro_scores and policy == "top_score_gte":
                    intro_scores = [top[0]["score"]]
        else:
            negatives.append(top[0]["score"])
    upper = (
        min(sorted(positives, reverse=True)[10], max(intro_scores))
        if (len(positives) >= 11 and intro_scores)
        else None
    )
    return {"lower_exclusive": max(negatives), "upper_inclusive": upper}


async def calibrate(clients: Clients, manager: Manager, checks: Checks, corpus: Path) -> Object:
    questions = load_questions(corpus)
    initial = await manager.preflight()
    require(
        initial.get("threshold_policy") in ("per_hit_gte", "top_score_gte")
        and finite(initial.get("search_threshold"))
        and finite(initial.get("reranker_score_floor"))
        and initial["search_threshold"] <= initial["reranker_score_floor"],
        "校准需要已知的 >= 拒答策略，且现阈值不高于模型分数下界",
    )
    documents = await manager.markdown_inventory()
    intervals = []
    async with clients.connect("md") as client:
        for round_number in range(1, 4):
            rows = await collect(client, checks, questions, documents, round_number=round_number)
            require(
                all(
                    hit["score"] >= initial["reranker_score_floor"]
                    for _, hits, _ in rows
                    for hit in hits
                ),
                "候选分数低于报告的模型分数下界",
            )
            intervals.append(bounds(rows, initial["threshold_policy"]))
    final = await manager.preflight()
    require(
        await manager.markdown_inventory() == documents
        and all(
            final.get(key) == initial.get(key)
            for key in (
                "active_set",
                "threshold_policy",
                "search_threshold",
                "reranker_score_floor",
            )
        ),
        "校准运行期间语料、模型或阈值配置发生变化",
    )
    lower = max(interval["lower_exclusive"] for interval in intervals)
    uppers = [interval["upper_inclusive"] for interval in intervals]
    upper = min(uppers) if None not in uppers else None
    safe = upper is not None and lower < upper
    return {
        "passed": safe,
        "dataset": "synthetic_markdown",
        "rounds": intervals,
        "safe_interval": {"lower_exclusive": lower, "upper_inclusive": upper} if safe else None,
        "citations": checks.citations(),
    }
