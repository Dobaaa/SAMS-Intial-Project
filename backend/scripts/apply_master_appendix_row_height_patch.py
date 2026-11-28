"""Appendix "Time for Completion" rows: drop oversized minimum heights.

"Time for Completion" (4.2(a)) kept a 1500-twip min height from when it held
two lines (Project + Subcontract Works); "Milestones" (4.2(b)) had 948. Both
now hold one line, so the dead space pushed the Milestones row onto its own
page (43 pages) as soon as any earlier cell wrapped one extra line.
Sets both to the sibling rows' ~526 twips.

Idempotent; writes ``.pre-rowheight.bak`` on first run.
Run from backend/:  venv/bin/python -m scripts.apply_master_appendix_row_height_patch
"""
from __future__ import annotations

import shutil

from docx import Document
from docx.oxml.ns import qn

from services.docx_pdf_service import MASTER_DOCX

TARGETS = ("Time for Completion", "Time for Completion of the Sections (Milestones)")
HEIGHT = "526"


def main() -> None:
    bak = MASTER_DOCX.with_suffix(".docx.pre-rowheight.bak")
    if not bak.exists():
        shutil.copy2(MASTER_DOCX, bak)
    doc = Document(MASTER_DOCX)
    hits = 0
    for tbl in doc.tables:
        for row in tbl.rows:
            label = row.cells[0].text.strip()
            if label in TARGETS:
                h = row._tr.find(qn("w:trPr")).find(qn("w:trHeight"))
                h.set(qn("w:val"), HEIGHT)
                hits += 1
    assert hits == 2, hits
    doc.save(MASTER_DOCX)
    print(f"patched {hits} rows")


if __name__ == "__main__":
    main()
