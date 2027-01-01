"""Stage 1-3 Ingestion for DOCX Manuscripts.

Directly ingests DOCX manuscripts into `mdook.core.models.DocumentTree` and
`mdook.core.models.BookManifest`, bypassing PDF-specific extraction and
heuristic clustering. See `Mdook-docs/ROADMAP.md` (Phase 4).

Features:
- Reads DOCX package properties (title, author, revision date, comments).
- Extracts embedded media (images) and relationship maps.
- Parses Word footnotes (word/footnotes.xml) and endnotes (word/endnotes.xml)
  and splices markers inline at their exact run position.
- Dynamically detects the document's top-level chapter heading tier (Heading 1
  by default, or the highest heading tier present when Heading 1 is absent).
- Coalesces adjacent identically styled runs and preserves whitespace outside
  Markdown emphasis delimiters to prevent malformed markers.
- Coalesces consecutive list items (preserving `<w:ilvl>` nesting and
  sequential ordered numbering) and consecutive code lines.
- Associates `Caption`-styled paragraphs with preceding images.
- Maps Word tables into TableData (detects merged cells -> is_complex).
- Classifies front matter, body chapters, and back matter divisions.
- Auto-detects literature vs technical profile when profile is 'auto'.
"""

from __future__ import annotations

import logging
import re
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any

import docx
from docx.oxml.ns import qn
from docx.table import Table
from docx.text.hyperlink import Hyperlink
from docx.text.paragraph import Paragraph as DocxParagraph
from docx.text.run import Run

from mdook.core.models import (
    BlockQuote,
    BookManifest,
    Bookmark,
    BookMetadata,
    Chapter,
    CodeBlock,
    DocumentTree,
    Footnote,
    ImageRef,
    ListData,
    ListItem,
    Paragraph,
    ProfileName,
    Section,
    TableData,
    ZoneEntry,
)
from mdook.core.rules.code import is_monospace_font
from mdook.core.rules.paragraphs import FOOTNOTE_MARKER_SENTINEL

logger = logging.getLogger(__name__)

FRONT_MATTER_LABELS = frozenset(
    {
        "cover",
        "title",
        "titlepage",
        "title page",
        "copyright",
        "dedication",
        "preface",
        "foreword",
        "prologue",
        "halftitle",
        "frontmatter",
        "contents",
        "table of contents",
        "toc",
    }
)

BACK_MATTER_LABELS = frozenset(
    {
        "epilogue",
        "afterword",
        "appendix",
        "appendices",
        "bibliography",
        "references",
        "glossary",
        "index",
        "colophon",
        "acknowledgments",
        "acknowledgements",
        "about the author",
        "backmatter",
    }
)

NUMBERED_HEADING_RE = re.compile(r"^\s*\d+\.\d+(?:\.\d+)*\.?\s+\S")
HEADING_STYLE_RE = re.compile(r"^heading\s+(\d+)$", re.IGNORECASE)
GUTENBERG_START_RE = re.compile(r"\*{3}\s*START OF THE PROJECT GUTENBERG", re.IGNORECASE)
GUTENBERG_END_RE = re.compile(r"\*{3}\s*END OF THE PROJECT GUTENBERG", re.IGNORECASE)
W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"


def _wrap_markdown(text: str, marker: str) -> str:
    """Wrap non-whitespace core of `text` in `marker`, keeping outer spaces outside."""
    if not text or not text.strip():
        return text
    leading_len = len(text) - len(text.lstrip())
    trailing_len = len(text) - len(text.rstrip())
    leading = text[:leading_len]
    trailing = text[len(text) - trailing_len :] if trailing_len else ""
    core = text[leading_len : len(text) - trailing_len if trailing_len else len(text)]
    return f"{leading}{marker}{core}{marker}{trailing}"


def _safe_style_name(paragraph: DocxParagraph) -> str:
    style = paragraph.style
    if style is None or not style.name:
        return ""
    return style.name.lower().strip()


def _heading_level_of(paragraph: DocxParagraph) -> int | None:
    style_name = _safe_style_name(paragraph)
    m = HEADING_STYLE_RE.match(style_name)
    if m:
        return int(m.group(1))
    # Fallback: check explicit <w:outlineLvl> on paragraph properties
    ppr = paragraph._element.find(qn("w:pPr"))
    if ppr is not None:
        outline = ppr.find(qn("w:outlineLvl"))
        if outline is not None:
            val = outline.get(qn("w:val"))
            if val is not None and val.isdigit():
                lvl = int(val) + 1
                if 1 <= lvl <= 6:
                    return lvl
    return None


def _extract_list_info(paragraph: DocxParagraph) -> tuple[bool, bool, int]:
    """Return (is_list, is_ordered, nesting_level) for a Word paragraph."""
    style_name = _safe_style_name(paragraph)
    ppr = paragraph._element.find(qn("w:pPr"))
    num_pr = ppr.find(qn("w:numPr")) if ppr is not None else None

    is_list_style = "list" in style_name or style_name.startswith("bullet")
    if not is_list_style and num_pr is None:
        return False, False, 0

    level = 0
    if num_pr is not None:
        ilvl = num_pr.find(qn("w:ilvl"))
        if ilvl is not None:
            val = ilvl.get(qn("w:val"))
            if val is not None and val.isdigit():
                level = int(val)

    ordered = "number" in style_name or "decimal" in style_name or "ordered" in style_name
    return True, ordered, level


class DocxIngester:
    """Parses a DOCX manuscript file directly into BookManifest and DocumentTree."""

    def __init__(self, docx_path: Path, profile_override: str = "auto") -> None:
        self.docx_path = docx_path
        self.profile_override = profile_override
        self.temp_img_dir = Path(tempfile.mkdtemp(prefix="mdook_docx_img_"))
        self.footnotes_by_id: dict[str, str] = {}
        self.endnotes_by_id: dict[str, str] = {}
        self.rel_map: dict[str, str] = {}
        self.image_path_map: dict[str, Path] = {}
        self.table_count = 0
        self.code_count = 0
        self.math_count = 0
        self.numbered_headings_count = 0

    def ingest(self) -> tuple[BookManifest, DocumentTree]:
        self._extract_package_assets()

        doc = docx.Document(str(self.docx_path))
        metadata = self._extract_metadata(doc)

        # Determine chapter heading tier dynamically: if Heading 1 appears only
        # once (e.g. as the book title) while Heading 2 has >=2 entries, treat
        # Heading 2 as the chapter boundary and keep the single Heading 1 as
        # book title / front matter.
        level_counts: dict[int, int] = {}
        for p in doc.paragraphs:
            lvl = _heading_level_of(p)
            if lvl is not None and p.text.strip():
                level_counts[lvl] = level_counts.get(lvl, 0) + 1
        if level_counts:
            min_lvl = min(level_counts)
            if level_counts[min_lvl] == 1 and level_counts.get(min_lvl + 1, 0) >= 2:
                chapter_heading_level = min_lvl + 1
            else:
                chapter_heading_level = min_lvl
        else:
            chapter_heading_level = 1

        front_matter: list[Section] = []
        chapters: list[Chapter] = []
        back_matter: list[Section] = []
        bookmarks: list[Bookmark] = []

        # Current state while traversing blocks
        current_division = "body"
        current_chapter_title: str | None = None
        current_chapter_sections: list[Section] = []
        current_section = Section(title=None, level=2, content=[])
        current_footnotes: list[Footnote] = []
        seen_footnote_ids: set[str] = set()
        page_counter = 1
        has_seen_chapter = False
        in_gutenberg_footer = False

        def append_content(item: Any) -> None:
            """Append item to current_section, coalescing adjacent lists/code blocks."""
            if not current_section.content:
                current_section.content.append(item)
                return

            prev = current_section.content[-1]
            # Coalesce consecutive ListData blocks and auto-number ordered runs
            if isinstance(prev, ListData) and isinstance(item, ListData):
                for li in item.items:
                    if li.ordered:
                        # Count preceding consecutive ordered items at same level
                        run_count = 0
                        for existing in reversed(prev.items):
                            if existing.level == li.level and existing.ordered:
                                run_count += 1
                            elif existing.level < li.level:
                                break
                        li.marker = str(run_count + 1)
                    prev.items.append(li)
                return

            # Coalesce consecutive CodeBlock paragraphs into one fenced block
            if isinstance(prev, CodeBlock) and isinstance(item, CodeBlock):
                prev.lines.extend(item.lines)
                return

            current_section.content.append(item)

        def flush_chapter() -> None:
            nonlocal current_chapter_title, current_chapter_sections, current_section
            nonlocal current_footnotes, seen_footnote_ids, page_counter
            if current_section.content or current_section.title:
                current_chapter_sections.append(current_section)
                current_section = Section(title=None, level=2, content=[])

            if current_chapter_sections or current_chapter_title or current_footnotes:
                if current_division == "front_matter":
                    for sec in current_chapter_sections:
                        if sec.title is None:
                            sec.title = current_chapter_title or "Front Matter"
                        front_matter.append(sec)
                elif current_division == "back_matter":
                    for sec in current_chapter_sections:
                        if sec.title is None:
                            sec.title = current_chapter_title or "Back Matter"
                        back_matter.append(sec)
                else:
                    ch_num = len(chapters) + 1
                    ch_title = current_chapter_title or f"Chapter {ch_num}"
                    chapters.append(
                        Chapter(
                            number=ch_num,
                            title=ch_title,
                            level=1,
                            sections=current_chapter_sections,
                            footnotes=current_footnotes,
                            page_spans=[(page_counter, page_counter)],
                        )
                    )
                    page_counter += 1

                current_chapter_title = None
                current_chapter_sections = []
                current_footnotes = []
                seen_footnote_ids = set()

        for block in doc.iter_inner_content():
            if isinstance(block, DocxParagraph):
                style_name = _safe_style_name(block)
                p_text = block.text.strip()

                # Filter Project Gutenberg header/footer license boilerplate
                if GUTENBERG_END_RE.search(p_text):
                    in_gutenberg_footer = True
                    continue
                if in_gutenberg_footer:
                    continue
                if GUTENBERG_START_RE.search(p_text):
                    # Discard any license preamble accumulated before START marker
                    current_section = Section(title=None, level=2, content=[])
                    current_chapter_sections = []
                    continue

                # Handle Title / Subtitle before first chapter
                if not has_seen_chapter and style_name in ("title", "subtitle"):
                    if style_name == "title" and p_text and metadata.title == self.docx_path.stem:
                        metadata.title = p_text
                    if p_text:
                        front_matter.append(
                            Section(
                                title=None,
                                level=2,
                                content=[Paragraph(text=p_text, page_number=page_counter)],
                            )
                        )
                    continue

                heading_level = _heading_level_of(block)

                # 0. Single root heading above chapter_heading_level (e.g. book Title as H1)
                if (
                    heading_level is not None
                    and heading_level < chapter_heading_level
                    and p_text
                ):
                    if not has_seen_chapter:
                        if metadata.title == self.docx_path.stem:
                            metadata.title = p_text
                        front_matter.append(
                            Section(
                                title=None,
                                level=2,
                                content=[Paragraph(text=p_text, page_number=page_counter)],
                            )
                        )
                    continue

                # 1. Chapter Boundary / Division Boundary
                if heading_level == chapter_heading_level and p_text:
                    if not has_seen_chapter and (
                        current_section.content or current_chapter_sections
                    ):
                        # Move pre-chapter content into front matter
                        current_division = "front_matter"
                    flush_chapter()
                    has_seen_chapter = True
                    current_chapter_title = p_text
                    current_division = self._classify_division(p_text)
                    bookmarks.append(
                        Bookmark(
                            level=1,
                            title=p_text,
                            page_number=page_counter,
                        )
                    )
                    if NUMBERED_HEADING_RE.match(p_text):
                        self.numbered_headings_count += 1
                    continue

                # 2. Sub-section Boundary
                if heading_level is not None and heading_level > chapter_heading_level and p_text:
                    normalized_level = min(6, max(2, heading_level - chapter_heading_level + 1))
                    if current_section.content or current_section.title:
                        current_chapter_sections.append(current_section)
                    current_section = Section(title=p_text, level=normalized_level, content=[])
                    bookmarks.append(
                        Bookmark(
                            level=normalized_level,
                            title=p_text,
                            page_number=page_counter,
                        )
                    )
                    if NUMBERED_HEADING_RE.match(p_text):
                        self.numbered_headings_count += 1
                    continue

                # 3. Caption style immediately following an ImageRef
                if style_name == "caption" and p_text and current_section.content:
                    if isinstance(current_section.content[-1], ImageRef):
                        current_section.content[-1].caption = p_text
                        continue

                # Check for embedded drawings/images in this paragraph
                img_refs = self._extract_paragraph_images(block)
                for img_ref in img_refs:
                    append_content(img_ref)

                # Paragraph content items
                content_item, fn_refs = self._parse_paragraph(block, page_counter)
                if content_item:
                    append_content(content_item)

                for marker, fn_text in fn_refs:
                    if marker not in seen_footnote_ids:
                        seen_footnote_ids.add(marker)
                        current_footnotes.append(
                            Footnote(
                                marker=marker,
                                text=fn_text,
                                page_number=page_counter,
                                style="page_bottom",
                            )
                        )

            elif isinstance(block, Table):
                if in_gutenberg_footer:
                    continue
                self.table_count += 1
                table_item = self._parse_table(block, page_counter)
                if table_item:
                    append_content(table_item)

        flush_chapter()

        # Fallback: if no chapters created (e.g. document had no headings at all)
        if not chapters:
            if front_matter:
                for idx, sec in enumerate(front_matter, start=1):
                    chapters.append(
                        Chapter(
                            number=idx,
                            title=sec.title or f"Chapter {idx}",
                            level=1,
                            sections=[sec],
                            page_spans=[(idx, idx)],
                        )
                    )
                front_matter = []
            elif back_matter:
                for idx, sec in enumerate(back_matter, start=1):
                    chapters.append(
                        Chapter(
                            number=idx,
                            title=sec.title or f"Chapter {idx}",
                            level=1,
                            sections=[sec],
                            page_spans=[(idx, idx)],
                        )
                    )
                back_matter = []

        total_pages = max(len(chapters), 1)
        resolved_profile = self._resolve_profile(bookmarks)

        zone_map: list[ZoneEntry] = []
        if front_matter:
            zone_map.append(ZoneEntry(start_page=1, end_page=1, zone_type="front_matter"))
        if chapters:
            zone_map.append(ZoneEntry(start_page=1, end_page=total_pages, zone_type="body"))
        if back_matter:
            zone_map.append(
                ZoneEntry(start_page=total_pages, end_page=total_pages, zone_type="back_matter")
            )

        manifest = BookManifest(
            file_path=str(self.docx_path),
            title=metadata.title,
            author=metadata.author,
            total_pages=total_pages,
            needs_ocr=False,
            profile=resolved_profile,
            zone_map=zone_map,
            bookmarks=bookmarks or None,
            metadata={
                "isbn": metadata.isbn,
                "publisher": metadata.publisher,
                **metadata.extra,
            },
        )

        tree = DocumentTree(
            metadata=metadata,
            front_matter=front_matter,
            chapters=chapters,
            back_matter=back_matter,
        )

        return manifest, tree

    # -----------------------------------------------------------------------
    # Package XML & Assets Extraction
    # -----------------------------------------------------------------------

    def _extract_package_assets(self) -> None:
        """Read footnotes, endnotes, images, and relationships from the DOCX zip."""
        try:
            with zipfile.ZipFile(self.docx_path, "r") as zf:
                names = set(zf.namelist())
                # 1. Parse word/_rels/document.xml.rels
                if "word/_rels/document.xml.rels" in names:
                    rels_data = zf.read("word/_rels/document.xml.rels")
                    root = ET.fromstring(rels_data)
                    for rel in root.findall(f"{{{REL_NS}}}Relationship"):
                        r_id = rel.get("Id", "")
                        target = rel.get("Target", "")
                        if r_id and target:
                            self.rel_map[r_id] = target

                # 2. Extract images in word/media/
                for name in names:
                    if name.startswith("word/media/"):
                        dest_file = self.temp_img_dir / Path(name).name
                        dest_file.write_bytes(zf.read(name))
                        self.image_path_map[name] = dest_file
                        self.image_path_map[Path(name).name] = dest_file
                        rel_target = name.removeprefix("word/")
                        self.image_path_map[rel_target] = dest_file

                # 3. Parse word/footnotes.xml
                if "word/footnotes.xml" in names:
                    self._parse_notes_xml(
                        zf.read("word/footnotes.xml"), "footnote", self.footnotes_by_id
                    )

                # 4. Parse word/endnotes.xml
                if "word/endnotes.xml" in names:
                    self._parse_notes_xml(
                        zf.read("word/endnotes.xml"), "endnote", self.endnotes_by_id
                    )

        except Exception as exc:
            logger.debug("Error extracting DOCX package assets: %s", exc)

    def _parse_notes_xml(
        self, xml_bytes: bytes, tag_name: str, target_dict: dict[str, str]
    ) -> None:
        root = ET.fromstring(xml_bytes)
        for elem in root.findall(f"{{{W_NS}}}{tag_name}"):
            note_id = elem.get(f"{{{W_NS}}}id")
            note_type = elem.get(f"{{{W_NS}}}type")
            if note_type in ("separator", "continuationSeparator") or not note_id:
                continue
            text = " ".join("".join(elem.itertext()).split()).strip()
            cleaned_text = re.sub(r"^(?:\[\d+\]|\d+[\.:\s]+|\^|\*)\s*", "", text).strip()
            target_dict[note_id] = cleaned_text or text

    def _extract_metadata(self, doc: docx.Document) -> BookMetadata:
        props = doc.core_properties
        title = (props.title or "").strip() or self.docx_path.stem
        author = (props.author or "").strip() or "Unknown"

        extra: dict[str, Any] = {}
        if props.comments:
            extra["comments"] = props.comments
        if props.created:
            extra["created"] = str(props.created)
            extra["year"] = props.created.year

        return BookMetadata(
            title=title,
            author=author,
            extra=extra,
        )

    def _classify_division(self, title: str) -> str:
        title_clean = title.lower().strip()
        for label in FRONT_MATTER_LABELS:
            if title_clean == label or title_clean.startswith(f"{label} "):
                return "front_matter"
        for label in BACK_MATTER_LABELS:
            if title_clean == label or title_clean.startswith(f"{label} "):
                return "back_matter"
        return "body"

    # -----------------------------------------------------------------------
    # Paragraph & Table Parsing
    # -----------------------------------------------------------------------

    def _run_style_key(self, r: Run) -> tuple[bool, bool, bool, bool, bool, bool]:
        is_mono = bool(r.font.name and is_monospace_font(r.font.name))
        return (
            is_mono,
            bool(r.bold),
            bool(r.italic),
            bool(r.font.strike),
            bool(r.font.superscript),
            bool(r.font.subscript),
        )

    def _format_styled_text(
        self, text: str, style_key: tuple[bool, bool, bool, bool, bool, bool]
    ) -> str:
        if not text:
            return ""
        is_mono, is_bold, is_italic, is_strike, is_sup, is_sub = style_key
        if is_mono:
            text = _wrap_markdown(text, "`")
        if is_bold:
            text = _wrap_markdown(text, "**")
        if is_italic:
            text = _wrap_markdown(text, "*")
        if is_strike:
            text = _wrap_markdown(text, "~~")
        if is_sup:
            text = _wrap_markdown(text, "^")
        if is_sub:
            text = _wrap_markdown(text, "~")
        return text

    def _parse_paragraph(
        self, p: DocxParagraph, page_number: int
    ) -> tuple[Any | None, list[tuple[str, str]]]:
        style_name = _safe_style_name(p)
        fn_refs: list[tuple[str, str]] = []

        parts: list[str] = []
        is_all_monospace = True
        has_non_empty_runs = False

        # Buffer adjacent runs with identical styling so `**a****b**` coalesces to `**ab**`
        pending_text: str = ""
        pending_style: tuple[bool, bool, bool, bool, bool, bool] | None = None

        def flush_pending() -> None:
            nonlocal pending_text, pending_style
            if pending_text and pending_style is not None:
                parts.append(self._format_styled_text(pending_text, pending_style))
            pending_text = ""
            pending_style = None

        for item in p.iter_inner_content():
            if isinstance(item, Hyperlink):
                flush_pending()
                inner_text = "".join(self._format_run(r) for r in item.runs) or item.text
                inner_stripped = inner_text.strip()
                if item.url and inner_stripped:
                    parts.append(f"[{inner_stripped}]({item.url})")
                elif inner_text:
                    parts.append(inner_text)
                if inner_stripped:
                    has_non_empty_runs = True
                    is_all_monospace = False
            elif isinstance(item, Run):
                # Check for inline footnote or endnote references inside this run
                run_fn_refs = item._element.xpath(".//w:footnoteReference")
                run_en_refs = item._element.xpath(".//w:endnoteReference")

                if run_fn_refs or run_en_refs:
                    flush_pending()
                    for fn_ref in run_fn_refs:
                        fn_id = fn_ref.get(qn("w:id"))
                        if fn_id and fn_id in self.footnotes_by_id:
                            fn_refs.append((fn_id, self.footnotes_by_id[fn_id]))
                            parts.append(
                                f"{FOOTNOTE_MARKER_SENTINEL}{fn_id}{FOOTNOTE_MARKER_SENTINEL}"
                            )
                    for en_ref in run_en_refs:
                        en_id = en_ref.get(qn("w:id"))
                        if en_id and en_id in self.endnotes_by_id:
                            marker = f"en-{en_id}" if en_id in self.footnotes_by_id else en_id
                            fn_refs.append((marker, self.endnotes_by_id[en_id]))
                            parts.append(
                                f"{FOOTNOTE_MARKER_SENTINEL}{marker}{FOOTNOTE_MARKER_SENTINEL}"
                            )
                    if not item.text:
                        continue

                run_text = item.text
                if not run_text:
                    continue

                if run_text.strip():
                    has_non_empty_runs = True
                    if not item.font.name or not is_monospace_font(item.font.name):
                        is_all_monospace = False

                style_key = self._run_style_key(item)
                if pending_style == style_key:
                    pending_text += run_text
                else:
                    flush_pending()
                    pending_style = style_key
                    pending_text = run_text

        flush_pending()

        full_text = "".join(parts).strip()
        if not full_text:
            return None, fn_refs

        # Style: Quote / Blockquote
        if "quote" in style_name:
            lines = [ln.strip() for ln in full_text.splitlines() if ln.strip()]
            return BlockQuote(lines=lines, page_number=page_number, italic=True), fn_refs

        # Style or <w:numPr>: List Item
        is_list, ordered, level = _extract_list_info(p)
        if is_list:
            item_obj = ListItem(
                text=full_text,
                level=level,
                ordered=ordered,
                marker="1" if ordered else None,
            )
            return ListData(items=[item_obj], page_number=page_number), fn_refs

        # Style: Code block
        if (
            "code" in style_name
            or "preformatted" in style_name
            or (has_non_empty_runs and is_all_monospace)
        ):
            self.code_count += 1
            lines = p.text.splitlines() or [p.text]
            return CodeBlock(lines=lines, page_number=page_number), fn_refs

        # Normal prose paragraph
        return Paragraph(text=full_text, page_number=page_number), fn_refs

    def _format_run(self, r: Run) -> str:
        return self._format_styled_text(r.text, self._run_style_key(r))

    def _extract_paragraph_images(self, p: DocxParagraph) -> list[ImageRef]:
        """Detect drawings and inline blips in a paragraph and map to ImageRef."""
        images: list[ImageRef] = []
        for blip in p._element.xpath(".//a:blip"):
            embed_id = blip.get(qn("r:embed"))
            if not embed_id or embed_id not in self.rel_map:
                continue
            target = self.rel_map[embed_id]
            local_path = (
                self.image_path_map.get(target)
                or self.image_path_map.get(Path(target).name)
                or self.image_path_map.get(f"word/{target}")
            )
            if local_path and local_path.exists():
                images.append(
                    ImageRef(
                        source_path=str(local_path),
                        figure_id=Path(target).stem,
                    )
                )
        return images

    def _parse_table(self, table: Table, page_number: int) -> TableData | None:
        rows: list[list[str]] = []
        is_complex = False

        for row in table.rows:
            row_cells: list[str] = []
            for cell in row.cells:
                grid_span = cell._tc.xpath(".//w:gridSpan")
                v_merge = cell._tc.xpath(".//w:vMerge")
                if grid_span or v_merge:
                    is_complex = True
                cell_text = " ".join(cell.text.split())
                row_cells.append(cell_text)
            if any(row_cells):
                rows.append(row_cells)

        if not rows:
            return None
        return TableData(cells=rows, is_complex=is_complex, page_number=page_number)

    def _resolve_profile(self, bookmarks: list[Bookmark]) -> ProfileName:
        if self.profile_override in ("literature", "technical"):
            return self.profile_override  # type: ignore[return-value]

        score = 0
        if self.numbered_headings_count >= 2:
            score += 3
        elif self.numbered_headings_count == 1:
            score += 1

        if any(NUMBERED_HEADING_RE.match(bm.title) for bm in bookmarks):
            score += 3

        if self.code_count >= 2:
            score += 3
        elif self.code_count == 1:
            score += 1

        if self.table_count >= 2:
            score += 2
        elif self.table_count == 1:
            score += 1

        detected: ProfileName = "technical" if score >= 3 else "literature"
        logger.info("DOCX profile auto-detected as '%s' (score=%d)", detected, score)
        return detected


def parse_docx(
    docx_path: Path, profile_override: str = "auto"
) -> tuple[BookManifest, DocumentTree]:
    """Public entry point for DOCX manuscript ingestion."""
    ingester = DocxIngester(docx_path, profile_override=profile_override)
    return ingester.ingest()
