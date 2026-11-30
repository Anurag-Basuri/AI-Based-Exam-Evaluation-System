"""
Structure-aware text chunking for RAG.
Splits structured Markdown by headings, paragraphs, sentences, and words
while keeping fenced code blocks and Markdown tables intact whenever possible.
"""

import re

_SEPARATORS = ["\n# ", "\n## ", "\n### ", "\n\n", "\n", ". ", "? ", "! ", " "]
_HEADING_SEPS = {"\n# ", "\n## ", "\n### "}


def _tokenize_atomic_blocks(text: str) -> list[tuple[str, bool]]:
    """
    Split text into segments marked (segment_text, is_atomic).
    Atomic segments are fenced code blocks (```...```) and Markdown pipe tables.
    """
    lines = text.split("\n")
    segments: list[tuple[str, bool]] = []
    prose_buf: list[str] = []
    block_buf: list[str] = []
    in_code = False
    in_table = False

    def _flush_prose() -> None:
        if prose_buf:
            chunk = "\n".join(prose_buf).strip()
            if chunk:
                segments.append((chunk, False))
            prose_buf.clear()

    def _flush_atomic() -> None:
        if block_buf:
            chunk = "\n".join(block_buf).rstrip()
            if chunk:
                segments.append((chunk, True))
            block_buf.clear()

    for line in lines:
        stripped = line.strip()

        if in_code:
            block_buf.append(line)
            if stripped.startswith("```"):
                in_code = False
                _flush_atomic()
            continue

        if stripped.startswith("```"):
            if in_table:
                in_table = False
                _flush_atomic()
            _flush_prose()
            in_code = True
            block_buf.append(line)
            continue

        is_table_line = stripped.startswith("|") and "|" in stripped[1:]
        if is_table_line:
            if not in_table:
                _flush_prose()
                in_table = True
            block_buf.append(line)
            continue

        if in_table:
            in_table = False
            _flush_atomic()

        prose_buf.append(line)

    if in_code or in_table:
        _flush_atomic()
    _flush_prose()
    return segments


def _split_segments_raw(
    text: str,
    chunk_size: int,
    separators: list[str],
) -> list[str]:
    """Recursively split text into <= chunk_size pieces WITHOUT applying overlap."""
    text = text.strip()
    if not text:
        return []
    if len(text) <= chunk_size:
        return [text]

    sep = ""
    for candidate in separators:
        if candidate in text:
            sep = candidate
            break

    if not sep:
        # Word-safe character fallback when no separator matches
        pieces: list[str] = []
        start = 0
        while start < len(text):
            end = min(start + chunk_size, len(text))
            pieces.append(text[start:end].strip())
            start = end
        return [p for p in pieces if p]

    raw_parts = text.split(sep)
    # Restore Markdown heading markers stripped by split()
    if sep in _HEADING_SEPS:
        marker = sep.lstrip("\n")
        parts = [raw_parts[0]] + [marker + p for p in raw_parts[1:]]
        joiner = "\n\n"
    else:
        parts = raw_parts
        joiner = sep

    remaining_seps = separators[separators.index(sep) + 1 :]
    chunks: list[str] = []
    current = ""

    for part in parts:
        cleaned_part = part.strip() if sep not in _HEADING_SEPS else part.rstrip()
        if not cleaned_part:
            continue

        candidate = f"{current}{joiner}{cleaned_part}".strip() if current else cleaned_part.strip()
        if len(candidate) <= chunk_size:
            current = candidate
            continue

        if current:
            chunks.append(current)

        if len(cleaned_part.strip()) > chunk_size and remaining_seps:
            chunks.extend(_split_segments_raw(cleaned_part, chunk_size, remaining_seps))
            current = ""
        elif len(cleaned_part.strip()) > chunk_size:
            chunks.extend(_split_segments_raw(cleaned_part, chunk_size, []))
            current = ""
        else:
            current = cleaned_part.strip()

    if current:
        chunks.append(current)

    return chunks


def _extract_word_safe_tail(text: str, overlap_size: int) -> str:
    """Return trailing context up to overlap_size characters aligned to a word/line boundary."""
    if overlap_size <= 0 or not text:
        return ""
    if len(text) <= overlap_size:
        return text

    tail = text[-overlap_size:]
    # Walk forward to first whitespace boundary so we don't chop a word in half
    match = re.search(r"\s+", tail)
    if match and match.end() < len(tail):
        return tail[match.end() :].strip()
    return ""


def _pack_units(units: list[str], chunk_size: int) -> list[str]:
    """Greedily pack adjacent small units together up to chunk_size."""
    packed: list[str] = []
    current = ""
    for unit in units:
        unit = unit.strip()
        if not unit:
            continue
        candidate = f"{current}\n\n{unit}".strip() if current else unit
        if len(candidate) <= chunk_size:
            current = candidate
        else:
            if current:
                packed.append(current)
            current = unit
    if current:
        packed.append(current)
    return packed


def split_text(text: str, chunk_size: int = 1200, chunk_overlap: int = 200) -> list[str]:
    """
    Split Markdown text into semantic chunks suitable for RAG embedding.
    Keeps code fences and Markdown tables intact when <= chunk_size,
    packs small adjacent sections together, and applies word-aligned overlap once.
    """
    if not text or not text.strip():
        return []

    segments = _tokenize_atomic_blocks(text.strip())
    raw_units: list[str] = []

    for seg_text, is_atomic in segments:
        if is_atomic and len(seg_text) <= chunk_size:
            raw_units.append(seg_text)
        elif is_atomic:
            # Oversized table/code block: split on line breaks cleanly
            raw_units.extend(_split_segments_raw(seg_text, chunk_size, ["\n", " "]))
        else:
            raw_units.extend(_split_segments_raw(seg_text, chunk_size, _SEPARATORS))

    packed = _pack_units(raw_units, chunk_size)

    if chunk_overlap <= 0 or len(packed) <= 1:
        return packed

    overlapped = [packed[0]]
    for i in range(1, len(packed)):
        prev = packed[i - 1]
        # Avoid duplicating fenced code blocks or pipe tables inside overlap prefix
        if prev.rstrip().endswith("```") or prev.splitlines()[-1].strip().startswith("|"):
            overlapped.append(packed[i])
            continue

        tail = _extract_word_safe_tail(prev, chunk_overlap)
        if not tail:
            overlapped.append(packed[i])
            continue

        merged = f"{tail}\n\n{packed[i]}".strip()
        if len(merged) <= int(chunk_size * 1.25):
            overlapped.append(merged)
        else:
            overlapped.append(packed[i])

    return overlapped
