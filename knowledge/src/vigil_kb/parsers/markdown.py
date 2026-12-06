import re

from markdown_it import MarkdownIt

from vigil_kb.models import Block, BlockKind


def markdown_blocks(value: str) -> list[Block]:
    tokens = MarkdownIt("commonmark").enable("table").parse(value)
    lines = value.split("\n")
    headings: list[tuple[int, str]] = []
    blocks: list[Block] = []
    for index, token in enumerate(tokens):
        if token.level or token.map is None:
            continue
        start, end = token.map
        content = "\n".join(lines[start:end])
        kind = BlockKind.TEXT
        if token.type == "heading_open":
            level = int(token.tag[1:])
            title = tokens[index + 1].content.strip()
            headings = [(depth, name) for depth, name in headings if depth < level]
            if title:
                headings.append((level, title))
            kind = BlockKind.HEADING
        elif token.type == "table_open":
            kind = BlockKind.TABLE
        elif token.type in {"fence", "code_block"}:
            kind = BlockKind.CODE
        if content.strip():
            blocks.append(
                Block(
                    kind,
                    content,
                    tuple(name for _, name in headings),
                    line_start=start + 1,
                    line_end=end,
                )
            )
    return blocks


def text_blocks(value: str) -> list[Block]:
    return [
        Block(
            BlockKind.TEXT,
            match.group(),
            (),
            line_start=value.count("\n", 0, match.start()) + 1,
            line_end=value.count("\n", 0, match.end()) + 1,
        )
        for match in re.finditer(r"(?m)^(?![^\S\n]*$)[^\n]+(?:\n(?![^\S\n]*$)[^\n]+)*", value)
    ]
