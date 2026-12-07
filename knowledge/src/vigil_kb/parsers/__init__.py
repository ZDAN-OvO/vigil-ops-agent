from pathlib import Path

from vigil_kb.config import Settings
from vigil_kb.models import KnowledgeError, ParsedDocument
from vigil_kb.parsers.base import finish, sha256
from vigil_kb.parsers.markdown import markdown_blocks, text_blocks
from vigil_kb.parsers.mineru import parse_pdf


def parse_document(path: Path, settings: Settings) -> ParsedDocument:
    suffix = path.suffix.lower()
    if suffix not in {".md", ".markdown", ".txt", ".pdf"}:
        raise KnowledgeError(f"不支持的文档格式 {suffix}")
    try:
        raw = path.read_bytes()
        if suffix == ".pdf":
            blocks = parse_pdf(raw, settings.mineru_executable, settings.mineru_timeout)
            version = "mineru4-middle-v2"
        else:
            value = raw.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
            blocks = text_blocks(value) if suffix == ".txt" else markdown_blocks(value)
            version = "text-v1" if suffix == ".txt" else "markdown-v1"
    except (OSError, UnicodeError) as exc:
        raise KnowledgeError("无法读取文档或文档编码不是 UTF-8") from exc
    return finish(blocks, version, sha256(raw))
