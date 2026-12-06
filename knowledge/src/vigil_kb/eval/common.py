"""评测失败、作用域和本地证据文件。"""

import hashlib
import json
import math
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

type Object = dict[str, Any]

DATABASE = "vigil_kb_eval"
MD_ENV = "vigil-shop"
PDF_ENV = "pdf-smoke"
LIFECYCLE_ENV = "lifecycle-eval"
MD_DOCUMENTS = {
    "kb-001": "kb-001-service-map.md",
    "kb-002": "kb-002-operation-constraints.md",
    "kb-003": "kb-003-runbook-homepage-500.md",
    "kb-004": "kb-004-incident-redis-proxy.md",
    "kb-005": "kb-005-payment-failure-playbook.md",
    "kb-006": "kb-006-glossary.md",
}


class EvaluationError(RuntimeError):
    """可对外展示的评测错误，不包含服务响应或密钥。"""


def require(condition: object, message: str) -> None:
    if not condition:
        raise EvaluationError(message)


def finite(value: object) -> bool:
    return type(value) in (float, int) and math.isfinite(value)


def read_object(path: Path, label: str) -> Object:
    try:
        result = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        raise EvaluationError(f"{label}无法读取或 JSON 格式错误") from None
    require(isinstance(result, dict), f"{label}必须为 JSON 对象")
    return result


def validate_endpoint(url: str) -> None:
    try:
        parts = urlsplit(url)
        valid = (
            parts.scheme == "http"
            and parts.netloc in {"127.0.0.1:18095", "[::1]:18095"}
            and parts.path == "/mcp"
            and not parts.query
            and not parts.fragment
        )
    except ValueError:
        valid = False
    require(valid, "评测 MCP 必须使用独立回环端口 18095 的 /mcp 端点")


def outside_checkout(path: Path) -> Path:
    path = path.resolve()
    require(
        not any((parent / ".git").exists() for parent in path.parents),
        "逐题证据和令牌配置必须存放在 Git 工作区之外",
    )
    return path


def load_tokens(path: Path, required: set[str]) -> dict[str, str]:
    data = read_object(outside_checkout(path), "令牌配置")
    tokens = {scope: data.get(scope) for scope in required}
    for value in tokens.values():
        require(
            isinstance(value, str)
            and bool(value)
            and value.isascii()
            and value.isprintable()
            and not any(ch.isspace() for ch in value),
            "令牌配置缺少所需作用域，或令牌格式错误",
        )
    require(len(set(tokens.values())) == len(tokens), "不同作用域必须使用不同令牌")
    return tokens


def fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:16]


class Artifacts:
    def __init__(self, mode: str, raw_path: Path | None, secrets: list[str]) -> None:
        self.secrets = sorted(secrets, key=len, reverse=True)
        if raw_path is None:
            temp_parent = outside_checkout(Path(tempfile.gettempdir()) / "probe").parent
            directory = Path(tempfile.mkdtemp(prefix="vigil-kb-eval-", dir=temp_parent))
            raw_path = directory / f"{mode}.jsonl"
        self.raw_path = outside_checkout(raw_path)

    def __enter__(self):
        self.stream = self.raw_path.open("x", encoding="utf-8")
        return self

    def __exit__(self, *_exc):
        self.stream.close()

    def record(self, **row: Any) -> None:
        line = json.dumps(row, ensure_ascii=False, allow_nan=False)
        for secret in self.secrets:
            # JSON 会转义双引号和反斜杠。
            line = line.replace(json.dumps(secret)[1:-1], "[REDACTED]")
        self.stream.write(line + "\n")
        self.stream.flush()
