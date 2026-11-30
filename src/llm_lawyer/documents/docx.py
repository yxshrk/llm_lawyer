"""DOCX text extraction. DOCX has no native page concept, so every block is
page 0 with no bbox; table cells are extracted row by row after the body
paragraphs so contract schedules and exhibits aren't silently dropped."""
import io
from dataclasses import dataclass

import docx as python_docx

from llm_lawyer.rag.chunker import ParsedBlock


@dataclass
class ParsedDocx:
    blocks: list[ParsedBlock]
    author: str | None = None


def parse_docx(data: bytes) -> ParsedDocx:
    doc = python_docx.Document(io.BytesIO(data))
    blocks: list[ParsedBlock] = []
    for para in doc.paragraphs:
        text = (para.text or "").strip()
        if text:
            blocks.append(ParsedBlock(page=0, text=text, bbox=None))
    for table in doc.tables:
        for row in table.rows:
            cells = [c.text.strip() for c in row.cells if c.text and c.text.strip()]
            if cells:
                blocks.append(ParsedBlock(page=0, text=" | ".join(cells), bbox=None))
    author = (doc.core_properties.author or "").strip() or None
    return ParsedDocx(blocks=blocks, author=author)
