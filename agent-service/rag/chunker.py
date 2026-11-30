"""
Structure-aware text chunking for RAG.
Splits structured Markdown by slide/section boundaries, headings, paragraphs,
sentences, and words while keeping fenced code blocks and Markdown tables
intact, binding captions to following blocks, and enriching each sub-chunk
with hierarchical breadcrumbs within the embedding model's token budget.
"""

import re

# Paragraph/sentence/word separators inside a section
_INNER_SEPARATORS = ["\n### ", "\n\n", "\n", ". ", "? ", "! ", " "]
_HEADING_LINE_RE = re.compile(r"^(#{1,3})\s+(.+?)\s*$")
_MAX_CAPTION_CHARS = 220
_MAX_ATOMIC_MULTIPLIER = 1.3  # Allow intact code/table slightly above target chunk_size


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


def _split_into_sections(text: str) -> list[tuple[str, str]]:
    """
    Split Markdown into major sections at level-1 (#) and level-2 (##) headings,
    ignoring lines inside fenced code blocks so code comments (# ...) never split.
    Returns list of (section_title, section_markdown_body).
    Folds pure heading-only divider slides (with no body content) forward into the next section.
    """
    lines = text.split("\n")
    raw_sections: list[tuple[str, list[str]]] = []
    h1_title = ""
    current_title = "Introduction"
    current_lines: list[str] = []
    in_code = False

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("```"):
            in_code = not in_code
            current_lines.append(line)
            continue

        if not in_code:
            match = _HEADING_LINE_RE.match(line)
            if match and len(match.group(1)) <= 2:
                level = len(match.group(1))
                heading_text = match.group(2).strip()

                if any(l.strip() for l in current_lines):
                    raw_sections.append((current_title, current_lines))
                    current_lines = []

                if level == 1:
                    h1_title = heading_text
                    current_title = heading_text
                else:
                    # Slide headings ("Slide 4: ...") are self-descriptive; nested ## uses H1 > H2
                    if h1_title and not heading_text.lower().startswith("slide ") and heading_text != h1_title:
                        current_title = f"{h1_title} > {heading_text}"
                    else:
                        current_title = heading_text

                current_lines.append(line)
                continue

        current_lines.append(line)

    if any(l.strip() for l in current_lines):
        raw_sections.append((current_title, current_lines))

    if not raw_sections:
        return [("General", text.strip())]

    # Fold heading-only divider sections (e.g. a lone "# SECTION 10: CNNs" slide) forward
    merged_sections: list[tuple[str, str]] = []
    pending_divider_lines: list[str] = []
    pending_divider_title = ""

    for title, sec_lines in raw_sections:
        non_empty = [l for l in sec_lines if l.strip()]
        is_divider_only = (
            len(non_empty) == 1
            and _HEADING_LINE_RE.match(non_empty[0]) is not None
            and len(non_empty[0]) <= 120
        )
        if is_divider_only:
            pending_divider_title = title
            pending_divider_lines.extend(non_empty)
            continue

        if pending_divider_lines:
            combined_body = "\n".join(pending_divider_lines + [""] + sec_lines).strip()
            combined_title = (
                f"{pending_divider_title} > {title}"
                if pending_divider_title and pending_divider_title not in title
                else title
            )
            merged_sections.append((combined_title, combined_body))
            pending_divider_lines = []
            pending_divider_title = ""
        else:
            merged_sections.append((title, "\n".join(sec_lines).strip()))

    if pending_divider_lines:
        merged_sections.append((pending_divider_title or "Section", "\n".join(pending_divider_lines).strip()))

    return merged_sections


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
        pieces: list[str] = []
        start = 0
        while start < len(text):
            end = min(start + chunk_size, len(text))
            pieces.append(text[start:end].strip())
            start = end
        return [p for p in pieces if p]

    raw_parts = text.split(sep)
    if sep == "\n### ":
        parts = [raw_parts[0]] + ["### " + p for p in raw_parts[1:]]
        joiner = "\n\n"
    else:
        parts = raw_parts
        joiner = sep

    remaining_seps = separators[separators.index(sep) + 1 :]
    chunks: list[str] = []
    current = ""

    for part in parts:
        cleaned_part = part.strip() if sep != "\n### " else part.rstrip()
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


def _split_oversized_atomic(seg_text: str, chunk_size: int) -> list[str]:
    """
    Split an oversized fenced code block or pipe table cleanly across line boundaries,
    preserving fence delimiters on code splits and header+separator rows on table splits.
    """
    lines = seg_text.splitlines()
    if not lines:
        return []

    is_code = lines[0].strip().startswith("```")
    if is_code:
        open_fence = lines[0].strip()
        inner_lines = lines[1:-1] if len(lines) >= 2 and lines[-1].strip().startswith("```") else lines[1:]
        inner_budget = max(120, chunk_size - len(open_fence) - 6)
        raw_parts = _split_segments_raw("\n".join(inner_lines), inner_budget, ["\n", " "])
        return [f"{open_fence}\n{part.rstrip()}\n```" for part in raw_parts if part.strip()]

    # Check if Markdown pipe table with separator row at index 1
    is_table = (
        len(lines) >= 2
        and lines[0].strip().startswith("|")
        and re.match(r"^\|[\s:\-\|]+\|$", lines[1].strip()) is not None
    )
    if is_table:
        header_block = f"{lines[0]}\n{lines[1]}"
        body_lines = lines[2:]
        if not body_lines:
            return [seg_text]
        row_budget = max(120, chunk_size - len(header_block) - 2)
        raw_rows = _split_segments_raw("\n".join(body_lines), row_budget, ["\n", " "])
        return [f"{header_block}\n{part}" for part in raw_rows if part.strip()]

    return _split_segments_raw(seg_text, chunk_size, ["\n", " "])


def _extract_word_safe_tail(text: str, overlap_size: int) -> str:
    """Return trailing context up to overlap_size characters aligned to a word/line boundary."""
    if overlap_size <= 0 or not text:
        return ""
    if len(text) <= overlap_size:
        return text

    tail = text[-overlap_size:]
    match = re.search(r"\s+", tail)
    if match and match.end() < len(tail):
        return tail[match.end() :].strip()
    return ""


def _pack_units(units: list[str], chunk_size: int) -> list[str]:
    """Greedily pack adjacent small units within a single section up to chunk_size."""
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


def _chunk_single_section(
    section_title: str,
    section_text: str,
    chunk_size: int,
    chunk_overlap: int,
) -> list[str]:
    """Chunk one self-contained section without mixing adjacent slides/sections."""
    segments = _tokenize_atomic_blocks(section_text.strip())
    max_atomic = int(chunk_size * _MAX_ATOMIC_MULTIPLIER)

    # Step 1: Bind short lead-in captions to immediately following atomic block
    bound_segments: list[tuple[str, bool]] = []
    i = 0
    while i < len(segments):
        seg_text, is_atomic = segments[i]
        if (
            not is_atomic
            and i + 1 < len(segments)
            and segments[i + 1][1]
            and len(seg_text) <= _MAX_CAPTION_CHARS
        ):
            lines_in_cap = [l for l in seg_text.splitlines() if l.strip()]
            is_short_intro = len(lines_in_cap) <= 3 or seg_text.rstrip().endswith(":")
            combined = f"{seg_text}\n\n{segments[i + 1][0]}"
            if is_short_intro and len(combined) <= max_atomic:
                bound_segments.append((combined, True))
                i += 2
                continue
        bound_segments.append((seg_text, is_atomic))
        i += 1

    # Step 2: Split oversized segments cleanly
    raw_units: list[str] = []
    for seg_text, is_atomic in bound_segments:
        if is_atomic and len(seg_text) <= max_atomic:
            raw_units.append(seg_text)
        elif is_atomic:
            raw_units.extend(_split_oversized_atomic(seg_text, chunk_size))
        else:
            raw_units.extend(_split_segments_raw(seg_text, chunk_size, _INNER_SEPARATORS))

    # Step 3: Pack units inside this section only
    packed = _pack_units(raw_units, chunk_size)
    if chunk_overlap <= 0 or len(packed) <= 1:
        return packed

    # Step 4: Apply word-safe overlap strictly within this same section
    overlapped = [packed[0]]
    max_with_overlap = int(chunk_size * 1.2)
    for idx in range(1, len(packed)):
        prev = packed[idx - 1]
        if prev.rstrip().endswith("```") or prev.splitlines()[-1].strip().startswith("|"):
            overlapped.append(packed[idx])
            continue

        tail = _extract_word_safe_tail(prev, chunk_overlap)
        if not tail:
            overlapped.append(packed[idx])
            continue

        merged = f"{tail}\n\n{packed[idx]}".strip()
        if len(merged) <= max_with_overlap:
            overlapped.append(merged)
        else:
            overlapped.append(packed[idx])

    return overlapped


def _has_pipe_table(text: str) -> bool:
    """Return True if text contains a Markdown pipe table line."""
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("|") and "|" in s[1:]:
            return True
    return False


def _build_search_text(source_name: str, section_title: str, chunk_text: str, max_chars: int = 1050) -> str:
    """
    Build breadcrumb-enriched text for vector + BM25 indexing while keeping
    dense text well within all-MiniLM-L6-v2's 256-WordPiece-token limit.
    """
    crumb_parts = [p for p in (source_name.strip(), section_title.strip()) if p]
    if not crumb_parts:
        return chunk_text[:max_chars]

    # Avoid duplicating heading when chunk already starts with the exact section title
    header = f"[{' | '.join(crumb_parts)}]"
    full = f"{header}\n{chunk_text}"
    if len(full) <= max_chars:
        return full
    # Trim trailing text safely at whitespace so breadcrumb never gets cut off
    allowed_body = max(120, max_chars - len(header) - 1)
    body_slice = chunk_text[:allowed_body]
    last_space = body_slice.rfind(" ")
    if last_space > allowed_body * 0.7:
        body_slice = body_slice[:last_space]
    return f"{header}\n{body_slice.strip()}"


def split_structured(
    text: str,
    source_name: str = "",
    chunk_size: int = 850,
    chunk_overlap: int = 140,
) -> list[dict]:
    """
    Split Markdown study notes into structured ChunkRecord dicts:
      - chunk_index: int
      - text: clean formatted Markdown for LLM context & UI display
      - search_text: breadcrumb-prefixed text capped for 256-token embeddings
      - section_title: active heading/slide breadcrumb
      - has_code: bool
      - has_table: bool
    """
    if not text or not text.strip():
        return []

    sections = _split_into_sections(text.strip())
    records: list[dict] = []
    idx = 0

    for section_title, section_body in sections:
        sec_chunks = _chunk_single_section(section_title, section_body, chunk_size, chunk_overlap)
        for chunk_text in sec_chunks:
            cleaned = chunk_text.strip()
            if not cleaned:
                continue
            records.append({
                "chunk_index": idx,
                "text": cleaned,
                "search_text": _build_search_text(source_name, section_title, cleaned),
                "section_title": section_title,
                "has_code": "```" in cleaned,
                "has_table": _has_pipe_table(cleaned),
            })
            idx += 1

    return records


def split_text(text: str, chunk_size: int = 850, chunk_overlap: int = 140) -> list[str]:
    """
    Split Markdown text into semantic chunks suitable for RAG embedding.
    Preserves slide/section boundaries, atomic code fences & Markdown tables,
    and word-aligned within-section overlap.
    """
    return [
        rec["text"]
        for rec in split_structured(
            text,
            source_name="",
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
        )
    ]
