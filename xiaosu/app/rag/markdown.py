"""Split text paragraphs while retaining exact source coordinates."""

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Paragraph:
    heading: str
    text: str
    start: int
    end: int
    first_line: int
    last_line: int


def split_markdown(source: str, limit: int = 360) -> list[Paragraph]:
    return split_text(source, limit, markdown=True)


def split_text(source: str, limit: int = 360, *, markdown: bool = False) -> list[Paragraph]:
    paragraphs = []
    heading = ""
    offset = 0
    block_start = None
    fence = ""

    def flush(end: int) -> None:
        if block_start is None:
            return
        start = block_start
        while start < end:
            stop = min(start + limit, end)
            if stop < end:
                breaks = list(re.finditer(r"[。！？；\n]", source[start:stop]))
                if breaks and breaks[-1].end() > limit // 2:
                    stop = start + breaks[-1].end()
            raw = source[start:stop]
            text = raw.strip()
            if text:
                left = start + len(raw) - len(raw.lstrip())
                right = left + len(text)
                paragraphs.append(
                    Paragraph(
                        heading, text, left, right,
                        source.count("\n", 0, left) + 1,
                        source.count("\n", 0, right - 1) + 1,
                    )
                )
            start = stop

    for line in source.splitlines(keepends=True):
        stripped = line.strip()
        marker = re.match(r"^(`{3,}|~{3,})", stripped) if markdown else None
        title = re.match(r"^#{1,6}\s+(.*)$", stripped) if markdown else None
        if marker:
            flush(offset)
            block_start = None
            token = marker[1][0]
            if not fence:
                fence = token
            elif token == fence:
                fence = ""
        elif not fence and (title or not stripped):
            flush(offset)
            block_start = None
            if title:
                heading = title[1].rstrip("# ").strip()
        elif not fence and block_start is None:
            block_start = offset
        offset += len(line)
    flush(len(source))
    return paragraphs
