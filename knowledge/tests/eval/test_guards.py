import asyncio
import json
import sys

import pytest

from vigil_kb.cli import argument_parser
from vigil_kb.eval.cli import main
from vigil_kb.eval.common import Artifacts, EvaluationError, validate_endpoint
from vigil_kb.eval.management import Management, database_url
from vigil_kb.eval.mcp_client import Checks, validate_chunk, validate_search
from vigil_kb.eval.observation import Gate


def test_project_cli_uses_built_in_manager_without_extra_arguments():
    args = argument_parser().parse_args(["eval", "run", "--token-config", "tokens.json"])
    assert args.command == "eval"
    assert args.eval_mode == "run"
    assert args.manager is None
    assert args.mcp_url == "http://127.0.0.1:18095/mcp"


async def test_expired_gate_no_longer_reports_a_held_request():
    gate = Gate()
    with pytest.raises(TimeoutError):
        await gate.hold(0)
    assert gate.entered.is_set()
    assert not gate.held


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8095/mcp",
        "http://192.0.2.4:18095/mcp",
        "http://127.0.0.1:18095/mcp?token=test",
    ],
)
def test_lifecycle_cannot_target_other_http_endpoints(url):
    with pytest.raises(EvaluationError, match="18095"):
        validate_endpoint(url)


@pytest.mark.parametrize(
    "dsn",
    [
        "postgresql://localhost/vigil",
        "postgresql://localhost/vigil_kb_eval?dbname=vigil",
        "postgresql://localhost/vigil_kb_eval/other",
    ],
)
def test_lifecycle_cannot_target_other_databases(dsn):
    with pytest.raises(EvaluationError, match="vigil_kb_eval"):
        database_url(dsn)


def test_cli_fails_for_absent_independent_database(monkeypatch, capsys):
    monkeypatch.delenv("VIGIL_KB_EVAL_DATABASE_URL", raising=False)
    result = main(["run", "--token-config", "unused.json", "--manager", sys.executable])
    assert result == 1
    assert "VIGIL_KB_EVAL_DATABASE_URL" in capsys.readouterr().err


def test_manager_must_prove_scope_even_when_process_exits_zero():
    command = [sys.executable, "-c", "print('{}')"]
    manager = Management(
        command, "postgresql://localhost/vigil_kb_eval", "http://127.0.0.1:18095/mcp", 10
    )
    with pytest.raises(EvaluationError, match="无有效回执"):
        asyncio.run(manager.preflight())


def test_manager_protocol_preserves_argv_and_pins_database_environment(monkeypatch):
    script = """
import json, os, sys
request = json.load(sys.stdin)
assert sys.argv[1] == 'value with spaces'
assert request['action'] == 'inspect'
assert request['database'] == 'vigil_kb_eval'
assert os.environ['KB_DATABASE_URL'] == os.environ['VIGIL_KB_EVAL_DATABASE_URL']
assert os.environ['KB_DATABASE_URL'].endswith('/vigil_kb_eval')
print(json.dumps({
    'status': 'ok', 'database': request['database'], 'endpoint': request['endpoint'],
    'mcp_database': 'vigil_kb_eval', 'active_set': {'id': 'test-set', 'dimensions': 8},
}))
"""
    monkeypatch.setenv("KB_DATABASE_URL", "postgresql://localhost/vigil")
    manager = Management(
        [sys.executable, "-c", script, "value with spaces"],
        "postgresql://localhost/vigil_kb_eval",
        "http://127.0.0.1:18095/mcp",
        10,
    )
    assert asyncio.run(manager.preflight())["active_set"]["dimensions"] == 8


def test_success_status_cannot_hide_empty_results_or_provenance_errors(hit_factory):
    with pytest.raises(EvaluationError, match="检索状态"):
        validate_search({"status": "ok", "hits": []}, 5)
    with pytest.raises(EvaluationError, match="命中字段"):
        validate_search({"status": "ok", "hits": [hit_factory(evidence_eligible=True)]}, 5)
    with pytest.raises(EvaluationError, match="拒绝码"):
        validate_chunk({"status": "denied", "code": "internal_error", "chunk": None})


def test_citation_verifies_content_and_only_counts_matching_requested_case(tmp_path, hit_factory):
    token = "fixture-only-sensitive-token"
    original = hit_factory(content=f"评测原文 {token}")
    current = original.copy()

    class Fake:
        async def search(self, *_args, **_kwargs):
            return {"status": "ok", "hits": [original]}

        async def chunk(self, _):
            return {"status": "ok", "chunk": current}

    async def exercise(checks):
        await checks.search(Fake(), "q12", "query")
        await checks.read(Fake(), "different_case", original)
        with pytest.raises(EvaluationError, match="未完成回查"):
            checks.citations()
        current["content"] = "改动"
        with pytest.raises(EvaluationError, match="不一致"):
            await checks.read(Fake(), "q12", original)
        current.update(original, score=0, retrieved_at="2026-12-06T10:00:01Z")
        await checks.read(Fake(), "q12", original)
        assert checks.citations() == {"returned": 1, "verified": 1, "rate": 1}

    path = tmp_path / "calls.jsonl"
    with Artifacts("run", path, [token]) as artifacts:
        asyncio.run(exercise(Checks(artifacts)))
    contents = path.read_text(encoding="utf-8")
    assert token not in contents
    assert "[REDACTED]" in json.loads(contents.splitlines()[0])["result"]["hits"][0]["content"]
