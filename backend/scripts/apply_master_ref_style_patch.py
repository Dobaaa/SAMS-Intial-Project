"""Match the master's body style to '2 Page SCA FORMAT': single line spacing only.
Idempotent; writes .pre-refstyle.bak on first run. Usage: python scripts/apply_master_ref_style_patch.py [src] [dst]"""
import shutil, sys
from pathlib import Path
from docx import Document

SRC = Path(sys.argv[1] if len(sys.argv) > 1 else Path(__file__).parent.parent / "masters/sca_master_v1.docx")
DST = Path(sys.argv[2]) if len(sys.argv) > 2 else SRC
bak = SRC.with_name(SRC.name + ".pre-refstyle.bak")
if DST == SRC and not bak.exists():
    shutil.copy(SRC, bak)

d = Document(SRC)
def fix(p, _in_table):
    p.paragraph_format.line_spacing = 1.0
for p in d.paragraphs: fix(p, False)
for t in d.tables:
    for row in t.rows:
        for c in row.cells:
            for p in c.paragraphs: fix(p, True)
d.save(DST)
print("saved", DST)
