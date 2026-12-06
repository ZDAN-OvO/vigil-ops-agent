"""纯 Markdown 评测与章节级地面真值。"""

from dataclasses import dataclass
from pathlib import Path
from statistics import median

from .common import MD_DOCUMENTS, MD_ENV, Object, fingerprint, read_object, require
from .management import Manager, in_inventory
from .mcp_client import MCP, Checks, Clients

# 原始 ground truth 只有文档和事实。在此冻结独立的章节映射，不按词命中代替章节。
SECTIONS: dict[str, dict[str, tuple[str, ...]]] = {
    "q01": {"kb-005": ("界定影响面",)},
    "q02": {"kb-003": ("排查步骤",), "kb-001": ("关键业务判定规则",)},
    "q03": {"kb-004": ("根因（人工确认）", "症状与证据"), "kb-001": ("关键业务判定规则",)},
    "q04": {"kb-002": ("OC-001",)},
    "q05": {"kb-002": ("OC-002",), "kb-003": ("注意事项", "排查步骤")},
    "q06": {"kb-004": ("根因（人工确认）", "错误处置尝试", "正确处置"), "kb-002": ("OC-003",)},
    "q07": {"kb-006": ("intro", "导言", "术语与同义词表"), "kb-003": ("注意事项",)},
    "q08": {"kb-001": ("负责人（虚构）",)},
    "q09": {"kb-001": ("关键业务判定规则", "业务与服务映射")},
    "q10": {"kb-001": ("SLO（演示值）",)},
    "q11": {"kb-006": ("intro", "导言", "术语与同义词表", "易混淆场景"), "kb-005": ("恢复判定",)},
    "q12": {"kb-006": ("intro", "导言", "术语与同义词表")},
}


@dataclass(frozen=True)
class Question:
    id: str
    query: str
    expected: tuple[str, ...]
    facts: tuple[str, ...]

    def document_hit(self, hits: list[Object]) -> bool:
        return any(hit["document_id"] in self.expected for hit in hits)

    def section_hit(self, hits: list[Object]) -> bool:
        return any(
            str(location).casefold() in hit["section_or_page"].casefold()
            for hit in hits
            for location in SECTIONS.get(self.id, {}).get(hit["document_id"], ())
        )

    def intro_hit(self, hits: list[Object]) -> bool:
        return any(
            self.section_hit([hit])
            and all(term in hit["content"].casefold() for term in ("canary", "小流量"))
            for hit in hits
        )


def load_questions(corpus: Path) -> list[Question]:
    rows = read_object(corpus / "ground-truth" / "eval-questions.json", "语料评测题").get(
        "questions"
    )
    require(isinstance(rows, list) and len(rows) == 16, "ground truth 必须恰好有 16 题")
    questions = []
    for number, row in enumerate(rows, start=1):
        case = f"q{number:02}"
        require(isinstance(row, dict) and row.get("id") == case, f"缺少或顺序错置 {case}")
        query, docs, facts = (row.get(key) for key in ("query", "expected_docs", "expected_facts"))
        require(isinstance(query, str) and 0 < len(query.strip()) <= 4000, f"{case} 缺少题目")
        require(
            isinstance(docs, list)
            and all(isinstance(doc, str) and doc in MD_DOCUMENTS for doc in docs)
            and isinstance(facts, list)
            and all(isinstance(fact, str) and fact for fact in facts)
            and bool(docs) == bool(facts) == (number <= 12),
            f"{case} 的标准文档或事实格式无效",
        )
        require(set(SECTIONS.get(case, {})) <= set(docs), f"{case} 的章节映射与标准文档不一致")
        questions.append(Question(case, query, tuple(docs), tuple(facts)))
    return questions


async def collect(
    client: MCP,
    checks: Checks,
    questions: list[Question],
    documents: dict[str, Object],
    *,
    round_number: int = 1,
) -> list[tuple[Question, list[Object], float]]:
    rows = []
    for question in questions:
        case = f"r{round_number}/{question.id}"
        hits, elapsed = await checks.search(client, case, question.query)
        require(
            all(in_inventory(hit, documents, MD_ENV) for hit in hits),
            f"{case} 检索命中未封存的 Markdown 版本或其他作用域",
        )
        await checks.read_all(client, case, hits)
        rows.append((question, hits, elapsed))
    return rows


def latency_metrics(latencies: list[float]) -> Object:
    # p95 用最近秩，16 题时取最大值。p50 用中位数。
    latencies = sorted(latencies)
    return {
        "p50": round(median(latencies), 2),
        "p95": round(latencies[(95 * len(latencies) + 99) // 100 - 1], 2),
    }


def summarize(rows: list[tuple[Question, list[Object], float]]) -> Object:
    per_question = {}
    for question, hits, elapsed in rows:
        texts = [
            "".join(hit["content"].casefold().split())
            for hit in hits
            if hit["document_id"] in question.expected
        ]
        per_question[question.id] = {
            "hit_at_1": question.document_hit(hits[:1]),
            "hit_at_5": question.document_hit(hits[:5]),
            "section_hit_at_5": question.section_hit(hits[:5]),
            "expected_facts_found": sum(
                any("".join(fact.casefold().split()) in text for text in texts)
                for fact in question.facts
            ),
            "no_answer_false_recall": not question.expected and bool(hits),
            "q12_intro_hit": question.id == "q12" and question.intro_hit(hits[:5]),
            "retrieved": len(hits),
            "search_ms": round(elapsed, 2),
        }
    answerable = sum(bool(question.expected) for question, _, _ in rows)
    latency = latency_metrics([elapsed for _, _, elapsed in rows])
    report = {
        "questions": len(rows),
        "answerable": answerable,
        "no_answer": len(rows) - answerable,
        "hit_at_1": sum(row["hit_at_1"] for row in per_question.values()),
        "hit_at_5": sum(row["hit_at_5"] for row in per_question.values()),
        "section_hit_at_5": sum(row["section_hit_at_5"] for row in per_question.values()),
        "no_answer_false_recall": sum(
            row["no_answer_false_recall"] for row in per_question.values()
        ),
        "q08_oncall_section_hit_at_5": per_question["q08"]["section_hit_at_5"],
        "q12_intro_hit_at_5": per_question["q12"]["q12_intro_hit"],
        "mcp_search_ms": latency,
        "historical_rerank_ms": {"p50": 419, "p95": 549},
        "per_question": per_question,
    }
    report["passed"] = (
        report["hit_at_5"] >= 11
        and report["no_answer_false_recall"] == 0
        and report["q12_intro_hit_at_5"]
    )
    report["hit_at_1_rate"] = report["hit_at_1"] / answerable
    report["hit_at_5_rate"] = report["hit_at_5"] / answerable
    report["section_hit_at_5_rate"] = report["section_hit_at_5"] / answerable
    report["no_answer_false_recall_rate"] = report["no_answer_false_recall"] / report["no_answer"]
    return report


async def run(clients: Clients, manager: Manager, checks: Checks, corpus: Path) -> Object:
    questions = load_questions(corpus)
    before = await manager.preflight()
    documents = await manager.markdown_inventory()
    async with clients.connect("md") as client:
        rows = await collect(client, checks, questions, documents)
    require(
        await manager.markdown_inventory() == documents
        and (await manager.preflight())["active_set"] == before["active_set"],
        "基线运行期间语料或活跃集合发生变化",
    )
    return {
        **summarize(rows),
        "citations": checks.citations(),
        "markdown_versions": {
            doc_id: fingerprint(doc["version_id"]) for doc_id, doc in documents.items()
        },
    }
