import hashlib
from dataclasses import replace
from unicodedata import normalize

from vigil_kb.models import Block, BlockKind, KnowledgeError, ParsedDocument


def sha256(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def finish(blocks: list[Block], version: str, raw_hash: str) -> ParsedDocument:
    if not any(block.kind != BlockKind.HEADING and block.content.strip() for block in blocks):
        raise KnowledgeError("没有可入库的正文、表格或代码")
    if any("\x00" in block.content or "\ufffd" in block.content for block in blocks):
        raise KnowledgeError("正文包含损坏字符，拒绝入库")
    normalized = tuple(
        replace(
            block,
            content=normalize("NFC", block.content.strip("\n")),
            section=tuple(normalize("NFC", title) for title in block.section),
        )
        for block in blocks
    )
    body = "\n\n".join(block.content for block in normalized)
    return ParsedDocument(normalized, version, raw_hash, sha256(body.encode("utf-8")))
