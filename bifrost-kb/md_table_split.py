"""Table-aware markdown splitting for bifrost-kb pipeline.py -- DRAFT, parked, not applied.

Drafted 2026-11-17 by CC-H against F:\\DockerDesktop\\bifrost-kb\\pipeline.py
(48,865 B, sha256 d428e88930646127..., byte-identical to /app/pipeline.py in the live
bifrost-kb container, image bifrost/knowledge-base:1.27).

The defect: ingest_document() sends every format through ONE RecursiveCharacterTextSplitter
(chunk_size 1000, overlap 200, separators ["\\n\\n", "\\n", ". ", " ", ""]). A markdown table
has no blank lines inside it, so any table longer than ~1000 chars is cut at an arbitrary
"\\n" -- the rows after the cut arrive in a chunk WITHOUT the header row, and the chunk that
holds the header ends mid-table. Retrieval then serves rows with no column names, or a
header with half its rows.

The fix, in shape:
  1. Cut the text into blocks: TABLE blocks (runs of consecutive lines whose first
     non-blank character is '|') and PROSE blocks (everything else).
  2. PROSE blocks go through the existing splitter unchanged.
  3. A TABLE block that fits in chunk_size is one piece. One that does not is split on ROW
     boundaries, and every piece REPEATS the header row and the |---| separator row, so each
     piece is a self-describing table. The line immediately before the table (usually a
     heading or a lead-in sentence) is carried as a caption on every piece.
  4. Adjacent pieces are merged greedily while the merge still fits in chunk_size, so small
     tables do not become tiny chunks. A table piece is never cut by the merge.

Only .md goes through this path; .txt/.pdf/.docx keep the existing splitter, so their chunk
ids do not move. A .md document's chunk ids DO move, which is harmless: ingest_document
already deletes a source's chunks before adding the new ones.
"""
from __future__ import annotations

import re
from typing import Callable, List, Tuple

_TABLE_LINE = re.compile(r"^\s*\|")
_SEP_LINE = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?\s*$")


def _blocks(text: str) -> List[Tuple[str, List[str]]]:
    """Return [(kind, lines)] with kind in {'prose', 'table'}; lines keep no terminator."""
    out: List[Tuple[str, List[str]]] = []
    for line in text.split("\n"):
        kind = "table" if _TABLE_LINE.match(line) else "prose"
        if out and out[-1][0] == kind:
            out[-1][1].append(line)
        else:
            out.append((kind, [line]))
    return out


def _table_pieces(rows: List[str], caption: str, chunk_size: int) -> List[str]:
    """Split one table on row boundaries, repeating caption + header + separator."""
    whole = "\n".join(([caption] if caption else []) + rows)
    if len(whole) <= chunk_size:
        return [whole]
    if len(rows) >= 2 and _SEP_LINE.match(rows[1]):
        head, body = rows[:2], rows[2:]
    else:  # a pipe block with no separator row: no header to repeat
        head, body = [], rows
    prefix = ([caption] if caption else []) + head
    pieces: List[str] = []
    cur: List[str] = []
    for row in body:
        trial = "\n".join(prefix + cur + [row])
        if cur and len(trial) > chunk_size:
            pieces.append("\n".join(prefix + cur))
            cur = [row]
        else:
            cur.append(row)
    if cur or not pieces:
        pieces.append("\n".join(prefix + cur))
    # A single row longer than chunk_size stays whole and oversize: cutting a row is the
    # defect being fixed, and the embedder truncates rather than fails on a long input.
    return pieces


def split_markdown(text: str, prose_split: Callable[[str], List[str]],
                   chunk_size: int) -> List[str]:
    """Table-aware split. `prose_split` is the existing splitter's split_text."""
    blocks = _blocks(text)
    pieces: List[Tuple[str, str]] = []  # (kind, text)
    for i, (kind, lines) in enumerate(blocks):
        if kind == "table":
            caption = ""
            if i > 0:
                prev = [l for l in blocks[i - 1][1] if l.strip()]
                if prev:
                    caption = prev[-1].strip()[:200]
            for p in _table_pieces(lines, caption, chunk_size):
                pieces.append(("table", p))
        else:
            prose = "\n".join(lines)
            if prose.strip():
                for p in prose_split(prose):
                    if p.strip():
                        pieces.append(("prose", p))
    # Merge only across a table boundary: two prose pieces are never merged, so a document
    # with no tables splits exactly as it does today (test leg C2).
    merged: List[Tuple[str, str]] = []
    for kind, p in pieces:
        if (merged and "table" in (kind, merged[-1][0])
                and len(merged[-1][1]) + 2 + len(p) <= chunk_size):
            merged[-1] = ("table", merged[-1][1] + "\n\n" + p)
        else:
            merged.append((kind, p))
    return [p for _k, p in merged]
