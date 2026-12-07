import re
from collections.abc import Iterator

from vigil_kb.models import Block, BlockKind, Chunk, ParsedDocument
from vigil_kb.parsers.base import sha256

CHUNKER_VERSION = "v1"


def text_parts(content: str, limit: int) -> Iterator[str]:
    while len(content) > limit:
        breaks = list(re.finditer(r"[\s。！？；]", content[limit // 2 : limit]))
        end = limit // 2 + breaks[-1].end() if breaks else limit
        yield content[:end].strip()
        content = content[end:].lstrip()
    if content:
        yield content


def make_chunk(parts: list[tuple[int, Block, str]], context: str = "") -> Chunk:
    _, first, _ = parts[0]
    _, last, _ = parts[-1]
    section = " / ".join(first.section) or "导言"
    if first.page is not None:
        location = f"{section} · 第 {first.page} 页"
    else:
        location = f"{section} · 第 {first.line_start}–{last.line_end} 行"
    content = "\n\n".join(text for _, _, text in parts)
    search_text = "\n\n".join(part for part in (section, context, content) if part)
    return Chunk(
        content, search_text, tuple(i for i, _, _ in parts), location, sha256(content.encode())
    )


def chunk_document(document: ParsedDocument, limit: int, table_context_chars: int) -> list[Chunk]:
    chunks: list[Chunk] = []
    pending: list[tuple[int, Block, str]] = []
    pending_chars = 0
    previous: Block | None = None

    def flush() -> None:
        nonlocal pending_chars
        if pending:
            chunks.append(make_chunk(pending))
            pending.clear()
            pending_chars = 0

    for ordinal, block in enumerate(document.blocks):
        if previous and (block.section, block.page) != (previous.section, previous.page):
            flush()
            previous = None
        if block.kind in {BlockKind.HEADING, BlockKind.CODE, BlockKind.TABLE}:
            flush()
            if block.kind != BlockKind.HEADING:
                context = ""
                if block.kind == BlockKind.TABLE and previous and table_context_chars:
                    context = previous.content[-table_context_chars:]
                chunks.append(make_chunk([(ordinal, block, block.content)], context))
        else:
            for part in text_parts(block.content, limit):
                if pending and pending_chars + len(part) + 2 > limit:
                    flush()
                pending_chars += len(part) + (2 if pending else 0)
                pending.append((ordinal, block, part))
        previous = block if block.kind == BlockKind.TEXT else None
    flush()
    return chunks
