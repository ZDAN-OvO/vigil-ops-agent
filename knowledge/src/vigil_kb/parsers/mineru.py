import json
import os
import subprocess
import tempfile
from io import BytesIO
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from pypdf import PdfReader
from pypdf.errors import PyPdfError

from vigil_kb.models import Block, BlockKind, KnowledgeError


def content_blocks(items: list[dict], page_count: int) -> list[Block]:
    if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
        raise KnowledgeError("MinerU 内容列表格式错误")
    headings: list[tuple[int, str]] = []
    blocks: list[Block] = []
    for item in items:
        page = item.get("page_idx")
        if type(page) is not int or not 0 <= page < page_count:
            raise KnowledgeError("MinerU 输出缺少有效页码")
        if (
            item.get("layout_error")
            or item.get("vertical_text")
            or item.get("direction") == "vertical"
        ):
            raise KnowledgeError(f"MinerU 第 {page + 1} 页版式异常")
        item_type = item.get("type")
        if item_type in {"image", "header", "footer", "page_number", "discarded", "aside_text"}:
            continue
        kind = BlockKind.TEXT
        text = item.get("content")
        if item_type == "table":
            kind = BlockKind.TABLE
            table = text
            if not isinstance(table, str) or not table.strip():
                raise KnowledgeError(f"MinerU 第 {page + 1} 页缺少表格正文")
            text = "\n".join([*item.get("captions", []), table, *item.get("footnotes", [])])
        elif item_type == "code":
            kind = BlockKind.CODE
        elif item_type not in {"text", "equation", "list", "doc_title", "paragraph_title"}:
            raise KnowledgeError(f"MinerU 输出含未识别的块类型 {item_type}")
        if not isinstance(text, str) or not text.strip():
            raise KnowledgeError(f"MinerU 第 {page + 1} 页包含空内容块")
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        if len(lines) >= 6 and all(len(line) == 1 for line in lines):
            raise KnowledgeError(f"MinerU 第 {page + 1} 页疑似竖排错乱")
        if item_type in {"doc_title", "paragraph_title"}:
            level = item.get("level", 1)
            if type(level) is not int or level < 1:
                raise KnowledgeError("MinerU 标题层级无效")
            kind = BlockKind.HEADING
            headings = [(depth, name) for depth, name in headings if depth < level]
            headings.append((level, text.strip()))
        blocks.append(Block(kind, text, tuple(name for _, name in headings), page=page + 1))
    return blocks


def bundle_blocks(archive: Path, page_count: int) -> list[Block]:
    """读取 MinerU 4.x 的明确协议，拒绝页码不完整或旧格式产物。"""
    with ZipFile(archive) as bundle:
        middle = json.loads(bundle.read("middle_json.json"))
        structured = json.loads(bundle.read("structured_content.json"))
    if (
        middle.get("schema") != "docvortex.middle"
        or middle.get("schema_version") != "2.0"
        or middle.get("is_full_document") is not True
    ):
        raise KnowledgeError("MinerU 输出协议不支持或文档不完整")
    expected = list(range(page_count))
    for result in (middle, structured):
        pages = result.get("pages")
        if not isinstance(pages, list) or [page["page_idx"] for page in pages] != expected:
            raise KnowledgeError("MinerU 输出页数不完整")
    items = []
    for page in structured["pages"]:
        blocks = page["blocks"]
        if not isinstance(blocks, list) or any(not isinstance(item, dict) for item in blocks):
            raise KnowledgeError("MinerU 内容列表格式错误")
        items.extend({**item, "page_idx": page["page_idx"]} for item in blocks)
    return content_blocks(items, page_count)


def parse_pdf(raw: bytes, executable: str, timeout: float) -> list[Block]:
    try:
        page_count = len(PdfReader(BytesIO(raw)).pages)
        if not page_count:
            raise KnowledgeError("PDF 没有可解析的页面")
        with tempfile.TemporaryDirectory(prefix="vigil-kb-mineru-") as directory:
            work = Path(directory)
            source = work / "document.pdf"
            source.write_bytes(raw)
            target = work / "output.zip"
            # 子进程仅继承运行环境，知识库数据库和模型凭据留在管理进程。
            env = {
                key: value for key, value in os.environ.items() if not key.upper().startswith("KB_")
            }
            subprocess.run(
                [
                    executable,
                    "parse",
                    str(source),
                    "--tier",
                    "standard",
                    "--pages",
                    "all",
                    "--format",
                    "zip",
                    "-o",
                    str(target),
                ],
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=True,
                timeout=timeout,
            )
            return bundle_blocks(target, page_count)
    except FileNotFoundError as exc:
        raise KnowledgeError(
            "找不到 MinerU，需安装可选解析依赖或配置 KB_MINERU_EXECUTABLE"
        ) from exc
    except (
        subprocess.SubprocessError,
        PyPdfError,
        ValueError,
        KeyError,
        TypeError,
        OSError,
        BadZipFile,
        AttributeError,
    ) as exc:
        raise KnowledgeError("MinerU PDF 解析失败或输出不完整") from exc
