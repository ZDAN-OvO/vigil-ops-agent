import hashlib
import json
from pathlib import Path
from zipfile import ZipFile

import pytest
from pypdf import PdfWriter

from vigil_kb.chunker import chunk_document
from vigil_kb.config import Settings
from vigil_kb.models import BlockKind, KnowledgeError
from vigil_kb.parsers import parse_document


def settings():
    return Settings(database_url="postgresql:///unused")


def test_intro_and_table_keep_source_and_hash(tmp_path):
    path = tmp_path / "glossary.md"
    content = (
        "# 术语表\n\n确认支付与资金对账的区别。\n\n"
        "## 值班\n\n支付超时通知对象。\n\n"
        "| 分类 | 负责人 |\n| --- | --- |\n| 支付超时 | 支付值班组 |\n"
        "| 对账异常 | 资金值班组 |\n\n"
        "```text\n保留原始代码\n```\n"
    )
    path.write_bytes(content.encode())
    parsed = parse_document(path, settings())
    chunks = chunk_document(parsed, limit=35, table_context_chars=30)
    assert parsed.raw_sha256 == hashlib.sha256(content.encode()).hexdigest()
    assert (
        parsed.normalized_sha256
        == hashlib.sha256(
            "\n\n".join(block.content for block in parsed.blocks).encode()
        ).hexdigest()
    )
    assert "确认支付与资金对账" in chunks[0].content
    assert chunks[0].location == "术语表 · 第 3–3 行"
    table = next(chunk for chunk in chunks if "| 分类" in chunk.content)
    assert "资金值班组" in table.content and len(table.content) > 35
    assert "支付超时通知对象" in table.search_text
    assert "支付超时通知对象" not in table.content
    assert table.sha256 == hashlib.sha256(table.content.encode()).hexdigest()
    without_context = chunk_document(parsed, limit=35, table_context_chars=0)
    assert "支付超时通知对象" not in without_context[2].search_text
    assert chunks[-1].content.startswith("```text")


def test_plain_text_preserves_indentation_and_normalizes_newlines(tmp_path):
    path = tmp_path / "body.txt"
    path.write_bytes(b"  first line\r\nsecond line\r\n \t\r\nthird line\r\n")
    first = parse_document(path, settings())
    path.write_bytes(b"  first line\nsecond line\n\nthird line\n")
    second = parse_document(path, settings())
    assert [block.line_start for block in first.blocks] == [1, 4]
    assert first.blocks[0].content == "  first line\nsecond line"
    assert first.raw_sha256 != second.raw_sha256
    assert first.normalized_sha256 == second.normalized_sha256


@pytest.mark.parametrize(
    ("suffix", "body", "message"),
    [
        (".docx", b"input", "不支持"),
        (".xlsx", b"input", "不支持"),
        (".md", b"# Title", "没有可入库"),
        (".txt", b"    ", "没有可入库"),
        (".txt", b"\xff", "UTF-8"),
        (".txt", b"partial\x00document", "损坏字符"),
        (".pdf", b"invalid PDF", "解析失败"),
    ],
)
def test_reject_invalid_documents(tmp_path, suffix, body, message):
    path = tmp_path / f"bad{suffix}"
    path.write_bytes(body)
    with pytest.raises(KnowledgeError, match=message):
        parse_document(path, settings())


@pytest.mark.parametrize("failure", [None, "missing_page", "vertical", "missing_table", "empty"])
def test_mineru_process_adapter(tmp_path, monkeypatch, failure):
    path = tmp_path / "original.pdf"
    writer = PdfWriter()
    writer.add_blank_page(100, 100)
    writer.add_blank_page(100, 100)
    writer.write(path)

    def fake_run(args, **kwargs):
        assert args[:2] == ["mineru-kit", "parse"]
        assert Path(args[2]).read_bytes() == path.read_bytes()
        assert "KB_DATABASE_URL" not in kwargs["env"]
        assert args[3:9] == ["--tier", "standard", "--pages", "all", "--format", "zip"]
        target = Path(args[-1])
        rows = [{"page_idx": 0}, {"page_idx": 1}]
        if failure == "missing_page":
            rows.pop()
        items = [
            {"type": "paragraph_title", "level": 1, "content": "支付业务", "page_idx": 0},
            {
                "type": "text",
                "content": "服务异常业务影响",
                "page_idx": 0,
                "vertical_text": failure == "vertical",
            },
            {
                "type": "table",
                "content": ""
                if failure == "missing_table"
                else "<table><tr><td>支付</td></tr></table>",
                "captions": ["值班表"],
                "page_idx": 1,
            },
        ]
        pages = [{**row, "blocks": []} for row in rows]
        structured = [
            {
                **row,
                "blocks": [
                    {key: value for key, value in item.items() if key != "page_idx"}
                    for item in items
                    if item["page_idx"] == row["page_idx"]
                ]
                if failure != "empty"
                else [],
            }
            for row in rows
        ]
        with ZipFile(target, "w") as bundle:
            bundle.writestr(
                "middle_json.json",
                json.dumps(
                    {
                        "schema": "docvortex.middle",
                        "schema_version": "2.0",
                        "is_full_document": True,
                        "pages": pages,
                    }
                ),
            )
            bundle.writestr("structured_content.json", json.dumps({"pages": structured}))

    monkeypatch.setenv("KB_DATABASE_URL", "postgresql:///unused")
    monkeypatch.setattr("vigil_kb.parsers.mineru.subprocess.run", fake_run)
    if failure:
        with pytest.raises(KnowledgeError):
            parse_document(path, settings())
    else:
        parsed = parse_document(path, settings())
        assert [block.kind for block in parsed.blocks] == [
            BlockKind.HEADING,
            BlockKind.TEXT,
            BlockKind.TABLE,
        ]
        chunks = chunk_document(parsed, limit=200, table_context_chars=20)
        assert [chunk.location for chunk in chunks] == ["支付业务 · 第 1 页", "支付业务 · 第 2 页"]
        assert chunks[-1].content == "值班表\n<table><tr><td>支付</td></tr></table>"
