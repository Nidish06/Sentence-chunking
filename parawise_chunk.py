"""Para-wise Markdown chunker using LangChain.

Performs para-wise chunking on all `.md` files in an input folder using
LangChain (`MarkdownHeaderTextSplitter` + `RecursiveCharacterTextSplitter`),
preserving page numbers, sequential chunk IDs, deterministic SHA-256 `doc_id`,
heading/structural tags, and HTML-extracted tables matching `chunk.py`.

Outputs one `.jsonl` file per input Markdown file inside `Parawise_chunk/`.

Usage:
    python parawise_chunk.py
    python parawise_chunk.py --input "md file" --output "Parawise_chunk"
"""

from __future__ import annotations

import argparse
import re
from pathlib import Path
from typing import Any

from langchain_core.documents import Document
from langchain_text_splitters import (
    MarkdownHeaderTextSplitter,
    RecursiveCharacterTextSplitter,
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
INPUT_DIR = Path(__file__).resolve().parent / "md file"
OUTPUT_DIR = Path(__file__).resolve().parent / "Parawise_chunk"

DOC_TYPE_TAG = "DOC"
DEFAULT_OUTPUT_EXT = ".jsonl"
REMOVE_TABLE_FROM_TEXT = True
MAX_PARAGRAPH_CHARS = 4000  # Safety ceiling; normal paragraphs remain 1-to-1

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


def split_pages_clean(md_text: str, doc_stem: str) -> list[tuple[int, str]]:
    """Split Markdown by explicit `<!-- page N -->` markers cleanly.

    Strips the redundant leading `# <doc_stem>` banner if it appears immediately
    before `<!-- page 1 -->` so page 1 is not duplicated.
    """
    normalized = md_text.replace("\r\n", "\n").replace("\r", "\n")
    normalized = strip_yaml_frontmatter(normalized)
    lines = normalized.split("\n")

    # Drop a single leading `# <doc_stem>` banner before the first page marker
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
    # Find the shallowest header level introduced in doc_headers
    shallowest_idx = min(
        HEADER_LEVEL_KEYS.index(k)
        for k in doc_headers
        if k in HEADER_LEVEL_KEYS
    )
    # Clear that level and all deeper levels before applying doc_headers
    for key in HEADER_LEVEL_KEYS[shallowest_idx:]:
        updated.pop(key, None)
    for key in HEADER_LEVEL_KEYS:
        if key in doc_headers and doc_headers[key].strip():
            updated[key] = doc_headers[key].strip()
    return updated


def _is_standalone_heading(text: str) -> bool:
    """Return True if a block consists solely of a single Markdown heading line."""
    lines = [ln.strip() for ln in text.strip().splitlines() if ln.strip()]
    return len(lines) == 1 and bool(MD_HEADING_LINE_RE.match(lines[0]))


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

    # If the page ends with a trailing heading and nothing after it, keep it as a block
    if pending_headings:
        last_meta = docs[-1].metadata if docs else {}
        merged.append(
            Document(
                page_content="\n\n".join(pending_headings),
                metadata=dict(last_meta),
            )
        )

    return merged


def _build_chunk_tags(
    chunk_text: str,
    header_meta: dict[str, Any],
    has_table: bool,
    doc_type_tag: str,
) -> list[str]:
    """Build deduplicated tags combining doc type, active headings, and legal/structural tags."""
    tags: list[str] = [doc_type_tag.lower(), "paragraph"]
    if has_table:
        tags.append("has_table")

    for key in HEADER_LEVEL_KEYS:
        val = str(header_meta.get(key) or "").strip()
        if val and len(val) <= 120:
            tags.append(val)

    # Reuse Act/structural pattern extraction from chunk.py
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


def chunk_file_parawise(
    input_path: Path,
    doc_name: str = "",
    doc_type_tag: str = DOC_TYPE_TAG,
    remove_table_from_text: bool = REMOVE_TABLE_FROM_TEXT,
    max_paragraph_chars: int = MAX_PARAGRAPH_CHARS,
) -> list[dict[str, Any]]:
    """Perform LangChain para-wise chunking on a Markdown file."""
    if not input_path.exists():
        raise FileNotFoundError(f"Input file not found: {input_path}")

    raw_md = input_path.read_text(encoding="utf-8")
    resolved_doc_name = doc_name.strip() or input_path.stem
    doc_id = generate_doc_id(input_path, prefix=doc_type_tag)

    header_splitter = MarkdownHeaderTextSplitter(
        headers_to_split_on=HEADERS_TO_SPLIT_ON,
        return_each_line=True,  # Splits strictly at paragraph/blank-line boundaries
        strip_headers=False,    # Preserves heading text so bolded body text is never dropped
    )
    sub_splitter = RecursiveCharacterTextSplitter(
        chunk_size=max_paragraph_chars,
        chunk_overlap=0,
        separators=["\n\n", "\n", ". ", " ", ""],
    )

    pages = split_pages_clean(raw_md, doc_stem=input_path.stem)
    running_headers: dict[str, str] = {}
    records: list[dict[str, Any]] = []
    chunk_counter = 0

    for page_number, page_content in pages:
        tokenized_page, page_tables = tokenize_tables_on_page(page_content)
        if not tokenized_page:
            continue

        # Step 1: LangChain header + paragraph-boundary split
        raw_para_docs = header_splitter.split_text(tokenized_page)

        # Carry over and update heading hierarchy across pages
        annotated_docs: list[Document] = []
        for doc in raw_para_docs:
            running_headers = _merge_header_state(running_headers, doc.metadata)
            meta = dict(running_headers)
            meta["page_number"] = page_number
            annotated_docs.append(Document(page_content=doc.page_content, metadata=meta))

        # Step 2: Merge standalone heading lines into their respective content/table
        merged_docs = _merge_headings_with_content(annotated_docs)

        # Step 3: Guard oversized paragraphs with LangChain RecursiveCharacterTextSplitter
        final_para_docs: list[Document] = []
        for doc in merged_docs:
            if len(doc.page_content) > max_paragraph_chars:
                final_para_docs.extend(sub_splitter.split_documents([doc]))
            else:
                final_para_docs.append(doc)

        # Step 4: Build output metadata records matching chunk.py schema
        for doc in final_para_docs:
            raw_text = doc.page_content.strip()
            if not raw_text or BLANK_PAGE_PLACEHOLDER_RE.match(raw_text):
                continue

            # Extract any HTML tables referenced by tokens inside this paragraph
            token_indices = [int(m.group(1)) for m in TABLE_TOKEN_RE.finditer(raw_text)]
            chunk_tables = [
                page_tables[idx]
                for idx in token_indices
                if 0 <= idx < len(page_tables)
            ]
            has_table = len(chunk_tables) > 0

            if remove_table_from_text:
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
                doc_type_tag=doc_type_tag,
            )

            records.append(
                {
                    "doc_id": doc_id,
                    "document_name": resolved_doc_name,
                    "type_code": doc_type_tag.upper(),
                    "chunk_index": chunk_counter,
                    "chunk_type": "paragraph",
                    "page_number": page_number,
                    "has_table": has_table,
                    "tables": chunk_tables,
                    "tags": tags,
                    "text": clean_text,
                }
            )

    return records


def process_directory(
    input_dir: Path,
    output_dir: Path,
    doc_type_tag: str = DOC_TYPE_TAG,
) -> list[tuple[Path, Path, int]]:
    """Para-wise chunk every `.md` file in `input_dir` into `output_dir`."""
    if not input_dir.exists() or not input_dir.is_dir():
        raise FileNotFoundError(f"Input directory not found: {input_dir}")

    md_files = sorted(input_dir.glob("*.md"))
    if not md_files:
        raise FileNotFoundError(f"No .md files found in: {input_dir}")

    output_dir.mkdir(parents=True, exist_ok=True)
    results: list[tuple[Path, Path, int]] = []

    for md_path in md_files:
        chunks = chunk_file_parawise(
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
        description="LangChain para-wise Markdown chunker."
    )
    parser.add_argument(
        "--input",
        default=str(INPUT_DIR),
        help="Input folder containing .md files (or a single .md file)",
    )
    parser.add_argument(
        "--output",
        default=str(OUTPUT_DIR),
        help="Output folder for individual .jsonl files (default: Parawise_chunk)",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    input_path = Path(args.input)
    output_dir = Path(args.output)

    if input_path.is_file():
        chunks = chunk_file_parawise(input_path=input_path)
        written_path = save_chunks(
            chunks=chunks,
            output_path=output_dir,
            input_path=input_path,
            default_ext=DEFAULT_OUTPUT_EXT,
        )
        print(
            f"Processed {len(chunks)} paragraph chunk(s) from "
            f"'{input_path}' -> '{written_path}'"
        )
    else:
        results = process_directory(input_dir=input_path, output_dir=output_dir)
        for md_path, written_path, count in results:
            print(
                f"Processed {count} paragraph chunk(s) from "
                f"'{md_path.name}' -> '{written_path}'"
            )


if __name__ == "__main__":
    main()
