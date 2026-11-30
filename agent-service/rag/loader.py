"""
Document loaders for the RAG pipeline.
Downloads files from URLs and extracts structured Markdown from:
  - PDF (.pdf) via pymupdf4llm (tables, headings, lists, code blocks, reading order)
  - Word (.docx, .doc) via python-docx / legacy-doc (in-order paragraphs & tables,
    nested lists, headings, code blocks, non-fallback textboxes, SmartArt, OMML math)
  - PowerPoint (.pptx, .ppt) via python-pptx / olefile (spatial reading order, group shapes,
    diagrams/SmartArt, tables, charts, nested bullets, code blocks, math, deduplicated notes)
  - Plain text (.txt) with encoding detection

Images and OCR are intentionally skipped to keep memory under 512MB RAM.
"""

import asyncio
from collections import Counter
import gc
from html.parser import HTMLParser
import logging
import os
import re
import struct
import tempfile
import textwrap
import unicodedata
import xml.etree.ElementTree as ET
import zipfile

import httpx
import olefile
import pymupdf
import pymupdf4llm
from docx import Document as DocxDocument
from docx.oxml.ns import qn
from docx.table import Table as DocxTable
from docx.text.paragraph import Paragraph as DocxParagraph
import legacy_doc
from pptx import Presentation
from pptx.enum.shapes import MSO_SHAPE_TYPE, PP_PLACEHOLDER

logger = logging.getLogger(__name__)

ALLOWED_EXTENSIONS = {".pdf", ".docx", ".doc", ".pptx", ".ppt", ".txt"}

# XML namespaces used across DOCX and PPTX DrawingML / MathML
_NS_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_NS_A = "http://schemas.openxmlformats.org/drawingml/2006/main"
_NS_P = "http://schemas.openxmlformats.org/presentationml/2006/main"
_NS_M = "http://schemas.openxmlformats.org/officeDocument/2006/math"
_NS_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_NS_MC = "http://schemas.openxmlformats.org/markup-compatibility/2006"
_NS_DGM = "http://schemas.openxmlformats.org/drawingml/2006/diagram"

_PUA_GLYPH_MAP = {
    "\uf0e0": "-> ",
    "\uf0e8": "-> ",
    "\uf0e7": "-> ",
    "\uf0a7": "- ",
    "\uf0b7": "- ",
    "\uf0d8": "- ",
    "\uf076": "- ",
    "\uf0fc": "✓ ",
    "\uf0fe": "✓ ",
}

MONOSPACE_FONT_KEYWORDS = (
    "consolas",
    "courier",
    "monospace",
    "mono",
    "lucida console",
    "monaco",
    "menlo",
    "fira code",
    "jetbrains",
    "source code",
    "cascadia",
    "inconsolata",
    "hack",
    "andale",
    "anonymous",
    "fixedsys",
    "terminal",
)

_PAGE_COUNTER_RE = re.compile(
    r"^\s*(?:(?:page|slide)\s+\d+(?:\s*(?:of|/)\s*\d+)?|\d+\s*/\s*\d+)\s*$",
    re.IGNORECASE,
)

# Operator unicode hints for OMML <m:nary>
_NARY_DEFAULT_CHAR = "\u2211"


# Shared Formatting & Cleanup Helpers
def _is_monospace_font(font_name: str | None) -> bool:
    """Return True if a font face name corresponds to a monospace/code font."""
    if not font_name:
        return False
    lowered = font_name.strip().lower()
    return any(kw in lowered for kw in MONOSPACE_FONT_KEYWORDS)


def _normalize_whitespace_inline(text: str) -> str:
    """Normalize non-breaking / zero-width / PUA symbols & Unicode math italics inside inline text."""
    out = (
        text.replace("\xa0", " ")
        .replace("\u200b", "")
        .replace("\ufeff", "")
        .replace("\x0b", "\n")
    )
    for k, v in _PUA_GLYPH_MAP.items():
        if k in out:
            out = out.replace(k + " ", v).replace(k, v)
    # Normalize Unicode Mathematical Alphanumeric Symbols (U+1D400..U+1D7FF, e.g. 𝑅 -> R)
    # without altering normal superscripts like ² or ° elsewhere
    if any("\U0001d400" <= ch <= "\U0001d7ff" for ch in out):
        out = "".join(
            unicodedata.normalize("NFKC", ch) if "\U0001d400" <= ch <= "\U0001d7ff" else ch
            for ch in out
        )
    return out

# Clean Markdown
def _clean_markdown(text: str) -> str:
    """Normalize line endings, PUA symbols, and excessive vertical whitespace cleanly."""
    if not text:
        return ""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _normalize_whitespace_inline(text)
    lines = [line.rstrip() for line in text.split("\n")]
    cleaned = "\n".join(lines)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def _flush_code_buffer(code_lines: list[str], out_lines: list[str]) -> None:
    """Flush accumulated monospace lines as a dedented fenced Markdown code block."""
    if not code_lines:
        return
    # Trim leading/trailing completely blank lines inside the code block
    while code_lines and not code_lines[0].strip():
        code_lines.pop(0)
    while code_lines and not code_lines[-1].strip():
        code_lines.pop()
    if not code_lines:
        return

    # Short monospace section headers like "Output:" shouldn't get an empty code fence
    if len(code_lines) == 1:
        single = code_lines[0].strip()
        if single.endswith(":") and len(single) <= 30 and not any(c in single for c in "()[]{}=;<>#"):
            out_lines.append(f"**{single}**")
            code_lines.clear()
            return

    dedented = textwrap.dedent("\n".join(code_lines)).rstrip()
    out_lines.append(f"\n```\n{dedented}\n```\n")
    code_lines.clear()


def _table_to_markdown(rows: list[list[str]]) -> str:
    """Convert a 2D table of strings into a clean GitHub-flavored Markdown table."""
    if not rows:
        return ""
    max_cols = max((len(r) for r in rows), default=0)
    if max_cols == 0:
        return ""

    normalized_rows: list[list[str]] = []
    for row in rows:
        padded = list(row) + [""] * (max_cols - len(row))
        cleaned_cells = []
        for cell in padded:
            c = _normalize_whitespace_inline(cell).replace("\r\n", "\n").replace("\r", "\n")
            c = re.sub(r"\s*\n+\s*", "<br>", c.strip())
            c = c.replace("|", "\\|")
            cleaned_cells.append(c)
        if any(cleaned_cells):
            normalized_rows.append(cleaned_cells)

    if not normalized_rows:
        return ""

    header = "| " + " | ".join(normalized_rows[0]) + " |"
    separator = "| " + " | ".join(["---"] * max_cols) + " |"
    body = ["| " + " | ".join(r) + " |" for r in normalized_rows[1:]]
    return "\n".join([header, separator, *body])


def _strip_repeating_boilerplate(sections: list[str], min_sections: int = 3) -> list[str]:
    """
    Remove repeating slide/page headers, footers, and standalone counters
    across multi-page/multi-slide documents without dropping first-seen context.
    """
    if len(sections) < min_sections:
        # Still remove standalone page counters like "1 / 100" outside code blocks
        cleaned_short = []
        for sec in sections:
            cleaned_short.append(_filter_section_lines(sec, set(), set()))
        return cleaned_short

    line_page_freq: Counter[str] = Counter()
    for sec in sections:
        in_code = False
        seen_on_page: set[str] = set()
        for raw_line in sec.splitlines():
            stripped = raw_line.strip()
            if stripped.startswith("```"):
                in_code = not in_code
                continue
            if in_code or not stripped:
                continue
            if stripped.startswith("|") or stripped.startswith("# Slide"):
                continue
            if len(stripped) <= 120:
                seen_on_page.add(stripped)
        for line in seen_on_page:
            line_page_freq[line] += 1

    threshold = max(3, int(len(sections) * 0.4))
    repeating = {line for line, count in line_page_freq.items() if count >= threshold}
    seen_once: set[str] = set()
    return [_filter_section_lines(sec, repeating, seen_once) for sec in sections]


def _filter_section_lines(
    section: str,
    repeating: set[str],
    seen_once: set[str],
) -> str:
    """Filter standalone page numbers and repeated header/footer boilerplate from one section."""
    kept: list[str] = []
    in_code = False
    for line in section.splitlines():
        stripped = line.strip()
        if stripped.startswith("```"):
            in_code = not in_code
            kept.append(line)
            continue
        if in_code:
            kept.append(line)
            continue
        if _PAGE_COUNTER_RE.match(stripped):
            continue
        if stripped in repeating:
            if stripped not in seen_once:
                seen_once.add(stripped)
                kept.append(line)
            continue
        kept.append(line)
    return "\n".join(kept)


# ---------------------------------------------------------------------------
# Shared OOXML Math (OMML) Converter
# ---------------------------------------------------------------------------

def _omml_to_text(node: ET.Element) -> str:
    """Recursively convert an OOXML <m:oMath> / <m:oMathPara> subtree to readable math text."""
    tag = node.tag.split("}")[-1]

    if tag == "t":
        return _normalize_whitespace_inline(node.text or "")

    if tag == "r":
        return "".join(_omml_to_text(child) for child in node)

    if tag == "f":
        # Fraction: <m:num> / <m:den>
        num_el = node.find(f"{{{_NS_M}}}num")
        den_el = node.find(f"{{{_NS_M}}}den")
        num = _omml_to_text(num_el).strip() if num_el is not None else ""
        den = _omml_to_text(den_el).strip() if den_el is not None else ""
        num_fmt = f"({num})" if (" " in num or "+" in num or "-" in num) else num
        den_fmt = f"({den})" if (" " in den or "+" in den or "-" in den) else den
        return f"{num_fmt} / {den_fmt}"

    if tag == "sSup":
        base_el = node.find(f"{{{_NS_M}}}e")
        sup_el = node.find(f"{{{_NS_M}}}sup")
        base = _omml_to_text(base_el).strip() if base_el is not None else ""
        sup = _omml_to_text(sup_el).strip() if sup_el is not None else ""
        sup_fmt = f"^({sup})" if len(sup) > 1 else f"^{sup}"
        return f"{base}{sup_fmt}"

    if tag == "sSub":
        base_el = node.find(f"{{{_NS_M}}}e")
        sub_el = node.find(f"{{{_NS_M}}}sub")
        base = _omml_to_text(base_el).strip() if base_el is not None else ""
        sub = _omml_to_text(sub_el).strip() if sub_el is not None else ""
        sub_fmt = f"_({sub})" if len(sub) > 1 else f"_{sub}"
        return f"{base}{sub_fmt}"

    if tag == "sSubSup":
        base_el = node.find(f"{{{_NS_M}}}e")
        sub_el = node.find(f"{{{_NS_M}}}sub")
        sup_el = node.find(f"{{{_NS_M}}}sup")
        base = _omml_to_text(base_el).strip() if base_el is not None else ""
        sub = _omml_to_text(sub_el).strip() if sub_el is not None else ""
        sup = _omml_to_text(sup_el).strip() if sup_el is not None else ""
        return f"{base}_({sub})^({sup})"

    if tag == "sPre":
        sub_el = node.find(f"{{{_NS_M}}}sub")
        sup_el = node.find(f"{{{_NS_M}}}sup")
        base_el = node.find(f"{{{_NS_M}}}e")
        sub = _omml_to_text(sub_el).strip() if sub_el is not None else ""
        sup = _omml_to_text(sup_el).strip() if sup_el is not None else ""
        base = _omml_to_text(base_el).strip() if base_el is not None else ""
        prefix = ""
        if sub:
            prefix += f"_{sub}"
        if sup:
            prefix += f"^{sup}"
        return f"{prefix}{base}"

    if tag == "rad":
        deg_el = node.find(f"{{{_NS_M}}}deg")
        base_el = node.find(f"{{{_NS_M}}}e")
        deg = _omml_to_text(deg_el).strip() if deg_el is not None else ""
        base = _omml_to_text(base_el).strip() if base_el is not None else ""
        return f"root[{deg}]({base})" if deg else f"sqrt({base})"

    if tag == "nary":
        pr = node.find(f"{{{_NS_M}}}naryPr")
        chr_el = pr.find(f"{{{_NS_M}}}chr") if pr is not None else None
        op = chr_el.get(f"{{{_NS_M}}}val", _NARY_DEFAULT_CHAR) if chr_el is not None else _NARY_DEFAULT_CHAR
        sub_el = node.find(f"{{{_NS_M}}}sub")
        sup_el = node.find(f"{{{_NS_M}}}sup")
        base_el = node.find(f"{{{_NS_M}}}e")
        sub = _omml_to_text(sub_el).strip() if sub_el is not None else ""
        sup = _omml_to_text(sup_el).strip() if sup_el is not None else ""
        base = _omml_to_text(base_el).strip() if base_el is not None else ""
        bounds = ""
        if sub:
            bounds += f"_({sub})"
        if sup:
            bounds += f"^({sup})"
        return f"{op}{bounds} {base}".strip()

    if tag == "d":
        pr = node.find(f"{{{_NS_M}}}dPr")
        beg_el = pr.find(f"{{{_NS_M}}}begChr") if pr is not None else None
        end_el = pr.find(f"{{{_NS_M}}}endChr") if pr is not None else None
        beg = beg_el.get(f"{{{_NS_M}}}val", "(") if beg_el is not None else "("
        end = end_el.get(f"{{{_NS_M}}}val", ")") if end_el is not None else ")"
        inner = ", ".join(
            _omml_to_text(e).strip()
            for e in node.findall(f"{{{_NS_M}}}e")
        )
        return f"{beg}{inner}{end}"

    if tag == "func":
        fname_el = node.find(f"{{{_NS_M}}}fName")
        base_el = node.find(f"{{{_NS_M}}}e")
        fname = _omml_to_text(fname_el).strip() if fname_el is not None else ""
        base = _omml_to_text(base_el).strip() if base_el is not None else ""
        return f"{fname}({base})"

    if tag == "m":
        rows = []
        for mr in node.findall(f"{{{_NS_M}}}mr"):
            cells = [_omml_to_text(e).strip() for e in mr.findall(f"{{{_NS_M}}}e")]
            rows.append(", ".join(cells))
        return "[" + "; ".join(rows) + "]"

    if tag == "eqArr":
        eqs = [_omml_to_text(e).strip() for e in node.findall(f"{{{_NS_M}}}e")]
        return " ; ".join(eq for eq in eqs if eq)

    # Ignore property blocks (m:rPr, m:fPr, etc.), recurse into structural containers
    if tag.endswith("Pr"):
        return ""

    return "".join(_omml_to_text(child) for child in node)


# ---------------------------------------------------------------------------
# Magic Byte & Container Inspection
# ---------------------------------------------------------------------------

def _sniff_magic(path: str) -> str:
    """Detect the actual file format from header bytes to handle misnamed files safely."""
    with open(path, "rb") as f:
        head = f.read(512)
    if not head:
        return "empty"
    if head.startswith(b"%PDF"):
        return "pdf"
    if head.startswith(b"PK\x03\x04") or head.startswith(b"PK\x05\x06"):
        return "zip"
    if head.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        return "ole2"
    stripped = head.lstrip()
    if stripped.startswith(b"{\\rtf"):
        return "rtf"
    lowered = stripped[:128].lower()
    if lowered.startswith(b"<!doctype html") or lowered.startswith(b"<html"):
        return "html"
    return "text"


class _HTMLTextExtractor(HTMLParser):
    """Minimal stdlib HTML-to-text helper for HTML-saved .doc files."""

    def __init__(self) -> None:
        super().__init__()
        self._parts: list[str] = []
        self._skip = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in ("script", "style"):
            self._skip = True
        elif t in ("p", "div", "br", "tr", "li", "h1", "h2", "h3", "h4", "h5", "h6"):
            self._parts.append("\n")
        elif t in ("td", "th"):
            self._parts.append(" | ")

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in ("script", "style"):
            self._skip = False

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self._parts.append(data)

    def get_text(self) -> str:
        return _clean_markdown("".join(self._parts))


_RTF_SKIP_DESTS = frozenset({
    "fonttbl", "colortbl", "stylesheet", "info", "pict",
    "object", "header", "footer", "footnote", "listtable",
    "listoverridetable", "revtbl", "rsidtbl", "generator",
})


def _extract_rtf_text(raw: bytes) -> str:
    """Single-pass pure-Python RTF text extractor for RTF files saved as .doc."""
    text = raw.decode("cp1252", errors="ignore")
    out: list[str] = []
    # Stack tracks whether each brace group's destination is skipped
    skip_stack: list[bool] = [False]
    i = 0
    n = len(text)

    while i < n:
        ch = text[i]
        if ch == "{":
            skip_stack.append(skip_stack[-1])
            i += 1
        elif ch == "}":
            if len(skip_stack) > 1:
                skip_stack.pop()
            i += 1
        elif ch == "\\":
            i += 1
            if i >= n:
                break
            esc = text[i]
            if esc in ("\\", "{", "}"):
                if not skip_stack[-1]:
                    out.append(esc)
                i += 1
            elif esc == "*":
                skip_stack[-1] = True
                i += 1
            elif esc == "'":
                hex_bytes = text[i + 1 : i + 3]
                if len(hex_bytes) == 2:
                    try:
                        decoded = bytes.fromhex(hex_bytes).decode("cp1252", errors="ignore")
                        if not skip_stack[-1]:
                            out.append(decoded)
                    except ValueError:
                        pass
                i += 3
            elif esc in ("\r", "\n"):
                if not skip_stack[-1]:
                    out.append("\n")
                i += 1
            elif esc.isalpha():
                word_start = i
                while i < n and text[i].isalpha():
                    i += 1
                word = text[word_start:i]
                # Optional numeric parameter
                if i < n and (text[i] == "-" or text[i].isdigit()):
                    if text[i] == "-":
                        i += 1
                    while i < n and text[i].isdigit():
                        i += 1
                # One optional trailing space delimiter belongs to the control word
                if i < n and text[i] == " ":
                    i += 1

                if word in _RTF_SKIP_DESTS:
                    skip_stack[-1] = True
                elif not skip_stack[-1]:
                    if word in ("par", "line"):
                        out.append("\n")
                    elif word == "tab":
                        out.append("\t")
                    elif word == "emdash":
                        out.append("—")
                    elif word == "endash":
                        out.append("–")
            else:
                i += 1
        elif ch in ("\r", "\n"):
            i += 1
        else:
            if not skip_stack[-1]:
                out.append(ch)
            i += 1

    return _clean_markdown("".join(out))


# ---------------------------------------------------------------------------
# PDF Extractor
# ---------------------------------------------------------------------------

def _extract_pdf(path: str) -> str:
    """
    Extract structured Markdown (headings, tables, lists, fenced code) from PDF
    using pymupdf4llm with images disabled to keep RAM low.
    """
    doc = pymupdf.open(path)
    try:
        if doc.is_encrypted:
            if not doc.authenticate(""):
                raise ValueError("PDF is password-protected/encrypted and cannot be parsed.")

        total_pages = len(doc)
        if total_pages == 0:
            raise ValueError("PDF contains zero pages.")

        page_chunks = pymupdf4llm.to_markdown(
            doc,
            page_chunks=True,
            ignore_images=True,
            table_strategy="lines_strict",
            margins=0,
            show_progress=False,
        )

        pages = [chunk.get("text", "") for chunk in page_chunks]
        cleaned_pages = _strip_repeating_boilerplate(pages)
        result = _clean_markdown("\n\n".join(p for p in cleaned_pages if p.strip()))

        if not result:
            raise ValueError(
                "No extractable text found in PDF (file may contain only scanned/embedded images)."
            )
        return result
    finally:
        doc.close()
        pymupdf.TOOLS.store_shrink(100)
        gc.collect()


# ---------------------------------------------------------------------------
# Word (DOCX & DOC) Extractors
# ---------------------------------------------------------------------------

def _load_docx_numbering_formats(doc: DocxDocument) -> dict[tuple[str, int], str]:
    """
    Parse word/numbering.xml to map (numId, ilvl) -> 'ordered' or 'bullet'.
    Handles Word 'List Paragraph' style accurately.
    """
    mapping: dict[tuple[str, int], str] = {}
    try:
        numbering_part = doc.part.numbering_part
    except (NotImplementedError, AttributeError, KeyError):
        return mapping

    if numbering_part is None:
        return mapping

    root = numbering_part._element
    abstract_levels: dict[str, dict[int, str]] = {}

    for abs_num in root.findall(qn("w:abstractNum")):
        abs_id = abs_num.get(qn("w:abstractNumId"))
        if abs_id is None:
            continue
        lvl_map: dict[int, str] = {}
        for lvl in abs_num.findall(qn("w:lvl")):
            ilvl_str = lvl.get(qn("w:ilvl"), "0")
            try:
                ilvl = int(ilvl_str)
            except ValueError:
                ilvl = 0
            num_fmt_el = lvl.find(qn("w:numFmt"))
            fmt = num_fmt_el.get(qn("w:val"), "bullet") if num_fmt_el is not None else "bullet"
            lvl_map[ilvl] = "bullet" if fmt in ("bullet", "none") else "ordered"
        abstract_levels[abs_id] = lvl_map

    for num_el in root.findall(qn("w:num")):
        num_id = num_el.get(qn("w:numId"))
        abs_ref = num_el.find(qn("w:abstractNumId"))
        if num_id is None or abs_ref is None:
            continue
        abs_id = abs_ref.get(qn("w:val"))
        for ilvl, kind in abstract_levels.get(abs_id, {}).items():
            mapping[(num_id, ilvl)] = kind

    return mapping


def _get_docx_run_font(run_el: ET.Element, para_style) -> str | None:
    """Resolve effective font name on a Word <w:r> element or fallback paragraph style."""
    rpr = run_el.find(f"{{{_NS_W}}}rPr")
    if rpr is not None:
        rfonts = rpr.find(f"{{{_NS_W}}}rFonts")
        if rfonts is not None:
            for attr in ("ascii", "hAnsi", "cs"):
                val = rfonts.get(f"{{{_NS_W}}}{attr}")
                if val:
                    return val
    if para_style is not None:
        try:
            if para_style.font and para_style.font.name:
                return para_style.font.name
        except AttributeError:
            pass
    return None


def _extract_docx_run_text(run_el: ET.Element) -> str:
    """Extract text, tabs, and breaks from a Word <w:r> XML element preserving indentation."""
    parts: list[str] = []
    for child in run_el:
        tag = child.tag.split("}")[-1]
        if tag == "t" or tag == "delText":
            parts.append(child.text or "")
        elif tag == "tab":
            parts.append("    ")
        elif tag in ("br", "cr"):
            parts.append("\n")
    return _normalize_whitespace_inline("".join(parts))


def _extract_docx_paragraph_payload(
    para_el: ET.Element,
    para_style,
) -> tuple[str, bool, list[ET.Element]]:
    """
    Parse one Word <w:p> element into:
      - formatted inline text (wrapping mixed inline code in backticks, math via OMML)
      - is_whole_code_block (True if every non-whitespace span uses monospace or code style)
      - list of non-fallback <w:txbxContent> elements embedded inside shapes in this paragraph
    """
    style_name = (para_style.name if para_style else "") or ""
    style_is_code = "code" in style_name.lower() or "verbatim" in style_name.lower()
    style_font_mono = False
    if para_style is not None:
        try:
            style_font_mono = _is_monospace_font(para_style.font.name)
        except AttributeError:
            pass

    segments: list[tuple[str, bool]] = []  # (text, is_mono)
    textbox_elements: list[ET.Element] = []

    def _walk(node: ET.Element) -> None:
        tag = node.tag.split("}")[-1]
        ns = node.tag.split("}")[0].lstrip("{")

        # Skip Word's VML mc:Fallback copy of shapes so textboxes never extract twice
        if ns == _NS_MC and tag == "Fallback":
            return

        if tag == "txbxContent":
            textbox_elements.append(node)
            return

        if ns == _NS_M and tag in ("oMathPara", "oMath"):
            math_txt = _omml_to_text(node)
            if math_txt:
                segments.append((math_txt, False))
            return

        if ns == _NS_W and tag == "r":
            txt = _extract_docx_run_text(node)
            if txt:
                font_name = _get_docx_run_font(node, para_style)
                is_mono = style_is_code or _is_monospace_font(font_name)
                segments.append((txt, is_mono))
            # A run can still contain <w:drawing> shapes/textboxes inside it
            for child in node:
                if child.tag.split("}")[-1] in ("drawing", "pict", "AlternateContent"):
                    _walk(child)
            return

        for child in node:
            _walk(child)

    _walk(para_el)

    raw_text = "".join(t for t, _ in segments)
    if not raw_text.strip():
        return "", False, textbox_elements

    non_ws_flags = [is_mono for t, is_mono in segments if t.strip()]
    all_mono = bool(non_ws_flags) and (style_is_code or style_font_mono or all(non_ws_flags))

    if all_mono:
        return raw_text.rstrip(), True, textbox_elements

    # Mixed prose + inline code spans: wrap contiguous mono spans cleanly in backticks
    has_any_mono = any(non_ws_flags)
    if has_any_mono:
        out_inline: list[str] = []
        i = 0
        while i < len(segments):
            txt, is_mono = segments[i]
            if is_mono and txt.strip():
                span_buf = [txt]
                while i + 1 < len(segments) and segments[i + 1][1]:
                    i += 1
                    span_buf.append(segments[i][0])
                combined = "".join(span_buf)
                lead = combined[: len(combined) - len(combined.lstrip())]
                trail = combined[len(combined.rstrip()):]
                core = combined.strip().replace("`", "'")
                out_inline.append(f"{lead}`{core}`{trail}")
            else:
                out_inline.append(txt)
            i += 1
        return "".join(out_inline).strip(), False, textbox_elements

    return raw_text.strip(), False, textbox_elements


def _extract_docx_table(table: DocxTable) -> str:
    """Extract a Word table into Markdown, deduplicating horizontally/vertically merged cells."""
    rows: list[list[str]] = []
    for row in table.rows:
        seen_tcs: set[int] = set()
        cells: list[str] = []
        for cell in row.cells:
            tc_id = id(cell._tc)
            if tc_id in seen_tcs:
                continue
            seen_tcs.add(tc_id)

            # Check vertical merge continuation (<w:vMerge/> without val="restart")
            tc_pr = cell._tc.find(qn("w:tcPr"))
            if tc_pr is not None:
                vmerge = tc_pr.find(qn("w:vMerge"))
                if vmerge is not None and vmerge.get(qn("w:val")) != "restart":
                    cells.append("")
                    continue

            cell_lines = []
            for p in cell.paragraphs:
                txt, _, _ = _extract_docx_paragraph_payload(p._p, p.style)
                if txt.strip():
                    cell_lines.append(txt.strip())
            cells.append("\n".join(cell_lines))
        rows.append(cells)
    return _table_to_markdown(rows)


def _extract_docx_smartart(doc: DocxDocument) -> list[str]:
    """Extract any SmartArt diagram text stored in word/diagrams/data*.xml parts."""
    diagrams: list[str] = []
    try:
        package = doc.part.package
        for part in package.parts:
            if "diagrams/data" in str(part.partname) and str(part.partname).endswith(".xml"):
                root = ET.fromstring(part.blob)
                items = []
                for p in root.findall(f".//{{{_NS_A}}}p"):
                    txt = "".join(t.text or "" for t in p.findall(f".//{{{_NS_A}}}t")).strip()
                    if txt:
                        items.append(txt)
                if items:
                    diagrams.append("[Diagram]\n" + "\n".join(f"- {item}" for item in items))
    except Exception as e:
        logger.debug(f"SmartArt inspection skipped in DOCX: {e}")
    return diagrams


def _extract_docx(path: str) -> str:
    """
    Extract structured Markdown from a DOCX file preserving:
    headings, bullet & numbered lists with nesting, monospace code blocks,
    tables in exact document order, non-fallback textboxes/shapes, SmartArt, and math.
    """
    magic = _sniff_magic(path)
    if magic != "zip":
        return _extract_doc_fallback_by_magic(path, magic)

    try:
        doc = DocxDocument(path)
    except zipfile.BadZipFile as e:
        raise ValueError(f"Corrupt or invalid DOCX archive: {e}") from e

    num_formats = _load_docx_numbering_formats(doc)
    out_lines: list[str] = []
    code_buffer: list[str] = []
    list_counters: dict[tuple[str, int], int] = {}

    def _emit_paragraph(para_el: ET.Element, para_style) -> None:
        nonlocal list_counters
        text, is_code, textboxes = _extract_docx_paragraph_payload(para_el, para_style)

        style_name = (para_style.name if para_style else "") or ""
        style_lower = style_name.lower()

        if is_code and text:
            code_buffer.append(text)
        else:
            if code_buffer:
                _flush_code_buffer(code_buffer, out_lines)

            if text:
                # Headings
                heading_level = None
                if style_lower.startswith("heading"):
                    suffix = style_lower.replace("heading", "").strip()
                    if suffix.isdigit():
                        heading_level = min(6, max(1, int(suffix)))
                elif style_lower == "title":
                    heading_level = 1
                elif style_lower == "subtitle":
                    heading_level = 2

                if heading_level is not None:
                    list_counters.clear()
                    out_lines.append(f"{'#' * heading_level} {text}")
                else:
                    # Check OOXML list numbering (<w:numPr>)
                    ppr = para_el.find(f"{{{_NS_W}}}pPr")
                    num_pr = ppr.find(f"{{{_NS_W}}}numPr") if ppr is not None else None
                    if num_pr is not None:
                        num_id_el = num_pr.find(f"{{{_NS_W}}}numId")
                        ilvl_el = num_pr.find(f"{{{_NS_W}}}ilvl")
                        num_id = num_id_el.get(f"{{{_NS_W}}}val", "0") if num_id_el is not None else "0"
                        try:
                            ilvl = int(ilvl_el.get(f"{{{_NS_W}}}val", "0")) if ilvl_el is not None else 0
                        except ValueError:
                            ilvl = 0

                        if num_id != "0":
                            kind = num_formats.get((num_id, ilvl), "bullet")
                            indent = "  " * ilvl
                            if kind == "ordered":
                                # Reset deeper levels when emitting parent level
                                for k in list(list_counters):
                                    if k[0] == num_id and k[1] > ilvl:
                                        del list_counters[k]
                                key = (num_id, ilvl)
                                list_counters[key] = list_counters.get(key, 0) + 1
                                out_lines.append(f"{indent}{list_counters[key]}. {text}")
                            else:
                                out_lines.append(f"{indent}- {text}")
                        else:
                            out_lines.append(text)
                    elif "list bullet" in style_lower:
                        out_lines.append(f"- {text}")
                    elif "list number" in style_lower:
                        out_lines.append(f"1. {text}")
                    else:
                        out_lines.append(text)

        # Extract any textboxes/shapes anchored to this paragraph
        if textboxes:
            if code_buffer:
                _flush_code_buffer(code_buffer, out_lines)
            for txbx in textboxes:
                box_lines: list[str] = []
                for child in txbx:
                    ctag = child.tag.split("}")[-1]
                    if ctag == "p":
                        t_txt, t_code, _ = _extract_docx_paragraph_payload(child, None)
                        if t_txt:
                            box_lines.append(f"```\n{textwrap.dedent(t_txt)}\n```" if t_code else t_txt)
                    elif ctag == "tbl":
                        tbl_rows = []
                        for tr in child.findall(f"{{{_NS_W}}}tr"):
                            row_cells = []
                            for tc in tr.findall(f"{{{_NS_W}}}tc"):
                                p_texts = []
                                for tp in tc.findall(f"{{{_NS_W}}}p"):
                                    tp_txt, _, _ = _extract_docx_paragraph_payload(tp, None)
                                    if tp_txt.strip():
                                        p_texts.append(tp_txt.strip())
                                row_cells.append("\n".join(p_texts))
                            tbl_rows.append(row_cells)
                        md_tbl = _table_to_markdown(tbl_rows)
                        if md_tbl:
                            box_lines.append(md_tbl)
                if box_lines:
                    out_lines.append("[Shape Text]\n" + "\n".join(box_lines))

    for item in doc.iter_inner_content():
        if isinstance(item, DocxParagraph):
            _emit_paragraph(item._p, item.style)
        elif isinstance(item, DocxTable):
            _flush_code_buffer(code_buffer, out_lines)
            list_counters.clear()
            md_table = _extract_docx_table(item)
            if md_table:
                out_lines.append("")
                out_lines.append(md_table)
                out_lines.append("")

    _flush_code_buffer(code_buffer, out_lines)

    smartart = _extract_docx_smartart(doc)
    if smartart:
        out_lines.extend(smartart)

    result = _clean_markdown("\n\n".join(line for line in out_lines if line is not None))
    if not result:
        raise ValueError("No extractable text found in DOCX file.")
    return result


def _extract_doc_fallback_by_magic(path: str, magic: str) -> str:
    """Route misnamed .doc / .docx files based on actual file signature."""
    if magic == "empty":
        raise ValueError("Document file is empty.")
    if magic == "pdf":
        return _extract_pdf(path)
    if magic == "zip":
        return _extract_docx(path)
    if magic == "ole2":
        return _extract_legacy_doc(path)
    with open(path, "rb") as f:
        raw = f.read()
    if magic == "rtf":
        text = _extract_rtf_text(raw)
        if text:
            return text
        raise ValueError("No readable text found in RTF/DOC file.")
    if magic == "html":
        parser = _HTMLTextExtractor()
        parser.feed(raw.decode("utf-8", errors="ignore"))
        text = parser.get_text()
        if text:
            return text
        raise ValueError("No readable text found in HTML/DOC file.")
    return _extract_text(path)


def _extract_legacy_doc(path: str) -> str:
    """Extract text from a legacy binary Word 97-2003 (.doc) file using pure-Python legacy-doc."""
    magic = _sniff_magic(path)
    if magic != "ole2":
        return _extract_doc_fallback_by_magic(path, magic)

    with open(path, "rb") as f:
        raw = f.read()

    try:
        res = legacy_doc.extract_text(raw)
        text = _clean_markdown(res.text)
    except Exception as e:
        raise ValueError(f"Failed to parse legacy .doc binary file: {e}") from e

    if not text:
        raise ValueError("No extractable text found in .doc file.")
    return text


# ---------------------------------------------------------------------------
# PowerPoint (PPTX & PPT) Extractors
# ---------------------------------------------------------------------------

def _get_pptx_para_default_font(para_el: ET.Element, shape_el: ET.Element | None) -> str | None:
    """Check paragraph-level <a:defRPr> and shape-level <a:lstStyle> for default font face."""
    ppr = para_el.find(f"{{{_NS_A}}}pPr")
    if ppr is not None:
        def_rpr = ppr.find(f"{{{_NS_A}}}defRPr")
        if def_rpr is not None:
            latin = def_rpr.find(f"{{{_NS_A}}}latin")
            if latin is not None and latin.get("typeface"):
                return latin.get("typeface")

    if shape_el is not None:
        raw_lvl = ppr.get("lvl", "0") if ppr is not None else "0"
        try:
            lvl = int(raw_lvl) + 1
        except (TypeError, ValueError):
            lvl = 1
        lvl_tag = f"{{{_NS_A}}}lvl{min(9, max(1, lvl))}pPr"
        lst_style = shape_el.find(f".//{{{_NS_A}}}lstStyle")
        if lst_style is not None:
            for candidate_tag in (lvl_tag, f"{{{_NS_A}}}defPPr"):
                lvl_el = lst_style.find(candidate_tag)
                if lvl_el is not None:
                    def_rpr = lvl_el.find(f"{{{_NS_A}}}defRPr")
                    if def_rpr is not None:
                        latin = def_rpr.find(f"{{{_NS_A}}}latin")
                        if latin is not None and latin.get("typeface"):
                            return latin.get("typeface")
    return None


def _get_pptx_run_font(run_el: ET.Element, para_default_font: str | None) -> str | None:
    """Resolve font name on a PPTX <a:r> XML element, falling back to paragraph/shape default."""
    rpr = run_el.find(f"{{{_NS_A}}}rPr")
    if rpr is not None:
        latin = rpr.find(f"{{{_NS_A}}}latin")
        if latin is not None and latin.get("typeface"):
            tf = latin.get("typeface")
            if tf and not tf.startswith("+"):
                return tf
    return para_default_font


def _extract_pptx_paragraph(
    para_el: ET.Element,
    shape_el: ET.Element | None,
) -> tuple[str, bool, int, str | None]:
    """
    Parse one PowerPoint <a:p> element.
    Returns (text, is_whole_code_line, indent_level, bullet_kind).
    bullet_kind is 'bullet', 'ordered', or None.
    """
    ppr = para_el.find(f"{{{_NS_A}}}pPr")
    lvl = 0
    bullet_kind: str | None = None
    if ppr is not None:
        try:
            lvl = int(ppr.get("lvl", "0"))
        except ValueError:
            lvl = 0
        if ppr.find(f"{{{_NS_A}}}buNone") is not None:
            bullet_kind = None
        elif ppr.find(f"{{{_NS_A}}}buAutoNum") is not None:
            bullet_kind = "ordered"
        elif ppr.find(f"{{{_NS_A}}}buChar") is not None:
            bullet_kind = "bullet"

    default_font = _get_pptx_para_default_font(para_el, shape_el)
    segments: list[tuple[str, bool]] = []

    for child in para_el:
        tag = child.tag.split("}")[-1]
        ns = child.tag.split("}")[0].lstrip("{")

        if tag in ("m", "oMathPara", "oMath"):
            if tag == "m":
                for om in child.findall(f".//{{{_NS_M}}}oMath"):
                    m_txt = _omml_to_text(om)
                    if m_txt:
                        segments.append((m_txt, False))
            else:
                m_txt = _omml_to_text(child)
                if m_txt:
                    segments.append((m_txt, False))
        elif ns == _NS_A and tag == "r":
            t_el = child.find(f"{{{_NS_A}}}t")
            txt = _normalize_whitespace_inline(t_el.text or "") if t_el is not None else ""
            if txt:
                font_name = _get_pptx_run_font(child, default_font)
                segments.append((txt, _is_monospace_font(font_name)))
        elif ns == _NS_A and tag == "br":
            segments.append(("\n", bool(default_font and _is_monospace_font(default_font))))
        elif ns == _NS_A and tag == "fld":
            t_el = child.find(f"{{{_NS_A}}}t")
            txt = _normalize_whitespace_inline(t_el.text or "") if t_el is not None else ""
            if txt:
                segments.append((txt, False))

    raw = "".join(t for t, _ in segments)
    if not raw.strip():
        return "", False, lvl, bullet_kind

    non_ws_flags = [is_mono for t, is_mono in segments if t.strip()]
    all_mono = bool(non_ws_flags) and all(non_ws_flags)

    if all_mono and bullet_kind is None:
        return raw.rstrip(), True, lvl, None

    if any(non_ws_flags) and not all_mono:
        out_inline: list[str] = []
        i = 0
        while i < len(segments):
            txt, is_mono = segments[i]
            if is_mono and txt.strip():
                span_buf = [txt]
                while i + 1 < len(segments) and segments[i + 1][1]:
                    i += 1
                    span_buf.append(segments[i][0])
                combined = "".join(span_buf)
                lead = combined[: len(combined) - len(combined.lstrip())]
                trail = combined[len(combined.rstrip()):]
                core = combined.strip().replace("`", "'")
                out_inline.append(f"{lead}`{core}`{trail}")
            else:
                out_inline.append(txt)
            i += 1
        return "".join(out_inline).strip(), False, lvl, bullet_kind

    text = raw.strip()
    # Normalize literal bullet glyphs when XML doesn't already mark a bullet
    if bullet_kind is None and text.startswith("• "):
        bullet_kind = "bullet"
        text = text[2:].strip()
    return text, False, lvl, bullet_kind


def _extract_pptx_tx_body(tx_body: ET.Element, shape_el: ET.Element | None) -> list[str]:
    """Extract formatted paragraphs, nested bullets, math, and code blocks from an XML txBody."""
    out_lines: list[str] = []
    code_buffer: list[str] = []
    ordered_counter: dict[int, int] = {}

    for p_el in tx_body.findall(f"{{{_NS_A}}}p"):
        text, is_code, lvl, bullet_kind = _extract_pptx_paragraph(p_el, shape_el)
        if not text:
            if code_buffer:
                # Preserve blank lines strictly inside an ongoing code block
                code_buffer.append("")
            continue

        if is_code:
            ordered_counter.clear()
            code_buffer.append(text)
            continue

        _flush_code_buffer(code_buffer, out_lines)

        indent = "  " * lvl
        if bullet_kind == "bullet":
            ordered_counter.clear()
            out_lines.append(f"{indent}- {text}")
        elif bullet_kind == "ordered":
            for k in list(ordered_counter):
                if k > lvl:
                    del ordered_counter[k]
            ordered_counter[lvl] = ordered_counter.get(lvl, 0) + 1
            out_lines.append(f"{indent}{ordered_counter[lvl]}. {text}")
        else:
            ordered_counter.clear()
            out_lines.append(text)

    _flush_code_buffer(code_buffer, out_lines)
    return out_lines


def _extract_pptx_text_frame(shape) -> list[str]:
    """Extract formatted paragraphs, nested bullets, math, and code blocks from a PPTX text frame."""
    shape_el = shape._element
    tx_body = shape_el.find(f"{{{_NS_P}}}txBody")
    if tx_body is None:
        tx_body = shape.text_frame._txBody
    return _extract_pptx_tx_body(tx_body, shape_el)


def _extract_pptx_table(table) -> str:
    """Extract a PPTX table to Markdown."""
    rows: list[list[str]] = []
    for row in table.rows:
        seen_tcs: set[int] = set()
        cells: list[str] = []
        for cell in row.cells:
            tc_id = id(cell._tc)
            if tc_id in seen_tcs:
                continue
            seen_tcs.add(tc_id)
            cell_lines = []
            for p_el in cell._tc.findall(f".//{{{_NS_A}}}p"):
                txt, _, _, _ = _extract_pptx_paragraph(p_el, None)
                if txt.strip():
                    cell_lines.append(txt.strip())
            cells.append("\n".join(cell_lines))
        rows.append(cells)
    return _table_to_markdown(rows)


def _extract_pptx_chart(chart) -> str:
    """Extract chart title, categories, and data series as structured text."""
    lines: list[str] = []
    try:
        if chart.has_title and chart.chart_title and chart.chart_title.has_text_frame:
            lines.append(f"**Chart:** {chart.chart_title.text_frame.text.strip()}")
        for plot in chart.plots:
            cats = [str(c) for c in (plot.categories or [])]
            if cats:
                lines.append("Categories: " + ", ".join(cats))
            for series in plot.series:
                vals = [str(v) for v in (series.values or [])]
                name = series.name or "Series"
                lines.append(f"- {name}: " + ", ".join(vals))
    except Exception as e:
        logger.debug(f"Could not extract chart details: {e}")
    return "\n".join(lines)


def _extract_pptx_smartart(slide, shape) -> str:
    """Extract text nodes from a SmartArt graphicFrame linked via slide relationships."""
    try:
        rel_ids_el = shape._element.find(f".//{{{_NS_DGM}}}relIds")
        if rel_ids_el is None:
            return ""
        dm_rid = rel_ids_el.get(f"{{{_NS_R}}}dm")
        if not dm_rid or dm_rid not in slide.part.rels:
            return ""
        data_part = slide.part.rels[dm_rid].target_part
        root = ET.fromstring(data_part.blob)
        nodes: list[str] = []
        for p in root.findall(f".//{{{_NS_A}}}p"):
            txt = _normalize_whitespace_inline(
                "".join(t.text or "" for t in p.findall(f".//{{{_NS_A}}}t"))
            ).strip()
            if txt:
                nodes.append(txt)
        if not nodes:
            return ""
        return "[Diagram]\n" + "\n".join(f"- {n}" for n in nodes)
    except Exception as e:
        logger.debug(f"Could not extract SmartArt from graphicFrame: {e}")
        return ""


def _extract_shape_content(slide, shape) -> str:
    """Extract structured content from a single non-group PPTX shape (text, table, chart, diagram)."""
    if shape.shape_type == MSO_SHAPE_TYPE.PICTURE:
        return ""
    if shape.has_table:
        return _extract_pptx_table(shape.table)
    if shape.has_chart:
        return _extract_pptx_chart(shape.chart)

    # SmartArt / Diagram graphic frames have <dgm:relIds> instead of has_text_frame
    smartart_txt = _extract_pptx_smartart(slide, shape)
    if smartart_txt:
        return smartart_txt

    if shape.has_text_frame:
        lines = _extract_pptx_text_frame(shape)
        return "\n".join(lines).strip()

    return ""


def _sort_spatial_blocks(blocks: list[tuple[int, int, str]], band_tol: int) -> list[tuple[int, int, str]]:
    """
    Sort shapes into human reading order using gap-based visual row clustering
    (avoids fixed grid boundary aliasing) then left-to-right within each row.
    """
    if len(blocks) <= 1:
        return blocks

    by_top = sorted(blocks, key=lambda b: (b[0], b[1]))
    rows: list[list[tuple[int, int, str]]] = [[by_top[0]]]
    row_anchor_top = by_top[0][0]

    for item in by_top[1:]:
        if item[0] - row_anchor_top <= band_tol:
            rows[-1].append(item)
        else:
            rows.append([item])
            row_anchor_top = item[0]

    ordered: list[tuple[int, int, str]] = []
    for row in rows:
        row.sort(key=lambda b: b[1])
        ordered.extend(row)
    return ordered


def _get_xml_shape_coords(elem: ET.Element) -> tuple[int, int]:
    """Read (top, left) EMUs from <a:xfrm><a:off x=... y=...> on a raw XML shape."""
    xfrm = elem.find(f".//{{{_NS_A}}}xfrm")
    if xfrm is None:
        return 0, 0
    off = xfrm.find(f"{{{_NS_A}}}off")
    if off is None:
        return 0, 0
    try:
        return int(off.get("y", "0")), int(off.get("x", "0"))
    except ValueError:
        return 0, 0


def _extract_alternate_content_shapes(
    container_el: ET.Element,
    slide_height: int,
    band_tol: int,
) -> tuple[list[str], list[tuple[int, int, str]]]:
    """
    Extract shapes wrapped inside <mc:AlternateContent> (used by PowerPoint for
    shapes containing Office Math <a14:m>, which python-pptx's slide.shapes skips).
    Returns (title_texts, body_blocks).
    """
    titles: list[str] = []
    blocks: list[tuple[int, int, str]] = []

    for alt in container_el.findall(f"{{{_NS_MC}}}AlternateContent"):
        choice = alt.find(f"{{{_NS_MC}}}Choice")
        target = choice if choice is not None else alt.find(f"{{{_NS_MC}}}Fallback")
        if target is None:
            continue

        for sp in target.findall(f".//{{{_NS_P}}}sp"):
            tx_body = sp.find(f"{{{_NS_P}}}txBody")
            if tx_body is None:
                continue
            lines = _extract_pptx_tx_body(tx_body, sp)
            content = "\n".join(lines).strip()
            if not content:
                continue
            top, left = _get_xml_shape_coords(sp)
            ph = sp.find(f".//{{{_NS_P}}}ph")
            is_title = ph is not None and ph.get("type") in ("title", "ctrTitle")
            if is_title and "```" not in content and "|" not in content:
                titles.append(content.replace("\n", " ").strip())
            else:
                blocks.append((top, left, content))

    return titles, blocks


def _extract_group_content(slide, group_shape, band_tol: int) -> str:
    """Recursively extract all text/tables inside a grouped diagram in spatial reading order."""
    entries: list[tuple[int, int, str]] = []
    for child in group_shape.shapes:
        top = getattr(child, "top", 0) or 0
        left = getattr(child, "left", 0) or 0
        if child.shape_type == MSO_SHAPE_TYPE.GROUP:
            content = _extract_group_content(slide, child, band_tol)
        else:
            content = _extract_shape_content(slide, child)
        if content:
            entries.append((top, left, content))

    # Also inspect AlternateContent (math boxes) directly inside this group
    _, alt_entries = _extract_alternate_content_shapes(group_shape._element, 0, band_tol)
    entries.extend(alt_entries)

    if not entries:
        return ""

    # Compute row tolerance in the group's own coordinate space
    tops = sorted(e[0] for e in entries)
    grp_span = max(1, tops[-1] - tops[0])
    grp_tol = max(1, min(band_tol, int(grp_span * 0.08)))
    ordered = _sort_spatial_blocks(entries, grp_tol)
    return "\n".join(item[2] for item in ordered)


def _is_slide_title_shape(shape, slide_height: int) -> bool:
    """Detect whether a shape holds the primary slide title."""
    if shape.is_placeholder:
        try:
            ph_type = shape.placeholder_format.type
            if ph_type in (PP_PLACEHOLDER.TITLE, PP_PLACEHOLDER.CENTER_TITLE):
                return True
        except Exception:
            pass
    # Heuristic for custom/Canva-exported PPTX without semantic placeholders:
    # top band (<15% slide height), non-code short title box
    top = getattr(shape, "top", 0) or 0
    height = getattr(shape, "height", 0) or 0
    if slide_height > 0 and top < slide_height * 0.14 and height < slide_height * 0.22:
        if shape.has_text_frame and len(shape.text_frame.text.strip()) <= 120:
            return True
    return False


def _extract_pptx(path: str) -> str:
    """
    Extract structured Markdown from a PPTX deck:
    slides in spatial reading order, group diagrams, SmartArt, AlternateContent math shapes,
    tables, charts, nested bullets, indented code blocks, and deduplicated speaker notes.
    """
    magic = _sniff_magic(path)
    if magic == "ole2":
        return _extract_legacy_ppt(path)
    if magic != "zip":
        raise ValueError(f"Invalid PPTX file format (detected signature: {magic}).")

    try:
        prs = Presentation(path)
    except Exception as e:
        raise ValueError(f"Failed to open PPTX archive: {e}") from e

    slide_height = int(prs.slide_height or 6858000)
    band_tol = max(1, int(slide_height * 0.045))  # ~4.5% of slide height (~0.34 in)

    slide_sections: list[str] = []
    last_note_text: str | None = None

    for slide_num, slide in enumerate(prs.slides, 1):
        title_texts: list[str] = []
        body_blocks: list[tuple[int, int, str]] = []

        for shape in slide.shapes:
            if shape.shape_type == MSO_SHAPE_TYPE.PICTURE:
                continue

            top = getattr(shape, "top", 0) or 0
            left = getattr(shape, "left", 0) or 0

            if shape.shape_type == MSO_SHAPE_TYPE.GROUP:
                grp_content = _extract_group_content(slide, shape, band_tol)
                if grp_content:
                    body_blocks.append((top, left, grp_content))
                continue

            content = _extract_shape_content(slide, shape)
            if not content:
                continue

            if _is_slide_title_shape(shape, slide_height) and "```" not in content and "|" not in content:
                title_texts.append(content.replace("\n", " ").strip())
            else:
                body_blocks.append((top, left, content))

        # Recover <mc:AlternateContent> shapes (e.g. Office Math <a14:m> boxes) skipped by python-pptx
        sp_tree = slide.shapes._spTree
        alt_titles, alt_blocks = _extract_alternate_content_shapes(sp_tree, slide_height, band_tol)
        title_texts.extend(alt_titles)
        body_blocks.extend(alt_blocks)

        ordered_blocks = _sort_spatial_blocks(body_blocks, band_tol)

        heading = f"## Slide {slide_num}"
        if title_texts:
            heading = f"## Slide {slide_num}: {' — '.join(title_texts)}"

        parts = [heading]
        parts.extend(b[2] for b in ordered_blocks)

        # Extract speaker notes (skip slide-number placeholder & deduplicate repeated notes)
        if slide.has_notes_slide:
            note_lines: list[str] = []
            for n_shape in slide.notes_slide.shapes:
                if n_shape.is_placeholder:
                    try:
                        if n_shape.placeholder_format.type == PP_PLACEHOLDER.SLIDE_NUMBER:
                            continue
                    except Exception:
                        pass
                if n_shape.has_text_frame:
                    txt = _clean_markdown(n_shape.text_frame.text)
                    if txt and not txt.isdigit():
                        note_lines.append(txt)
            note_text = "\n".join(note_lines).strip()
            if note_text and note_text != last_note_text:
                parts.append(f"**Speaker Notes:**\n{note_text}")
                last_note_text = note_text

        if len(parts) > 1 or title_texts:
            slide_sections.append("\n\n".join(parts))

    del prs
    gc.collect()

    cleaned_slides = _strip_repeating_boilerplate(slide_sections)
    result = _clean_markdown("\n\n".join(s for s in cleaned_slides if s.strip()))
    if not result:
        raise ValueError("No extractable text found in PPTX presentation.")
    return result


def _extract_legacy_ppt(path: str) -> str:
    """
    Extract text from a legacy binary PowerPoint 97-2003 (.ppt) file
    by walking OLE2 PowerPoint Document binary records using olefile.
    """
    magic = _sniff_magic(path)
    if magic == "zip":
        return _extract_pptx(path)
    if magic != "ole2":
        raise ValueError(f"Invalid PPT binary file (detected signature: {magic}).")

    if not olefile.isOleFile(path):
        raise ValueError("File is not a valid OLE2 .ppt binary document.")

    with olefile.OleFileIO(path) as ole:
        if ole.exists("EncryptedPackage"):
            raise ValueError("PPT file is password-protected/encrypted.")
        if not ole.exists("PowerPoint Document"):
            raise ValueError("Missing 'PowerPoint Document' stream inside .ppt file.")
        stream_data = ole.openstream("PowerPoint Document").read()

    # Record types per MS-PPT specification:
    # 0x03E8 = Slide container, 0x03F0 = Notes container, 0x03F8 = MainMaster container
    # 0x0FA0 = TextCharsAtom (UTF-16LE), 0x0FA8 = TextBytesAtom (cp1252)
    slides_text: list[list[str]] = []

    def _walk_records(data: bytes, offset: int, end: int, current_slide: list[str] | None, skip: bool) -> None:
        pos = offset
        while pos + 8 <= end:
            ver_inst, rec_type, rec_len = struct.unpack_from("<HHI", data, pos)
            rec_ver = ver_inst & 0x0F
            body_start = pos + 8
            body_end = min(end, body_start + rec_len)
            if body_end < body_start:
                break

            is_container = rec_ver == 0x0F
            if rec_type == 0x03F8:  # MainMaster template — skip template placeholder boilerplate
                pos = body_end
                continue
            if rec_type == 0x03E8:  # Slide container
                bucket: list[str] = []
                slides_text.append(bucket)
                if is_container:
                    _walk_records(data, body_start, body_end, bucket, False)
                pos = body_end
                continue
            if rec_type == 0x0FA0 and current_slide is not None and not skip:
                txt = data[body_start:body_end].decode("utf-16-le", errors="ignore")
                txt = txt.replace("\r", "\n").replace("\x0b", "\n").strip()
                if txt:
                    current_slide.append(txt)
            elif rec_type == 0x0FA8 and current_slide is not None and not skip:
                txt = data[body_start:body_end].decode("cp1252", errors="ignore")
                txt = txt.replace("\r", "\n").replace("\x0b", "\n").strip()
                if txt:
                    current_slide.append(txt)
            elif is_container:
                _walk_records(data, body_start, body_end, current_slide, skip)

            pos = body_end

    _walk_records(stream_data, 0, len(stream_data), None, False)

    # Fallback: if no Slide container 0x03E8 boundaries were matched, collect all text atoms directly
    if not any(slides_text):
        fallback_items: list[str] = []
        _walk_records(stream_data, 0, len(stream_data), fallback_items, False)
        if not fallback_items:
            raise ValueError("No extractable text found in legacy .ppt file.")
        return _clean_markdown("\n\n".join(fallback_items))

    slide_sections = [
        f"## Slide {idx}\n\n" + "\n\n".join(items)
        for idx, items in enumerate(slides_text, 1)
        if items
    ]
    cleaned = _strip_repeating_boilerplate(slide_sections)
    result = _clean_markdown("\n\n".join(s for s in cleaned if s.strip()))
    if not result:
        raise ValueError("No extractable text found in legacy .ppt file.")
    return result


# ---------------------------------------------------------------------------
# Plain Text Extractor
# ---------------------------------------------------------------------------

def _extract_text(path: str) -> str:
    """Read a plain text file with BOM & encoding fallback handling."""
    with open(path, "rb") as f:
        raw = f.read()

    if not raw.strip():
        raise ValueError("Text file is empty.")

    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = raw.decode("utf-16", errors="replace")
    elif raw.startswith(b"\xef\xbb\xbf"):
        text = raw.decode("utf-8-sig", errors="replace")
    else:
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            text = raw.decode("cp1252", errors="replace")

    return _clean_markdown(text)


# ---------------------------------------------------------------------------
# Public Entrypoints
# ---------------------------------------------------------------------------

_EXTRACTORS = {
    ".pdf": _extract_pdf,
    ".docx": _extract_docx,
    ".doc": _extract_legacy_doc,
    ".pptx": _extract_pptx,
    ".ppt": _extract_legacy_ppt,
    ".txt": _extract_text,
}


def extract_text_from_file(path: str, filename: str | None = None) -> str:
    """Extract structured Markdown from a local file path."""
    target_name = filename or path
    ext = os.path.splitext(target_name)[1].lower()
    if ext not in _EXTRACTORS:
        raise ValueError(
            f"Unsupported file extension '{ext}' for '{os.path.basename(target_name)}'. "
            "Allowed: PDF, DOC, DOCX, PPT, PPTX, TXT."
        )
    return _EXTRACTORS[ext](path)


async def download_file(url: str, suffix: str) -> str:
    """Download a remote file to a temporary location."""
    fd, temp_path = tempfile.mkstemp(suffix=suffix)
    os.close(fd)

    try:
        async with httpx.AsyncClient(timeout=60.0, follow_redirects=True) as client:
            response = await client.get(url)
            response.raise_for_status()
            with open(temp_path, "wb") as f:
                f.write(response.content)
        return temp_path
    except Exception:
        if os.path.exists(temp_path):
            os.remove(temp_path)
        raise


async def extract_text_from_url(url: str, filename: str) -> str:
    """
    Download a file and extract its structured Markdown content off the event loop.
    Supported extensions: .pdf, .docx, .doc, .pptx, .ppt, .txt
    """
    ext = os.path.splitext(filename)[1].lower()
    if ext not in _EXTRACTORS:
        raise ValueError(
            f"Unsupported file extension '{ext}' for '{filename}'. "
            "Allowed: PDF, DOC, DOCX, PPT, PPTX, TXT."
        )

    temp_path = await download_file(url, ext)
    try:
        return await asyncio.to_thread(_EXTRACTORS[ext], temp_path)
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)
