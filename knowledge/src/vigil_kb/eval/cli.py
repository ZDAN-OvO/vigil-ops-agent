"""评测命令行。独立使用，也可以由 vigil-kb 挂载。"""

import argparse
import asyncio
import json
import logging
import os
import sys
from pathlib import Path

from psycopg import Error as DatabaseError
from pydantic import ValidationError

from vigil_kb.models import EmbeddingSpec, KnowledgeError

from .adversarial import adversarial
from .calibrate import calibrate
from .common import (
    Artifacts,
    EvaluationError,
    Object,
    finite,
    load_tokens,
    require,
    validate_endpoint,
)
from .lifecycle_suite import lifecycle
from .management import Management, Manager, database_url
from .mcp_client import Checks, Clients
from .pdf_smoke import pdf_smoke
from .runner import run
from .runtime import local_runtime

TOKEN_SCOPES = {
    "prepare": {"md"},
    "run": {"md"},
    "calibrate": {"md"},
    "pdf-smoke": {"md", "pdf"},
    "adversarial": {"md", "wrong_role", "staging"},
    "lifecycle": {"lifecycle"},
}


def register_commands(parser: argparse.ArgumentParser) -> None:
    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument("--mcp-url", default="http://127.0.0.1:18095/mcp")
    shared.add_argument("--token-config", type=Path, required=True, help="仓库外的作用域令牌 JSON")
    shared.add_argument("--manager", help="可选外部管理命令，默认使用内置适配器与同进程 MCP")
    shared.add_argument("--manager-arg", action="append", default=[], help="适配器参数，可重复")
    shared.add_argument("--out", type=Path, help="仓库外新建的逐请求 JSONL 文件")
    shared.add_argument("--timeout", type=float, default=45, help="单次 HTTP 超时秒数")
    shared.add_argument("--management-timeout", type=float, default=300, help="单次管理超时秒数")

    sub = parser.add_subparsers(dest="eval_mode", required=True)
    prepare = sub.add_parser("prepare", parents=[shared], help="迁移并发布固定六份 Markdown")
    baseline = sub.add_parser("run", parents=[shared], help="封存纯 Markdown 16 题基线")
    calibrator = sub.add_parser("calibrate", parents=[shared], help="三轮求取阈值安全区间")
    for command in (prepare, baseline, calibrator):
        command.add_argument("--corpus", type=Path, help="合成语料根目录，默认 VIGIL_CORPUS_DIR")
    calibrator.add_argument("--reranker-score-floor", type=float, help="当前重排模型的已知分数下界")
    calibrator.add_argument("--runs", type=int, choices=[3], default=3)
    pdf = sub.add_parser("pdf-smoke", parents=[shared], help="验证两份 PDF 入库并回查原 Markdown")
    pdf.add_argument("--dir", type=Path, help="本机 synthetic 目录")
    acl = sub.add_parser("adversarial", parents=[shared], help="验证鉴权、作用域和审核状态")
    life = sub.add_parser("lifecycle", parents=[shared], help="验证版本、删除及换模型并发")
    life.add_argument("--model", required=True, help="目标模型，维度必须与当前模型不同")
    life.add_argument("--dim", type=int, help="目标模型维度，内置适配器必填")
    life.add_argument("--provider", default="default", help="目标向量模型提供方名称")
    life.add_argument("--preprocess-version", choices=("v1", "v2"), default="v2")
    for command in (acl, life):
        command.add_argument("--fixtures", type=Path, default=Path("tests/fixtures/eval"))


def corpus_location(explicit: Path | None) -> Path:
    if explicit is not None:
        return explicit
    configured = os.environ.get("VIGIL_CORPUS_DIR")
    require(configured, "缺少 --corpus 或 VIGIL_CORPUS_DIR")
    return Path(configured)


async def evaluate(
    args: argparse.Namespace, clients: Clients, manager: Manager, checks: Checks
) -> Object:
    mode = args.eval_mode
    if mode == "run":
        return await run(clients, manager, checks, corpus_location(args.corpus))
    if mode == "calibrate":
        return await calibrate(clients, manager, checks, corpus_location(args.corpus))
    if mode == "pdf-smoke":
        directory = args.dir if args.dir is not None else corpus_location(None) / "synthetic"
        return await pdf_smoke(clients, manager, checks, directory)
    if mode == "adversarial":
        return await adversarial(clients, manager, checks, args.fixtures)
    return await lifecycle(clients, manager, checks, args.fixtures, args.model)


async def run_mode(args: argparse.Namespace, dsn: str, tokens: dict[str, str]) -> Object:
    clients = Clients(args.mcp_url, tokens, args.timeout)
    if args.manager:
        require(args.eval_mode != "prepare", "prepare 使用内置适配器")
        manager = Management(
            [args.manager, *args.manager_arg], dsn, args.mcp_url, args.management_timeout
        )
        return await record_evaluation(args, clients, manager, tokens)

    target = None
    floor = None
    if args.eval_mode == "lifecycle":
        require(args.dim is not None and 1 <= args.dim <= 16000, "请用 --dim 指定目标模型维度")
        target = EmbeddingSpec(args.model, args.dim, args.preprocess_version, args.provider)
    if args.eval_mode == "calibrate":
        floor = args.reranker_score_floor
        require(finite(floor), "请用 --reranker-score-floor 指定重排模型分数下界")
    async with local_runtime(
        dsn,
        args.mcp_url,
        tokens,
        http_timeout=args.timeout,
        management_timeout=args.management_timeout,
        target_spec=target,
        score_floor=floor,
    ) as manager:
        if args.eval_mode == "prepare":
            return await manager.prepare(corpus_location(args.corpus) / "synthetic")
        return await record_evaluation(args, clients, manager, tokens)


async def record_evaluation(
    args: argparse.Namespace, clients: Clients, manager: Manager, tokens: dict[str, str]
) -> Object:
    with Artifacts(args.eval_mode, args.out, list(tokens.values())) as artifacts:
        print(f"原始证据文件 {artifacts.raw_path}", file=sys.stderr)
        preflight = await manager.preflight()
        active = preflight["active_set"]
        artifacts.record(
            case="preflight",
            endpoint=args.mcp_url,
            database=preflight["database"],
            mcp_database=preflight["mcp_database"],
            active_set={"id": active["id"], "dimensions": active["dimensions"]},
        )
        return await evaluate(args, clients, manager, Checks(artifacts))


def execute(args: argparse.Namespace) -> int:
    previous_log_level = logging.root.manager.disable
    # SDK 异常日志可能带入凭据或响应正文。只输出本模块的诊断。
    logging.disable(logging.CRITICAL)
    context: Object = {"mode": args.eval_mode}
    try:
        validate_endpoint(args.mcp_url)
        require(finite(args.timeout) and args.timeout > 0, "HTTP 超时须为正数")
        require(
            finite(args.management_timeout) and args.management_timeout > 0,
            "管理操作超时须为正数",
        )
        dsn = database_url(os.environ.get("VIGIL_KB_EVAL_DATABASE_URL", ""))
        require(args.manager or not args.manager_arg, "--manager-arg 需要同时设置 --manager")
        tokens = load_tokens(args.token_config, TOKEN_SCOPES[args.eval_mode])
        # MinerU 子进程会过滤 KB_ 变量。直接传递评测连接串，避免另一个变量被继承。
        os.environ.pop("VIGIL_KB_EVAL_DATABASE_URL", None)
        try:
            result = asyncio.run(
                run_mode(args, dsn, tokens), loop_factory=asyncio.SelectorEventLoop
            )
        finally:
            os.environ["VIGIL_KB_EVAL_DATABASE_URL"] = dsn
        print(json.dumps({**context, **result}, ensure_ascii=False, indent=2, allow_nan=False))
        return 0 if result["passed"] else 1
    except (
        EvaluationError,
        ExceptionGroup,
        OSError,
        DatabaseError,
        KnowledgeError,
        ValidationError,
    ) as exc:
        if isinstance(exc, ExceptionGroup):
            errors = exc.subgroup(EvaluationError)
            while isinstance(errors, ExceptionGroup):
                errors = errors.exceptions[0]
            exc = errors if errors is not None else exc
        context["passed"] = False
        context["error"] = (
            str(exc)
            if isinstance(exc, EvaluationError)
            else (f"评测无法完成（{type(exc).__name__}）")
        )
        print(json.dumps(context, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1
    finally:
        logging.disable(previous_log_level)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Vigil 知识库独立评测")
    register_commands(parser)
    return execute(parser.parse_args(argv))
