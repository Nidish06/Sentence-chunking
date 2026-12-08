"""Raw pagewise Markdown chunker for Act documents.

Performs 1-to-1 raw pagewise chunking (one chunk per page, no chunk size or
overlap splitting) and outputs JSON Lines (one compact JSON object per line),
matching the sample chunking format:
- doc_id: Deterministic SHA-256 hash-based ID (e.g. ACT-A1B2C3D4E5F6)
- document_name: Document name (auto-derived from filename or configured manually)
- type_code: Document type tag (default: "ACT")
- chunk_index: Numeric chunk identifier (1, 2, 3, ...)
- chunk_type: "page"
- page_number: Page number (1, 2, 3, ...)
- has_table: Boolean indicating whether the page contains any table
- tables: List of extracted tables formatted as HTML <table>...</table> strings
- tags: Extracted Act tags (type, structural headings, chapters, sections, rules, etc.)
- text: Raw page text/content

Usage:
1. Set INPUT_PATH and OUTPUT_PATH below, then run:
       python chunk.py
   - If OUTPUT_PATH is a folder (e.g. `C:/nidish_project/chunk/Chunk_OP`) or empty,
     the output is saved as `<input_md_name>.jsonl` (one JSON chunk per line).
2. Or pass paths via CLI:
       python chunk.py --input path/to/act.md --output path/to/output_folder
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import re
from pathlib import Path
from typing import Any

# ==============================================================================
# USER CONFIGURATION - Add your input and output paths here
# ==============================================================================
INPUT_PATH = r"C:\nidish_project\chunk\The_Tamil_Nadu_Transparency_in_Tenders_Rules_2000_Amendments.md.jsonl"
OUTPUT_PATH = r"C:\nidish_project\chunk\Chunk_OP"

# Optional settings
DOC_NAME = ""  # Leave empty to use the input file name without extension
DOC_TYPE_TAG = "ACT"  # Prefix for doc_id and `type_code`
OFFICE = ""  # Optional office metadata (included when non-empty)
DEFAULT_OUTPUT_EXT = ".jsonl"  # One JSON object per line (change to ".json" if you prefer .json extension)
REMOVE_TABLE_FROM_TEXT = True  # True: extract tables into `tables` only; False: keep in `text` too
SPLIT_ON_HORIZONTAL_RULE = True  # Fallback: split pages on `---` / `-----` if no explicit page markers exist
# ==============================================================================


# Patterns for detecting page boundaries in Markdown files
EXPLICIT_HEADER_PAGE_PATTERNS = [
    # <!-- Page 1 -->, <!-- page: 1 -->, <!-- page_number: 1 -->
    re.compile(r"^\s*<!--\s*page(?:[_\s:-]*number)?\s*[:=]?\s*(\d+)\s*-->\s*$", re.IGNORECASE),
    # # Page 1, ## Page 1, ### Page 1
    re.compile(r"^\s*#{1,6}\s*page\s+(\d+)\s*$", re.IGNORECASE),
    # --- Page 1 --- or === Page 1 === or [Page 1]
    re.compile(r"^\s*(?:[-=]{2,}\s*)?\[?\s*page\s+(\d+)\s*\]?(?:\s*[-=]{2,})?\s*$", re.IGNORECASE),
    # <page 1> or <page number="1">
    re.compile(r"^\s*<page(?:\s+number\s*=\s*[\"']?(\d+)[\"']?)?\s*/?>\s*$", re.IGNORECASE),
]

# Footer marker commonly produced by PDF->MD extractors, e.g. `Page 1 of 20` followed by `---`
FOOTER_PAGE_OF_TOTAL_PATTERN = re.compile(
    r"^\s*(?:\*{0,2})page\s+(\d+)\s+of\s+\d+(?:\*{0,2})\s*$",
    re.IGNORECASE,
)

UNNUMBERED_PAGE_BREAK_PATTERN = re.compile(
    r"^\s*(?:<!--\s*page\s*break\s*-->|<pagebreak\s*/?>)\s*$",
    re.IGNORECASE,
)

HORIZONTAL_RULE_PATTERN = re.compile(r"^\s*(?:-{3,}|\*{3,}|_{3,})\s*$")
MD_SEPARATOR_CELL_RE = re.compile(r"^:?-{2,}:?$")
HTML_TABLE_RE = re.compile(r"<table\b[^>]*>.*?</table>", re.IGNORECASE | re.DOTALL)
FENCED_CODE_BLOCK_RE = re.compile(r"```.*?```", re.DOTALL)


def generate_doc_id(file_path: Path, prefix: str = "ACT") -> str:
    """Create a deterministic document ID using a SHA-256 hash of the file."""
    hasher = hashlib.sha256()
    with file_path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            hasher.update(chunk)
    digest = hasher.hexdigest()[:12].upper()
    clean_prefix = prefix.strip().upper() or "DOC"
    return f"{clean_prefix}-{digest}"


def strip_yaml_frontmatter(text: str) -> str:
    """Remove leading YAML frontmatter if present so `---` is not mistaken for a page break."""
    if text.startswith("---\n") or text.startswith("---\r\n"):
        match = re.match(r"^---\r?\n.*?\r?\n---\r?\n", text, flags=re.DOTALL)
        if match:
            return text[match.end() :]
    return text


def split_markdown_pages(md_text: str, split_on_hr: bool = True) -> list[tuple[int, str]]:
    """Split Markdown content into raw (page_number, page_content) pairs.

    Detection priority:
    1. Footer markers like `Page 1 of 20` (optionally followed by `---`)
    2. Explicit header/comment page markers (`<!-- Page N -->`, `## Page N`, `<!-- pagebreak -->`, etc.)
    3. Form feed characters (`\\f`)
    4. Standalone horizontal rules (`---`, `-----`, `***`) when split_on_hr is True
    5. Fallback to a single page (page 1)
    """
    normalized = md_text.replace("\r\n", "\n").replace("\r", "\n")
    normalized = strip_yaml_frontmatter(normalized)
    lines = normalized.split("\n")

    # 1. Check for footer markers like `Page 1 of 20` (common in Act PDF->MD outputs)
    footer_pages: list[tuple[int, str]] = []
    buf: list[str] = []
    found_footer_marker = False
    in_code_block = False
    i = 0

    while i < len(lines):
        line = lines[i]
        if line.strip().startswith("```"):
            in_code_block = not in_code_block

        if not in_code_block:
            footer_match = FOOTER_PAGE_OF_TOTAL_PATTERN.match(line)
            if footer_match:
                found_footer_marker = True
                page_num = int(footer_match.group(1))
                # Include the footer line in raw page content if desired, or strip trailing HR after it
                buf.append(line)
                content = "\n".join(buf).strip()
                if content:
                    footer_pages.append((page_num, content))
                buf = []
                i += 1
                # Skip blank lines and optional `---` separator immediately following the footer
                while i < len(lines) and not lines[i].strip():
                    i += 1
                if i < len(lines) and HORIZONTAL_RULE_PATTERN.match(lines[i]):
                    i += 1
                continue

        buf.append(line)
        i += 1

    if found_footer_marker:
        trailing = "\n".join(buf).strip()
        if trailing:
            next_num = footer_pages[-1][0] + 1 if footer_pages else 1
            footer_pages.append((next_num, trailing))
        return footer_pages

    # 2. Check for explicit header or comment page markers
    explicit_pages: list[tuple[int, str]] = []
    current_lines: list[str] = []
    current_page_num: int | None = None
    found_explicit_marker = False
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
                found_explicit_marker = True
                if current_lines and "".join(current_lines).strip():
                    page_num = current_page_num if current_page_num is not None else len(explicit_pages) + 1
                    explicit_pages.append((page_num, "\n".join(current_lines).strip()))
                current_lines = []
                current_page_num = matched_page_num
                continue

        current_lines.append(line)

    if found_explicit_marker:
        if current_lines and "".join(current_lines).strip():
            page_num = current_page_num if current_page_num is not None else len(explicit_pages) + 1
            explicit_pages.append((page_num, "\n".join(current_lines).strip()))
        return explicit_pages

    # 3. Check for form feed (\f) page separators
    if "\f" in normalized:
        raw_pages = normalized.split("\f")
        pages = [
            (idx, content.strip())
            for idx, content in enumerate(raw_pages, start=1)
            if content.strip()
        ]
        if pages:
            return pages

    # 4. Fallback: split on horizontal rules (`---`, `-----`, `***`) outside code blocks
    if split_on_hr:
        hr_pages: list[str] = []
        buf = []
        in_code_block = False

        for line in lines:
            if line.strip().startswith("```"):
                in_code_block = not in_code_block
            if not in_code_block and HORIZONTAL_RULE_PATTERN.match(line):
                section = "\n".join(buf).strip()
                if section:
                    hr_pages.append(section)
                buf = []
                continue
            buf.append(line)

        trailing = "\n".join(buf).strip()
        if trailing:
            hr_pages.append(trailing)

        if len(hr_pages) > 1:
            return [(idx, content) for idx, content in enumerate(hr_pages, start=1)]

    # 5. Single-page fallback
    stripped = normalized.strip()
    return [(1, stripped)] if stripped else []


def _split_md_row(line: str) -> list[str]:
    """Split a Markdown table row into stripped cell values, respecting escaped pipes."""
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|") and not stripped.endswith(r"\|"):
        stripped = stripped[:-1]
    cells = re.split(r"(?<!\\)\|", stripped)
    return [cell.replace(r"\|", "|").strip() for cell in cells]


def _is_md_separator_row(line: str) -> bool:
    """Return True if a line is a Markdown table separator row like `| --- | :---: |`."""
    if "|" not in line and "-" not in line:
        return False
    cells = _split_md_row(line)
    if not cells:
        return False
    return all(bool(MD_SEPARATOR_CELL_RE.match(cell)) for cell in cells)


def _md_table_to_html(header_cells: list[str], body_rows: list[list[str]]) -> str:
    """Convert parsed Markdown table headers and rows into a clean HTML <table> string."""
    col_count = max(
        [len(header_cells)] + [len(row) for row in body_rows],
        default=len(header_cells),
    )

    def pad(row: list[str]) -> list[str]:
        return row + [""] * (col_count - len(row))

    parts = ["<table>", "<thead>", "<tr>"]
    for cell in pad(header_cells):
        parts.append(f"<th>{html.escape(cell)}</th>")
    parts.extend(["</tr>", "</thead>"])

    if body_rows:
        parts.append("<tbody>")
        for row in body_rows:
            parts.append("<tr>")
            for cell in pad(row):
                parts.append(f"<td>{html.escape(cell)}</td>")
            parts.append("</tr>")
        parts.append("</tbody>")

    parts.append("</table>")
    return "".join(parts)


def extract_tables_and_clean_text(page_text: str, remove_table_from_text: bool = True) -> tuple[list[str], str]:
    """Extract both embedded HTML tables and Markdown pipe tables in HTML format."""
    extracted_tables: list[str] = []
    html_placeholders: dict[str, str] = {}

    def _replace_html_table(match: re.Match[str]) -> str:
        raw_html = re.sub(r"\s*\n\s*", "", match.group(0)).strip()
        token = f"__HTML_TABLE_TOKEN_{len(extracted_tables)}__"
        extracted_tables.append(raw_html)
        html_placeholders[token] = "" if remove_table_from_text else match.group(0)
        return f"\n{token}\n"

    working_text = HTML_TABLE_RE.sub(_replace_html_table, page_text)

    lines = working_text.split("\n")
    cleaned_lines: list[str] = []
    i = 0
    in_code_block = False

    while i < len(lines):
        line = lines[i]
        if line.strip().startswith("```"):
            in_code_block = not in_code_block
            cleaned_lines.append(line)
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
                    if not row_line.strip() or "|" not in row_line or row_line.strip().startswith("```"):
                        break
                    body_rows.append(_split_md_row(row_line))
                    j += 1

                html_table = _md_table_to_html(header_cells, body_rows)
                extracted_tables.append(html_table)

                if not remove_table_from_text:
                    cleaned_lines.extend(lines[i:j])

                i = j
                continue

        cleaned_lines.append(line)
        i += 1

    final_text = "\n".join(cleaned_lines)
    for token, replacement in html_placeholders.items():
        final_text = final_text.replace(token, replacement)

    final_text = re.sub(r"\n{3,}", "\n\n", final_text).strip()
    return extracted_tables, final_text


def extract_act_tags(page_text: str, has_table: bool, doc_type_tag: str = "ACT") -> list[str]:
    """Extract structural and legal reference tags from an Act page."""
    tags: list[str] = [doc_type_tag.lower(), "page"]
    if has_table:
        tags.append("has_table")

    searchable = FENCED_CODE_BLOCK_RE.sub("", page_text)

    tag_patterns = [
        # English Act structures
        re.compile(r"\b(Chapter\s+[IVXLCDM0-9]+[A-Z]?)\b", re.IGNORECASE),
        re.compile(r"\b(Part\s+[IVXLCDM0-9]+[A-Z]?)\b", re.IGNORECASE),
        re.compile(r"\b(Schedule\s+[IVXLCDM0-9]+|First\s+Schedule|Second\s+Schedule|Third\s+Schedule)\b", re.IGNORECASE),
        re.compile(r"\b(Section\s+\d+[A-Z]?(?:\(\d+\))?)\b", re.IGNORECASE),
        re.compile(r"\b(Rule\s+\d+[A-Z]?(?:\(\d+\))?)\b", re.IGNORECASE),
        re.compile(r"\b(Article\s+\d+[A-Z]?)\b", re.IGNORECASE),
        # Hindi / Devanagari Act structures
        re.compile(r"(अध्याय[\s\-–]*[0-9०-९IVXLCDM]+)"),
        re.compile(r"(धारा\s+[0-9०-९]+[क-ह]?)"),
        re.compile(r"(नियम\s+[0-9०-९]+(?:\([0-9०-९]+\))?)"),
        re.compile(r"(अनुसूची[\s\-–]*[0-9०-९]+)"),
    ]

    for pattern in tag_patterns:
        for match in pattern.findall(searchable):
            cleaned = re.sub(r"\s+", " ", match).strip()
            if cleaned:
                tags.append(cleaned)

    for heading_match in re.finditer(r"^\s*#{1,3}\s+(.+?)\s*$", searchable, flags=re.MULTILINE):
        heading = re.sub(r"\s+", " ", heading_match.group(1)).strip(" -:#")
        if heading and len(heading) <= 80:
            tags.append(heading)

    seen: set[str] = set()
    unique_tags: list[str] = []
    for tag in tags:
        key = tag.casefold()
        if key not in seen:
            seen.add(key)
            unique_tags.append(tag)

    return unique_tags


def _load_pages_from_jsonl(input_path: Path) -> tuple[str | None, list[tuple[int, str, list[str]]]]:
    """Read pre-extracted page records from a `.jsonl` / `.md.jsonl` file."""
    pages: list[tuple[int, str, list[str]]] = []
    inferred_doc_name: str | None = None

    with input_path.open("r", encoding="utf-8") as f:
        for idx, raw_line in enumerate(f, start=1):
            line = raw_line.strip()
            if not line:
                continue
            obj = json.loads(line)
            if not inferred_doc_name:
                inferred_doc_name = obj.get("document_name") or obj.get("doc_name")
            page_num = int(obj.get("page_number") or obj.get("chunk_index") or idx)
            text = str(obj.get("text") or obj.get("content") or "")
            existing_tables = [str(t) for t in (obj.get("tables") or obj.get("table") or []) if t]
            pages.append((page_num, text, existing_tables))

    return inferred_doc_name, pages


def chunk_file(
    input_path: Path,
    doc_name: str = "",
    doc_type_tag: str = "ACT",
    remove_table_from_text: bool = True,
    split_on_hr: bool = True,
) -> list[dict[str, Any]]:
    """Perform raw pagewise chunking (1 chunk per page) on a `.md` or `.jsonl` file."""
    if not input_path.exists():
        raise FileNotFoundError(f"Input file not found: {input_path}")

    doc_id = generate_doc_id(input_path, prefix=doc_type_tag)
    chunks: list[dict[str, Any]] = []

    if input_path.suffix.lower() == ".jsonl":
        inferred_name, jsonl_pages = _load_pages_from_jsonl(input_path)
        resolved_doc_name = doc_name.strip() or inferred_name or input_path.stem
        page_items = jsonl_pages
    else:
        raw_md = input_path.read_text(encoding="utf-8")
        resolved_doc_name = doc_name.strip() or input_path.stem
        page_items = [
            (page_num, page_content, [])
            for page_num, page_content in split_markdown_pages(raw_md, split_on_hr=split_on_hr)
        ]

    for chunk_id, (page_number, page_content, preset_tables) in enumerate(page_items, start=1):
        extracted_tables, clean_text = extract_tables_and_clean_text(
            page_content,
            remove_table_from_text=remove_table_from_text,
        )
        all_tables = preset_tables + extracted_tables if preset_tables else extracted_tables
        has_table = len(all_tables) > 0
        tags = extract_act_tags(
            page_content,
            has_table=has_table,
            doc_type_tag=doc_type_tag,
        )

        record: dict[str, Any] = {
            "doc_id": doc_id,
            "document_name": resolved_doc_name,
            "type_code": doc_type_tag.upper(),
        }
        if OFFICE.strip():
            record["office"] = OFFICE.strip()

        record.update(
            {
                "chunk_index": chunk_id,
                "chunk_type": "page",
                "page_number": page_number,
                "has_table": has_table,
                "tables": all_tables,
                "tags": tags,
                "text": clean_text,
            }
        )
        chunks.append(record)

    return chunks


def _default_output_stem(input_path: Path) -> str:
    """Return the default base filename derived from the input `.md` (or `.md.jsonl`) file."""
    name_lower = input_path.name.lower()
    if name_lower.endswith(".md.jsonl"):
        return input_path.name[: -len(".md.jsonl")]
    return input_path.stem


def save_chunks(
    chunks: list[dict[str, Any]],
    output_path: Path | None,
    input_path: Path,
    default_ext: str = DEFAULT_OUTPUT_EXT,
) -> Path:
    """Save chunks as one compact JSON object per line (JSONL), matching the sample format.

    - If `output_path` is empty/None: saves `<input_dir>/<input_stem><default_ext>`.
    - If `output_path` is a directory or has no extension (e.g. `Chunk_OP`):
      saves `<output_path>/<input_stem><default_ext>`.
    - Otherwise writes directly to `output_path` (one JSON object per line).
    """
    default_stem = _default_output_stem(input_path)
    ext = default_ext if default_ext.startswith(".") else f".{default_ext}"

    if output_path is None or not str(output_path).strip():
        resolved_output = input_path.parent / f"{default_stem}{ext}"
    elif output_path.is_dir() or not output_path.suffix:
        output_path.mkdir(parents=True, exist_ok=True)
        resolved_output = output_path / f"{default_stem}{ext}"
    else:
        resolved_output = output_path

    resolved_output.parent.mkdir(parents=True, exist_ok=True)
    with resolved_output.open("w", encoding="utf-8") as f:
        for chunk in chunks:
            f.write(json.dumps(chunk, ensure_ascii=False) + "\n")
    return resolved_output


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Raw pagewise Markdown chunker for Act documents.")
    parser.add_argument("--input", default=INPUT_PATH, help="Path to input .md (or .jsonl) file")
    parser.add_argument(
        "--output",
        default=OUTPUT_PATH,
        help="Output folder, .json file, or .jsonl file (leave empty to save <md_name>.json next to input)",
    )
    parser.add_argument("--doc-name", default=DOC_NAME, help="Optional document name override")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    input_path = Path(args.input)
    output_path = Path(args.output) if str(args.output).strip() else None

    chunks = chunk_file(
        input_path=input_path,
        doc_name=args.doc_name,
        doc_type_tag=DOC_TYPE_TAG,
        remove_table_from_text=REMOVE_TABLE_FROM_TEXT,
        split_on_hr=SPLIT_ON_HORIZONTAL_RULE,
    )
    written_path = save_chunks(chunks, output_path, input_path=input_path)
    print(f"Processed {len(chunks)} page chunk(s) from '{input_path}' -> '{written_path}'")


if __name__ == "__main__":
    main()
