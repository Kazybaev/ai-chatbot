"""Convert docs/operator_knowledge_intake.md → .docx with operator-friendly styling.

Handles only the markdown subset used in that document:
  #/##/### headings, paragraphs, **bold**, bullet/numbered lists, tables,
  >quotes, and `___` underlined blanks. Not a general-purpose md→docx tool.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.shared import Pt, RGBColor

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "docs" / "operator_knowledge_intake.md"
DST = ROOT / "docs" / "operator_knowledge_intake.docx"

BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
INLINE_CODE_RE = re.compile(r"`([^`]+)`")
BLANK_LINE_RE = re.compile(r"_{5,}")


def add_runs(paragraph, text: str) -> None:
    """Render **bold** and `code` inline. Other text becomes plain runs."""
    pos = 0
    tokens = []
    for match in re.finditer(r"(\*\*.+?\*\*|`[^`]+`)", text):
        if match.start() > pos:
            tokens.append(("plain", text[pos : match.start()]))
        chunk = match.group(0)
        if chunk.startswith("**"):
            tokens.append(("bold", chunk[2:-2]))
        else:
            tokens.append(("code", chunk[1:-1]))
        pos = match.end()
    if pos < len(text):
        tokens.append(("plain", text[pos:]))
    if not tokens:
        tokens = [("plain", text)]

    for kind, content in tokens:
        if not content:
            continue
        run = paragraph.add_run(content)
        if kind == "bold":
            run.bold = True
        elif kind == "code":
            run.font.name = "Consolas"
            run.font.color.rgb = RGBColor(0x33, 0x33, 0x33)


def parse_table(lines: list[str], start: int) -> tuple[list[list[str]], int]:
    """Parse a markdown table starting at line index `start`. Return rows + new index."""
    rows: list[list[str]] = []
    i = start
    while i < len(lines) and lines[i].strip().startswith("|"):
        raw = lines[i].strip().strip("|")
        cells = [c.strip() for c in raw.split("|")]
        # Skip separator row (---|---).
        if not all(set(c) <= set("-: ") for c in cells if c):
            rows.append(cells)
        i += 1
    return rows, i


def main() -> int:
    md = SRC.read_text(encoding="utf-8")
    lines = md.split("\n")

    doc = Document()

    # Default font tweaks: easier reading, wider margins kept at Word defaults.
    style = doc.styles["Normal"]
    style.font.name = "Calibri"
    style.font.size = Pt(11)

    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()

        # Blank line → spacing only.
        if not stripped:
            i += 1
            continue

        # Headings.
        if stripped.startswith("# "):
            doc.add_heading(stripped[2:].strip(), level=0)
            i += 1
            continue
        if stripped.startswith("## "):
            doc.add_heading(stripped[3:].strip(), level=1)
            i += 1
            continue
        if stripped.startswith("### "):
            doc.add_heading(stripped[4:].strip(), level=2)
            i += 1
            continue

        # Horizontal rule → spacer paragraph.
        if stripped == "---":
            p = doc.add_paragraph()
            p.add_run("─" * 40).font.color.rgb = RGBColor(0xCC, 0xCC, 0xCC)
            p.alignment = WD_ALIGN_PARAGRAPH.CENTER
            i += 1
            continue

        # Blockquote.
        if stripped.startswith("> "):
            p = doc.add_paragraph(style="Intense Quote")
            add_runs(p, stripped[2:])
            i += 1
            continue

        # Tables.
        if stripped.startswith("|"):
            rows, new_i = parse_table(lines, i)
            if rows:
                table = doc.add_table(rows=len(rows), cols=len(rows[0]))
                table.style = "Light Grid Accent 1"
                for r_idx, row in enumerate(rows):
                    for c_idx, cell_text in enumerate(row):
                        if c_idx >= len(table.rows[r_idx].cells):
                            continue
                        cell = table.rows[r_idx].cells[c_idx]
                        cell.text = ""
                        p = cell.paragraphs[0]
                        add_runs(p, cell_text)
                        if r_idx == 0:
                            for run in p.runs:
                                run.bold = True
                doc.add_paragraph()  # trailing spacer
            i = new_i
            continue

        # Bullet list.
        if stripped.startswith("- "):
            p = doc.add_paragraph(style="List Bullet")
            add_runs(p, stripped[2:])
            i += 1
            continue

        # Numbered list (1., 2., …).
        num_match = re.match(r"^(\d+)\.\s+(.*)$", stripped)
        if num_match:
            p = doc.add_paragraph(style="List Number")
            add_runs(p, num_match.group(2))
            i += 1
            continue

        # Underline-style blank fill-in.
        if BLANK_LINE_RE.fullmatch(stripped.replace(" ", "")):
            p = doc.add_paragraph()
            run = p.add_run("_" * 80)
            run.font.color.rgb = RGBColor(0x99, 0x99, 0x99)
            i += 1
            continue

        # Regular paragraph.
        p = doc.add_paragraph()
        add_runs(p, stripped)
        i += 1

    doc.save(DST)
    print(f"Wrote {DST.relative_to(ROOT)} ({DST.stat().st_size // 1024} KB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
