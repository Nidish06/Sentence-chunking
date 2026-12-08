"""Sentence-wise Markdown chunker using LangChain.

Performs sentence-wise chunking on all `.md` files in an input folder using
LangChain (`BaseLoader`, `BaseDocumentTransformer`, `MarkdownHeaderTextSplitter`,
a custom `SentenceTextSplitter(TextSplitter)`, and `RecursiveCharacterTextSplitter`),
preserving page numbers, sequential chunk IDs, deterministic SHA-256 `doc_id`,
heading/structural tags, and HTML-extracted tables matching `chunk.py`.

Outputs one `.jsonl` file per input Markdown file inside `sentence_chunk/`.

Usage:
    python sentence_chunk.py
    python sentence_chunk.py --input "md file" --output "sentence_chunk"
"""

from __future__ import annotations

import argparse
import re
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

from langchain_core.document_loaders import BaseLoader
from langchain_core.documents import BaseDocumentTransformer, Document
from langchain_text_splitters import (
    MarkdownHeaderTextSplitter,
    RecursiveCharacterTextSplitter,
    TextSplitter,
)

from chunk import (
    EXPLICIT_HEADER_PAGE_PATTERNS,
    HTML_TABLE_RE,
    UNNUMBERED_PAGE_BREAK_PATTERN,
    _is_md_separator_row,
    _md_table_to_html,
    _split_md_row,
    extract_act_tags,
    generate_doc_id,
    save_chunks,
    strip_yaml_frontmatter,
)

# ==============================================================================
# CONFIGURATION
# ==============================================================================
BASE_DIR = Path(__file__).resolve().parent
OUTPUT_DIR = BASE_DIR / "sentence_chunk"

DOC_TYPE_TAG = "DOC"
DEFAULT_OUTPUT_EXT = ".jsonl"
REMOVE_TABLE_FROM_TEXT = True
MAX_SENTENCE_CHARS = 4000  # Safety ceiling for abnormally long unpunctuated blocks

HEADERS_TO_SPLIT_ON: list[tuple[str, str]] = [
    ("#", "h1"),
    ("##", "h2"),
    ("###", "h3"),
    ("####", "h4"),
    ("#####", "h5"),
    ("######", "h6"),
]
HEADER_LEVEL_KEYS = [name for _, name in HEADERS_TO_SPLIT_ON]

TABLE_TOKEN_RE = re.compile(r"__TABLE_TOKEN_(\d+)__")
MD_HEADING_LINE_RE = re.compile(r"^\s*#{1,6}\s+\S.*$")
BARE_HASH_LINE_RE = re.compile(r"^\s*#{1,6}\s*$")
BLANK_PAGE_PLACEHOLDER_RE = re.compile(
    r"^\s*\*\[image-only\s*/\s*blank\s+page\s*-\s*no\s+text\]\*\s*$",
    re.IGNORECASE,
)
MD_IMAGE_LINE_RE = re.compile(r"^\s*!\[[^\]]*\]\([^)]+\)\s*$")
LIST_ITEM_START_RE = re.compile(
    r"^\s*(?:[-*+]\s+|(?:\d+(?:\.\d+)*|[a-zA-Z])[.)]\s+|\([a-zA-Z0-9]+\)\s+)"
)
BLOCKQUOTE_PREFIX_RE = re.compile(r"^\s*>\s?")

# Protection patterns for sentence boundary detection
_DOT_PLACEHOLDER = "\uE000"
_URL_OR_EMAIL_RE = re.compile(
    r"(?:https?://\S+|www\.\S+|\b[\w.+-]+@[\w-]+\.[\w.-]+|\b[\w/-]+\.(?:png|jpg|jpeg|pdf|md|jsonl|html|csv|xlsx)\b)",
    re.IGNORECASE,
)
_DOTTED_NUMBER_RE = re.compile(r"\b\d+(?:\.\d+)+\b")
_MULTI_DOT_ABBR_RE = re.compile(r"\b(?:[A-Za-z]{1,4}\.){2,}")
_KNOWN_ABBR_RE = re.compile(
    r"\b("
    r"mr|mrs|ms|dr|prof|sr|jr|st|no|nos|rs|vol|vols|fig|figs|ref|refs|"
    r"sec|secs|art|arts|ch|pt|dt|sl|dy|asst|addl|jt|pr|hon|govt|dept|"
    r"para|paras|pvt|ltd|co|inc|corp|dist|app|col|gen|capt|maj|lt|sh|smt|"
    r"km|vs|viz|approx|ed|eds|ibid|reg|cl|sub|pp|p|s|u/s|w\.e\.f|w\.r\.t"
    r")\.",
    re.IGNORECASE,
)
_ETC_NON_END_RE = re.compile(r"\betc\.(?=\s*(?:[,;:)\]]|[a-z]))", re.IGNORECASE)
_SINGLE_INITIAL_RE = re.compile(r"(?<![A-Za-z0-9.])([A-Z])\.(?=\s+[A-Z][a-zA-Z])")
_LEADING_ITEM_MARKER_RE = re.compile(
    r"(^|(?<=[\n:;(\[]))(\s*)(\d{1,3}|[a-zA-Z])\.(?=\s+)"
)
_SENTENCE_SPLIT_RE = re.compile(
    r'(?<=[.!?])(?:["”’)\]]*)(?=\s+(?:[A-Z“"\'(\[]|\d+(?:[.\uE000]\d+)*\s+[A-Z]|\([a-z0-9]+\)\s+))'
)


def resolve_default_input_dir() -> Path:
    """Locate the `md file` folder in the workspace or sibling chunk folders."""
    candidates = [
        BASE_DIR / "md file",
        BASE_DIR.parent / "Paragraph_chunk" / "md file",
        BASE_DIR.parent / "Page_wise_chunk" / "md file",
    ]
    for candidate in candidates:
        if candidate.is_dir() and any(candidate.glob("*.md")):
            return candidate
    return candidates[0]


def split_pages_clean(md_text: str, doc_stem: str) -> list[tuple[int, str]]:
    """Split Markdown by explicit `<!-- page N -->` markers cleanly.

    Strips the redundant leading `# <doc_stem>` banner if it appears immediately
    before `<!-- page 1 -->` so page 1 is not duplicated.
    """
    normalized = md_text.replace("\r\n", "\n").replace("\r", "\n")
    normalized = strip_yaml_frontmatter(normalized)
    lines = normalized.split("\n")

    first_non_empty = next((idx for idx, ln in enumerate(lines) if ln.strip()), None)
    if first_non_empty is not None:
        first_line = lines[first_non_empty].strip()
        if first_line.startswith("# ") and first_line[2:].strip().casefold() == doc_stem.casefold():
            lines[first_non_empty] = ""

    pages: list[tuple[int, str]] = []
    current_lines: list[str] = []
    current_page_num: int | None = None
    in_code_block = False

    for line in lines:
        if line.strip().startswith("```"):
            in_code_block = not in_code_block

        if not in_code_block:
            matched_page_num: int | None = None
            is_break = False

            for pattern in EXPLICIT_HEADER_PAGE_PATTERNS:
                m = pattern.match(line)
                if m:
                    is_break = True
                    if m.lastindex and m.group(1):
                        matched_page_num = int(m.group(1))
                    break

            if not is_break and UNNUMBERED_PAGE_BREAK_PATTERN.match(line):
                is_break = True

            if is_break:
                content = "\n".join(current_lines).strip()
                if content:
                    page_num = (
                        current_page_num
                        if current_page_num is not None
                        else len(pages) + 1
                    )
                    pages.append((page_num, content))
                current_lines = []
                current_page_num = matched_page_num
                continue

        current_lines.append(line)

    trailing = "\n".join(current_lines).strip()
    if trailing:
        page_num = current_page_num if current_page_num is not None else len(pages) + 1
        pages.append((page_num, trailing))

    if not pages:
        stripped = normalized.strip()
        if stripped:
            pages = [(1, stripped)]

    return pages


def tokenize_tables_on_page(page_text: str) -> tuple[str, list[str]]:
    """Extract tables into HTML and replace them with atomic `__TABLE_TOKEN_k__` blocks."""
    extracted_tables: list[str] = []

    def _replace_html_table(match: re.Match[str]) -> str:
        raw_html = re.sub(r"\s*\n\s*", "", match.group(0)).strip()
        idx = len(extracted_tables)
        extracted_tables.append(raw_html)
        return f"\n\n__TABLE_TOKEN_{idx}__\n\n"

    working_text = HTML_TABLE_RE.sub(_replace_html_table, page_text)
    lines = working_text.split("\n")
    out_lines: list[str] = []
    i = 0
    in_code_block = False

    while i < len(lines):
        line = lines[i]
        if line.strip().startswith("```"):
            in_code_block = not in_code_block
            out_lines.append(line)
            i += 1
            continue

        if BARE_HASH_LINE_RE.match(line):
            i += 1
            continue

        if (
            not in_code_block
            and i + 1 < len(lines)
            and "|" in line
            and _is_md_separator_row(lines[i + 1])
        ):
            header_cells = _split_md_row(line)
            if header_cells:
                body_rows: list[list[str]] = []
                j = i + 2
                while j < len(lines):
                    row_line = lines[j]
                    if (
                        not row_line.strip()
                        or "|" not in row_line
                        or row_line.strip().startswith("```")
                    ):
                        break
                    body_rows.append(_split_md_row(row_line))
                    j += 1

                html_table = _md_table_to_html(header_cells, body_rows)
                idx = len(extracted_tables)
                extracted_tables.append(html_table)
                out_lines.extend(["", f"__TABLE_TOKEN_{idx}__", ""])
                i = j
                continue

        out_lines.append(line)
        i += 1

    cleaned = re.sub(r"\n{3,}", "\n\n", "\n".join(out_lines)).strip()
    return cleaned, extracted_tables


def _merge_header_state(
    running_headers: dict[str, str],
    doc_headers: dict[str, str],
) -> dict[str, str]:
    """Update running header hierarchy across page breaks."""
    if not doc_headers:
        return dict(running_headers)

    updated = dict(running_headers)
    shallowest_idx = min(
        HEADER_LEVEL_KEYS.index(k)
        for k in doc_headers
        if k in HEADER_LEVEL_KEYS
    )
    for key in HEADER_LEVEL_KEYS[shallowest_idx:]:
        updated.pop(key, None)
    for key in HEADER_LEVEL_KEYS:
        if key in doc_headers and doc_headers[key].strip():
            updated[key] = doc_headers[key].strip()
    return updated


def _is_standalone_heading(text: str) -> bool:
    """Return True if a block is a single Markdown heading line (not a quoted prose sentence)."""
    lines = [ln.strip() for ln in text.strip().splitlines() if ln.strip()]
    if len(lines) != 1 or not MD_HEADING_LINE_RE.match(lines[0]):
        return False
    line = lines[0]
    # Avoid treating long mis-tagged quoted prose (e.g. `### “Organisation ...”`) as a heading prefix
    if len(line) > 160:
        return False
    if line.endswith((".", ".”", ".'", "?", "!")) and not _KNOWN_ABBR_RE.search(line):
        return False
    return True


def _merge_headings_with_content(docs: list[Document]) -> list[Document]:
    """Attach standalone Markdown heading blocks to the following paragraph or table."""
    merged: list[Document] = []
    pending_headings: list[str] = []

    for doc in docs:
        content = doc.page_content.strip()
        if not content:
            continue

        if _is_standalone_heading(content):
            pending_headings.append(content)
            continue

        if pending_headings:
            combined = "\n\n".join([*pending_headings, content])
            pending_headings = []
            merged.append(Document(page_content=combined, metadata=dict(doc.metadata)))
        else:
            merged.append(doc)

    if pending_headings:
        last_meta = docs[-1].metadata if docs else {}
        merged.append(
            Document(
                page_content="\n\n".join(pending_headings),
                metadata=dict(last_meta),
            )
        )

    return merged


def _split_heading_prefix(block_text: str) -> tuple[str, str]:
    """Separate leading standalone Markdown heading lines from the body content."""
    paragraphs = [p.strip() for p in re.split(r"\n{2,}", block_text.strip()) if p.strip()]
    heading_parts: list[str] = []
    idx = 0
    while idx < len(paragraphs) and _is_standalone_heading(paragraphs[idx]):
        heading_parts.append(paragraphs[idx])
        idx += 1

    if not heading_parts:
        return "", block_text.strip()
    if idx >= len(paragraphs):
        # Entire block is headings (e.g. a cover/title page)
        return "", "\n\n".join(heading_parts)
    return "\n\n".join(heading_parts), "\n\n".join(paragraphs[idx:])


def _split_logical_lines(body_text: str) -> list[str]:
    """Group soft-wrapped lines into logical paragraphs/list items while preserving structure."""
    lines = body_text.splitlines()
    units: list[str] = []
    buf: list[str] = []

    def _flush() -> None:
        if buf:
            units.append(" ".join(buf).strip())
            buf.clear()

    for raw_line in lines:
        stripped = raw_line.strip()
        if not stripped:
            _flush()
            continue

        if TABLE_TOKEN_RE.fullmatch(stripped) or MD_IMAGE_LINE_RE.match(stripped):
            _flush()
            units.append(stripped)
            continue

        # Preserve blockquote callout markers as separate units
        if stripped.startswith(">") and "**[" in stripped:
            _flush()
            units.append(stripped)
            continue

        clean_line = BLOCKQUOTE_PREFIX_RE.sub("", stripped).strip()
        if not clean_line:
            _flush()
            continue

        if MD_HEADING_LINE_RE.match(clean_line) or LIST_ITEM_START_RE.match(clean_line):
            _flush()
            buf.append(clean_line)
        else:
            buf.append(clean_line)

    _flush()
    return [u for u in units if u]


def _protect_dots(text: str) -> str:
    """Temporarily replace non-sentence-ending periods so boundary splitting stays accurate."""

    def _mask_all_dots(match: re.Match[str]) -> str:
        return match.group(0).replace(".", _DOT_PLACEHOLDER)

    def _mask_last_dot(match: re.Match[str]) -> str:
        s = match.group(0)
        return s[:-1] + _DOT_PLACEHOLDER if s.endswith(".") else s

    protected = _URL_OR_EMAIL_RE.sub(_mask_all_dots, text)
    protected = _DOTTED_NUMBER_RE.sub(_mask_all_dots, protected)
    protected = _MULTI_DOT_ABBR_RE.sub(_mask_all_dots, protected)
    protected = _KNOWN_ABBR_RE.sub(_mask_last_dot, protected)
    protected = _ETC_NON_END_RE.sub(_mask_last_dot, protected)
    protected = _SINGLE_INITIAL_RE.sub(lambda m: f"{m.group(1)}{_DOT_PLACEHOLDER}", protected)
    protected = _LEADING_ITEM_MARKER_RE.sub(
        lambda m: f"{m.group(1)}{m.group(2)}{m.group(3)}{_DOT_PLACEHOLDER}",
        protected,
    )
    return protected


def _split_unit_into_sentences(unit: str) -> list[str]:
    """Split a single logical paragraph/list-item into clean sentences."""
    stripped = unit.strip()
    if not stripped:
        return []
    if TABLE_TOKEN_RE.fullmatch(stripped) or MD_IMAGE_LINE_RE.match(stripped):
        return [stripped]
    if _is_standalone_heading(stripped):
        return [stripped]

    protected = _protect_dots(stripped)
    parts = [
        part.replace(_DOT_PLACEHOLDER, ".").strip()
        for part in _SENTENCE_SPLIT_RE.split(protected)
    ]
    return [p for p in parts if p]


class SentenceTextSplitter(TextSplitter):
    """LangChain TextSplitter that splits Markdown blocks into sentence chunks."""

    def __init__(
        self,
        max_sentence_chars: int = MAX_SENTENCE_CHARS,
        **kwargs: Any,
    ) -> None:
        super().__init__(chunk_size=max_sentence_chars, chunk_overlap=0, **kwargs)
        self.max_sentence_chars = max_sentence_chars
        self._fallback_splitter = RecursiveCharacterTextSplitter(
            chunk_size=max_sentence_chars,
            chunk_overlap=0,
            separators=["\n\n", "\n", "; ", ", ", " ", ""],
        )

    def split_text(self, text: str) -> list[str]:
        stripped = text.strip()
        if not stripped:
            return []

        heading_prefix, body = _split_heading_prefix(stripped)
        if not body:
            return [stripped]

        # If the body is purely a table token, attach heading prefix directly to it
        if TABLE_TOKEN_RE.fullmatch(body.strip()):
            return [f"{heading_prefix}\n\n{body.strip()}" if heading_prefix else body.strip()]

        sentences: list[str] = []
        for unit in _split_logical_lines(body):
            for sent in _split_unit_into_sentences(unit):
                if len(sent) > self.max_sentence_chars:
                    sentences.extend(self._fallback_splitter.split_text(sent))
                else:
                    sentences.append(sent)

        if not sentences:
            return [stripped]

        if heading_prefix:
            sentences[0] = f"{heading_prefix}\n\n{sentences[0]}"

        return sentences


class MarkdownFileLoader(BaseLoader):
    """LangChain BaseLoader that reads a Markdown file into a Document with hash doc_id."""

    def __init__(self, file_path: Path, doc_type_tag: str = DOC_TYPE_TAG) -> None:
        self.file_path = Path(file_path)
        self.doc_type_tag = doc_type_tag

    def lazy_load(self) -> Iterator[Document]:
        raw_text = self.file_path.read_text(encoding="utf-8")
        doc_id = generate_doc_id(self.file_path, prefix=self.doc_type_tag)
        yield Document(
            page_content=raw_text,
            metadata={
                "doc_id": doc_id,
                "document_name": self.file_path.stem,
                "type_code": self.doc_type_tag.upper(),
                "source": str(self.file_path),
            },
        )


def _build_chunk_tags(
    chunk_text: str,
    header_meta: dict[str, Any],
    has_table: bool,
    doc_type_tag: str,
) -> list[str]:
    """Build deduplicated tags combining doc type, active headings, and structural tags."""
    tags: list[str] = [doc_type_tag.lower(), "sentence"]
    if has_table:
        tags.append("has_table")

    for key in HEADER_LEVEL_KEYS:
        val = str(header_meta.get(key) or "").strip()
        if val and len(val) <= 120:
            tags.append(val)

    extra_tags = extract_act_tags(
        chunk_text,
        has_table=has_table,
        doc_type_tag=doc_type_tag,
    )
    for tag in extra_tags:
        if tag.casefold() != "page":
            tags.append(tag)

    seen: set[str] = set()
    unique_tags: list[str] = []
    for tag in tags:
        key = tag.casefold()
        if key not in seen:
            seen.add(key)
            unique_tags.append(tag)
    return unique_tags


def _active_title_from_meta(header_meta: dict[str, Any]) -> str:
    """Return the deepest non-empty heading from header metadata."""
    for key in reversed(HEADER_LEVEL_KEYS):
        val = str(header_meta.get(key) or "").strip()
        if val:
            return val
    return ""


class SentenceMarkdownTransformer(BaseDocumentTransformer):
    """LangChain BaseDocumentTransformer performing sentence-wise chunking with table & page metadata."""

    def __init__(
        self,
        remove_table_from_text: bool = REMOVE_TABLE_FROM_TEXT,
        max_sentence_chars: int = MAX_SENTENCE_CHARS,
    ) -> None:
        self.remove_table_from_text = remove_table_from_text
        self.header_splitter = MarkdownHeaderTextSplitter(
            headers_to_split_on=HEADERS_TO_SPLIT_ON,
            return_each_line=True,
            strip_headers=False,
        )
        self.sentence_splitter = SentenceTextSplitter(max_sentence_chars=max_sentence_chars)

    def transform_documents(
        self,
        documents: Sequence[Document],
        **kwargs: Any,
    ) -> list[Document]:
        output_docs: list[Document] = []

        for source_doc in documents:
            doc_id = str(source_doc.metadata["doc_id"])
            document_name = str(source_doc.metadata["document_name"])
            type_code = str(source_doc.metadata.get("type_code", DOC_TYPE_TAG)).upper()

            pages = split_pages_clean(source_doc.page_content, doc_stem=document_name)
            running_headers: dict[str, str] = {}
            chunk_counter = 0

            for page_number, page_content in pages:
                tokenized_page, page_tables = tokenize_tables_on_page(page_content)
                if not tokenized_page:
                    continue

                raw_blocks = self.header_splitter.split_text(tokenized_page)

                annotated_blocks: list[Document] = []
                for block in raw_blocks:
                    running_headers = _merge_header_state(running_headers, block.metadata)
                    meta = dict(running_headers)
                    meta["page_number"] = page_number
                    annotated_blocks.append(
                        Document(page_content=block.page_content, metadata=meta)
                    )

                merged_blocks = _merge_headings_with_content(annotated_blocks)
                sentence_docs = self.sentence_splitter.split_documents(merged_blocks)

                for doc in sentence_docs:
                    raw_text = doc.page_content.strip()
                    if not raw_text or BLANK_PAGE_PLACEHOLDER_RE.match(raw_text):
                        continue

                    token_indices = [int(m.group(1)) for m in TABLE_TOKEN_RE.finditer(raw_text)]
                    chunk_tables = [
                        page_tables[idx]
                        for idx in token_indices
                        if 0 <= idx < len(page_tables)
                    ]
                    has_table = len(chunk_tables) > 0

                    if self.remove_table_from_text:
                        clean_text = TABLE_TOKEN_RE.sub("", raw_text)
                    else:
                        clean_text = raw_text
                        for idx in token_indices:
                            if 0 <= idx < len(page_tables):
                                clean_text = clean_text.replace(
                                    f"__TABLE_TOKEN_{idx}__", page_tables[idx]
                                )

                    clean_text = re.sub(r"\n{3,}", "\n\n", clean_text).strip()

                    # Ensure table-only chunks retain their respective title in `text`
                    if not clean_text and has_table:
                        active_title = _active_title_from_meta(doc.metadata)
                        clean_text = active_title or f"Table on page {page_number}"

                    if not clean_text:
                        continue

                    chunk_counter += 1
                    tags = _build_chunk_tags(
                        chunk_text=clean_text,
                        header_meta=doc.metadata,
                        has_table=has_table,
                        doc_type_tag=type_code,
                    )

                    output_docs.append(
                        Document(
                            page_content=clean_text,
                            metadata={
                                "doc_id": doc_id,
                                "document_name": document_name,
                                "type_code": type_code,
                                "chunk_index": chunk_counter,
                                "chunk_type": "sentence",
                                "page_number": page_number,
                                "has_table": has_table,
                                "tables": chunk_tables,
                                "tags": tags,
                            },
                        )
                    )

        return output_docs


def document_to_record(doc: Document) -> dict[str, Any]:
    """Serialize a LangChain sentence Document into the target JSONL metadata layout."""
    meta = doc.metadata
    return {
        "doc_id": meta["doc_id"],
        "document_name": meta["document_name"],
        "type_code": meta["type_code"],
        "chunk_index": meta["chunk_index"],
        "chunk_type": meta["chunk_type"],
        "page_number": meta["page_number"],
        "has_table": meta["has_table"],
        "tables": meta["tables"],
        "tags": meta["tags"],
        "text": doc.page_content,
    }


def chunk_file_sentence(
    input_path: Path,
    doc_name: str = "",
    doc_type_tag: str = DOC_TYPE_TAG,
    remove_table_from_text: bool = REMOVE_TABLE_FROM_TEXT,
    max_sentence_chars: int = MAX_SENTENCE_CHARS,
) -> list[dict[str, Any]]:
    """Perform LangChain sentence-wise chunking on a single Markdown file."""
    if not input_path.exists():
        raise FileNotFoundError(f"Input file not found: {input_path}")

    loader = MarkdownFileLoader(input_path, doc_type_tag=doc_type_tag)
    raw_docs = loader.load()
    if doc_name.strip():
        for d in raw_docs:
            d.metadata["document_name"] = doc_name.strip()

    transformer = SentenceMarkdownTransformer(
        remove_table_from_text=remove_table_from_text,
        max_sentence_chars=max_sentence_chars,
    )
    sentence_docs = transformer.transform_documents(raw_docs)
    return [document_to_record(doc) for doc in sentence_docs]


def process_directory(
    input_dir: Path,
    output_dir: Path,
    doc_type_tag: str = DOC_TYPE_TAG,
) -> list[tuple[Path, Path, int]]:
    """Sentence-chunk every `.md` file in `input_dir` and save individual `.jsonl` files."""
    if not input_dir.exists() or not input_dir.is_dir():
        raise FileNotFoundError(f"Input directory not found: {input_dir}")

    md_files = sorted(input_dir.glob("*.md"))
    if not md_files:
        raise FileNotFoundError(f"No .md files found in: {input_dir}")

    output_dir.mkdir(parents=True, exist_ok=True)
    results: list[tuple[Path, Path, int]] = []

    for md_path in md_files:
        chunks = chunk_file_sentence(
            input_path=md_path,
            doc_type_tag=doc_type_tag,
        )
        written_path = save_chunks(
            chunks=chunks,
            output_path=output_dir,
            input_path=md_path,
            default_ext=DEFAULT_OUTPUT_EXT,
        )
        results.append((md_path, written_path, len(chunks)))

    return results


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="LangChain sentence-wise Markdown chunker."
    )
    parser.add_argument(
        "--input",
        default=str(resolve_default_input_dir()),
        help="Input folder containing .md files (or a single .md file)",
    )
    parser.add_argument(
        "--output",
        default=str(OUTPUT_DIR),
        help="Output folder for individual .jsonl files (default: sentence_chunk)",
    )
    parser.add_argument(
        "--type-code",
        default=DOC_TYPE_TAG,
        help="Document type tag prefix for doc_id and type_code (default: DOC)",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    input_path = Path(args.input)
    output_dir = Path(args.output)

    if input_path.is_file():
        chunks = chunk_file_sentence(input_path=input_path, doc_type_tag=args.type_code)
        written_path = save_chunks(
            chunks=chunks,
            output_path=output_dir,
            input_path=input_path,
            default_ext=DEFAULT_OUTPUT_EXT,
        )
        print(
            f"Processed {len(chunks)} sentence chunk(s) from "
            f"'{input_path}' -> '{written_path}'"
        )
    else:
        results = process_directory(
            input_dir=input_path,
            output_dir=output_dir,
            doc_type_tag=args.type_code,
        )
        for md_path, written_path, count in results:
            print(
                f"Processed {count} sentence chunk(s) from "
                f"'{md_path.name}' -> '{written_path}'"
            )


if __name__ == "__main__":
    main()
